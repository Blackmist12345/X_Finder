from finder import xsource
from tests.conftest import SDResponse


def test_to_tio_reads_socialdata_shape():
    sd = {
        "id_str": "5", "full_text": "本文", "tweet_created_at": "2026-12-20T01:02:03.000000Z",
        "in_reply_to_status_id_str": "4", "in_reply_to_user_id_str": "40", "in_reply_to_screen_name": "parent",
        "conversation_id_str": "1",
        "entities": {"user_mentions": [{"id_str": "9", "screen_name": "m", "name": "M"}],
                     "media": [{"media_url_https": "https://pbs.twimg.com/a.jpg", "type": "photo"}]},
        "user": {"id_str": "100", "screen_name": "me", "name": "名前", "followers_count": 10, "friends_count": 3,
                 "description": "lit.link/abc", "location": "東京", "profile_image_url_https": "https://p",
                 "url": "https://lit.link/me"},
        "quoted_status": {"id_str": "3", "full_text": "引用元", "user": {"id_str": "300", "screen_name": "q"}},
    }
    t = xsource.to_tio(sd)
    assert t["id"] == "5" and t["text"] == "本文" and t["url"] == "https://x.com/me/status/5"
    assert t["author"]["id"] == "100" and t["author"]["userName"] == "me" and t["author"]["followers"] == 10
    assert t["author"]["entities"]["url"]["urls"][0]["expanded_url"] == "https://lit.link/me"
    assert t["inReplyToId"] == "4" and t["inReplyToUserId"] == "40" and t["conversationId"] == "1"
    assert t["quoted_tweet"]["id"] == "3" and t["quoted_tweet"]["author"]["id"] == "300"
    assert t["entities"]["media"][0]["media_url_https"].endswith("a.jpg")


def test_to_tio_works_with_store(make_tweet):
    from finder import store
    from tests.conftest import to_sd
    t = xsource.to_tio(to_sd(make_tweet("7", author_id="70")))
    posts, full, partial, links = store.extract([t], {})
    assert posts[0][0] == "7" and posts[0][1] == "70" and posts[0][5].startswith("2026-10-10T03:00:00")
    assert full[0][1] == "user70"


class UserSession:
    def __init__(self, status, data):
        self.status, self.data = status, data

    def get(self, url, headers=None, params=None, timeout=None):
        return SDResponse(self.data, self.status)


def test_lookup_user_results():
    ok = UserSession(200, {"id_str": "1", "screen_name": "a", "followers_count": 5})
    assert xsource.lookup_user("k", "a", ok)[0] == "ok"
    assert xsource.lookup_user("k", "a", UserSession(404, {"status": "error", "message": "User not found"}))[0] == "not_found"
    assert xsource.lookup_user("k", "a", UserSession(403, {"status": "error", "message": "suspended"}))[0] == "unavailable"
    try:
        xsource.lookup_user("k", "a", UserSession(402, {"status": "error"}))
    except xsource.SourceError as e:
        assert "チャージ" in str(e)
    else:
        raise AssertionError("SourceError が出るはず")
