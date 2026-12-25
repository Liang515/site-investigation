import duckdb

from sitefloor import audit, permit_split

FA = "共用 B2 7,537 m²（2,280 坪）；A棟 1F 5,612 m²（1,698 坪）；A棟 2–14F 每層 4,957 m²（1,499 坪）；A棟 屋突1F 872 m²（264 坪）；B棟 1F 754 m²（228 坪）"


def test_heights_per_building():
    assert permit_split.heights(FA) == {"A棟": (14, 5612), "B棟": (1, 754)}
    assert permit_split.heights("1–7F 每層 100 m²（30 坪）") == {"": (7, 100)}
    assert permit_split.heights(None) == {}


def test_match_needs_two_clues():
    blds = {"A棟": (14, 5612), "B棟": (1, 754)}
    assert permit_split.match(blds, "某園區 B棟", None, 800) == 1  # 名稱＋面積
    assert permit_split.match(blds, "某園區 B棟", 2, 3000) == 1  # 名稱＋OSM 樓層（差一層內）
    assert permit_split.match(blds, "某園區 B棟", None, 3000) is None  # 只有名稱
    assert permit_split.match(blds, "某園區 B棟", 14, 3000) == 14  # 名稱和 OSM 樓層矛盾：看樓層
    assert permit_split.match(blds, None, 1, 3000) == 1
    assert permit_split.match(blds, None, None, 800) is None  # 只有面積：不採用，稽核列線索
    assert permit_split.match(blds, None, 2, 800) == 1  # OSM 差一層、面積相近
    assert permit_split.guess(blds, 800) == [1]
    assert permit_split.match(blds, None, 6, 800) is None  # OSM 樓層哪一棟都對不上
    assert permit_split.match({"A棟": (14, 478), "B棟": (14, 496)}, None, 14, 480) is None  # 都一樣高，不用分


def test_apply_and_ambiguous():
    con = duckdb.connect()
    con.execute("""CREATE TABLE permits AS SELECT '臺北市' AS county, '甲區' AS town, base, 'X1' AS permit_no, 14::SMALLINT AS floors_above,
                   5827.0 AS bldg_area, '1–14F 商場' AS usage_floors, false AS small FROM (VALUES ('甲路1號'), ('甲路2號'), ('甲路3號')) t(base)""")
    con.execute("""CREATE TABLE door_osm AS SELECT '臺北市' AS county, '甲區' AS town, base, uid AS osm_uid
                   FROM (VALUES ('甲路1號', 'osm:a'), ('甲路2號', 'osm:b'), ('甲路3號', 'osm:c')) t(base, uid)""")
    info = {"osm:a": (None, None, 5600.0), "osm:b": (None, 1, 800.0), "osm:c": (None, None, 2500.0)}
    assert permit_split.apply(con, info) == 0  # 第一次建庫還沒有 permit_area
    con.execute("CREATE TABLE permit_area AS SELECT '臺北市' AS county, 'X1' AS permit_no, ? AS floor_areas", [FA])
    assert permit_split.apply(con, info) == 1 and permit_split.apply(con, info) == 0  # 重跑結果不變
    rows = con.execute("SELECT base, floors_above, usage_floors FROM permits ORDER BY 1").fetchall()
    assert rows == [("甲路1號", 14, "1–14F 商場"), ("甲路2號", 1, None), ("甲路3號", 14, "1–14F 商場")]
    assert list(permit_split.ambiguous(con, info)) == ["osm:c"]


def test_audit_lists_shared_permit_only_when_floors_come_from_it():
    import datetime as dt

    base = {"uid": "osm:c", "tier": 3, "floors": 14, "f_permit": 14, "f_trade": None}
    day = dt.date(2026, 12, 25)
    assert [c for c, _ in audit.check(base, day, None, "說明")] == ["permit_shared"]
    assert audit.check({**base, "f_trade": 14}, day, None, "說明") == []


def test_outvoted_needs_permit_and_osm_agree():
    assert permit_split.outvoted(17, 15, 15) and permit_split.outvoted(4, 14, 13)
    assert not permit_split.outvoted(16, 15, 15)  # 只差一層
    assert not permit_split.outvoted(17, 15, 12)  # 使照和 OSM 不一致
    assert not permit_split.outvoted(17, 15, None) and not permit_split.outvoted(float("nan"), 15, 15)


def test_lookup_takes_permit_when_osm_agrees():
    """查地址：使照與所在 OSM 建物一致、實價不同時採使照。"""
    from sitefloor import derive
    from sitefloor.db import SCHEMA
    from sitefloor.lookup import lookup

    con = duckdb.connect()
    con.execute(SCHEMA)
    con.execute("""INSERT INTO addresses (county, town, base, "full", lon, lat) VALUES ('臺中市', '西區', '甲路1號', '甲路1號', 120.6, 24.1)""")
    con.execute("""INSERT INTO trades (county, town, base, "full", floor, total_floors, built_year, kind, source)
                   VALUES ('臺中市', '西區', '甲路1號', '甲路1號', 3, 17, 2011, '買賣', '實價登錄')""")
    con.execute(derive.SQL)
    con.execute("""CREATE TABLE permits AS SELECT '臺中市' AS county, '西區' AS town, '甲路1號' AS base, 15::SMALLINT AS floors_above,
                   3::SMALLINT AS floors_below, 'RC' AS structure, 2010::SMALLINT AS year, 'X1' AS permit_no, '使照' AS source,
                   NULL::VARCHAR AS usage, NULL::VARCHAR AS usage_floors, NULL::VARCHAR AS zoning, 100.0 AS bldg_area, false AS small, NULL::VARCHAR[] AS lend, NULL::VARCHAR[] AS no_lend""")
    con.execute("CREATE TABLE door_osm AS SELECT '臺中市' AS county, '西區' AS town, '甲路1號' AS base, 'osm:1' AS osm_uid")
    con.execute("CREATE TABLE osm_buildings AS SELECT 'osm:1' AS uid, NULL::VARCHAR AS name, 'yes' AS building, 15 AS levels, 15 AS permit_floors")
    r = lookup(con, "臺中市西區甲路1號")
    assert r["floors_above"] == 15 and "採使照" in r["note"]
    con.execute("UPDATE osm_buildings SET levels = 17")
    assert lookup(con, "臺中市西區甲路1號")["floors_above"] == 17
    # 使照登記在同一棟的其他門牌：一樣和 OSM 比對
    con.execute("UPDATE osm_buildings SET levels = 14, permit_floors = 14")
    con.execute("UPDATE permits SET base = '甲路3號'")
    r = lookup(con, "臺中市西區甲路1號")
    assert r["floors_above"] == 14 and r["source"] == "使用執照"
    con.execute("UPDATE permits SET base = '甲路1號'")
    # 沒有實價、使照只是 1 層的小增建：用 OSM 樓層
    con.execute("UPDATE osm_buildings SET levels = 10")
    con.execute("UPDATE permits SET floors_above = 1")
    con.execute("DELETE FROM trades")
    con.execute(derive.SQL)
    r = lookup(con, "臺中市西區甲路1號")
    assert r["floors_above"] == 10 and "小增建" in r["note"]
    # 學校：1 層使照、OSM 3 層、門牌點又落在同一張 1 層建照的外框內，仍採 OSM
    con.execute("UPDATE osm_buildings SET levels = 3, building = 'school', permit_floors = NULL")
    con.execute("INSERT INTO buildings (uid, floors_above, source) VALUES ('tp:1', 1, '臺北市建照套繪圖')")
    con.execute("UPDATE addresses SET bldg_uid = 'tp:1', match = 'within'")
    assert lookup(con, "臺中市西區甲路1號")["floors_above"] == 3


def test_campus_permit():
    assert permit_split.campus(None, "school", 100, 900) and permit_split.campus("警衛室", "public", 30, None)
    assert permit_split.campus("捷運某站2號出口", "transportation", 30, None)
    assert not permit_split.campus("信義樓", "school", 1000, 2000)
    assert not permit_split.campus(None, "apartments", 100, 5000)  # 社區各棟通常一樣高


def test_minor_permit():
    assert permit_split.minor(1, 3, "school") and not permit_split.minor(1, 3, "yes")
    assert permit_split.minor(1, 10) and permit_split.minor(2, 6)
    assert not permit_split.minor(2, 5) and not permit_split.minor(3, 14) and not permit_split.minor(1, None)


def test_outline_info_converts_missing_values():
    import geopandas as gpd
    import pandas as pd
    import shapely

    from sitefloor.osm import outline_info

    b = gpd.GeoDataFrame({"uid": ["osm:1", "osm:2"], "name": [None, "B棟"], "levels": pd.array([pd.NA, 3], dtype="Int16")},
                         geometry=[shapely.box(121.5, 25, 121.501, 25.001)] * 2, crs=4326)
    info = outline_info(b)
    assert info["osm:1"][:2] == (None, None) and info["osm:2"][:2] == ("B棟", 3)
    assert permit_split.match({"A棟": (14, 500), "B棟": (3, 80)}, *info["osm:1"]) is None


def test_borrowed_permit():
    """之號借主號的使照，和所在 OSM 建物差兩層以上：是同地址的別棟，改用 OSM。"""
    assert permit_split.borrowed(3, 11, own=False) and permit_split.borrowed(11, 2, own=False)
    assert not permit_split.borrowed(3, 11, own=True)
    assert not permit_split.borrowed(3, 4, own=False) and not permit_split.borrowed(3, None, own=False)


def test_sub_number_borrows_main_permit_only_when_near():
    """臺北的之號：和主號同一個外框才借使照；新北：太遠又不同外框的不借；全國建管的使照一律不借。查地址、建物卡片、用途同一規則。"""
    from sitefloor import derive
    from sitefloor.db import SCHEMA
    from sitefloor.lookup import building_attrs, building_risk, lookup

    con = duckdb.connect()
    con.execute(SCHEMA)
    con.execute("""INSERT INTO addresses (county, town, base, "full", lon, lat, bldg_uid, match)
        SELECT county, CASE county WHEN '臺北市' THEN '信義區' WHEN '新北市' THEN '板橋區' ELSE '中正區' END, base, base, lon, lat, uid, match FROM (VALUES
            ('臺北市', '甲路1號', 121.5, 25.0, 'tp:1', 'within'),
            ('臺北市', '甲路1之1號', 121.5001, 25.0, 'tp:1', 'within'),   -- 同一個建物圖外框
            ('臺北市', '甲路1之2號', 121.5002, 25.0, NULL, 'none'),       -- 同一個 OSM 外框
            ('臺北市', '甲路1之3號', 121.5, 25.0, NULL, 'none'),          -- 座標相同
            ('臺北市', '甲路1之4號', 121.5003, 25.0, 'tp:1', 'nearest'),  -- 只是靠近，不在外框內
            ('臺北市', '甲路1之5號', 121.51, 25.0, NULL, 'none'),
            ('新北市', '甲路1號', 121.4, 25.0, NULL, 'none'), ('新北市', '甲路1之5號', 121.41, 25.0, NULL, 'none'),
            ('新北市', '甲路1之1號', 121.4003, 25.0, NULL, 'none'),       -- 約 30 公尺
            ('新北市', '甲路1之2號', 121.401, 25.0, NULL, 'none'),        -- 約 100 公尺，但同一個 OSM 外框
            ('基隆市', '甲路1號', 121.7, 25.1, NULL, 'none'), ('基隆市', '甲路1之1號', 121.7, 25.1, NULL, 'none')
        ) t(county, base, lon, lat, uid, match)""")
    con.execute(derive.SQL)
    con.execute("CREATE TABLE door_osm AS SELECT '臺北市' AS county, '信義區' AS town, unnest(['甲路1號', '甲路1之2號']) AS base, 'osm:1' AS osm_uid")
    con.execute("INSERT INTO door_osm SELECT '新北市', '板橋區', unnest(['甲路1號', '甲路1之2號']), 'osm:2'")
    con.execute("""CREATE TABLE permits AS SELECT county, CASE county WHEN '臺北市' THEN '信義區' WHEN '新北市' THEN '板橋區' ELSE '中正區' END AS town, '甲路1號' AS base, 5::SMALLINT AS floors_above, 1::SMALLINT AS floors_below,
        'RC' AS structure, 2020::SMALLINT AS year, 'X1' AS permit_no, source, '醫院' AS usage, NULL::VARCHAR AS usage_floors, NULL::VARCHAR AS zoning,
        100.0 AS bldg_area, false AS small, NULL::VARCHAR[] AS lend, NULL::VARCHAR[] AS no_lend
        FROM (VALUES ('臺北市', '臺北市使用執照'), ('新北市', '新北市建築執照存查'), ('基隆市', ?)) t(county, source)""", [permit_split.API_SOURCE])
    assert permit_split.mark_lend(con) == (3, 1) and permit_split.mark_lend(con) == (3, 1)  # 重跑結果不變
    want = {"臺北市信義區甲路1號": 5, "臺北市信義區甲路1之1號": 5, "臺北市信義區甲路1之2號": 5, "臺北市信義區甲路1之3號": 5,
            "臺北市信義區甲路1之4號": None, "臺北市信義區甲路1之5號": None, "新北市板橋區甲路1之5號": None,
            "新北市板橋區甲路1之1號": 5, "新北市板橋區甲路1之2號": 5, "新北市板橋區甲路1之9號": 5,  # 1之9號沒有座標：量不出距離，照借
           
            "基隆市中正區甲路1號": 5, "基隆市中正區甲路1之1號": None}
    for addr, floors in want.items():
        r = lookup(con, addr)
        door = [(addr[:3], addr[3:6], addr[6:], 121.5)]
        assert (r["floors_above"], r["usage"], r["year"]) == ((5, "醫院", 2020) if floors else (None, None, None)), addr
        assert building_attrs(con, door).get("year") == r["year"], addr
        assert building_risk(con, door).get("usage") == r["usage"], addr
