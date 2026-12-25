import xml.etree.ElementTree as ET

import duckdb
import pandas as pd
import pytest

from sitefloor import areas, autodeploy, db, derive
from sitefloor.lookup import lookup
from sitefloor.permits import taipei_floor_areas, taipei_total_area
from sitefloor.trades import M2_PER_PING, to_trades


def _permit(no, total, *, base="測試路1號", floors=5, below=0, year=2010, footprint=100, n=None, county="新竹市", floor_areas=None):
    return {"county": county, "town": "東區", "base": base, "permit_no": no, "floors_above": floors,
            "floors_below": below, "year": year, "total_area": total, "bldg_area": footprint, "bldg_n": n, "floor_areas": floor_areas}


def _areas(*rows):
    got = areas.permit_areas(pd.DataFrame(list(rows)))
    return {r.permit_no: r.total_area for r in got.itertuples()}


def test_taipei_total_area_sums_all_floors():
    el = ET.fromstring("<Data><建築概要><樓層>地下1樓,面積:200㎡,用途:停車空間</樓層><樓層>地上1樓,面積:1,118.5㎡,用途:住宅</樓層>"
                       "<樓層>突出物1樓,面積:18㎡,用途:機械室</樓層></建築概要></Data>")
    assert taipei_total_area(el) == 1336.5
    assert taipei_total_area(ET.fromstring("<Data/>")) is None


def _floors(*rows):
    return taipei_floor_areas(ET.fromstring("<Data><建築概要>" + "".join(f"<樓層>{r},用途:住宅</樓層>" for r in rows) + "</建築概要></Data>"))


def test_taipei_floor_areas_merges_equal_floors():
    got = _floors("地上3樓,面積:121㎡", "地下1樓,面積:1,210㎡", "地上2樓,面積:121㎡", "騎樓,面積:12.1㎡", "地上1樓,面積:100㎡",
                  "地上1樓,面積:21㎡", "地上5樓,面積:121㎡", "地上5樓夾層,面積:24.2㎡", "突出物1樓,面積:0㎡")
    assert got == ("B1 1,210 m²（366 坪）；騎樓 12 m²（4 坪）；1–3F 每層 121 m²（37 坪）；5F 121 m²（37 坪）；"
                   "地上5樓夾層 24 m²（7 坪）")
    assert taipei_floor_areas(ET.fromstring("<Data/>")) is None


def test_taipei_floor_areas_labels_buildings():
    got = _floors("****-地下1樓,面積:121㎡", "A-地上1樓,面積:121㎡", "A,B-突出物1樓,面積:121㎡", "甲棟-地上1樓,面積:121㎡")
    assert [x.rsplit(" 121", 1)[0] for x in got.split("；")] == ["共用 B1", "A棟 1F", "A,B 屋突1F", "甲棟 1F"]


def test_permit_areas_drops_tiny_area_without_footprint():
    assert _areas(_permit("A使1", 0.39, footprint=None, floors=4), _permit("A使2", 49, footprint=None),
                  _permit("A使3", 50, footprint=None)) == {"A使3": 50}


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


def test_building_ratio_falls_back_to_main_door_once():
    con = _con()
    for _ in range(2):
        _trade(con, 70, 100)
    _trade(con, 60, 100, base="甲路1號之3")  # 不是「之N號」寫法：不相干
    _trade(con, 50, 100, base="甲路1之2號")
    con.execute(areas.RATIO_SQL)
    doors = [("臺中市", "西區", f"甲路1之{i}號") for i in (1, 2, 3)]
    assert areas.building_ratio(con, doors[:1], 12) == {"public_ratio": 30.0, "public_ratio_n": 2}
    assert areas.building_ratio(con, doors, 12) == {"public_ratio": 30.0, "public_ratio_n": 3}  # 主號 2 筆只算一次
    assert areas.building_ratio(con, doors[:1], 4) == {}


@pytest.mark.parametrize(("p_floors", "p_year", "shown"), [(1, 2002, False), (46, 2019, True), (14, 2002, True)])
def test_lookup_skips_area_of_permit_before_rebuild(p_floors, p_year, shown):
    con = _con()
    con.execute("""CREATE TABLE permits AS SELECT '臺中市' AS county, '西區' AS town, '甲路1號' AS base, ?::SMALLINT AS floors_above,
                   1::SMALLINT AS floors_below, NULL::VARCHAR AS structure, ?::SMALLINT AS year, 'X1' AS permit_no, '測試' AS source,
                   NULL::VARCHAR AS usage, NULL::VARCHAR AS usage_floors, NULL::VARCHAR AS zoning, 100.0 AS bldg_area,
                   false AS small, NULL::VARCHAR[] AS lend, NULL::VARCHAR[] AS no_lend""", [p_floors, p_year])
    con.execute("""CREATE TABLE permit_area AS SELECT '臺中市' AS county, 'X1' AS permit_no, 1300.0 AS total_area,
                   1::SMALLINT AS bldg_n, '1F 100 m²' AS floor_areas""")
    _trade(con, 70, 100, floors=14)
    con.execute("UPDATE trades SET built_year = 2019")
    con.execute(derive.SQL)
    r = lookup(con, "臺中市西區甲路1號")
    assert r["floors_above"] == 14
    assert (r["total_area"], r["floor_areas"]) == ((1300, "1F 100 m²") if shown else (None, None))


@pytest.mark.parametrize(("btype", "filled"), [("住宅大樓", True), ("透天厝", False)])
def test_fill_from_building_adds_missing_ratio(monkeypatch, btype, filled):
    from app import server

    monkeypatch.setattr(server, "_building_doors", lambda *a, **k: ([("臺中市", "西區", "甲路1號"), ("臺中市", "西區", "甲路3號")], None))
    monkeypatch.setattr(server, "_cur", lambda: None)
    monkeypatch.setattr(server, "building_attrs", lambda *a, **k: {"public_ratio": 30.0, "public_ratio_n": 4})
    r = {"county": "臺中市", "year": 2019, "zoning": "住宅區", "usage": "住家用", "floors_above": 14, "btype": btype}
    server._fill_from_building(r, "osm:1")
    assert r.get("public_ratio") == (30.0 if filled else None)


def test_lookup_fills_areas_only_for_the_resolved_door():
    con = _con()
    con.execute("""CREATE TABLE permits (county VARCHAR, town VARCHAR, base VARCHAR, floors_above SMALLINT, floors_below SMALLINT,
                   structure VARCHAR, year SMALLINT, permit_no VARCHAR, source VARCHAR, usage VARCHAR, usage_floors VARCHAR,
                   zoning VARCHAR, bldg_area DOUBLE, small BOOLEAN, lend VARCHAR[], no_lend VARCHAR[])""")
    for town in ("西區", "北區"):
        con.execute("INSERT INTO addresses (county, town, base, \"full\") VALUES ('臺中市', ?, '甲路1號', '甲路1號')", [town])
    con.execute("INSERT INTO permits VALUES ('臺中市', '西區', '甲路1號', 12, 1, NULL, 2010, 'X1', '測試', NULL, NULL, NULL, 100, false, NULL, NULL)")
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
    assert autodeploy.rebuild_steps(["sitefloor/areas.py"]) == ["areas", "export"]


@pytest.mark.parametrize(("p_year", "stale"), [(2002, True), (2016, False)])
def test_permit_before_rebuild_is_ignored(p_year, stale):
    """改建前的舊使照：用途、地下樓層、構造不套到新大樓；查地址和點建物一致。樓層不同但年份相近的（同照較矮棟）照用。"""
    from sitefloor.lookup import building_attrs, building_risk

    con = _con()
    con.execute("INSERT INTO addresses (county, town, base, \"full\") VALUES ('臺中市', '西區', '甲路1號', '甲路1號')")
    con.execute("""CREATE TABLE permits AS SELECT '臺中市' AS county, '西區' AS town, '甲路1號' AS base, 7::SMALLINT AS floors_above,
                   1::SMALLINT AS floors_below, '磚造' AS structure, ?::SMALLINT AS year, 'X1' AS permit_no, '測試' AS source,
                   '旅館' AS usage, '1–7F 旅館' AS usage_floors, '商業區' AS zoning, 100.0 AS bldg_area, false AS small, NULL::VARCHAR[] AS lend, NULL::VARCHAR[] AS no_lend""", [p_year])
    _trade(con, 70, 100, floors=14)
    con.execute("UPDATE trades SET built_year = 2019")
    con.execute(derive.SQL)
    keys = ("floors_below", "structure", "usage", "usage_floors")
    want = (None,) * 4 if stale else (1, "磚造", "旅館", "1–7F 旅館")
    r = lookup(con, "臺中市西區甲路1號")
    assert tuple(r[k] for k in keys) == want
    assert r["zoning"] == "商業區"  # 分區屬於土地：沒有別的資料時保留
    doors = [("臺中市", "西區", "甲路1號", 120.6)]
    b = building_attrs(con, doors, floors=14) | building_risk(con, doors, 14, 2019)
    assert tuple(b.get(k) for k in keys) == want


def test_taller_sibling_permit_floor_usage_is_dropped():
    """同一張使照的矮棟：高棟的逐層用途不套用，主要用途仍保留；查地址和點建物一致。"""
    from sitefloor.lookup import building_risk

    con = _con()
    con.execute("INSERT INTO addresses (county, town, base, \"full\") VALUES ('臺中市', '西區', '甲路1號', '甲路1號')")
    con.execute("""CREATE TABLE permits AS SELECT '臺中市' AS county, '西區' AS town, '甲路1號' AS base, 14::SMALLINT AS floors_above,
                   5::SMALLINT AS floors_below, '鋼骨／鋼構' AS structure, 2019::SMALLINT AS year, 'X1' AS permit_no,
                   '測試' AS source, '零售商場' AS usage, '1–14F 零售商場' AS usage_floors, '商業區' AS zoning,
                   100.0 AS bldg_area, false AS small, NULL::VARCHAR[] AS lend, NULL::VARCHAR[] AS no_lend""")
    _trade(con, 70, 100, floors=1)
    con.execute("UPDATE trades SET built_year = 2019")
    con.execute(derive.SQL)
    r = lookup(con, "臺中市西區甲路1號")
    assert (r["floors_above"], r["usage"], r["usage_floors"]) == (1, "零售商場", None)
    doors = [("臺中市", "西區", "甲路1號", 120.6)]
    b = building_risk(con, doors, 1, 2019)
    assert (b["usage"], b["usage_floors"]) == ("零售商場", None)
    assert building_risk(con, doors, 13, 2019)["usage_floors"] == "1–14F 零售商場"


def test_merge_attrs_keeps_own_permit_floor_areas():
    from app.server import _merge_attrs

    out = {"total_area": 1300, "total_area_note": "A", "floor_areas": "1F 100 m²"}
    _merge_attrs(out, {"total_area": 50, "total_area_note": "B", "floor_areas": "1F 5 m²"}, keep_permit=True)
    assert out == {"total_area": 1300, "total_area_note": "A", "floor_areas": "1F 100 m²"}
