import json
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from finder.d1 import D1, schema_statements  # noqa: E402


class SqliteD1(D1):
    """D1 の代わりにメモリ上の SQLite で同じ SQL を実行する(D1 も中身は SQLite)。"""

    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        for s in schema_statements():
            self.db.execute(s)

    def query(self, sql, params=None):
        if not params and sql.count(";") > 0:  # D1 と同じく、複数の文をまとめて流せるようにする
            self.db.executescript(sql)
            return []
        cur = self.db.execute(sql, list(params or []))
        rows = [dict(r) for r in cur.fetchall()]
        self.db.commit()
        return rows


@pytest.fixture
def d1():
    return SqliteD1()


def tweet(tid, text="カメラマンさん募集します", author_id="100", followers=500, **extra):
    t = {
        "id": tid, "text": text, "url": f"https://x.com/u/status/{tid}", "createdAt": "Sat Oct 10 03:00:00 +0000 2026",
        "author": {"id": author_id, "userName": f"user{author_id}", "name": f"名前{author_id}", "followers": followers,
                   "following": 100, "description": "コスプレ", "location": "東京", "profilePicture": "https://example.com/p.jpg"},
        "entities": {"user_mentions": []},
    }
    t.update(extra)
    return t


@pytest.fixture
def make_tweet():
    return tweet


def dumps(x):
    return json.dumps(x, ensure_ascii=False)


def to_sd(t):
    """テスト用: TwitterAPI.io の形のポスト(tweet() など)を SocialData の返事の形にする(xsource.to_tio の逆)。"""
    if not t:
        return None
    a = t.get("author") or {}
    out = {
        "id_str": str(t["id"]) if t.get("id") not in (None, "") else "", "id": t.get("id"),
        "full_text": t.get("text"), "tweet_created_at": t.get("createdAt"),
        "in_reply_to_status_id_str": t.get("inReplyToId"), "in_reply_to_user_id_str": t.get("inReplyToUserId"),
        "in_reply_to_screen_name": t.get("inReplyToUsername"), "conversation_id_str": t.get("conversationId"),
        "entities": t.get("entities") or {},
        "user": {"id_str": a.get("id"), "screen_name": a.get("userName"), "name": a.get("name"),
                 "followers_count": a.get("followers"), "friends_count": a.get("following"),
                 "description": a.get("description"), "location": a.get("location"),
                 "profile_image_url_https": a.get("profilePicture"),
                 "url": (((a.get("entities") or {}).get("url") or {}).get("urls") or [{}])[0].get("expanded_url")} if a else None,
    }
    if t.get("extendedEntities"):
        out["extended_entities"] = t["extendedEntities"]
    if t.get("quoted_tweet"):
        out["quoted_status"] = to_sd(t["quoted_tweet"])
    if t.get("retweeted_tweet"):
        out["retweeted_status"] = to_sd(t["retweeted_tweet"])
    return out


class SDResponse:
    def __init__(self, data, status=200):
        self.status_code, self._data, self.text = status, data, json.dumps(data, ensure_ascii=False)
        self.content, self.headers = b"x", {}

    def json(self):
        return self._data


class FakeSocialData:
    """SocialData の tweets-by-ids の代わり。remote にあるポスト(TwitterAPI.io の形で書く)だけ返す。calls は頼んだ ID の列。"""

    def __init__(self, remote, status=200):
        self.remote, self.status, self.calls = remote, status, []

    def post(self, url, headers=None, json=None, timeout=None):
        ids = [str(i) for i in json["ids"]]
        self.calls.append(ids)
        if self.status != 200:
            return SDResponse({"status": "error", "message": "bad"}, self.status)
        return SDResponse({"tweets": [to_sd(self.remote[i]) for i in ids if i in self.remote]})
