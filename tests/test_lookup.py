from sitefloor.lookup import _is_factory


def test_is_factory():
    assert _is_factory("工廠")
    assert _is_factory(None, "倉庫")
    assert not _is_factory("廠辦")  # 分層出售的工業大樓，推估準確率與一般建物相當
    assert not _is_factory(None, float("nan"), "住宅大樓(11層含以上有電梯)")


def test_extrude_height():
    from sitefloor.render import extrude_height

    assert extrude_height(85, 50) == 85 * 3.2  # OSM 高度標錯（85 層只標 50 m）
    assert extrude_height(31, 134) == 31 * 3.2  # 有樓層就用樓層，不同來源才能比高低
    assert extrude_height(None, 40) == 40  # 不知道樓層才用 OSM 高度
    assert extrude_height(5, None) == 16.0


class _Row:
    """_resolve 的輸入列：沒給的欄位都是缺值。"""

    def __init__(self, **kw):
        self.__dict__.update(kw)

    def __getattr__(self, name):
        return float("nan")


def test_resolve_neighbors_without_address_point():
    from sitefloor.lookup import _resolve

    # 門牌點位資料沒有此門牌、自己也沒有實價：同巷鄰居一致時照樣推估，並提醒確認門牌存在
    r = _Row(county_q="宜蘭縣", town_q="羅東鎮", base="中正路10號", nb_floors=4.0, nb_n=3, nb_factory=False)
    got = _resolve(r, {"宜蘭縣"})
    assert got["floors_above"] == 4 and got["confidence"] == "中"
    assert "門牌點位資料沒有此門牌" in got["note"]
    assert "可能低估" in got["note"]  # 鄰居類推估都提醒新建物可能低估
    # 沒寫鄉鎮市區：鄰居可能來自不同區，不推估
    r = _Row(county_q="宜蘭縣", town_q="", base="中正路10號", nb_floors=4.0, nb_n=3, nb_factory=False)
    assert _resolve(r, {"宜蘭縣"})["confidence"] == "無"
    # 也沒有鄰居：查無此門牌
    assert _resolve(_Row(county_q="宜蘭縣", town_q="羅東鎮", base="中正路10號"), {"宜蘭縣"})["note"] == "查無此門牌"


def test_resolve_nearby_trades():
    from sitefloor.lookup import _resolve

    base = {"county_q": "屏東縣", "town_q": "潮州鎮", "base": "中山路1號", "lvl": 2, "n_town": 1,
            "county": "屏東縣", "town": "潮州鎮"}
    # 附近實價全部一致：中
    got = _resolve(_Row(**base, ar_floors=3.0, ar_k=5, ar_n=5), {"屏東縣"})
    assert (got["floors_above"], got["confidence"]) == (3, "中")
    assert "都是 3 層" in got["note"] and "可能低估" in got["note"]
    # 七成以上：低
    got = _resolve(_Row(**base, ar_floors=2.0, ar_k=5, ar_n=7), {"屏東縣"})
    assert (got["floors_above"], got["confidence"]) == (2, "低")
    # 不到七成：不推估
    assert _resolve(_Row(**base, ar_floors=2.0, ar_k=4, ar_n=7), {"屏東縣"})["confidence"] == "無"
    # 其他來源優先（建物圖）
    got = _resolve(_Row(**base, b_floors=4.0, b_source="臺中市建物圖114", ar_floors=2.0, ar_k=5, ar_n=5), {"屏東縣"})
    assert got["floors_above"] == 4


def test_near_sql():
    import duckdb
    import pandas as pd

    from sitefloor.derive import NEAR_GRID
    from sitefloor.lookup import _NEAR_SQL

    con = duckdb.connect()
    lat, lon = 22.55, 120.54
    m = 1 / 111320  # 約 1 公尺（緯度）
    pts = [(lat + 10 * m, lon, 3), (lat + 20 * m, lon, 3), (lat - 30 * m, lon, 3), (lat + 50 * m, lon, 2),
           (lat + 150 * m, lon, 9)]  # 超過 100 m 的不算
    con.execute("CREATE TABLE trade_pts (county VARCHAR, gy INTEGER, gx INTEGER, lon DOUBLE, lat DOUBLE, floors SMALLINT)")
    for y, x, f in pts:
        con.execute("INSERT INTO trade_pts VALUES ('屏東縣', floor(?/?), floor(?/?), ?, ?, ?)",
                    [y, NEAR_GRID, x, NEAR_GRID, x, y, f])
    con.register("qp", pd.DataFrame({"idx": [0, 1], "county": ["屏東縣", "臺東縣"], "lon": [lon, lon], "lat": [lat, lat]}))
    got = con.execute(_NEAR_SQL).fetchall()
    assert got == [(0, 3, 3, 4)]  # 100 m 內 4 個，3 個是 3 層；別的縣市不算


def test_resolve_same_road():
    from sitefloor.lookup import _resolve

    # 門牌點位資料沒有、同巷也推不出來：同路一致時給「低」，並提醒確認門牌存在
    r = _Row(county_q="宜蘭縣", town_q="羅東鎮", base="中正路50號", rd_floors=3.0, rd_n=5)
    got = _resolve(r, {"宜蘭縣"})
    assert (got["floors_above"], got["confidence"], got["source"]) == (3, "低", "推估：同路門牌")
    assert "可能低估" in got["note"]
    assert "門牌點位資料沒有此門牌" in got["note"]
    # 同巷優先
    r = _Row(county_q="宜蘭縣", town_q="羅東鎮", base="中正路50號", rd_floors=3.0, rd_n=5, nb_floors=4.0, nb_n=2,
             nb_factory=False)
    assert _resolve(r, {"宜蘭縣"})["floors_above"] == 4


def test_road_sql():
    import duckdb
    import pandas as pd

    from sitefloor.lookup import _ROAD_SQL

    con = duckdb.connect()
    con.execute("CREATE TABLE trade_doors (county VARCHAR, town VARCHAR, base VARCHAR, floors SMALLINT, prefix VARCHAR, num INTEGER)")
    rows = [("中正路", n, 3) for n in (2, 9, 30, 41)] + [("中正路", 200, 9), ("中山路", 11, 7)]
    for prefix, n, f in rows:
        con.execute("INSERT INTO trade_doors VALUES ('宜蘭縣', '羅東鎮', ?, ?, ?, ?)", [f"{prefix}{n}號", f, prefix, n])
    q = pd.DataFrame({"idx": [0, 1, 2], "county": ["宜蘭縣"] * 3, "town": ["羅東鎮", "羅東鎮", ""],
                      "base": ["中正路10號", "中山路10號", "中正路10號"]})
    con.register("q", q)
    # 中正路：±40 號內 4 個都是 3 層（200 號太遠）；中山路只有 1 個；沒寫鄉鎮市區不推估
    assert con.execute(_ROAD_SQL).fetchall() == [(0, 3, 4)]


def test_trade_records():
    import datetime as dt

    import duckdb
    import pandas as pd

    from sitefloor.db import SCHEMA
    from sitefloor.lookup import trade_records

    con = duckdb.connect()
    con.execute(SCHEMA)
    rows = [("大安區", dt.date(2025, 3, 1), 5, "買賣", 12_000_000, "實價登錄"),
            ("大安區", dt.date(2025, 3, 1), 5, "買賣", 12_000_000, "臺北市實價週報"),  # 同一筆，只留實價登錄
            (None, dt.date(2026, 1, 2), 3, "買賣", 9_000_000, "實價登錄"),  # 缺鄉鎮仍比對
            ("大安區", dt.date(2026, 2, 1), 4, "租賃", 30_000, "實價登錄"),  # 租賃不列
            ("中正區", dt.date(2026, 2, 1), 4, "買賣", 1, "實價登錄")]  # 別區同門牌
    for town, d, f, kind, price, src in rows:
        con.execute("""INSERT INTO trades (county, town, base, floor, trade_date, kind, total_price, source)
                       VALUES ('臺北市', ?, '信義路三段1號', ?, ?, ?, ?, ?)""", [town, f, d, kind, price, src])
    one = pd.DataFrame({"county": ["臺北市"], "town": ["大安區"], "base": ["信義路三段1號"]})
    got = trade_records(con, one)
    assert [(r["trade_date"], r["floor"], r["source"]) for r in got] == [
        ("2026-01-02", 3, "實價登錄"), ("2025-03-01", 5, "實價登錄")]
    # 一棟多個門牌：合在一起新到舊；沒有門牌時回空
    con.execute("""INSERT INTO trades (county, town, base, floor, trade_date, kind, total_price, source)
                   VALUES ('臺北市', '大安區', '信義路三段1之1號', 2, '2025-06-01', '買賣', 8000000, '實價登錄')""")
    two = pd.concat([one, one.assign(base="信義路三段1之1號")])
    assert [r["base"] for r in trade_records(con, two)] == ["信義路三段1號", "信義路三段1之1號", "信義路三段1號"]
    assert trade_records(con, one.iloc[:0]) == []
    # 沒寫鄉鎮市區：同縣市不同區都有這個門牌時分不出是哪一區，不列；只有一區（或缺鄉鎮）時照列
    assert trade_records(con, one.assign(town="")) == []
    assert [r["base"] for r in trade_records(con, one.assign(town="", base="信義路三段1之1號"))] == ["信義路三段1之1號"]
    # 價格圖用：建物型態分組、特殊交易標記（和區域統計同一套規則）
    con.execute("""INSERT INTO trades (county, town, base, floor, trade_date, kind, total_price, source, btype, note)
                   VALUES ('臺北市', '大安區', '信義路三段1號', 7, '2026-03-01', '買賣', 5000000, '實價登錄',
                           '華廈(10層含以下有電梯)', '親友、員工或其他特殊關係間之交易。')""")
    top = trade_records(con, one)[0]
    assert (top["grp"], top["special"]) == ("華廈", True)
    assert trade_records(con, one)[1]["special"] is False
    # 含車位但車位總價 0：標記車位價格未拆分；有拆開或沒有車位的不標
    con.execute("""INSERT INTO trades (county, town, base, floor, trade_date, kind, total_price, source, park_n, park_price)
                   VALUES ('臺北市', '大安區', '信義路三段1號', 8, '2026-04-01', '買賣', 20000000, '實價登錄', 1, 0),
                          ('臺北市', '大安區', '信義路三段1號', 9, '2026-05-01', '買賣', 22000000, '實價登錄', 1, 2000000)""")
    got = trade_records(con, one)
    assert [r["park_unsplit"] for r in got[:4]] == [False, True, False, False]
    # 一次買賣多筆建物：帶出建物筆數；舊部署檔沒有這個欄位時留空，其他照列
    con.execute("UPDATE trades SET bldg_n = 12, total_area = 2400 WHERE floor = 9")
    assert (trade_records(con, one)[0]["bldg_n"], trade_records(con, one)[1]["bldg_n"]) == (12, None)
    con.execute("ALTER TABLE trades DROP COLUMN bldg_n")
    old = trade_records(con, one)[0]
    assert (old["bldg_n"], old["total_area"]) == (None, 2400)
    # 舊部署檔沒有車位個數欄位：照列，不標
    con.execute("ALTER TABLE trades DROP COLUMN park_n")
    assert [r["park_unsplit"] for r in trade_records(con, one)[:2]] == [False, False]


def test_landmark_floors_override_estimates(monkeypatch):
    """門牌在有手工模型的地標裡：推估樓層不套用（有地標樓層表就用表上的）；有實際資料或一般建物照舊。"""
    import pandas as pd

    from sitefloor import lookup

    monkeypatch.setitem(lookup.MODELS, "osm:a", None)
    monkeypatch.setitem(lookup.MODELS, "osm:b", None)
    monkeypatch.setitem(lookup.MODEL_FLOORS, "osm:b", 47)
    df = pd.DataFrame({
        "osm_uid": ["osm:a", "osm:b", "osm:a", "osm:plain"],
        "floors_above": [12, 12, 10, 12],
        "source": ["推估：附近 100 公尺實價", "推估：同巷鄰近門牌", "實價登錄", "推估：附近 100 公尺實價"],
        "confidence": ["中", "中", "高", "中"], "note": ["", "", "", ""]}, dtype=object)
    lookup._landmark_floors(df)
    assert df.floors_above.tolist() == [None, 47, 10, 12]
    assert df.source.tolist()[:2] == [None, "地標資料"] and df.confidence.tolist() == ["無", "中", "高", "中"]


def test_osm_btype_parsing():
    from sitefloor.lookup import osm_btype

    assert osm_btype("office") == "辦公大樓"
    assert osm_btype(" University ") == "學校"
    assert osm_btype("yes;office") == "辦公大樓"
    assert osm_btype("hotel;yes") == "旅館／飯店"
    assert osm_btype("yes") is None
    assert osm_btype("roof;yes") is None
    assert osm_btype(None) is None
    assert osm_btype(float("nan")) is None


def test_resolve_btype_fallback_priority():
    from sitefloor.lookup import _resolve

    base = {"county_q": "臺北市", "town_q": "中山區", "base": "測試路100號", "lvl": 2, "n_town": 1,
            "county": "臺北市", "town": "中山區", "mrank": 0}
    # 1. 無實價、建照無型態、OSM 為泛稱 yes → None
    got = _resolve(_Row(**base, p_floors=20, p_source="臺北市使用執照", p_no="110使字第0001號", p_exact=True,
                        o_btype="yes"), {"臺北市"})
    assert got["btype"] is None and got["btype_source"] is None
    # 2. 同棟實價一致且樓層吻合 → 採同棟實價
    got = _resolve(_Row(**base, s_floors=12, s_n=3, s_spread=0, s_btype="住宅大樓(11層含以上有電梯)",
                        o_btype="apartments"), {"臺北市"})
    assert (got["btype"], got["btype_source"]) == ("住宅大樓(11層含以上有電梯)", "同棟實價")
    # 3. 人工校正為 20 層，但同棟表殘留舊 3 層透天 → 樓層不符不套舊型態，退回 OSM
    got = _resolve(_Row(**base, c_floors=20, c_source="實勘",
                        s_floors=3, s_n=2, s_spread=0, s_btype="透天厝", o_btype="office"), {"臺北市"})
    assert (got["btype"], got["btype_source"]) == ("辦公大樓", "OSM")
    # 4. 同棟型態若是店面／套房／其他，或同棟樓層不一致 → 略過，退回 OSM
    got = _resolve(_Row(**base, s_floors=12, s_n=2, s_spread=0, s_btype="店面(店鋪)", o_btype="commercial"), {"臺北市"})
    assert (got["btype"], got["btype_source"]) == ("商業／商場", "OSM")
    got = _resolve(_Row(**base, s_floors=12, s_n=2, s_spread=4, s_btype="住宅大樓(11層含以上有電梯)", o_btype="office"), {"臺北市"})
    assert (got["btype"], got["btype_source"]) == ("辦公大樓", "OSM")
    # 5. OSM 同棟（same_osm）備援
    got = _resolve(_Row(**base, so_floors=15, so_n=4, so_spread=0, so_btype="辦公商業大樓", o_btype="yes"), {"臺北市"})
    assert (got["btype"], got["btype_source"]) == ("辦公商業大樓", "同棟實價")
    # 6. 本門牌實價只有「其他」時，優先取同棟或 OSM 具體型態；都沒有才保留「其他」
    got = _resolve(_Row(**base, tlvl=2, t_floors=12, t_nfloors=1, t_source="實價登錄", t_btype="其他",
                        o_btype="office"), {"臺北市"})
    assert (got["btype"], got["btype_source"]) == ("辦公大樓", "OSM")
    got = _resolve(_Row(**base, tlvl=2, t_floors=12, t_nfloors=1, t_source="實價登錄", t_btype="其他",
                        o_btype="yes"), {"臺北市"})
    assert (got["btype"], got["btype_source"]) == ("其他", "實價登錄")


def test_btype_mode_sql():
    import duckdb

    from sitefloor.derive import btype_mode_sql

    con = duckdb.connect()
    con.execute("CREATE TABLE t (g INT, btype VARCHAR)")
    con.execute("""INSERT INTO t VALUES
        (1, '店面(店鋪)'), (1, '店面(店鋪)'), (1, '住宅大樓(11層含以上有電梯)'),
        (2, '其他'), (2, '其他'), (2, '店面(店鋪)'),
        (3, '其他'), (3, '其他')""")
    got = dict(con.execute(f"SELECT g, {btype_mode_sql()} FROM t GROUP BY g").fetchall())
    assert got == {1: "住宅大樓(11層含以上有電梯)", 2: "店面(店鋪)", 3: "其他"}


def test_lookup_not_found_no_crash():
    """查無此門牌時 lookup_many 不應因缺 source／floors_above／btype 欄位而拋 AttributeError。"""
    import duckdb

    from sitefloor.db import SCHEMA
    from sitefloor.derive import SQL as DERIVE_SQL
    from sitefloor.lookup import lookup

    con = duckdb.connect()
    con.execute(SCHEMA)
    con.execute(DERIVE_SQL)
    got = lookup(con, "臺北市中正區不存在路999號", covered={"臺北市"})
    assert got["confidence"] == "無" and got["note"] == "查無此門牌"
    assert got["btype"] is None and got["btype_source"] is None


def test_resolve_rebuilt_permit_supersedes_old_trades():
    """原址改建：非變更使照竣工年明顯晚於舊實價且樓層增加時，採新使照（樓層／構造／年份），不套舊屋型態。"""
    from sitefloor.lookup import _resolve

    base = {"county_q": "臺北市", "town_q": "某區", "base": "某路100號", "lvl": 2, "n_town": 1,
            "county": "臺北市", "town": "某區", "mrank": 0,
            "tlvl": 2, "t_floors": 6, "t_nfloors": 1, "t_year": 1973, "t_structure": "RC 鋼筋混凝土",
            "t_btype": "華廈(10層含以下有電梯)", "t_source": "實價登錄"}
    got = _resolve(_Row(**base, p_floors=31, p_below=7, p_year=2026, p_structure="SRC 鋼骨鋼筋混凝土",
                        p_no="115使字第0001號", p_source="臺北市使用執照", p_exact=True), {"臺北市"})
    assert (got["floors_above"], got["floors_below"], got["year"], got["year_kind"]) == (31, 7, 2026, "竣工年（使照）")
    assert got["structure"] == "SRC 鋼骨鋼筋混凝土" and got["btype"] is None and got["confidence"] == "高"
    assert "改建前舊建物" in got["note"]
    # 變更使用執照（變使字）不算改建，仍採實價
    alt = _resolve(_Row(**base, p_floors=16, p_year=2014, p_no="(103)府工變使字第0001號",
                        p_source="新竹市使用執照", p_exact=True), {"臺北市"})
    assert (alt["floors_above"], alt["year"]) == (6, 1973)
    # 高樓只差 1 層不算改建
    one = _resolve(_Row(**{**base, "t_floors": 14, "t_year": 2008},
                        p_floors=15, p_year=2023, p_no="113使字第0001號",
                        p_source="臺北市使用執照", p_exact=True), {"臺北市"})
    assert one["floors_above"] == 14


def test_building_attrs_ignores_stale_trades_on_rebuilt():
    """建物卡片屬性：棟內只有拆除前舊屋實價時，不蓋掉較新的使照或建照套繪圖屬性。"""
    import duckdb

    from sitefloor.db import SCHEMA
    from sitefloor.lookup import building_attrs

    con = duckdb.connect()
    con.execute(SCHEMA)
    con.execute("""INSERT INTO trades (county, town, base, total_floors, structure, btype, built_year, kind, source)
                   VALUES ('臺北市', '某區', '某路100號', 6, 'RC 鋼筋混凝土', '華廈(10層含以下有電梯)', 1973, '買賣', '實價登錄')""")
    con.execute("""CREATE TABLE permits (county VARCHAR, town VARCHAR, base VARCHAR, floors_above SMALLINT,
                   floors_below SMALLINT, structure VARCHAR, year SMALLINT, permit_no VARCHAR, small BOOLEAN, lend VARCHAR[], no_lend VARCHAR[])""")
    con.execute("""INSERT INTO permits VALUES
                   ('臺北市', '某區', '某路100號', 31, 7, 'SRC 鋼骨鋼筋混凝土', 2026, '115使字第0001號', false, NULL, NULL)""")
    doors = [("臺北市", "某區", "某路100號", 121.5)]
    got = building_attrs(con, doors, floors=31)
    assert got == {"structure": "SRC 鋼骨鋼筋混凝土", "year": 2026, "year_kind": "竣工年（使照）", "floors_below": 7}
    # 還沒發使照、只有建照套繪圖（min_year=2019）：也不被 1973 年 6 層舊實價覆蓋
    con.execute("DELETE FROM permits")
    assert building_attrs(con, doors, floors=31, min_year=2019) == {}


def test_trade_attrs_prefer_matching_floors_then_latest():
    """原址改建：舊屋與新大樓成交筆數相同時，構造、型態、年份取新大樓的；同樓層平手取最近一筆成交，結果固定。"""
    import duckdb

    from sitefloor import derive
    from sitefloor.db import SCHEMA
    from sitefloor.lookup import building_attrs, lookup

    con = duckdb.connect()
    con.execute(SCHEMA)
    con.execute("INSERT INTO addresses (county, town, base, \"full\") VALUES ('臺中市', '西區', '甲路1號', '甲路1號')")
    rows = [(2, "加強磚造", "透天厝", None, "2013-01-01")] * 4 + [
        (17, "RC 鋼筋混凝土", "辦公商業大樓", 2022, "2023-05-01"), (17, "SRC 鋼骨鋼筋混凝土", "住宅大樓(11層含以上有電梯)", 2023, "2024-05-01")]
    for i, (f, st, bt, y, d) in enumerate(rows):
        con.execute("""INSERT INTO trades (county, town, base, total_floors, structure, btype, built_year, trade_date, floor, kind, source)
                       VALUES ('臺中市', '西區', '甲路1號', ?, ?, ?, ?, ?, ?, '買賣', '實價登錄')""", [f, st, bt, y, d, i])
    con.execute("DELETE FROM trades WHERE total_floors = 2 AND floor < 2")  # 2 筆對 2 筆
    con.execute(derive.SQL)
    want = ("SRC 鋼骨鋼筋混凝土", "住宅大樓(11層含以上有電梯)", 2023)
    for _ in range(5):
        r = lookup(con, "臺中市西區甲路1號")
        assert (r["floors_above"], r["structure"], r["btype"], r["year"]) == (17, *want)
        b = building_attrs(con, [("臺中市", "西區", "甲路1號", 120.6)], floors=17)
        assert (b["structure"], b["btype"], b["year"]) == want


def test_trade_floors_skip_contradictory_records():
    """查地址和 derive.door_trade（地圖用）同一規則：同門牌有其他紀錄時，不採型態和總樓層矛盾的（公寓 10 層）。"""
    import duckdb

    from sitefloor.derive import SQL
    from sitefloor.lookup import _TRADE_SQL

    con = duckdb.connect()
    con.execute("""CREATE TABLE trades (county VARCHAR, town VARCHAR, base VARCHAR, floor INT, total_floors INT,
                   structure VARCHAR, btype VARCHAR, built_year INT, trade_date DATE, source VARCHAR)""")
    con.execute("""INSERT INTO trades VALUES
        ('某市', '某區', '甲路1號', 1, 10, 'RC', '公寓(5樓含以下無電梯)', 1990, '2024-01-01', '實價登錄'),
        ('某市', '某區', '甲路1號', 1, 10, 'RC', '公寓(5樓含以下無電梯)', 1990, '2024-02-01', '實價登錄'),
        ('某市', '某區', '甲路1號', NULL, 4, 'RC', '公寓(5樓含以下無電梯)', 1990, '2020-01-01', '實價登錄'),
        ('某市', '某區', '甲路2號', 1, 10, 'RC', '透天厝', 1990, '2024-01-01', '實價登錄')""")
    con.execute("""CREATE TABLE q AS SELECT * FROM (VALUES
        (0, '某市', '某區', '甲路1號', '甲路1號'), (1, '某市', '某區', '甲路2號', '甲路2號')) v(idx, county, town, base, base_main)""")
    got = con.execute(f"SELECT idx, t_floors FROM ({_TRADE_SQL}) ORDER BY idx").fetchall()
    assert got == [(0, 4), (1, 10)]  # 只有矛盾紀錄時照用
    con.execute(SQL.split("CREATE OR REPLACE TABLE trade_doors")[0])
    assert con.execute("SELECT floors FROM door_trade ORDER BY base").fetchall() == [(f,) for _, f in got]


def test_building_attrs_ignores_old_house_when_new_trades_lack_year():
    """舊屋成交有年份、新大樓成交只有樓層（筆數相同）：不能把兩批湊在一起，當成新大樓是舊屋那年蓋的。"""
    import duckdb

    from sitefloor.db import SCHEMA
    from sitefloor.lookup import building_attrs

    con = duckdb.connect()
    con.execute(SCHEMA)
    con.execute("""INSERT INTO trades (county, town, base, total_floors, structure, built_year, trade_date, kind) VALUES
                   ('臺北市', '某區', '某路1號', 4, 'RC 鋼筋混凝土', 1972, '2023-12-28', '買賣'),
                   ('臺北市', '某區', '某路1號', 12, NULL, NULL, '2026-09-19', '預售屋')""")
    assert building_attrs(con, [("臺北市", "某區", "某路1號", 121.5)], floors=11, min_year=2004) == {}
