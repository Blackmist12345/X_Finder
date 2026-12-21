from finder import collect, run_collect, search_diag
from finder import xsource
from tests.test_collect_filters import FakeResponse, FakeSession, redly
from tests.test_run_collect import wired  # noqa: F401  (fixture)


def jst(ts):
    return str(int(ts))


def test_diag_compares_five_conditions_without_leaking_query(monkeypatch):
    monkeypatch.setattr(xsource.time, "sleep", lambda s: None)
    s = FakeSession([
        redly([]),
        redly([]),
        redly([1]),
        FakeResponse(400, {"error": {"code": "invalid_input", "message": "bad query"}}),
        redly([2, 3], "c"),
    ])
    lines, usd = search_diag.run("key", "Q_FULL", "Q_BASE", 100, 200, jst, session=s)
    text = "\n".join(lines)
    assert [c["q"] for c in s.calls] == [
        "Q_FULL since_time:100 until_time:200", "Q_BASE since_time:100 until_time:200",
        search_diag.SHORT_QUERY + " since_time:100 until_time:200", "Q_FULL", search_diag.SHORT_QUERY]
    rows = [l for l in lines if l[:3] in ("| ①", "| ②", "| ③", "| ④", "| ⑤")]
    assert len(rows) == 5
    assert "| 0件 |" in rows[0] and "| 1件 | 2026-12-20T00:00:00Z" in rows[2]
    assert "400" in rows[3] and "| 2件 |" in rows[4]
    assert "Q_FULL" not in text and "key" not in text.replace("キー", "")
    assert usd == (3 + 6) * xsource.REDLY_USD_PER_CREDIT  # 1件=3クレジット(空のページは無料)


def test_diagnose_mode_saves_nothing(wired, monkeypatch):  # noqa: F811
    d1, summary = wired
    monkeypatch.setenv("MODE", "diagnose")
    monkeypatch.setenv("REDLY_API_KEY", "k")
    seen = {}

    def fake_run(api_key, query, base, since_ts, until_ts, jst, session=None, excluded_queries=()):
        seen.update(query=query, base=base, hours=(until_ts - since_ts) / 3600, excluded=excluded_queries)
        return ["## 検索の診断", "- ok"], 0.0

    monkeypatch.setattr(search_diag, "run", fake_run)
    monkeypatch.setattr(collect, "fetch", lambda *a, **k: (_ for _ in ()).throw(AssertionError("収集はしない")))
    run_collect.main()
    assert seen["hours"] == 1 and seen["query"].startswith(seen["base"])
    assert [n for n, _ in seen["excluded"]] == list(search_diag.EXCLUDE_COUNTS)
    assert all(q.startswith(seen["base"]) for _, q in seen["excluded"])
    assert d1.query("SELECT COUNT(*) AS n FROM runs")[0]["n"] == 0
    assert d1.get_meta(run_collect.WINDOW_KEY) is None
    assert "## 検索の診断" in summary.read_text()


def test_diag_adds_rows_for_exclude_counts():
    s = FakeSession([redly([]) for _ in range(7)])
    lines, _ = search_diag.run("key", "Q", "B", 0, 1, jst, session=s, excluded_queries=[(5, "Q5"), (10, "Q10")])
    assert [c["q"] for c in s.calls][-2:] == ["Q5", "Q10"]
    assert any("除外語5語入り" in l for l in lines) and any("除外語10語入り" in l for l in lines)
