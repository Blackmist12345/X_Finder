"""収集の 1 回分: N1 設定読込 → N2 収集 → N3 一次フィルタ → N12/N15 保存 → 手動追加の取り込み → 遡り・2 回目の N3 → N4 AI 判定 → N10 採点。

環境変数:
  MODE   production(保存して検索時間枠を進める)/ backfill(HOURS 時間前から取り直して保存する)/ dry_run(何も保存しない試し)/ diagnose(検索の条件を変えて件数を比べる。何も保存しない)
  HOURS  dry_run と初回の実行で、何時間さかのぼるか
"""
import os
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

from finder import account_step, collect, deleted_step, filters, image_step, judge, judge_step, link_step, manual_step, mention_step, search_diag, store, tree_step
from finder.config import load_config
from finder.d1 import D1
from finder.notion import Notion

OVERLAP_SECONDS = 180       # 前回の終わりから 3 分重ねて取る(取りこぼし防止。重なった分も課金されるので短めに)
MAX_WINDOW_HOURS = 48       # 長く止まっていた場合の上限
WINDOW_KEY = "last_window_end"
PURGE_DAY_KEY = "purge_day"          # 掃除(削除予定・遡りの片付け)を最後にした日(UTC)。1 日 1 回だけにする
MONTH_COST_KEY = "month_cost_sum"    # 今月の費用の、前回までの合計(サービスごと)と、そこまでに読んだ costs の id
ROWS_READ_KEY = "d1_rows_read"       # 今日(UTC)の収集で D1 が読んだ行数の合計
ZERO_SINCE_KEY = "zero_fetch_since"   # 0件が続き始めた時刻(取れたら消す)
ZERO_ALERTED_KEY = "zero_fetch_alerted"  # 0件が続いていることを知らせたか(1回だけ失敗にしてメールを出す)
ZERO_ALERT_HOURS = 6        # 夜でもふつうはこの時間までに1件は取れる
FAIL_SINCE_KEY = "fetch_fail_since"      # 検索先(Redly・SocialData)の一時的な失敗(遅い・混雑・不調)が続き始めた時刻(取れたら消す)
FAIL_ALERTED_KEY = "fetch_fail_alerted"  # 続いていることを知らせたか(1回だけ失敗にしてメールを出す)
FAIL_ALERT_HOURS = 1        # 一時的な失敗がこの時間続いたら知らせる。失敗した回は検索時間枠を進めないので、次に取れた回で取り戻せる
JST = timezone(timedelta(hours=9))


def jst(ts):
    return datetime.fromtimestamp(ts, JST).strftime("%m/%d %H:%M")


def write_summary(lines):
    text = "\n".join(lines) + "\n"
    print(text)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text)


D1_FREE_ROWS_PER_DAY = 5_000_000  # D1 の無料枠(1 日に読める行数。00:00 UTC = 日本時間 9:00 に戻る)


def rows_read_lines(d1, production, now=None):
    """今回の実行で D1 が読んだ行数(多い順)と、今日(UTC)の収集での合計。画面を開いて読んだ分は入らない。"""
    reads = getattr(d1, "rows_read", None)
    if not reads:
        return []
    total = sum(reads.values())
    top = "、".join(f"{k} {v:,}" for k, v in reads.most_common(6) if v)
    lines = ["", f"D1 の読み取り: 今回 {total:,}行" + (f"(多い順: {top})" if top else "")]
    if production:
        today = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%d")
        saved = d1.get_meta(ROWS_READ_KEY) or {}
        day_total = (saved.get("rows", 0) if saved.get("day") == today else 0) + total
        runs = (saved.get("runs", 0) if saved.get("day") == today else 0) + 1
        d1.set_meta(ROWS_READ_KEY, {"day": today, "rows": day_total, "runs": runs})
        lines.append(f"- 今日(日本時間 9:00 から)の収集での合計: {day_total:,}行 / 無料枠 {D1_FREE_ROWS_PER_DAY:,}行"
                     f"({day_total / D1_FREE_ROWS_PER_DAY:.1%}、{runs}回。画面を開いて読んだ分は別)")
    return lines


def month_cost_lines(d1, basic, production=True):
    start = datetime.now(JST).replace(day=1, hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).isoformat()
    # 今月の費用の行を毎回全部は読まない。前回までの合計を meta に置き、そのあとに足された行だけ読む(D1 の読み取り行数を増やさないため)
    saved = d1.get_meta(MONTH_COST_KEY) or {}
    if saved.get("month") != start:
        saved = {"month": start, "last_id": 0, "usd": {}}
    # NOT INDEXED: 日時の索引ではなく id の順に、前回の続きからだけ読ませる
    rows = d1.query("SELECT service, SUM(usd) AS usd, MAX(id) AS last_id FROM costs NOT INDEXED "
                    "WHERE id > ? AND at >= ? GROUP BY service", [saved.get("last_id") or 0, start])
    sums = dict(saved.get("usd") or {})
    for r in rows:
        sums[r["service"]] = sums.get(r["service"], 0) + (r["usd"] or 0)
    if rows and production:
        d1.set_meta(MONTH_COST_KEY, {"month": start, "last_id": max(r["last_id"] for r in rows), "usd": sums})
    rows = [{"service": k, "usd": sums[k]} for k in sorted(sums)]
    rate, goal = basic["為替レート(円/ドル)"], basic["月の費用の目標(円)"]
    total = sum(r["usd"] or 0 for r in rows) * rate
    parts = "、".join(f"{r['service']} 約{(r['usd'] or 0) * rate:.0f}円" for r in rows)
    return ["", f"今月の費用(保存した分): 約{total:.0f}円 / 目標 {goal}円" + (f"({parts})" if parts else "")]


def main():
    mode = os.environ.get("MODE", "production")
    hours = float(os.environ.get("HOURS") or 1)
    backfill = mode == "backfill"   # 保存はするが、前回の終わりではなく HOURS 時間前から取り直す(取りこぼしの回収)
    production = mode == "production" or backfill

    keys = collect.Keys(os.environ.get("REDLY_API_KEY"), os.environ.get("SOCIALDATA_API_KEY"))
    d1 = D1.from_env()
    notion = Notion(os.environ.get("NOTION_API_KEY"))
    config, warnings = load_config(notion, d1)
    kw, basic = config["keywords"], config["basic"]
    rate = basic["為替レート(円/ドル)"]

    query, used, overflow = collect.build_query(kw["group_a"], kw["group_b"], config["search_excludes"])

    until_ts = time.time() - 30
    if mode == "diagnose":
        excluded = [(n, collect.build_query(kw["group_a"], kw["group_b"], config["search_excludes"], max_excludes=n)[0])
                    for n in search_diag.EXCLUDE_COUNTS]
        lines, _ = search_diag.run(os.environ.get("REDLY_API_KEY"), query, collect.base_query(kw["group_a"], kw["group_b"]),
                                   until_ts - hours * 3600, until_ts, jst, excluded_queries=excluded)
        write_summary(lines)
        return
    last_end = d1.get_meta(WINDOW_KEY) if production and not backfill else None
    since_ts = (last_end - OVERLAP_SECONDS) if last_end else until_ts - hours * 3600
    if until_ts - since_ts > MAX_WINDOW_HOURS * 3600:
        warnings.append(f"前回から{MAX_WINDOW_HOURS}時間以上空いていたので、直近{MAX_WINDOW_HOURS}時間だけ取りました")
        since_ts = until_ts - MAX_WINDOW_HOURS * 3600

    started = store.now_iso()
    run_id = None
    if production:
        try:
            d1.ensure_schema()
        except Exception as e:  # 表がそろっていれば収集は続けられる
            warnings.append(f"D1 の表の確認に失敗しました: {e}")
        try:
            # 掃除は古いポストをたくさん読むので 1 日 1 回だけ(D1 の無料枠は 1 日 500 万行)
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            if d1.get_meta(PURGE_DAY_KEY) != today:
                purged = store.purge_deleted(d1)
                d1.set_meta(PURGE_DAY_KEY, today)
                if purged:
                    warnings.append(f"「削除予定」の案件のうち投稿から{store.DELETE_AFTER_DAYS}日たった {purged}件を消しました")
        except Exception as e:  # 消せなくても収集は続ける(次の実行でもう一度試す)
            warnings.append(f"「削除予定」の案件を消せませんでした: {e}")
        run_id = d1.query(
            "INSERT INTO runs (started_at, window_start, window_end, status) VALUES (?, ?, ?, 'running') RETURNING id",
            [started, datetime.fromtimestamp(since_ts, timezone.utc).isoformat(), datetime.fromtimestamp(until_ts, timezone.utc).isoformat()],
        )[0]["id"]

    title = "## 収集の結果" + ("(取り直し: backfill)" if backfill else "" if production else "(試し実行: 何も保存していません)")
    head = [title, "", f"- 検索時間枠: {jst(since_ts)} 〜 {jst(until_ts)}(日本時間)",
            f"- 検索除外語: 検索に入れた {len(used)}語 / 入りきらず収集後に除いた {len(overflow)}語(クエリ {len(query)}文字)"]

    diag, pre_skipped = [], []
    try:
        tweets, calls, costs = collect.fetch(keys, query, since_ts, until_ts, diag=diag,
                                     max_pages=collect.BACKFILL_MAX_PAGES if backfill else collect.MAX_PAGES,
                                     pre_excludes=overflow, pre_skipped=pre_skipped)
    except collect.CollectError as e:
        if production:
            d1.query("UPDATE runs SET finished_at = ?, status = 'failed', note = ? WHERE id = ?", [store.now_iso(), str(e), run_id])
        notes, alert = [], True
        if mode == "production" and isinstance(e, collect.TransientCollectError):
            alert = fail_streak(d1, until_ts, notes)
        write_summary(head + ["", f"**収集に失敗しました。検索時間枠は進めていません。** {e}"]
                      + [f"- 検索の返事: {d}" for d in diag] + [f"- {n}" for n in notes] + [f"- ⚠️ {w}" for w in warnings])
        if alert:
            sys.exit(1)
        return
    if mode == "production":
        clear_fail_streak(d1)
    head += [f"- 検索の返事: {d}" for d in diag[:3]]
    alert_zero = production and zero_streak(d1, len(tweets), since_ts, until_ts, warnings)

    usd = sum(c[1] for c in costs.values())
    existing = store.existing_post_ids(d1, [str(t.get("id")) for t in tweets])
    fresh = [t for t in tweets if str(t.get("id")) not in existing]

    try:
        blocked = store.blacklisted_ids(d1)
    except Exception as e:  # 読めなくても収集は続ける(その回はブラックリストの人も判定に回る)
        blocked = set()
        warnings.append(f"ブラックリストを読めませんでした: {e}")

    decisions, reasons, penalty_count = {}, Counter(), Counter()
    if pre_skipped:  # 検索の本文で除外語に当たり、中身を取りに行かなかった分(保存しない)
        reasons["検索除外語"] += len(pre_skipped)
    min_followers = basic["最小フォロワー数"]
    for tw in fresh:
        in_blacklist = str((tw.get("author") or {}).get("id")) in blocked
        reason = store.BLACKLIST_REASON if in_blacklist else filters.skip_reason(tw, overflow, min_followers)
        hits = filters.word_hits(tw.get("text", ""), config["words"])
        decisions[str(tw.get("id"))] = ("skipped" if reason else "new", reason, hits)
        if reason:
            reasons[reason.split(":")[0]] += 1
        for h in hits:
            penalty_count[h["word"]] += 1

    posts, full_users, partial_users, links = store.extract(fresh, decisions)
    if production:
        store.save(d1, posts, full_users, partial_users, links)
        try:
            store.save_links(d1, store.link_rows(fresh))
        except Exception as e:  # リンクが保存できなくても収集は続ける
            warnings.append(f"プロフィールのリンクを保存できませんでした: {e}")
        for service, (units, service_usd) in costs.items():
            if units:
                store.record_cost(d1, service, units, service_usd, f"収集 run {run_id}")
        d1.set_meta(WINDOW_KEY, until_ts)
        d1.query("UPDATE runs SET finished_at = ?, status = 'ok', fetched = ?, new_posts = ?, api_calls = ?, cost_usd = ? WHERE id = ?",
                 [store.now_iso(), len(tweets), len(fresh), calls, usd, run_id])

    kept = [t for t in fresh if decisions[str(t.get("id"))][0] == "new"]
    lines = head + [
        f"- 取得: {len(tweets)}件(うち新しいポスト {len(fresh)}件、AI 判定待ち {len(kept)}件)",
        f"- ユーザー台帳: プロフィールあり {len(full_users)}人 / ID と名前だけ {len(partial_users)}人",
        f"- 費用: ${usd:.4f}(約{usd * rate:.2f}円、呼び出し {calls}回)",
    ]
    if reasons:
        lines.append("- 除いた理由: " + "、".join(f"{k} {v}件" for k, v in reasons.most_common()))
    if penalty_count:
        lines.append("- 減点語に当たった数: " + "、".join(f"{k} {v}件" for k, v in penalty_count.most_common(10)))
    for w in warnings:
        lines.append(f"- ⚠️ {w}")
    try:
        lines += manual_step.run(d1, config, production, keys.socialdata)
    except Exception as e:  # 取り込めなくても収集の結果は残す(受付は残るので次の収集でもう一度)
        lines += ["", f"- ⚠️ 手動追加のポストを取り込めませんでした: {e}"]
    try:
        lines += tree_step.run(d1, config, production, keys.socialdata)
    except Exception as e:  # 遡れなくても収集の結果は残す(次の収集でもう一度遡る)
        lines += ["", f"- ⚠️ 引用元・返信元を遡れませんでした: {e}"]
    lines += judge_step.run(d1, config, production, {k: os.environ.get(k) for k in judge.KEY_NAMES.values()},
                            tweets=fresh, decisions=decisions, notion=notion)
    try:
        lines += image_step.run(d1, config, production, {k: os.environ.get(k) for k in judge.KEY_NAMES.values()})
    except Exception as e:  # 画像が読めなくても収集・判定の結果は残す
        lines += ["", f"- ⚠️ 画像からアカウントを読めませんでした: {e}"]
    try:
        lines += mention_step.run(d1, production)
    except Exception as e:  # 拾えなくても収集・判定の結果は残す(次の収集でもう一度)
        lines += ["", f"- ⚠️ 本文から X の ID を拾えませんでした: {e}"]
    try:
        lines += account_step.run(d1, config, production, keys.socialdata)
    except Exception as e:  # 調べられなくても収集・判定の結果は残す(次の収集でもう一度)
        lines += ["", f"- ⚠️ 画像・本文から読んだアカウントのフォロワー数を取れませんでした: {e}"]
    try:
        lines += link_step.run(d1, production)
    except Exception as e:  # リンク先が読めなくても収集・判定の結果は残す
        lines += ["", f"- ⚠️ プロフィールのリンク先を読めませんでした: {e}"]
    try:
        lines += deleted_step.run(d1, config, production, keys.socialdata)
    except Exception as e:  # 確かめられなくても収集・判定の結果は残す(次の収集でもう一度試す)
        lines += ["", f"- ⚠️ 削除ポスト確認ができませんでした: {e}"]
    lines += month_cost_lines(d1, basic, production)
    try:
        lines += rows_read_lines(d1, production)
    except Exception as e:  # 数えられなくても収集の結果は残す
        lines += ["", f"- ⚠️ D1 の読み取り行数を記録できませんでした: {e}"]
    write_summary(lines)
    if alert_zero:
        # 1回だけ失敗にして GitHub からメールを出す(次の回からは成功に戻る)
        sys.exit(1)


def fail_streak(d1, now_ts, notes):
    """検索先の一時的な失敗が続いた時間を数える。メールを出すべき回だけ True を返す。

    短い間の失敗はメールを出さずに終える(次に取れた回で、進めなかった検索時間枠の分を取り戻す)。
    FAIL_ALERT_HOURS 続いたら1回だけ失敗にして GitHub からメールを出す。取れたら数え直す。
    """
    start = d1.get_meta(FAIL_SINCE_KEY)
    if start is None:
        start = now_ts
        d1.set_meta(FAIL_SINCE_KEY, start)
    hours = (now_ts - start) / 3600
    if hours < FAIL_ALERT_HOURS:
        notes.append(f"検索先(Redly・SocialData)の一時的な失敗なので、メールは出していません({jst(start)} から。"
                     f"{FAIL_ALERT_HOURS}時間続いたら1回だけ知らせます)")
        return False
    if d1.get_meta(FAIL_ALERTED_KEY):
        notes.append(f"⚠️ {jst(start)} から約{hours:.1f}時間、検索先(Redly・SocialData)から取れていません(メールは送信済み)")
        return False
    d1.set_meta(FAIL_ALERTED_KEY, True)
    notes.append(f"⚠️ {jst(start)} から約{hours:.1f}時間、検索先(Redly・SocialData)から取れていません。両サービスの状態と残高を確かめてください")
    return True


def clear_fail_streak(d1):
    """取れたら、一時的な失敗の数えを消す。"""
    if d1.get_meta(FAIL_SINCE_KEY) is not None:
        d1.set_meta(FAIL_SINCE_KEY, None)
        d1.set_meta(FAIL_ALERTED_KEY, False)


def zero_streak(d1, fetched, since_ts, until_ts, warnings):
    """0件が続いた時間を数え、長く続いたら警告を足す。メールを出すべき回だけ True を返す。"""
    if fetched:
        if d1.get_meta(ZERO_SINCE_KEY) is not None:
            d1.set_meta(ZERO_SINCE_KEY, None)
            d1.set_meta(ZERO_ALERTED_KEY, False)
        return False
    start = d1.get_meta(ZERO_SINCE_KEY)
    if start is None:
        start = since_ts
        d1.set_meta(ZERO_SINCE_KEY, start)
    hours = (until_ts - start) / 3600
    if hours < ZERO_ALERT_HOURS:
        return False
    warnings.append(f"{jst(start)} から約{hours:.0f}時間、ポストが1件も取れていません。"
                    "Notion【1】の検索語と Redly の状態を確かめてください")
    if d1.get_meta(ZERO_ALERTED_KEY):
        return False
    d1.set_meta(ZERO_ALERTED_KEY, True)
    return True


if __name__ == "__main__":
    main()
