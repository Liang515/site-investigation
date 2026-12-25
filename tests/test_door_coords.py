import duckdb

from sitefloor import autodeploy, door_coords
from sitefloor.db import SCHEMA
from sitefloor.update import NEEDS, PIPELINE

GOOD, BAD = (121.0204, 24.7862), (120.9636, 24.7982)


def _db(rows):
    con = duckdb.connect()
    con.execute(SCHEMA)
    con.executemany("INSERT INTO addresses VALUES ('某市', '東區', ?, ?, ?, ?, ?, ?, NULL, NULL)", rows)
    return con


def _points(con, base):
    return set(con.execute("SELECT lon, lat, bldg_uid FROM addresses WHERE base = ?", [base]).fetchall())


def test_neighbors_beat_majority():
    """錯的座標樓層比較多時，仍選離鄰近門牌近的那個；座標集中的門牌不動。"""
    near = [(f"某路{n}號", f"某路{n}號", None, GOOD[0] + n / 1e6, GOOD[1], None) for n in (2, 4, 6, 8)]
    con = _db([("某路10號", "某路10號", None, *GOOD, "b1"), ("某路10號", "某路10號2樓", 2, *BAD, "b2"),
               ("某路10號", "某路10號3樓", 3, *BAD, "b2"), *near])
    assert door_coords.fix(con) == (1, 0)
    assert _points(con, "某路10號") == {(*GOOD, "b1")}
    assert _points(con, "某路2號") == {(near[0][3], near[0][4], None)}
    assert door_coords.fix(con) == (0, 0)  # 可重複執行


def test_without_neighbors_uses_majority_then_ground():
    assert door_coords.choose([(None, *BAD), (2, *GOOD), (3, *GOOD)], []) == GOOD
    assert door_coords.choose([(2, *BAD), (None, *GOOD)], []) == GOOD
    assert door_coords.choose([(None, *BAD), (2, *GOOD), (3, *GOOD)], [(122.0, 23.0)] * 5) == GOOD  # 鄰近門牌都很遠：不採用


def test_doors_without_road_are_cleared():
    con = _db([("6號", "6號", None, *GOOD, None), ("6號", "6號", None, *BAD, None), ("7號", "7號", None, *GOOD, None)])
    assert door_coords.fix(con) == (0, 1)
    assert _points(con, "6號") == {(None, None, None)} and _points(con, "7號") == {(*GOOD, None)}


def test_runs_right_after_addresses():
    assert PIPELINE.index("door_coords") == PIPELINE.index("addr") + 1 and "door_coords" in NEEDS["addr"]
    steps = autodeploy.rebuild_steps(["sitefloor/door_coords.py"])
    assert steps[0] == "door_coords" and {"derive", "osm", "risk", "stats", "export"} <= set(steps)
