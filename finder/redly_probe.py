"""(2026-12-20 16:00)試作: Redly の検索で今の収集と同じことができるかを確かめる(何も保存しない)。

無料分(1万クレジット)の中で、呼び出しは合計25回以内に抑える。
公開リポジトリの Actions ログに出るので、本文・ID・アカウント名は出さず、件数と項目名だけを出す。
"""
import os
import time
from datetime import datetime, timezone

import requests

from finder import collect
from finder.config import load_config
from finder.notion import Notion
from finder.socialdata_probe import ReadOnlyD1, shape, ts

BASE = "https://api.redly.dev/v1"
COMPARE_START = os.environ.get("COMPARE_START", "2026-12-18T03:00:00+00:00")
COMPARE_END = os.environ.get("COMPARE_END", "2026-12-18T09:00:00+00:00")
MAX_CALLS = 25


class Budget:
    calls = 0
    credits = 0


def get(http, budget, path, params=None):
    if budget.calls >= MAX_CALLS:
        return None, "上限"
    budget.calls += 1
    for attempt in range(4):
        res = http.get(BASE + path, params=params, timeout=60)
        if res.status_code not in (429, 500, 503):
            break
        time.sleep(float(res.headers.get("Retry-After") or 2 ** attempt))
    if res.status_code != 200:
        return None, f"HTTP {res.status_code}: {res.text[:150]}"
    data = res.json()
    budget.credits += int(((data or {}).get("usage") or {}).get("cost") or 0)
    return data, None


def published(p):
    s = (p or {}).get("published_at")
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() if s else None
    except ValueError:
        return None


def search(http, budget, q, max_pages, limit=100):
    found, cursor, pages, err, order_ok = {}, None, 0, None, True
    last = None
    while pages < max_pages:
        params = {"q": q, "limit": limit}
        if cursor:
            params["cursor"] = cursor
        data, err = get(http, budget, "/x/search/posts", params)
        pages += 1
        if err:
            break
        batch = data.get("data") or []
        for p in batch:
            t = published(p)
            if last is not None and t is not None and t > last + 1:
                order_ok = False
            last = t if t is not None else last
            found[str(p.get("id"))] = p
        cursor = data.get("next_cursor")
        if not data.get("has_more") or not cursor or not batch:
            break
        time.sleep(0.3)
    return found, pages, err, order_ok


def main():
    key = os.environ.get("REDLY_API_KEY")
    if not key:
        raise SystemExit("REDLY_API_KEY が設定されていません")
    http = requests.Session()
    http.headers.update({"Authorization": f"Bearer {key}", "Accept": "application/json"})
    budget = Budget()

    d1 = ReadOnlyD1.from_env()
    config, _ = load_config(Notion(os.environ.get("NOTION_API_KEY")), d1)
    kw = config["keywords"]
    query = collect.base_query(kw["group_a"], kw["group_b"])  # Redly は q が200字まで。除外語は入れず、取ったあとで取り除く
    out = ["## Redly 試作(何も保存していません)", "", f"- 検索式の長さ: {len(query)}字"]

    now = time.time() - 60
    since, until = int(now - 3 * 3600), int(now)
    tests = [
        ("今の式(除外語なし、時間の指定なし)", query),
        ("今の式 + since_time/until_time(直近3時間)", f"{query} since_time:{since} until_time:{until}"),
    ]
    out += ["", "### 0. 書き方ごとの結果(1ページ目、最大100件)"]
    sample = None
    for label, q in tests:
        found, pages, err, order_ok = search(http, budget, q, 1)
        if found and sample is None:
            sample = next(iter(found.values()))
        times = [published(p) for p in found.values()]
        outside = sum(1 for t in times if t is not None and "since_time" in q and not (since - 1 <= t <= until + 1))
        newest = max((t for t in times if t), default=None)
        age = f"、いちばん新しいのは {int((time.time() - newest) / 60)}分前" if newest else ""
        out.append(f"- {label}: " + (err or f"{len(found)}件、新しい順 {'はい' if order_ok else 'いいえ'}、時間枠の外 {outside}件{age}"))
        time.sleep(0.5)

    # 1. 過去の時間枠で見比べ
    saved = d1.query("SELECT id FROM posts WHERE source = 'search' AND created_at >= ? AND created_at < ?",
                     [COMPARE_START, COMPARE_END])
    saved_ids = {str(r["id"]) for r in saved}
    s_ts, e_ts = int(ts(COMPARE_START)), int(ts(COMPARE_END))
    found, pages, err, order_ok = search(http, budget, f"{query} since_time:{s_ts} until_time:{e_ts}", 12)
    got = set(found)
    in_window = sum(1 for p in found.values() if published(p) and s_ts - 1 <= published(p) <= e_ts + 1)
    both = saved_ids & got
    out += ["", "### 1. 過去の時間枠で見比べ",
            f"- 時間枠: {COMPARE_START} 〜 {COMPARE_END}(UTC)",
            f"- TwitterAPI.io で保存してあった件数: {len(saved_ids)}",
            f"- Redly で取れた件数: {len(got)}(うち時間枠の中 {in_window}、ページ {pages})" + (f"、止まった理由: {err}" if err else ""),
            f"- 両方にある: {len(both)}" + (f"(保存分の {len(both) / len(saved_ids):.0%})" if saved_ids else ""),
            f"- 保存分にだけある: {len(saved_ids - got)}、Redly にだけある: {len(got - saved_ids)}",
            f"- 新しい順: {'はい' if order_ok else 'いいえ'}"]

    # 1b. 保存分にだけあるポストが、今もXにあるか(SocialData でまとめて確かめる)
    sd = requests.Session()
    sd.headers.update({"Authorization": f"Bearer {os.environ.get('SOCIALDATA_API_KEY')}", "Accept": "application/json"})
    only_saved = sorted(saved_ids - got)
    if only_saved:
        res = sd.post("https://api.socialdata.tools/twitter/tweets-by-ids", json={"ids": only_saved[:100]}, timeout=60)
        alive = res.json() if res.status_code == 200 else []
        alive = alive if isinstance(alive, list) else (alive or {}).get("tweets") or []
        out.append(f"- 保存分にだけある {len(only_saved)}件のうち、今もXで見られる: {len(alive)}件(HTTP {res.status_code})")
    # 1c. Redly で見つけたポストの詳細(投稿者のID・画像・引用元)を SocialData で取れるか
    if got:
        res = sd.post("https://api.socialdata.tools/twitter/tweets-by-ids", json={"ids": sorted(got)[:100]}, timeout=60)
        det = res.json() if res.status_code == 200 else []
        det = det if isinstance(det, list) else (det or {}).get("tweets") or []
        media = sum(1 for t in det if (t.get("extended_entities") or t.get("entities") or {}).get("media"))
        quoted = sum(1 for t in det if t.get("quoted_status"))
        uid = sum(1 for t in det if (t.get("user") or {}).get("id_str"))
        out.append(f"- Redly で見つけた {len(got)}件の詳細を SocialData で: {len(det)}件取れた"
                   f"(投稿者ID {uid}、画像あり {media}、引用あり {quoted})")

    # 2. 1件ずつのポスト(画像・引用元が付くか)
    detail = None
    for pid in []:
        data, err = get(http, budget, f"/x/posts/{pid}")
        out.append(f"- ポスト1件: " + (err or "取れた"))
        detail = detail or data

    out += ["", f"呼び出し {budget.calls}回、使ったクレジット {budget.credits}"]
    if sample:
        out += ["", "### 検索結果のポストの項目(中身は出さない)"] + shape(sample)
    if detail:
        out += ["", "### 1件取得の返事の項目"] + shape(detail)

    text = "\n".join(out) + "\n"
    print(text)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text)


if __name__ == "__main__":
    main()
