import json
import re

import pytest

from finder import collect, judge, judge_step, run_collect
from finder.score import score
from finder.tables import BASIC
from tests.test_config import chk, good_tables, kv_rows, num, row, sel, setup, title


def ai_result(pid, **over):
    r = {"id": pid, "wants_photographer": True, "official_or_job": False, "case_type": "コスプレ撮影", "is_cosplay": True,
         "works": "", "matched_works": [], "prefecture": "東京都", "prefecture_source": "本文", "place": "",
         "dates": "", "summary": "併せの撮影"}
    r.update(over)
    return r


class FakeResponse:
    def __init__(self, status, data):
        self.status_code, self._data, self.text = status, data, json.dumps(data, ensure_ascii=False)

    def json(self):
        return self._data


class FakeGemini:
    """プロンプトに書かれた id を読み、answers[id] を返す。skip に入れた id は 1 回目だけ返さない。

    呼ばれた URL に合わせて、Claude と Gemini それぞれの返事の形で返す。
    """

    def __init__(self, answers=None, skip=(), status=200):
        self.answers, self.skip, self.status, self.prompts = answers or {}, set(skip), status, []

    def post(self, url, headers=None, json=None, timeout=None):
        claude = "anthropic" in url
        prompt = json["messages"][0]["content"] if claude else json["contents"][0]["parts"][0]["text"]
        self.prompts.append(prompt)
        if self.status != 200:
            return FakeResponse(self.status, {"error": "bad"})
        ids = re.findall(r"### id: (\S+)", prompt)
        out = []
        for pid in ids:
            if pid in self.skip and len(ids) > 1:
                continue
            out.append(self.answers.get(pid, ai_result(pid)))
        if claude:
            return FakeResponse(200, {"content": [{"type": "tool_use", "name": "submit_results", "input": {"results": out}}],
                                      "usage": {"input_tokens": 1000, "output_tokens": 250}})
        return FakeResponse(200, {"candidates": [{"content": {"parts": [{"text": _dumps(out)}]}}],
                                  "usageMetadata": {"promptTokenCount": 1000, "candidatesTokenCount": 200, "thoughtsTokenCount": 50}})


def _dumps(x):
    return json.dumps(x, ensure_ascii=False)


def prow(cond, kind, points, names=None, category="その他"):
    return {"condition": cond, "names": names or [cond], "kind": kind, "points": float(points), "category": category}


def config():
    cfg = {
        "points": [
            prow("コスプレ撮影", "種類", 50), prow("ポートレート", "種類", 30),
            prow("東京都", "都道府県", 0), prow("神奈川県", "都道府県", -5),
            prow("その他の道府県", "都道府県", -30), prow("場所不明", "都道府県", 0),
            prow("呪術廻戦", "作品", -100, ["呪術廻戦", "呪術"]), prow("ブルーアーカイブ", "作品", 10, ["ブルーアーカイブ", "ブルアカ"]),
            prow("コミックマーケット", "イベント", 5, ["コミックマーケット"]),
        ],
        "events": [{"aliases": ["コミケ", "C107"], "name": "コミックマーケット", "venue": "東京ビッグサイト", "prefecture": "東京都"}],
        "basic": {"コスプレに絞る": "オフ", "判定に使うAI": "gemini-3.5-flash-lite", "まとめて判定する件数": 2, "為替レート(円/ドル)": 155},
    }
    return cfg


def test_judge_batches_and_asks_again_for_missing():
    items = [{"id": str(i), "text": f"募集{i}", "penalties": []} for i in range(3)]
    fake = FakeGemini(skip={"1"})
    results, t_in, t_out, calls = judge.judge(items, "key", "gemini-3.5-flash-lite", [["呪術廻戦", "呪術"]], 2, session=fake)
    assert set(results) == {"0", "1", "2"}
    assert calls == 3  # 2件 + 1件 + 返し忘れた 1件を聞き直し
    assert (t_in, t_out) == (3000, 750)
    assert "- 呪術廻戦(別名: 呪術)" in fake.prompts[0]


def test_judge_error_is_raised():
    with pytest.raises(judge.JudgeError):
        judge.judge([{"id": "1", "text": "x"}], "key", "m", [], 20, session=FakeGemini(status=400))


def test_reject_reason():
    assert judge.reject_reason(ai_result("1"), False) is None
    assert judge.reject_reason(ai_result("1", wants_photographer=False), False) == "カメラマン募集ではない"
    assert judge.reject_reason(ai_result("1", official_or_job=True), False) == "公式・求人"
    assert judge.reject_reason(ai_result("1", matched_works=["呪術廻戦"]), False) is None  # 作品では対象外にしない(点数で下げる)
    assert judge.reject_reason(ai_result("1", is_cosplay=False, case_type="ポートレート"), True) == "コスプレ以外"


def test_cost_uses_model_price():
    assert judge.cost_usd("gemini-3.5-flash-lite", 1_000_000, 1_000_000) == pytest.approx(2.80)


def test_score_type_and_prefecture():
    total, detail = score(ai_result("1"), [], "併せ", config())
    assert total == 50
    total, detail = score(ai_result("1", prefecture="大阪府"), [], "", config())
    assert total == 20
    assert detail[1]["label"] == "場所: 大阪府(その他の道府県)"


def test_region_penalty_only_when_prefecture_unknown():
    penalties = [{"word": "大阪", "category": "地方・都市名", "points": -30}, {"word": "栄", "category": "その他", "points": -10}]
    known, _ = score(ai_result("1", prefecture="大阪府"), penalties, "", config())
    assert known == 50 - 30 - 10  # 地名の語は使わず、都道府県の点だけ
    unknown, detail = score(ai_result("1", prefecture="不明"), penalties, "", config())
    assert unknown == 50 + 0 - 30 - 10
    assert "場所: 場所不明" in [d["label"] for d in detail]


def test_ff_rate_multiplies_positive_score_within_range():
    def total(followers, following, **kw):
        return score(ai_result("1", **kw), [], "", config(), {"followers": followers, "following": following})[0]
    assert total(3000, 500) == 75   # FF率 6 → 上限の 1.5 倍
    assert total(200, 1000) == 25   # FF率 0.2 → 下限の 0.5 倍
    assert total(800, 0) == 75      # フォロー 0 人は 1 人として割る
    assert total(300, 300) == 50    # FF率 1 → そのまま
    assert total(None, None) == 50  # フォロワー数が分からなければ掛けない
    assert total(3000, 500, case_type="その他", prefecture="大阪府") == -30  # マイナスの点には掛けない
    cfg = config()
    cfg["basic"].update({"FF率の倍率の下限": 0, "FF率の倍率の上限": 0})
    assert score(ai_result("1"), [], "", cfg, {"followers": 300, "following": 100})[0] == 150  # 0 は制限なし


def test_text_prefecture_stands_in_when_place_unknown():
    total, detail = score(ai_result("1", prefecture="不明"), [{"word": "梅田", "category": "地方・都市名", "points": -10}],
                          "大阪の梅田か神奈川でカメラマン募集", config())
    assert total == 50 - 30  # 本文に最初に出た大阪の点を当て、地名の語は使わない
    assert "場所(本文の地名): 大阪府(その他の道府県)" in [d["label"] for d in detail]
    total, _ = score(ai_result("1", prefecture="不明"), [], "東京都内のスタジオ", config())
    assert total == 50  # 「東京都」の中の「京都」は数えない
    _, detail = score(ai_result("1", prefecture="不明"), [], "スタジオで", config())
    assert "場所: 場所不明" in [d["label"] for d in detail]  # 本文に地名がなければ場所不明


def test_works_and_event_points():
    total, detail = score(ai_result("1", matched_works=["呪術廻戦", "ブルアカ", "呪術", "知らない作品"], event="C107"), [], "", config())
    assert total == 50 - 100 + 10 + 5  # 同じ作品は1回、表にない作品は 0、イベントは一覧の略称から正式名で当てる
    labels = [d["label"] for d in detail]
    assert "作品: 呪術廻戦" in labels and "作品: ブルーアーカイブ" in labels and "イベント: コミックマーケット" in labels
    assert score(ai_result("1", event="コミックマーケット"), [], "", config())[0] == 55  # 一覧を通さず名前で当たる
    assert score(ai_result("1", event="知らないイベント"), [], "", config())[0] == 50


def test_negative_total_is_not_multiplied():
    total, _ = score(ai_result("1", matched_works=["呪術廻戦"]), [], "", config(), {"followers": 3000, "following": 100})
    assert total == -50


@pytest.fixture
def wired(d1, monkeypatch, tmp_path):
    tables = good_tables()
    tables["basic"] = kv_rows(BASIC, まとめて判定する件数="1")  # 1件でも判定する(待たない)
    tables["points"] += [row(条件=title("東京都"), 区分=sel("都道府県"), 点数=num(0), 有効=chk()),
                         row(条件=title("その他の道府県"), 区分=sel("都道府県"), 点数=num(-30), 有効=chk())]
    notion = setup(d1, tables)
    monkeypatch.setattr(run_collect.D1, "from_env", classmethod(lambda cls: d1))
    monkeypatch.setattr(run_collect, "Notion", lambda key: notion)
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key")
    return d1, summary


def test_production_judges_and_scores(wired, monkeypatch, make_tweet):
    d1, summary = wired
    tweets = [make_tweet("1", text="都内スタジオでカメラマンさん募集"), make_tweet("2", text="被写体さん募集", author_id="101"),
              make_tweet("3", text="大阪でカメラマン募集", author_id="102")]
    monkeypatch.setattr(collect, "fetch", lambda *a, **k: (tweets, 1, {}))
    fake = FakeGemini({"2": ai_result("2", wants_photographer=False), "3": ai_result("3", prefecture="大阪府")})
    real_judge = judge.judge
    monkeypatch.setattr(judge, "judge", lambda *a, **k: real_judge(*a[:5], session=fake))
    monkeypatch.setenv("MODE", "production")
    run_collect.main()

    status = {r["id"]: (r["status"], r["skip_reason"]) for r in d1.query("SELECT id, status, skip_reason FROM posts")}
    assert status == {"1": ("judged", None), "2": ("rejected", "カメラマン募集ではない"), "3": ("judged", None)}
    j = {r["post_id"]: r for r in d1.query("SELECT * FROM judgments")}
    assert j["1"]["score"] == 75 and j["3"]["score"] == 30 and j["2"]["score"] is None  # FF率 5 なので ×1.5
    assert d1.query("SELECT COUNT(*) AS n FROM costs WHERE service = 'claude'")[0]["n"] == 1
    text = summary.read_text()
    assert "対象 2件 / 対象外 1件" in text and "今月の費用" in text

    # 2 回目: 判定済みのポストはもう判定しない
    fake.prompts.clear()
    run_collect.main()
    assert fake.prompts == []


def test_failed_judge_keeps_posts_waiting(wired, monkeypatch, make_tweet):
    d1, summary = wired
    monkeypatch.setattr(collect, "fetch", lambda *a, **k: ([make_tweet("1")], 1, {}))
    real_judge = judge.judge
    monkeypatch.setattr(judge, "judge", lambda *a, **k: real_judge(*a[:5], session=FakeGemini(status=403)))
    monkeypatch.setenv("MODE", "production")
    run_collect.main()
    assert d1.query("SELECT status FROM posts")[0]["status"] == "new"
    assert "判定待ちのまま" in summary.read_text()


def test_dry_run_judges_without_saving(wired, monkeypatch, make_tweet):
    d1, summary = wired
    monkeypatch.setattr(collect, "fetch", lambda *a, **k: ([make_tweet("1")], 1, {}))
    real_judge = judge.judge
    monkeypatch.setattr(judge, "judge", lambda *a, **k: real_judge(*a[:5], session=FakeGemini()))
    monkeypatch.setenv("MODE", "dry_run")
    run_collect.main()
    assert d1.query("SELECT COUNT(*) AS n FROM judgments")[0]["n"] == 0
    assert "75点" in summary.read_text() and "FF率 5.0(×1.5) +25" in summary.read_text()


def test_claude_call_reads_tool_result():
    fake = FakeGemini()
    results, t_in, t_out, calls = judge.judge([{"id": "1", "text": "募集"}], "key", "claude-haiku-5-5", [], 20, session=fake)
    assert results["1"]["case_type"] == "コスプレ撮影" and (t_in, t_out, calls) == (1000, 250, 1)
    assert judge.cost_usd("claude-haiku-5-5", 1_000_000, 1_000_000) == pytest.approx(0.60)


def test_claude_schema_is_lowercase_json_schema():
    schema = judge.json_schema(judge.SCHEMA)
    assert schema["type"] == "array" and schema["items"]["properties"]["case_type"]["type"] == "string"
    assert "コスプレ撮影" in schema["items"]["properties"]["case_type"]["enum"]


def test_missing_key_skips_judging(d1):
    lines = judge_step.run(d1, config(), True, {})
    assert any("GEMINI_API_KEY" in line for line in lines)
    cfg = config()
    cfg["basic"]["判定に使うAI"] = "claude-haiku-5-5"
    assert any("ANTHROPIC_API_KEY" in line for line in judge_step.run(d1, cfg, True, {}))
    cfg["basic"]["判定に使うAI"] = "gpt-6-luna"
    assert any("使えません" in line for line in judge_step.run(d1, cfg, True, {"X": "k"}))


def test_out_of_list_prefecture_becomes_unknown():
    r = judge.normalize(ai_result("1", prefecture="関東", case_type="撮影会"))
    assert (r["prefecture"], r["prefecture_source"], r["place"], r["case_type"]) == ("不明", "不明", "関東", "その他")
    assert judge.normalize(ai_result("1", prefecture="千葉県"))["prefecture"] == "千葉県"


def test_production_waits_until_batch_is_full(wired, monkeypatch, make_tweet):
    d1, summary = wired
    tables = good_tables()  # まとめて判定する件数 = 20
    monkeypatch.setattr(run_collect, "Notion", lambda key: setup(d1, tables))
    monkeypatch.setattr(collect, "fetch", lambda *a, **k: ([make_tweet("1")], 1, {}))
    fake = FakeGemini()
    real_judge = judge.judge
    monkeypatch.setattr(judge, "judge", lambda *a, **k: real_judge(*a[:5], session=fake))
    monkeypatch.setenv("MODE", "production")
    run_collect.main()
    assert fake.prompts == []
    assert d1.query("SELECT status FROM posts")[0]["status"] == "new"
    assert "20件たまるか" in summary.read_text()


def test_should_wait():
    from datetime import datetime, timezone
    now = datetime(2026, 10, 12, 12, 0, tzinfo=timezone.utc)
    fresh = [{"collected_at": "2026-10-12T11:30:00+00:00"}]
    old = [{"collected_at": "2026-10-12T10:30:00+00:00"}]
    assert judge_step.should_wait(fresh, 20, 60, now) is True
    assert judge_step.should_wait(old, 20, 60, now) is False
    assert judge_step.should_wait(fresh * 20, 20, 60, now) is False


def test_old_penalties_get_category_from_config():
    cfg = config()
    cfg["words"] = [{"word": "大阪", "category": "地方・都市名", "points": -30}]
    items = [{"id": "1", "text": "大阪", "penalties": [{"word": "大阪", "points": -30}]}]
    (_, _, _, total, _), = judge_step.evaluate(items, {"1": ai_result("1", prefecture="大阪府")}, cfg)
    assert total == 20  # 地名の減点語は使われず、都道府県の -30 だけ


def test_emoji_hints_in_prompt():
    emojis = [{"emoji": "🐑", "name": "ひつじ太郎", "group": "にじさんじ"},
              {"emoji": "🌸", "name": "さくら", "group": "A"}, {"emoji": "🌸", "name": "はな", "group": "B"},
              {"emoji": "❤️‍🔥", "name": "ほのお", "group": ""}, {"emoji": "❤️", "name": "はーと", "group": ""}]
    prompt = judge.build_prompt([{"id": "1", "text": "🐑の併せ募集 ❤‍🔥", "quoted_text": "🌸 も"}], [], emojis)
    line = [l for l in prompt.splitlines() if l.startswith("絵文字の意味")][0]
    assert "🐑=ひつじ太郎(にじさんじ)" in line
    assert "🌸=さくら(A) / はな(B)" in line
    assert "❤‍🔥=ほのお" in line and "はーと" not in line  # 組み合わせの絵文字を先に取る。異体字セレクタは無視
    assert "絵文字の意味" not in judge.build_prompt([{"id": "2", "text": "募集"}], [], emojis).split("点数を付ける作品")[1]


def test_event_hints_in_prompt():
    events = [{"aliases": ["コミケ", "夏コミ"], "name": "コミックマーケット", "venue": "東京ビッグサイト", "prefecture": "東京都"},
              {"aliases": ["TGS"], "name": "東京ゲームショウ", "venue": "幕張メッセ", "prefecture": "千葉県"},
              {"aliases": ["acosta"], "name": "acosta!", "venue": "", "prefecture": "毎回ちがう"}]
    prompt = judge.build_prompt([{"id": "1", "text": "夏コミ 3日目 と ACOSTA の併せ", "quoted_text": ""}], [], None, events)
    line = [l for l in prompt.splitlines() if l.startswith("イベントの意味")][0]
    assert "夏コミ=コミックマーケット(東京ビッグサイト、東京都)" in line
    assert "acosta=acosta!(開催地は回ごとにちがう)" in line
    assert "TGS" not in line
    assert not judge.event_hints("STGSX の撮影", events)  # 英字の略称はほかの単語の一部では当たらない
    assert judge.event_hints("TGSで撮影", events)


def test_normalize_unknown_place_source():
    assert judge.normalize(ai_result("1", prefecture="千葉県", prefecture_source="画面"))["prefecture_source"] == "本文"


def test_normalize_event_guess():
    # 一覧にないイベントは、AI が知っている開催地を「イベント推定」で使う
    r = judge.normalize(ai_result("1", prefecture="千葉県", prefecture_source="イベント推定", event=" ホココス ",
                                  event_venue="幕張メッセ", event_prefecture="千葉県"))
    assert (r["prefecture"], r["prefecture_source"], r["event"]) == ("千葉県", "イベント推定", "ホココス")
    # 推定と言いながら開催地を知らない・食い違うときは使わない
    r = judge.normalize(ai_result("2", prefecture="東京都", prefecture_source="イベント推定", event="なにか", event_prefecture="不明"))
    assert (r["prefecture"], r["prefecture_source"]) == ("不明", "不明")
    r = judge.normalize(ai_result("3", event_prefecture="関東"))
    assert r["event_prefecture"] == "不明" and r["event"] == "" and r["prefecture"] == "東京都"
    assert "イベント推定" in judge.RULES and "event_prefecture" in judge.SCHEMA["items"]["required"]


class EventNotion:
    def __init__(self, fail=False):
        self.created, self.fail = [], fail

    def create_page(self, db_id, props):
        if self.fail:
            raise RuntimeError("down")
        self.created.append((db_id, props))


def test_add_unknown_events_to_list(d1):
    from finder.config import TABLE_IDS_KEY
    d1.set_meta(TABLE_IDS_KEY, {"events": "ev-db"})
    cfg = {"events": [{"aliases": ["コミケ", "夏コミ"], "name": "コミックマーケット", "venue": "", "prefecture": "東京都"}]}
    def ev(pid, name, pref="千葉県", reject=None, venue="幕張メッセ"):
        it = {"id": pid, "url": f"https://x.com/u/status/{pid}"}
        return (it, judge.normalize(ai_result(pid, event=name, event_venue=venue, event_prefecture=pref)), reject, 50, [], False, "")
    evaluated = [ev("1", "ホココス"), ev("2", "ﾎｺｺｽ"),  # 全角半角ちがいは同じイベント
                 ev("3", "夏コミ"),  # 一覧にある
                 ev("4", "ACOSTA", pref="毎回ちがう", venue=""), ev("5", "撮影NG", reject="カメラマン募集ではない"),
                 ev("6", "なぞイベ", pref="不明", venue=""), ev("7", "")]
    notion = EventNotion()
    lines = judge_step.add_events(notion, d1, evaluated, cfg)
    names = [p["略称"]["title"][0]["text"]["content"] for _, p in notion.created]
    assert names == ["ホココス", "ACOSTA", "なぞイベ"]
    first = notion.created[0][1]
    assert first["会場"]["rich_text"][0]["text"]["content"] == "幕張メッセ"
    assert first["都道府県"]["rich_text"][0]["text"]["content"] == "千葉県"
    assert "推定" in first["備考"]["rich_text"][0]["text"]["content"]
    assert notion.created[1][1]["都道府県"]["rich_text"][0]["text"]["content"] == "毎回ちがう"
    assert notion.created[2][1]["都道府県"] == {"rich_text": []}
    assert lines == ["- イベントの一覧に足した: ホココス(千葉県)、ACOSTA(毎回ちがう)、なぞイベ(開催地不明)"]
    # 一度足したものは、Notion で消されても足し直さない。この回の一覧にも入る
    assert judge.match_events("ホココスで撮影", cfg["events"])
    cfg["events"] = cfg["events"][:1]
    notion2 = EventNotion()
    assert judge_step.add_events(notion2, d1, evaluated, cfg) == [] and notion2.created == []
    # Notion に書けなくても例外にしない
    assert "足せませんでした" in judge_step.add_events(EventNotion(fail=True), d1, [ev("8", "新イベ")], cfg)[0]
    # 一覧の表がまだないときは何もしない
    d1.set_meta(TABLE_IDS_KEY, {})
    assert judge_step.add_events(EventNotion(), d1, [ev("9", "別イベ")], cfg) == []


def test_post_time_in_prompt_for_relative_dates():
    # 「今週の土曜」などを日付に直せるよう、投稿日時を日本時間と曜日で渡す
    assert judge.posted_label("2026-10-15T13:08:00+00:00") == "2026/10/15(木) 22:08"
    assert judge.posted_label("2026-10-15T16:00:00+00:00") == "2026/10/16(金) 01:00"  # 日本時間では次の日
    assert judge.posted_label(None) == "" and judge.posted_label("bad") == ""
    prompt = judge.build_prompt([{"id": "1", "text": "今週の土曜に撮影してくれる人いませんか", "created_at": "2026-10-15T13:08:00+00:00"},
                                 {"id": "2", "text": "募集"}], [])
    assert "### id: 1\n投稿日時: 2026/10/15(木) 22:08\n本文:" in prompt
    assert "### id: 2\n本文:" in prompt
    assert "今週の土曜" in judge.RULES and "投稿日時" in judge.RULES


def test_items_carry_post_time(make_tweet):
    tw = make_tweet("1")
    items = judge_step.items_from_tweets([tw], {})
    assert items[0]["created_at"]


def test_profile_is_not_used_for_shoot_place():
    # 依頼主の活動地域は撮影場所とは別に持つので、AI がプロフィールから決めた都道府県は不明にする
    r = judge.normalize(ai_result("1", prefecture="大阪府", prefecture_source="プロフィール"))
    assert (r["prefecture"], r["prefecture_source"]) == ("不明", "不明")
    assert "プロフィール" not in judge.PLACE_SOURCES
    assert "使わない" in judge.RULES
