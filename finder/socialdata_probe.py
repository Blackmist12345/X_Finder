"""(2026-12-20 08:00 再確認)試作: SocialData で今の収集と同じことができるかを確かめる(何も保存しない)。

TwitterAPI.io の終了(2026-12-19)に伴う取得先の切り替えの試作。D1 は読むだけで、書き込みは止めてある。
公開リポジトリの Actions ログに出るので、本文・ID・アカウント名は出さず、件数と項目名だけを出す。

確かめること:
  1. 検索: 今と同じ検索式 + since_time/until_time で、過去に TwitterAPI.io で取れたポストがどれだけ取れるか
  2. ID でポストを取る(遡り・削除確認・手動追加で使う)
  3. ユーザーのプロフィール(フォロワー数)
  4. 返ってくるデータの項目名(今の形に直す変換を作るため)
"""
import os
import time
from datetime import datetime, timezone

import requests

from finder import collect
from finder.config import load_config
from finder.d1 import D1
from finder.notion import Notion

BASE = "https://api.socialdata.tools"
USD_PER_ITEM = 0.0002
COMPARE_START = os.environ.get("COMPARE_START", "2026-12-18T03:00:00+00:00")  # 日本時間 12/18 12:00
COMPARE_END = os.environ.get("COMPARE_END", "2026-12-18T09:00:00+00:00")      # 日本時間 12/18 18:00
MAX_PAGES = 40


class ReadOnlyD1(D1):
    """SELECT だけ通す。設定の読み込みが meta に書こうとしても書かない。"""

    def query(self, sql, params=None):
        if not sql.lstrip().upper().startswith("SELECT"):
            return []
        return super().query(sql, params)

    def set_meta(self, key, value):
        return None

    def insert_many(self, *a, **k):
        return None


def shape(obj, depth=0, max_depth=3):
    """項目名と型だけを並べる(中身は出さない)。"""
    pad = "  " * depth
    lines = []
    if isinstance(obj, dict):
        for k in sorted(obj):
            v = obj[k]
            kind = type(v).__name__
            if isinstance(v, list):
                kind = f"list[{len(v)}]"
            lines.append(f"{pad}- {k}: {kind}")
            if depth < max_depth and isinstance(v, dict):
                lines += shape(v, depth + 1, max_depth)
            if depth < max_depth and isinstance(v, list) and v and isinstance(v[0], dict):
                lines += shape(v[0], depth + 1, max_depth)
    return lines


def ts(iso):
    return datetime.fromisoformat(iso).timestamp()


def created_ts(tw):
    s = tw.get("tweet_created_at") or tw.get("created_at")
    if not s:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ", "%a %b %d %H:%M:%S %z %Y"):
        try:
            d = datetime.strptime(s, fmt)
            if d.tzinfo is None:
                d = d.replace(tzinfo=timezone.utc)
            return d.timestamp()
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def get(http, path, params=None):
    for attempt in range(4):
        res = http.get(BASE + path, params=params, timeout=60)
        if res.status_code == 429 or res.status_code >= 500:
            time.sleep(2 ** (attempt + 1))
            continue
        return res
    return res


def search(http, query, since_ts, until_ts):
    full = f"{query} since_time:{int(since_ts)} until_time:{int(until_ts)}"
    tweets, seen, cursor, pages, statuses = [], set(), None, 0, []
    while pages < MAX_PAGES:
        params = {"query": full, "type": "Latest"}
        if cursor:
            params["cursor"] = cursor
        res = get(http, "/twitter/search", params)
        pages += 1
        statuses.append(res.status_code)
        if res.status_code != 200:
            return tweets, pages, statuses, f"HTTP {res.status_code}: {res.text[:200]}"
        data = res.json()
        batch = data.get("tweets") or []
        for tw in batch:
            tid = str(tw.get("id_str") or tw.get("id"))
            if tid not in seen:
                seen.add(tid)
                tweets.append(tw)
        cursor = data.get("next_cursor")
        if not cursor or not batch:
            return tweets, pages, statuses, None
        time.sleep(0.5)
    return tweets, pages, statuses, f"{MAX_PAGES}ページで打ち切り"


def main():
    key = os.environ.get("SOCIALDATA_API_KEY")
    if not key:
        raise SystemExit("SOCIALDATA_API_KEY が設定されていません")
    http = requests.Session()
    http.headers.update({"Authorization": f"Bearer {key}", "Accept": "application/json"})

    d1 = ReadOnlyD1.from_env()
    config, _ = load_config(Notion(os.environ.get("NOTION_API_KEY")), d1)
    kw = config["keywords"]
    query, used, overflow = collect.build_query(kw["group_a"], kw["group_b"], config["search_excludes"])
    out = ["## SocialData 試作(何も保存していません)", "",
           f"- 検索式の長さ: {len(query)}字(除外語 {len(used)}語を式に入れ、{len(overflow)}語はあとで取り除く分)"]
    items = 0

    # 使用量: 直近30日の TwitterAPI.io の件数(costs の units を用途ごとに)
    since30 = datetime.fromtimestamp(time.time() - 30 * 86400, timezone.utc).isoformat()
    rows = d1.query("SELECT CASE WHEN note LIKE '収集%' THEN '検索' ELSE note END AS kind, COUNT(*) AS n, "
                    "SUM(units) AS units, SUM(usd) AS usd FROM costs WHERE at >= ? AND service = 'twitterapi.io' "
                    "GROUP BY kind ORDER BY units DESC", [since30])
    out += ["", "### 直近30日の TwitterAPI.io の使用量"]
    for r in rows:
        out.append(f"- {r['kind']}: {r['units'] or 0:,}件({r['n']:,}回、${(r['usd'] or 0):.2f})")

    # 0. どの書き方なら検索が通るか(1ページだけ、件数と HTTP の番号だけ出す)
    base = collect.base_query(kw["group_a"], kw["group_b"])
    now = time.time() - 60
    since, until = int(now - 3 * 3600), int(now)
    d_since = datetime.fromtimestamp(since, timezone.utc).strftime("%Y-%m-%d_%H:%M:%S_UTC")
    d_until = datetime.fromtimestamp(until, timezone.utc).strftime("%Y-%m-%d_%H:%M:%S_UTC")
    tests = [
        ("簡単な語1つ", "コスプレ"),
        ("簡単な語1つ + since_time/until_time", f"コスプレ since_time:{since} until_time:{until}"),
        ("簡単な語1つ + since/until(日時)", f"コスプレ since:{d_since} until:{d_until}"),
        ("今の式(除外語なし)", base),
        ("今の式(除外語あり)", query),
        ("今の式(除外語なし) + since_time/until_time", f"{base} since_time:{since} until_time:{until}"),
        ("今の式(除外語あり) + since_time/until_time", f"{query} since_time:{since} until_time:{until}"),
    ]
    out += ["", "### 0. 検索の書き方ごとの結果(1ページ目だけ)"]
    for label, q in tests:
        res = http.get(BASE + "/twitter/search", params={"query": q, "type": "Latest"}, timeout=60)
        n = len((res.json() or {}).get("tweets") or []) if res.status_code == 200 else 0
        items += n
        msg = "" if res.status_code == 200 else f" {res.text[:120]}"
        out.append(f"- {label}({len(q)}字): HTTP {res.status_code}、{n}件{msg}")
        time.sleep(1)

    # 1. 過去の時間枠で見比べる
    s_ts, e_ts = ts(COMPARE_START), ts(COMPARE_END)
    saved = d1.query("SELECT id FROM posts WHERE source = 'search' AND created_at >= ? AND created_at < ?",
                     [COMPARE_START, COMPARE_END])
    saved_ids = {str(r["id"]) for r in saved}
    tweets, pages, statuses, err = search(http, query, s_ts, e_ts)
    items += len(tweets)
    got_ids = {str(t.get("id_str") or t.get("id")) for t in tweets}
    times = [created_ts(t) for t in tweets]
    outside = sum(1 for x in times if x is not None and not (s_ts - 1 <= x <= e_ts + 1))
    both = saved_ids & got_ids
    out += ["", "### 1. 検索(過去の時間枠で見比べ)",
            f"- 時間枠: {COMPARE_START} 〜 {COMPARE_END}(UTC)",
            f"- TwitterAPI.io で取れて保存してあった件数: {len(saved_ids)}",
            f"- SocialData で取れた件数: {len(got_ids)}(ページ {pages}、HTTP {sorted(set(statuses))})" + (f"、止まった理由: {err}" if err else ""),
            f"- 両方にある: {len(both)}" + (f"(保存分の {len(both) / len(saved_ids):.0%})" if saved_ids else ""),
            f"- 保存分にだけある: {len(saved_ids - got_ids)}",
            f"- SocialData にだけある: {len(got_ids - saved_ids)}",
            f"- 時間枠の外のポスト: {outside}(0なら since_time/until_time が効いている)"]

    # 2. 止まっている間(TwitterAPI.io 最後の成功のあと)の件数
    last_end = d1.get_meta("last_window_end")
    if last_end:
        gap, gp, gs, gerr = search(http, query, last_end - 180, time.time() - 30)
        items += len(gap)
        out += ["", "### 2. 止まっている間の件数",
                f"- 最後に進めた時刻から今まで: {len(gap)}件(ページ {gp}、HTTP {sorted(set(gs))})" + (f"、{gerr}" if gerr else "")]

    # 3. ID でポストを取る
    ids = sorted(saved_ids)[:20]
    if ids:
        res = http.post(BASE + "/twitter/tweets-by-ids", json={"ids": ids}, timeout=60)
        body = res.json() if res.status_code == 200 else None
        got = body if isinstance(body, list) else (body or {}).get("tweets") or []
        items += len(got)
        out += ["", "### 3. ID でポストを取る",
                f"- {len(ids)}件を頼んで {len(got)}件返った(HTTP {res.status_code})"
                + ("" if res.status_code == 200 else f": {res.text[:200]}")]

    # 4. プロフィール(フォロワー数)
    users = d1.query("SELECT username, followers FROM users WHERE followers IS NOT NULL AND username IS NOT NULL "
                     "ORDER BY profile_updated_at DESC LIMIT 3")
    ok, close, sample_user = 0, 0, None
    for u in users:
        res = get(http, f"/twitter/user/{u['username']}")
        if res.status_code == 200:
            ok += 1
            items += 1
            sample_user = res.json()
            f = sample_user.get("followers_count")
            if isinstance(f, int) and u["followers"] and abs(f - u["followers"]) <= max(50, u["followers"] * 0.1):
                close += 1
    out += ["", "### 4. プロフィール",
            f"- {len(users)}人を調べて {ok}人取れた、うち保存済みのフォロワー数と近い(±10%): {close}人"]

    out += ["", f"費用の見込み: 約 ${items * USD_PER_ITEM:.4f}({items}件 × $0.0002)"]
    if tweets:
        out += ["", "### 検索結果のポストの項目(中身は出さない)"] + shape(tweets[0])
        q = next((t for t in tweets if t.get("quoted_status")), None)
        out.append(f"- 引用ポストあり: {sum(1 for t in tweets if t.get('quoted_status'))}件、"
                   f"返信: {sum(1 for t in tweets if t.get('in_reply_to_status_id_str'))}件、"
                   f"画像あり: {sum(1 for t in tweets if ((t.get('entities') or {}).get('media') or (t.get('extended_entities') or {}).get('media')))}件")
        if q:
            out += ["", "### 引用元ポスト(quoted_status)の項目"] + shape(q["quoted_status"], max_depth=1)
    if sample_user:
        out += ["", "### プロフィールの項目"] + shape(sample_user, max_depth=1)

    text = "\n".join(out) + "\n"
    print(text)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text)


if __name__ == "__main__":
    main()
