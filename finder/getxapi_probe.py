"""(2026-12-20 15:40 GetXAPI)試作: GetXAPI の検索で今の収集と同じことができるかを確かめる(何も保存しない)。

無料分($0.10 ≈ 100回)を使い切らないよう、呼び出しは合計30回以内に抑える。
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

URL = "https://api.getxapi.com/twitter/tweet/advanced_search"
COMPARE_START = os.environ.get("COMPARE_START", "2026-12-18T03:00:00+00:00")
COMPARE_END = os.environ.get("COMPARE_END", "2026-12-18T09:00:00+00:00")
MAX_CALLS = 30


class Budget:
    def __init__(self):
        self.calls = 0


def call(http, budget, q, cursor=None):
    if budget.calls >= MAX_CALLS:
        return None, "上限"
    budget.calls += 1
    params = {"q": q, "product": "Latest"}
    if cursor:
        params["cursor"] = cursor
    tries = []
    for attempt in range(6):  # 429(混雑)は retry_after を見て待ってやり直す
        res = http.get(URL, params=params, timeout=60)
        tries.append(res.status_code)
        if res.status_code != 429 and res.status_code < 500:
            break
        try:
            wait = float((res.json() or {}).get("retry_after") or 0)
        except ValueError:
            wait = 0
        time.sleep(max(wait, 2 ** attempt))
    budget.retries = getattr(budget, "retries", 0) + len(tries) - 1
    if res.status_code != 200:
        return None, f"HTTP {res.status_code}: {res.text[:150]}"
    return res.json(), None


def tweets_of(data):
    if isinstance(data, list):
        return data
    for k in ("tweets", "data", "results"):
        if isinstance((data or {}).get(k), list):
            return data[k]
    return []


def next_cursor(data):
    if not isinstance(data, dict):
        return None
    return data.get("next_cursor") or data.get("cursor") or (data.get("meta") or {}).get("next_cursor")


def created(tw):
    s = tw.get("createdAt") or tw.get("created_at") or tw.get("tweet_created_at")
    if not s:
        return None
    for fmt in ("%a %b %d %H:%M:%S %z %Y", "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            d = datetime.strptime(s, fmt)
            return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
        except ValueError:
            pass
    return None


def search_all(http, budget, q, max_pages):
    found, cursor, pages, err = {}, None, 0, None
    while pages < max_pages:
        data, err = call(http, budget, q, cursor)
        pages += 1
        if err:
            break
        batch = tweets_of(data)
        for tw in batch:
            found[str(tw.get("id") or tw.get("id_str"))] = tw
        cursor = next_cursor(data)
        if not cursor or not batch:
            break
        time.sleep(0.5)
    return found, pages, err


def main():
    key = os.environ.get("GETXAPI_API_KEY")
    if not key:
        raise SystemExit("GETXAPI_API_KEY が設定されていません")
    http = requests.Session()
    http.headers.update({"Authorization": f"Bearer {key}", "Accept": "application/json"})
    budget = Budget()

    d1 = ReadOnlyD1.from_env()
    config, _ = load_config(Notion(os.environ.get("NOTION_API_KEY")), d1)
    kw = config["keywords"]
    query, used, overflow = collect.build_query(kw["group_a"], kw["group_b"], config["search_excludes"])
    out = ["## GetXAPI 試作(何も保存していません)", "", f"- 検索式の長さ: {len(query)}字"]

    now = time.time() - 60
    since, until = int(now - 3 * 3600), int(now)
    d_since = datetime.fromtimestamp(since, timezone.utc).strftime("%Y-%m-%d_%H:%M:%S_UTC")
    d_until = datetime.fromtimestamp(until, timezone.utc).strftime("%Y-%m-%d_%H:%M:%S_UTC")
    tests = [
        ("簡単な語1つ", "コスプレ"),
        ("今の式 + since_time/until_time(直近3時間)", f"{query} since_time:{since} until_time:{until}"),
        ("今の式 + since/until(日時、直近3時間)", f"{query} since:{d_since} until:{d_until}"),
    ]
    out += ["", "### 0. 書き方ごとの結果(1ページ目だけ)"]
    first = None
    for label, q in tests:
        data, err = call(http, budget, q)
        batch = tweets_of(data) if data is not None else []
        if batch and first is None:
            first = batch[0]
        times = [created(t) for t in batch]
        outside = sum(1 for x in times if x is not None and "since" in q and not (since - 1 <= x <= until + 1))
        out.append(f"- {label}: " + (err or f"{len(batch)}件、次のページ {'あり' if next_cursor(data) else 'なし'}、時間枠の外 {outside}件"))
        time.sleep(1)

    # 1. 過去の時間枠で、TwitterAPI.io で取れて保存してあったポストと見比べる
    saved = d1.query("SELECT id FROM posts WHERE source = 'search' AND created_at >= ? AND created_at < ?",
                     [COMPARE_START, COMPARE_END])
    saved_ids = {str(r["id"]) for r in saved}
    s_ts, e_ts = int(ts(COMPARE_START)), int(ts(COMPARE_END))
    found, pages, err = search_all(http, budget, f"{query} since_time:{s_ts} until_time:{e_ts}", 15)
    got = set(found)
    both = saved_ids & got
    out += ["", "### 1. 過去の時間枠で見比べ",
            f"- 時間枠: {COMPARE_START} 〜 {COMPARE_END}(UTC)",
            f"- TwitterAPI.io で保存してあった件数: {len(saved_ids)}",
            f"- GetXAPI で取れた件数: {len(got)}(ページ {pages})" + (f"、止まった理由: {err}" if err else ""),
            f"- 両方にある: {len(both)}" + (f"(保存分の {len(both) / len(saved_ids):.0%})" if saved_ids else ""),
            f"- 保存分にだけある: {len(saved_ids - got)}、GetXAPI にだけある: {len(got - saved_ids)}"]

    out += ["", f"やり直し(429 など): {getattr(budget, 'retries', 0)}回", f"呼び出し回数: {budget.calls}回(約 ${budget.calls * 0.001:.3f})"]
    sample = first or next(iter(found.values()), None)
    if sample:
        out += ["", "### ポストの項目(中身は出さない)"] + shape(sample)

    text = "\n".join(out) + "\n"
    print(text)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text)


if __name__ == "__main__":
    main()
