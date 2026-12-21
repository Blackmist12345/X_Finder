import requests

from finder import collect, filters, xsource
from tests.conftest import to_sd, tweet


def test_build_query_fills_by_score_and_reports_overflow():
    excludes = [{"word": "時給", "score": 1}, {"word": "VRChat", "score": 9}, {"word": "とても長い除外語" * 30, "score": 5}]
    query, used, overflow = collect.build_query(["カメラマン"], ["募集"], excludes, max_length=100, max_excludes=99)
    assert query.startswith('(("カメラマン") ("募集"))')
    assert used == ["VRChat", "時給"]
    assert overflow == ["とても長い除外語" * 30]
    assert len(query) <= 100


def test_build_query_caps_number_of_excludes():
    excludes = [{"word": "時給", "score": 1}, {"word": "VRChat", "score": 9}, {"word": "有償", "score": 5}]
    query, used, overflow = collect.build_query(["カメラマン"], ["募集"], excludes, max_excludes=1)
    assert used == ["VRChat"] and overflow == ["有償", "時給"]
    # 0語: 除外語はすべて収集後に取り除く
    query, used, overflow = collect.build_query(["カメラマン"], ["募集"], excludes, max_excludes=0)
    assert query == '(("カメラマン") ("募集"))' and used == [] and len(overflow) == 3
    # 既定は MAX_QUERY_EXCLUDES 語まで(点数の高い順)
    many = [{"word": f"語{i}", "score": 100 - i} for i in range(collect.MAX_QUERY_EXCLUDES + 5)]
    query, used, overflow = collect.build_query(["カメラマン"], ["募集"], many)
    assert used == [f"語{i}" for i in range(collect.MAX_QUERY_EXCLUDES)] and len(overflow) == 5


def test_cost_is_socialdata_price_per_returned_post():
    assert collect.cost_usd(100, 5) == 100 * 0.0002
    assert collect.cost_usd(0, 2) == 0


def test_penalty_word_does_not_match_inside_tokyo():
    words = [{"word": "京都", "points": -30}, {"word": "大阪", "points": -30}]
    assert filters.word_hits("東京都内のスタジオで撮影", words) == []
    assert filters.word_hits("京都で撮影、東京都も可", words) == [{"word": "京都", "category": "その他", "points": -30}]


def test_skip_reason(make_tweet):
    assert filters.skip_reason(make_tweet("1", followers=5), [], 10) == "フォロワー数が10未満"
    assert filters.skip_reason(make_tweet("2", text="時給1500円 カメラマン募集"), ["時給"], 0) == "検索除外語: 時給"
    assert filters.skip_reason(make_tweet("3", retweeted_tweet={"id": "9"}), [], 0) == "リポスト"
    assert filters.skip_reason(make_tweet("4"), ["時給"], 0) is None


class FakeResponse:
    def __init__(self, status, data, headers=None):
        self.status_code, self._data, self.text = status, data, str(data)
        self.content, self.headers = b"x", headers or {}

    def json(self):
        return self._data


def redly(ids, cursor=None, cost=None):
    """Redly の検索の返事(1ページ)。"""
    return FakeResponse(200, {"data": [{"id": str(i), "url": f"https://x.com/u/status/{i}", "text": "t",
                                        "published_at": "2026-12-20T00:00:00Z", "author": {"handle": "u", "name": "n"}}
                                       for i in ids],
                              "has_more": bool(cursor), "next_cursor": cursor,
                              "usage": {"cost": len(ids) if cost is None else cost}})


class FakeSession:
    """Redly(GET)は responses を順に返す。SocialData(POST)は頼まれた ID のうち remote にあるものを返す。"""

    def __init__(self, responses, remote=None, sd_status=200):
        self.responses, self.calls, self.posts = list(responses), [], []
        self.remote, self.sd_status = remote, sd_status

    def get(self, url, headers=None, params=None, timeout=None):
        self.calls.append(params)
        return self.responses.pop(0)

    def post(self, url, headers=None, json=None, timeout=None):
        self.posts.append(json["ids"])
        if self.sd_status != 200:
            return FakeResponse(self.sd_status, {"status": "error", "message": "bad"})
        remote = self.remote if self.remote is not None else {i: tweet(i) for i in json["ids"]}
        return FakeResponse(200, {"tweets": [to_sd(remote[i]) for i in json["ids"] if i in remote]})


KEYS = collect.Keys("rk", "sk")


def test_fetch_pages_until_done_and_gets_details(monkeypatch):
    monkeypatch.setattr(xsource.time, "sleep", lambda s: None)
    monkeypatch.setattr(collect.time, "sleep", lambda s: None)
    s = FakeSession([redly([1, 2], "c1"), FakeResponse(429, {}), redly([2, 3])])
    tweets, calls, costs = collect.fetch(KEYS, "q", 100, 200, session=s)
    assert [t["id"] for t in tweets] == ["1", "2", "3"]
    assert tweets[0]["author"]["userName"] == "user100"  # 中身は SocialData から、TwitterAPI.io の形で
    assert s.posts == [["1", "2", "3"]]  # 見つけた ID をまとめて 1 回で取る
    assert calls == 3  # Redly 2ページ + SocialData 1回(429 のやり直しは数えない)
    assert s.calls[-1]["cursor"] == "c1"
    assert s.calls[0]["q"] == "q since_time:100 until_time:200"
    # Redly は返ってきた件数×3クレジット(重なった ID も請求される)、SocialData は返ってきた件数
    assert costs == {"redly": (3, 12 * xsource.REDLY_USD_PER_CREDIT), "socialdata": (3, 3 * xsource.SD_USD_PER_ITEM)}


def test_fetch_drops_posts_deleted_before_details(monkeypatch):
    monkeypatch.setattr(xsource.time, "sleep", lambda s: None)
    s = FakeSession([redly([1, 2])], remote={"2": tweet("2")})
    tweets, _, costs = collect.fetch(KEYS, "q", 0, 1, session=s)
    assert [t["id"] for t in tweets] == ["2"] and costs["socialdata"][0] == 1


def test_fetch_error_raises_so_window_is_not_advanced(monkeypatch):
    monkeypatch.setattr(xsource.time, "sleep", lambda s: None)
    s = FakeSession([redly([1], "c"), FakeResponse(401, {"error": {"code": "unauthorized", "message": "bad key"}})])
    try:
        collect.fetch(KEYS, "q", 0, 1, session=s)
    except collect.TransientCollectError:
        raise AssertionError("キーの誤りは一時的な失敗ではない")
    except collect.CollectError as e:
        assert "401" in str(e)
    else:
        raise AssertionError("CollectError が出るはず")


def test_fetch_skips_details_for_excluded_words(monkeypatch):
    monkeypatch.setattr(xsource.time, "sleep", lambda s: None)
    page = redly([1, 2, 3])
    page._data["data"][1]["text"] = "大阪の撮影会です"
    s = FakeSession([page])
    skipped = []
    tweets, _, costs = collect.fetch(KEYS, "q", 0, 1, session=s, pre_excludes=["撮影会", "京都"], pre_skipped=skipped)
    assert s.posts == [["1", "3"]]  # 除外語に当たったポストは中身を取りに行かない
    assert [t["id"] for t in tweets] == ["1", "3"] and skipped == [("2", ["撮影会"])]
    assert costs["redly"][0] == 3 and costs["socialdata"][0] == 2


def test_redly_credits_follow_price_table():
    assert xsource.redly_credits(0) == 0
    assert xsource.redly_credits(1) == 3
    assert xsource.redly_credits(20) == 60


def test_fetch_records_what_came_back(monkeypatch):
    s = FakeSession([redly([])])
    diag = []
    tweets, calls, costs = collect.fetch(KEYS, "q", 0, 1, session=s, diag=diag)
    assert tweets == [] and calls == 1 and s.posts == []  # 0件なら SocialData は呼ばない
    assert diag == ["1ページ目: HTTP 200・0件・次のページ なし"]


def test_fetch_needs_both_keys():
    for keys in (collect.Keys(None, "s"), collect.Keys("r", None)):
        try:
            collect.fetch(keys, "q", 0, 1, session=FakeSession([]))
        except collect.CollectError as e:
            assert "_API_KEY" in str(e)
        else:
            raise AssertionError("CollectError が出るはず")


def test_fetch_too_long_query_is_not_sent():
    s = FakeSession([])
    try:
        collect.fetch(KEYS, "x" * 190, 0, 1, session=s)
    except collect.CollectError as e:
        assert "200字" in str(e)
    else:
        raise AssertionError("CollectError が出るはず")
    assert s.calls == []


class TimeoutSession:
    """毎回タイムアウトする検索先の代わり。"""

    def __init__(self):
        self.calls = 0

    def get(self, url, headers=None, params=None, timeout=None):
        self.calls += 1
        raise requests.ReadTimeout("Read timed out. (read timeout=30)")


def test_fetch_timeout_is_transient_and_lists_each_try(monkeypatch):
    monkeypatch.setattr(xsource.time, "sleep", lambda s: None)
    s = TimeoutSession()
    try:
        collect.fetch(KEYS, "q", 0, 1, session=s)
    except collect.TransientCollectError as e:
        assert "接続に失敗しました" in str(e)
        assert "各回: タイムアウト、タイムアウト、タイムアウト、タイムアウト" in str(e)
    else:
        raise AssertionError("TransientCollectError が出るはず")
    assert s.calls == 4


def test_fetch_busy_is_transient_and_shows_http_codes(monkeypatch):
    monkeypatch.setattr(xsource.time, "sleep", lambda s: None)
    s = FakeSession([FakeResponse(429, {}), FakeResponse(503, {}), FakeResponse(504, {}), FakeResponse(502, {})])
    try:
        collect.fetch(KEYS, "q", 0, 1, session=s)
    except collect.TransientCollectError as e:
        assert "再試行後も取得できませんでした(各回: HTTP 429、HTTP 503、HTTP 504、HTTP 502)" in str(e)
    else:
        raise AssertionError("TransientCollectError が出るはず")


def test_fetch_details_failure_is_not_saved(monkeypatch):
    monkeypatch.setattr(xsource.time, "sleep", lambda s: None)
    s = FakeSession([redly([1, 2, 3])], remote={})  # 3 件見つけたのに中身が 1 件も返らない = 向こうの不調
    try:
        collect.fetch(KEYS, "q", 0, 1, session=s)
    except collect.TransientCollectError as e:
        assert "1 件も返ってきませんでした" in str(e)
    else:
        raise AssertionError("TransientCollectError が出るはず")
