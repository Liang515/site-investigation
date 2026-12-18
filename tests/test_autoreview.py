import datetime as dt
import json

import pytest

from sitefloor import autoreview, curated, easymap, feedback, review
from sitefloor.easymap import Building

NOW = dt.datetime(2026, 12, 20, 4, 0, tzinfo=dt.UTC)
DETAIL = "<tr><td>樓層數</td><td>{f}</td></tr><tr><td>建物完成日期</td><td>{d} (屋齡:約 56年)</td></tr><td>一層</td>"


def _fb(**kw):
    return feedback.validate({"address": "新北市板橋區測試路8號", "kind": "info", "detail": "x" * 3, **kw})


def _issue(n, fb, labels=(), result=None, hours=0, who="OWNER"):
    cs = [{"authorAssociation": who, "body": autoreview.comment(result),
           "createdAt": (NOW - dt.timedelta(hours=hours)).isoformat().replace("+00:00", "Z")}] if result else []
    return {"number": n, "body": feedback.issue(fb)["body"], "labels": [{"name": x} for x in labels], "comments": cs}


def _result(verdict="adopt"):
    r = {"verdict": verdict, "reason": "r", "claim": {"floors": 2}, "official": {"floors": 2, "year": 1970, "below": 0},
         "site": {"floors": None, "year": None, "below": None}, "units": 1}
    if verdict == "adopt":
        r["row"] = autoreview.make_row(_fb(), 7, {"floors": 2, "year": 1970})
    return r


def test_parse_building_and_parcel():
    b = easymap.parse_building(DETAIL.format(f="002", d="0590311") + "<td>地下二層</td>")
    assert b == Building(2, 1970, 2)
    assert easymap.parse_building(DETAIL.format(f="000", d="")) == Building(None, None, 0)
    assert easymap.parse_building(DETAIL.format(f="005", d="0590311") + "<td>地下層</td>").below is None
    with pytest.raises(easymap.EasymapError):
        easymap.parse_building("<p>系統維護中</p>")
    html = "地號 <a onclick=\"getBuildDetail('FA','0012','00043000','','x')\">" * 2
    assert easymap.parse_parcel(html) == [("FA", "0012", "00043000")]
    with pytest.raises(easymap.EasymapError):
        easymap.parse_parcel("<p>系統維護中</p>")
    assert easymap.roc_year("1150101") == 2026 and easymap.roc_year("0591399") is None


@pytest.mark.parametrize(("kw", "want"), [
    ({"detail": "樓層數002 建物完成日期0590311 (屋齡:約 56年)"}, {"floors": 2, "year": 1970}),
    ({"detail": "樓層數004 建物完成日期 0661219", "floors_above": "4"}, {"floors": 4, "year": 1977}),
    ({"detail": "民國 70 年蓋的"}, {"year": 1981}),
    ({"kind": "floors", "detail": "", "floors_above": "12", "floors_below": "2"}, {"floors": 12, "below": 2}),
    ({"detail": "樓層數004", "floors_above": "5"}, None),  # 前後不一
    ({"detail": "樓層數002，構造是磚造"}, None),  # 還有構造要看
    ({"detail": "年份不對"}, None),
    ({"kind": "shape", "detail": "樓層數002"}, None),
    ({"quick": True}, None),
])
def test_claims(kw, want):
    assert autoreview.claims(_fb(**kw)) == want


@pytest.mark.parametrize(("claim", "found", "site", "want"), [
    ({"floors": 2, "year": 1970}, [Building(2, 1970, 0)], {}, "adopt"),
    ({"floors": 4}, [Building(4, 1977, 0)] * 12, {"floors": 3}, "adopt"),
    ({"floors": 5}, [Building(4, 1977, 0)], {"floors": 4}, "reject"),
    ({"floors": 5}, [Building(4, 1977, 0)], {}, "unsure"),
    ({"floors": 4, "year": 1978}, [Building(4, 1977, 0)], {"floors": 4}, "unsure"),  # 年份差 1 年也不採用
    ({"floors": 4}, [Building(4, 1977, 0), Building(12, 1993, 1)], {}, "unsure"),  # 同地號不只一棟
    ({"year": 1977}, [Building(None, 1977, 0)], {}, "unsure"),
    ({"floors": 4, "below": 1}, [Building(4, 1977, 0)], {}, "unsure"),
    ({"floors": 4}, [Building(4, 1977, 0)], {"floors": 4}, "unsure"),  # 網站已經對了
    ({"floors": 4}, [], {}, "unsure"),
    ({"floors": 4, "year": 1980}, [Building(4, 1977, 0)], {"floors": 3, "year": 1977}, "unsure"),  # 回報的樓層是對的
    ({"floors": 5, "below": 0}, [Building(5, 1977, None)], {}, "unsure"),  # 登記只寫「地下層」
    ({"year": 1977}, [Building(4, 1977, 0)], {"floors": 12}, "unsure"),  # 只說年份，不能順便改掉樓層
    ({"year": 1977}, [Building(4, 1977, 0)], {"floors": 4}, "adopt"),
])
def test_judge(claim, found, site, want):
    assert autoreview.judge(claim, found, "", site)[0] == want


def test_plan_waits_and_labels():
    fb, adopt, unsure = _fb(), _result(), _result("unsure")
    got = autoreview.plan([
        _issue(1, fb), _issue(2, fb, result=adopt, hours=23), _issue(3, fb, result=adopt, hours=25),
        _issue(4, fb, ["暫緩"], adopt, 99), _issue(5, fb, ["採用"], adopt, 1), _issue(6, fb, result=_result("reject"), hours=25),
        _issue(7, fb, result=unsure, hours=25), _issue(8, fb, result=unsure, hours=15 * 24), _issue(9, fb, ["測試"]),
        _issue(10, fb, result=adopt, hours=99, who="NONE"),  # 不可信任的人貼的結果不算
    ], NOW)
    assert [i["number"] for i in got["new"]] == [1, 10]
    assert [(i["number"], human) for i, _, human in got["adopt"]] == [(3, False), (5, True)]
    assert [i["number"] for i in got["close"]] == [6, 8]


def test_plan_respects_reviewer_corrections():
    fb, issues = _fb(kind="floors", detail="", floors_above="2"), []
    for n, labels in ((1, []), (2, ["採用"])):
        i = _issue(n, fb, labels, _result(), 99)
        i["comments"].append({"authorAssociation": "OWNER", "body": "改成 3 層", "createdAt": "2026-12-19T00:00:00Z"})
        issues.append(i)
    got = autoreview.plan(issues, NOW)
    assert [(i["number"], row["floors_above"]) for i, row, _ in got["adopt"]] == [(2, "3")]
    assert not got["new"] and not got["close"]


def test_merge_keeps_basement(tmp_path, monkeypatch):
    f = tmp_path / "c.csv"
    f.write_text(",".join(curated.COLUMNS) + "\n新北市,板橋區,測試路8號,,2,1,,,s,,\n")
    monkeypatch.setattr(curated, "CSV", f)
    review.merge([_result()["row"]])
    df = curated.load()
    assert (int(df.floors_below.iloc[0]), int(df.year.iloc[0])) == (1, 1970)


def test_auto_comment_is_not_a_correction():
    fb = _fb(kind="floors", detail="", floors_above="10")
    cs = [{"authorAssociation": "OWNER", "createdAt": "1", "body": autoreview.comment(_result())}]
    assert feedback.apply_comments(fb, cs) == (fb, [])


@pytest.fixture
def world(monkeypatch, tmp_path):
    """假的 GitHub、推播與狀態檔；回傳（gh 呼叫, 推播標題, 設定 Issue 的函式）。"""
    calls, notes, box = [], [], []
    monkeypatch.setattr(autoreview, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(review, "gh", lambda *a: calls.append(a) or "")
    monkeypatch.setattr(review, "repo", lambda: "a/b")
    monkeypatch.setattr(review, "issues", lambda rp, label: box)
    monkeypatch.setattr("sitefloor.update.notify", lambda title, msg, priority=3: notes.append(title))
    monkeypatch.setattr("sitefloor.autodeploy.LOCK", tmp_path / "lock")
    return calls, notes, box


def test_daily_review_limit(world, monkeypatch):
    calls, notes, box = world
    box += [_issue(n, _fb(detail="樓層數002")) for n in range(1, 9)] + [_issue(9, _fb(detail="年份不對"))]
    monkeypatch.setattr(autoreview, "review_one", lambda i: _result())
    assert autoreview.main([]) == 0 and autoreview.main([]) == 0
    assert len([c for c in calls if c[1] == "comment"]) == autoreview.DAILY_REVIEWS == len(notes)


def test_failures_back_off_then_disable(world, monkeypatch):
    _, notes, box = world
    box.append(_issue(1, _fb(detail="樓層數002")))
    tries = []

    def boom(i):
        tries.append(1)
        raise easymap.EasymapError("改版")

    monkeypatch.setattr(autoreview, "review_one", boom)
    for _ in range(5):
        autoreview.main([])
        assert autoreview.main([]) == 0  # 還沒到重試時間：不動作
        st = autoreview.load_state()
        autoreview.save_state({**st, "retry_at": None})
    assert len(tries) == autoreview.MAX_FAILS and notes == ["建物查詢平台：自動審核已停用"]
    autoreview.main(["--resume"])
    autoreview.main([])
    assert len(tries) == autoreview.MAX_FAILS + 1


def test_close_label_by_reason(world):
    calls, _, box = world
    box += [_issue(1, _fb(), result=_result("unsure"), hours=10**4),
            _issue(2, _fb(), result={**_result("unsure"), "reason": autoreview.ALREADY}, hours=10**4)]
    assert autoreview.main([]) == 0
    assert [c[-1] for c in calls] == ["查無依據", "not planned", "已上線", "completed"]


def test_database_error_counts_as_failure(world, monkeypatch):
    import duckdb

    def boom(i):
        raise duckdb.IOException("locked")

    world[2].append(_issue(1, _fb(detail="樓層數002")))
    monkeypatch.setattr(autoreview, "review_one", boom)
    assert autoreview.main([]) == 1 and autoreview.load_state()["fails"] == 1


def _repo(tmp_path, monkeypatch):
    """暫存的 git repo（含遠端），校正表在裡面。"""
    import subprocess

    def git(*a, cwd=tmp_path / "w"):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *a], cwd=cwd,
                              capture_output=True, text=True, check=False)

    git("init", "-q", "--bare", str(tmp_path / "r.git"), cwd=tmp_path)
    git("clone", "-q", str(tmp_path / "r.git"), str(tmp_path / "w"), cwd=tmp_path)
    f = tmp_path / "w" / "c.csv"
    f.write_text(",".join(curated.COLUMNS) + "\n,,,osm:1,9,,,,s,,\n")
    git("add", "."), git("commit", "-qm", "init"), git("push", "-q", "-u", "origin", "HEAD")
    monkeypatch.setattr(curated, "CSV", f)
    monkeypatch.setattr(autoreview, "ROOT", tmp_path / "w")
    monkeypatch.setattr(autoreview, "git", git)
    return git, f


def test_adopt_commits_pushes_and_closes(world, monkeypatch, tmp_path):
    calls, _, box = world
    git, f = _repo(tmp_path, monkeypatch)
    box += [_issue(n, _fb(), result=_result(), hours=10**4) for n in (1, 2, 3)]
    for k, i in enumerate(box):  # 三則不同門牌
        row = {**_result()["row"], "base": f"測試路{k + 1}號"}
        i["comments"][0]["body"] = autoreview.comment({**_result(), "row": row})
    assert autoreview.main([]) == 0
    assert f.read_text().count("測試路") == autoreview.DAILY_ADOPTS and "\r" not in f.read_text()
    assert git("rev-parse", "HEAD").stdout == git("rev-parse", "@{u}").stdout  # 已 push
    assert [c[2] for c in calls if c[1] == "close"] == ["1", "2"]
    autoreview.main([])
    assert f.read_text().count("測試路") == autoreview.DAILY_ADOPTS  # 今天不再自動採用


def test_adopt_rolls_back_when_push_fails(world, monkeypatch, tmp_path):
    calls, _, box = world
    git, f = _repo(tmp_path, monkeypatch)
    old, head = f.read_text(), git("rev-parse", "HEAD").stdout
    real = git
    monkeypatch.setattr(autoreview, "git", lambda *a: real("push", "nowhere") if a[0] == "push" else real(*a))
    box.append(_issue(1, _fb(), result=_result(), hours=10**4))
    assert autoreview.main([]) == 1
    assert f.read_text() == old and git("rev-parse", "HEAD").stdout == head and not calls


def test_adopt_skipped_with_local_changes(world, monkeypatch, tmp_path):
    calls, _, box = world
    _, f = _repo(tmp_path, monkeypatch)
    f.write_text(f.read_text() + "\n")
    box.append(_issue(1, _fb(), result=_result(), hours=10**4))
    assert autoreview.main([]) == 0 and not calls


def test_comment_roundtrip():
    r = _result()
    got = autoreview.read_result(_issue(1, _fb(), result=r, hours=1))
    assert got[0] == json.loads(json.dumps(r)) and "24 小時後" in autoreview.comment(r)
