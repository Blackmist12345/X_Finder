"""(2)試作: SocialData のポスト・ユーザーの項目の形を確かめる(中身は出さない、何も保存しない)。"""
import os

import requests

from finder.socialdata_probe import ReadOnlyD1, shape


def main():
    d1 = ReadOnlyD1.from_env()
    rows = d1.query("SELECT id FROM posts WHERE source = 'search' AND reply_to_id IS NOT NULL ORDER BY collected_at DESC LIMIT 5")
    rows += d1.query("SELECT id FROM posts WHERE source = 'search' AND quoted_id IS NOT NULL ORDER BY collected_at DESC LIMIT 5")
    rows += d1.query("SELECT id FROM posts WHERE source = 'search' AND media_json != '[]' ORDER BY collected_at DESC LIMIT 5")
    ids = list({str(r["id"]) for r in rows})
    sd = requests.Session()
    sd.headers.update({"Authorization": f"Bearer {os.environ['SOCIALDATA_API_KEY']}", "Accept": "application/json"})
    res = sd.post("https://api.socialdata.tools/twitter/tweets-by-ids", json={"ids": ids}, timeout=60)
    data = res.json()
    tweets = data if isinstance(data, list) else data.get("tweets") or []
    out = [f"## SocialData の形", f"- {len(ids)}件を頼んで {len(tweets)}件(HTTP {res.status_code})、返事の型 {type(data).__name__}"]
    keys = {}
    for t in tweets:
        for k in t:
            keys[k] = keys.get(k, 0) + 1
    out.append("- ポストの項目(何件に入っていたか): " + "、".join(f"{k} {v}" for k, v in sorted(keys.items())))
    ukeys = {}
    for t in tweets:
        for k, v in (t.get("user") or {}).items():
            if v not in (None, "", [], {}):
                ukeys[k] = ukeys.get(k, 0) + 1
    out.append("- 投稿者の項目(中身があった件数): " + "、".join(f"{k} {v}" for k, v in sorted(ukeys.items())))
    rich = max(tweets, key=lambda t: len(str(t)), default=None)
    if rich:
        out += ["", "### いちばん項目の多いポストの形"] + shape(rich, max_depth=4)
    conv = sum(1 for t in tweets if t.get("conversation_id_str") or t.get("conversation_id"))
    out.append(f"- 会話のID: {conv}件")
    u = None
    r = d1.query("SELECT username FROM users WHERE username IS NOT NULL AND description LIKE '%lit.link%' LIMIT 1")
    if r:
        res = sd.get(f"https://api.socialdata.tools/twitter/user/{r[0]['username']}", timeout=60)
        u = res.json() if res.status_code == 200 else None
        out += ["", f"### プロフィール(lit.link を書いている人、HTTP {res.status_code})"] + (shape(u, max_depth=4) if u else [])
    out.append(f"- 返事のいちばん上の項目: {sorted(data) if isinstance(data, dict) else 'list'}")
    users = [t.get("user") or {} for t in tweets] + ([u] if u else [])
    def kind(v):
        v = v or ""
        return "t.co" if "t.co/" in v else ("http" if "http" in v else ("空" if not v else "その他"))
    from collections import Counter
    out.append("- 投稿者の url 欄の形: " + str(Counter(kind(x.get("url")) for x in users)))
    out.append("- 自己紹介の中のリンクの形: " + str(Counter(kind(x.get("description")) for x in users)))
    out.append("- 自己紹介に lit.link の文字: " + str(sum(1 for x in users if "lit.link" in (x.get("description") or ""))))
    print("\n".join(out))
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(out) + "\n")


if __name__ == "__main__":
    main()
