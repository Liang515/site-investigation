import math

import duckdb
import pandas as pd

from sitefloor.lookup import NO_MAP, NOT_IN_ZONE, _add_risk


def _con():
    con = duckdb.connect()
    con.execute("""CREATE TABLE door_risk AS SELECT * FROM (VALUES
        ('臺北市', '信義區', '松仁路28號', '0.5-1.0', '1.0-2.0', NULL, NULL, NULL, NULL, '商業用', '商業區'),
        ('臺南市', '東區', '大學路1號', NULL, NULL, '中潛勢', '新化斷層', NULL, NULL, NULL, NULL))
        t(county, town, base, flood500, flood650, liquefaction, fault, landslide, debris, usage, zoning)""")
    con.execute("""CREATE TABLE risk_coverage AS SELECT * FROM (VALUES
        ('flood500', '臺北市'), ('flood500', '臺南市'), ('flood650', '臺北市'), ('flood650', '臺南市'),
        ('fault', '臺北市'), ('fault', '臺南市'), ('debris', '臺北市'), ('debris', '臺南市'),
        ('landslide', '臺北市'), ('liquefaction', '臺南市')) t(kind, county)""")
    return con


def _df(rows):
    return pd.DataFrame(rows, columns=["county", "town", "base", "base_main", "lon"])


def test_add_risk_labels():
    df = _add_risk(_con(), _df([
        ("臺北市", "信義區", "松仁路28號", "松仁路28號", 121.5),   # 在淹水範圍內
        ("臺南市", "東區", "大學路1之3號", "大學路1號", 120.2),    # 用主號找到
        ("臺北市", "信義區", "松仁路30號", "松仁路30號", 121.5),   # 都不在範圍內
        ("臺北市", "信義區", "松仁路32號", "松仁路32號", None),    # 沒有座標
    ]))
    a, b, c, d = (df.iloc[i] for i in range(4))
    assert a.flood500 == "0.5-1.0" and a.usage == "商業用" and a.fault == NOT_IN_ZONE
    assert a.liquefaction == NO_MAP  # 臺北市沒有液化圖資
    assert b.liquefaction == "中潛勢" and b.fault == "新化斷層" and b.landslide == NO_MAP
    assert c.flood500 == NOT_IN_ZONE and pd.isna(c.usage)
    assert pd.isna(d.flood500)  # 沒有座標不判斷


def test_add_risk_without_tables():
    df = _df([("臺北市", "信義區", "松仁路28號", "松仁路28號", 121.5)])
    assert _add_risk(duckdb.connect(), df).equals(df)


def test_building_risk_takes_worst():
    from sitefloor.lookup import building_risk
    con = _con()
    con.execute("""INSERT INTO door_risk VALUES
        ('臺北市', '信義區', '松仁路30號', '1.0-2.0', NULL, NULL, NULL, NULL, NULL, '住家用', '商業區')""")
    doors = pd.DataFrame({"county": ["臺北市"] * 3, "town": ["信義區"] * 3,
                          "base": ["松仁路28號", "松仁路30號", "松仁路32號"], "lon": [121.5] * 3})
    r = building_risk(con, doors)
    assert r["flood500"] == "1.0-2.0"  # 棟內最深的
    assert r["fault"] == NOT_IN_ZONE and r["liquefaction"] == NO_MAP
    assert r["zoning"] == "商業區"
    assert building_risk(con, doors.iloc[0:0]) == {}


def test_add_risk_keeps_no_map_inside_covered_county():
    con = _con()  # 臺南市有液化圖資，但這個門牌沒被任何區塊蓋到（例：山區）
    con.execute(f"""INSERT INTO door_risk VALUES
        ('臺南市', '東區', '大學路3號', NULL, NULL, '{NO_MAP}', NULL, NULL, NULL, NULL, NULL)""")
    df = _add_risk(con, _df([("臺南市", "東區", "大學路3號", "大學路3號", 120.2)]))
    assert df.iloc[0].liquefaction == NO_MAP and df.iloc[0].fault == NOT_IN_ZONE


def test_neighbors_distance_and_nesting():
    import numpy as np
    import shapely

    from sitefloor.risk import neighbors

    box = shapely.box
    geoms = np.array([
        box(0, 0, 10, 10),     # 0：和 1 共用牆
        box(10, 0, 20, 10),    # 1
        box(25, 0, 35, 10),    # 2：離 1 有 5 公尺
        box(2, 2, 4, 4),       # 3：在 0 裡面（巢狀），不算鄰棟
        box(200, 0, 210, 10),  # 4：30 公尺內沒有
    ])
    nb = neighbors(geoms)
    assert list(nb.neighbor_m[:3]) == [0.0, 0.0, 5.0]
    assert list(nb.neighbors_10m[:3]) == [1, 3, 1]  # 1 的鄰棟：0、2、3
    assert math.isnan(nb.neighbor_m[4]) and nb.neighbors_10m[4] == 0
    # 3 只和 0 巢狀；離 1 有 6 公尺
    assert nb.neighbor_m[3] == 6.0


def test_building_risk_neighbors():
    from sitefloor.lookup import building_risk
    con = _con()
    con.execute("ALTER TABLE door_risk ADD COLUMN neighbor_m DOUBLE")
    con.execute("ALTER TABLE door_risk ADD COLUMN neighbors_10m INTEGER")
    con.execute("UPDATE door_risk SET neighbor_m = 3.5, neighbors_10m = 2 WHERE base = '松仁路28號'")
    doors = pd.DataFrame({"county": ["臺北市"], "town": ["信義區"], "base": ["松仁路28號"], "lon": [121.5]})
    r = building_risk(con, doors)
    assert r["neighbor_m"] == 3.5 and r["neighbors_10m"] == 2


def test_merge_split_same_permit():
    import numpy as np
    import shapely

    from sitefloor.risk import merge_split, neighbors

    box = shapely.box
    geoms = np.array([
        box(0, 0, 10, 10),     # 0、1：OSM 把同一棟切成兩塊，都在套繪外框 A 裡
        box(10, 0, 20, 10),
        box(20, 0, 30, 10),    # 2：真的連棟，只有一小角在 A 裡
        box(50, 0, 60, 10),    # 3：沒有套繪外框
    ])
    footprints = np.array([box(0, 0, 21, 10)])
    merged, idx = merge_split(geoms, footprints, np.array([12.0]))
    assert len(merged) == 3 and idx[0] == idx[1] and len({idx[1], idx[2], idx[3]}) == 3
    nb = neighbors(merged).iloc[idx].reset_index(drop=True)
    assert list(nb.neighbor_m) == [0.0, 0.0, 0.0, 20.0]  # 0、1 貼的是 2，不是彼此
    assert list(nb.neighbors_10m) == [1, 1, 1, 0]
    # 沒有套繪外框、或套繪外框 4 層以下（連棟透天）、樓層不明時不合併
    for fp, fl in ((np.array([], dtype=object), np.array([])), (footprints, np.array([4.0])),
                   (footprints, np.array([np.nan]))):
        merged, idx = merge_split(geoms, fp, fl)
        assert len(merged) == 4 and list(idx) == [0, 1, 2, 3]
