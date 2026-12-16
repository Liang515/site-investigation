import xml.etree.ElementTree as ET

import duckdb
import pandas as pd
import pytest

from sitefloor import areas, autodeploy, db, derive
from sitefloor.lookup import lookup
from sitefloor.permits import taipei_total_area
from sitefloor.trades import M2_PER_PING, to_trades


def _permit(no, total, *, base="測試路1號", floors=5, below=0, year=2010, footprint=100, n=None, county="新竹市"):
    return {"county": county, "town": "東區", "base": base, "permit_no": no, "floors_above": floors,
            "floors_below": below, "year": year, "total_area": total, "bldg_area": footprint, "bldg_n": n}


def _areas(*rows):
    got = areas.permit_areas(pd.DataFrame(list(rows)))
    return {r.permit_no: r.total_area for r in got.itertuples()}


def test_taipei_total_area_sums_all_floors():
    el = ET.fromstring("<Data><建築概要><樓層>地下1樓,面積:200㎡,用途:停車空間</樓層><樓層>地上1樓,面積:1,118.5㎡,用途:住宅</樓層>"
                       "<樓層>突出物1樓,面積:18㎡,用途:機械室</樓層></建築概要></Data>")
    assert taipei_total_area(el) == 1336.5
    assert taipei_total_area(ET.fromstring("<Data/>")) is None


def test_permit_areas_drops_implausible_and_conflicting():
    got = _areas(_permit("A使1", 500), _permit("A使1", 500, base="測試路3號"),
                 _permit("A使2", 50000), _permit("A使3", 5),  # 差太多：誤植、只列局部
                 _permit("A使4", 450), _permit("A使4", 480),  # 照號重複、面積不同
                 _permit("A使5", 470, footprint=None))  # 沒有建築面積可比
    assert got == {"A使1": 500, "A使5": 470}


def test_change_of_use_permit_takes_original_area():
    old = _permit("府使1", 500, year=2010)
    assert _areas(old, _permit("府變使9", None, year=2020))["府變使9"] == 500
    assert _areas(old, _permit("府變使9", 80, year=2020))["府變使9"] == 500  # 變更的那一戶面積不當成整棟
    assert "府變使9" not in _areas(old, _permit("府變使9", 80, year=2020, floors=12))  # 樓層不同：不是同一棟
    assert "府變使9" not in _areas(old, _permit("府變使9", 80, year=2005))  # 原使照比它新：改建後的


@pytest.mark.parametrize(("n", "text"), [(1, "使用執照 X，含"), (3, "3 棟合計"), (None, "整張使照合計")])
def test_area_note_states_scope(n, text):
    assert text in areas.area_fields(1234.56, n, "X")["total_area_note"]
    assert areas.area_fields(None, n, "X") == {}


def _con():
    con = duckdb.connect()
    con.execute(db.SCHEMA)
    return con


def _trade(con, main, total, *, floors=12, aux=0, park_n=0, park=0, btype="住宅大樓(11層含以上有電梯)", base="甲路1號", kind="買賣"):
    con.execute("""INSERT INTO trades (county, town, base, total_floors, btype, kind, main_area, total_area, aux_area, park_n, park_area)
                   VALUES ('臺中市', '西區', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [base, floors, btype, kind, main, total, aux, park_n, park])


def test_door_ratio_excludes_parking_and_bad_rows():
    con = _con()
    _trade(con, 60, 130, aux=10, park_n=1, park=30)  # 1 − 70/100
    _trade(con, 60, 130, aux=10, park_n=1, park=0)  # 有車位、沒申報車位面積
    _trade(con, 60, 50)  # 主建物比總面積大
    _trade(con, 10, 100)  # 超過上限
    _trade(con, 60, 100, park_n=1, park=100)  # 扣掉車位後沒有面積
    _trade(con, 60, 100, btype="透天厝")
    _trade(con, 60, 100, kind="租賃")
    _trade(con, 90, 100, floors=4)  # 改建前的舊成交：分開存
    con.execute(areas.RATIO_SQL)
    rows = con.execute("SELECT floors, ratio, n FROM door_ratio ORDER BY 1").fetchall()
    assert [(f, round(r, 1), n) for f, r, n in rows] == [(4, 10.0, 1), (12, 30.0, 1)]


def test_building_ratio_weights_doors_of_same_height():
    con = _con()
    for _ in range(3):
        _trade(con, 70, 100)
    _trade(con, 50, 100, base="甲路3號")
    _trade(con, 99, 100, base="甲路5號", floors=4)
    con.execute(areas.RATIO_SQL)
    doors = [("臺中市", "西區", f"甲路{i}號") for i in (1, 3, 5)]
    assert areas.building_ratio(con, doors, 12) == {"public_ratio": 30.0, "public_ratio_n": 4}
    assert areas.building_ratio(con, doors, None) == areas.building_ratio(con, doors, 20) == {}


def test_lookup_fills_areas_only_for_the_resolved_door():
    con = _con()
    con.execute("""CREATE TABLE permits (county VARCHAR, town VARCHAR, base VARCHAR, floors_above SMALLINT, floors_below SMALLINT,
                   structure VARCHAR, year SMALLINT, permit_no VARCHAR, source VARCHAR, usage VARCHAR, usage_floors VARCHAR,
                   zoning VARCHAR, bldg_area DOUBLE, small BOOLEAN)""")
    for town in ("西區", "北區"):
        con.execute("INSERT INTO addresses (county, town, base, \"full\") VALUES ('臺中市', ?, '甲路1號', '甲路1號')", [town])
    con.execute("INSERT INTO permits VALUES ('臺中市', '西區', '甲路1號', 12, 1, NULL, 2010, 'X1', '測試', NULL, NULL, NULL, 100, false)")
    con.execute("CREATE TABLE permit_area AS SELECT '臺中市' AS county, 'X1' AS permit_no, 1300.0 AS total_area, 2::SMALLINT AS bldg_n")
    _trade(con, 70, 100)
    _trade(con, 90, 100, floors=4)  # 樓層和本棟不同
    _trade(con, 70, 100)
    con.execute(areas.RATIO_SQL)
    con.execute(derive.SQL)
    r = lookup(con, "臺中市西區甲路1號")
    assert (r["floors_above"], r["total_area"], r["public_ratio"], r["public_ratio_n"]) == (12, 1300, 30, 2)
    assert "2 棟合計" in r["total_area_note"]
    r = lookup(con, "臺中市甲路1號")  # 兩個區都有：不猜
    assert r["confidence"] == "待確認" and r["total_area"] is None and r["public_ratio"] is None


def test_missing_tables_are_ignored():
    con = duckdb.connect()
    assert areas.permit_total(con, "臺北市", "X") == {}
    assert areas.building_ratio(con, [("臺北市", "大安區", "甲路1號")], 5) == {}


def test_to_trades_areas_are_square_metres():
    df = pd.DataFrame([{"a": "臺北市大安區甲路1號", "t": "30", "m": "15", "s": "2", "b": "3"}])
    kw = {"county": "臺北市", "address": "a", "town": None, "floor": "x", "total": "x", "btype": "x", "structure": "x",
          "built": "x", "date": "x", "kind": None, "source": "測試", "total_area": "t", "main_area": "m",
          "aux_areas": ("s", "b")}
    r = to_trades(df, **kw).iloc[0]
    assert (r.total_area, r.main_area, r.aux_area) == (30, 15, 5)
    assert to_trades(df, **kw, wan=True).iloc[0].total_area == pytest.approx(30 * M2_PER_PING, abs=0.01)


def test_autodeploy_rebuilds_areas():
    assert autodeploy.rebuild_steps(["sitefloor/trades.py"]) == ["trades", "areas", "export"]
    assert autodeploy.rebuild_steps(["sitefloor/areas.py", "sitefloor/permits.py"]) == ["areas", "export"]
