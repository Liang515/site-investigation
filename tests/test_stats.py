import datetime as dt

import duckdb

from sitefloor import stats

TRADE_COLS = "county, town, base, btype, structure, built_year, total_floors, trade_date, kind, source, unit_price, note"


def _con():
    con = duckdb.connect()
    con.execute("""CREATE TABLE trades (county VARCHAR, town VARCHAR, base VARCHAR, btype VARCHAR, structure VARCHAR,
        built_year INT, total_floors INT, trade_date DATE, kind VARCHAR, source VARCHAR, unit_price DOUBLE, note VARCHAR,
        park_n SMALLINT, park_price DOUBLE, total_area DOUBLE)""")
    rows = []
    big = "住宅大樓(11層含以上有電梯)"
    for i, p in enumerate([300_000, 310_000, 320_000, 330_000, 340_000]):  # 元／m²
        rows.append(("臺北市", "大安區", f"仁愛路{i}號", big, "RC 鋼筋混凝土", 2000, 14, dt.date(2024, 3, 1), "買賣", "實價登錄", p, None))
    rows += [
        ("臺北市", "大安區", "仁愛路0號", big, "RC 鋼筋混凝土", 2000, 14, dt.date(2024, 5, 1), "買賣", "實價登錄", 10_000,
         "親友、員工或其他特殊關係間之交易。"),  # 特殊交易：不算
        ("臺北市", "大安區", "仁愛路1號", big, None, None, None, dt.date(2024, 6, 1), "租賃", "實價登錄", 900, None),  # 租賃
        ("臺北市", None, "某路9號", "透天厝", "加強磚造", 1970, 3, dt.date(2024, 7, 1), "買賣", "實價登錄", 100_000, None),  # 鄉鎮不明
        ("臺北市", "大安區", "空地1號", "其他", None, None, None, dt.date(2025, 1, 1), "買賣", "實價登錄", 50_000, None),  # 只有土地
    ]
    con.executemany(f"INSERT INTO trades ({TRADE_COLS}) VALUES ({', '.join('?' * 12)})", rows)
    # 含車位：車位價格未拆分（車位總價 0）與有拆開的都照算（排除會讓樣本偏向沒車位的舊屋）
    con.execute("""INSERT INTO trades (county, town, base, btype, trade_date, kind, source, unit_price, park_n, park_price)
        VALUES ('臺北市', '大安區', '仁愛路7號', '住宅大樓(11層含以上有電梯)', '2024-08-01', '買賣', '實價登錄', 200000, 1, 0),
               ('臺北市', '大安區', '仁愛路8號', '住宅大樓(11層含以上有電梯)', '2024-08-01', '買賣', '實價登錄', 320000, 1, 2000000)""")
    con.execute("""CREATE TABLE door_risk AS SELECT * FROM (VALUES
        ('臺北市', '大安區', '仁愛路0號', '0.5-1.0', NULL, NULL, NULL, '高潛勢', 500, true),
        ('臺北市', '大安區', '仁愛路1號', NULL, NULL, NULL, NULL, '低潛勢', 4000, true),
        ('新北市', '板橋區', '文化路1號', '0.3-0.5', '新莊斷層', NULL, NULL, NULL, 800, true),
        ('臺北市', '大安區', '沒座標1號', NULL, NULL, NULL, NULL, NULL, NULL, false))  -- 只有營業登記：不算
        t(county, town, base, flood500, fault, landslide, debris, liquefaction, fire_station_m, on_map)""")
    stats.build(con)
    return con


def test_price_levels_and_filters():
    con = _con()
    q = "SELECT n, p50 FROM stats_price WHERE county = ? AND town = ? AND grp = ? AND per = 'Y' AND t = '2024-01-01'"
    n, p50 = con.execute(q, ["臺北市", "大安區", "大樓"]).fetchall()[0]
    assert n == 7  # 特殊交易、租賃不算；車位價格未拆分照算
    assert p50 == round(320_000 * stats.M2_PER_PING)  # 元／坪
    assert con.execute(q, ["臺北市", "大安區", "全部"]).fetchall()[0][0] == 7
    assert con.execute(q, ["臺北市", "", "全部"]).fetchall()[0][0] == 8  # 鄉鎮不明的透天只算進縣市
    assert con.execute(q, ["全國", "", "透天"]).fetchall()[0][0] == 1
    assert not con.execute("SELECT count(*) FROM stats_price WHERE grp IS NULL OR town IS NULL").fetchall()[0][0]


def test_house_shares_count_once():
    """透天的持分拆成多筆申報：同門牌同期間只算一筆，不讓一間房子拉走整區中位數；整戶與其他型態不併。"""
    con = _con()
    def add(base, btype, date, price, area):
        con.execute("INSERT INTO trades (county, town, base, btype, trade_date, kind, source, unit_price, total_area) "
                    "VALUES ('新北市', '板橋區', ?, ?, ?, '買賣', '實價登錄', ?, ?)", [base, btype, date, price, area])
    for i in range(5):
        add(f"整戶{i}號", "透天厝", "2024-02-01", 100_000 + i, 150)
    for m in (4, 4, 5, 5, 5, 5, 8, 8):
        add("持分1號", "透天厝", f"2024-{m:02d}-01", 2_000_000, 2.5)
    for _ in range(3):
        add("建案1號", "透天厝", "2024-02-01", 100_000, 200)  # 多戶共用門牌：各算一筆
        add("大樓1號", "住宅大樓(11層含以上有電梯)", "2024-02-01", 100_000, 30)  # 一個門牌很多戶：各算一筆
    q = ("SELECT t::VARCHAR, n, p50 FROM stats_price WHERE county = '新北市' AND town = '板橋區' AND grp = ? AND per = ? "
         "ORDER BY t")
    stats.build(con)
    assert con.execute(q, ["透天", "Y"]).fetchall() == [("2024-01-01", 9, round(100_001 * stats.M2_PER_PING))]
    assert [r[:2] for r in con.execute(q, ["透天", "Q"]).fetchall()] == [
        ("2024-01-01", 8), ("2024-04-01", 1), ("2024-07-01", 1)]  # 每季各自合併
    assert con.execute(q, ["大樓", "Y"]).fetchall()[0][1] == 3
    assert con.execute(q, ["全部", "Y"]).fetchall()[0][1] == 12


def test_bldg_one_row_per_door():
    con = _con()
    got = dict(con.execute("SELECT bucket, n FROM stats_bldg WHERE county = '臺北市' AND town = '' AND dim = 'type'").fetchall())
    assert got == {"大樓": 7, "透天": 1}  # 每個門牌算一次；只有土地（其他）的門牌不算
    ages = dict(con.execute("SELECT bucket, n FROM stats_bldg WHERE county = '臺北市' AND town = '' AND dim = 'age'").fetchall())
    assert ages["40 年以上"] == 1 and sum(ages.values()) == 6
    assert {b for (b,) in con.execute("SELECT DISTINCT bucket FROM stats_bldg").fetchall()} <= {
        b for v in stats.BUCKETS.values() for b in v}


def test_risk_counts():
    con = _con()
    r = con.execute("SELECT doors, flood, flood_deep, fault, liq_high, liq_low, fire_far FROM stats_risk "
                    "WHERE county = '臺北市' AND town = '大安區'").fetchall()[0]
    assert r == (2, 1, 1, 0, 1, 1, 1)
    assert con.execute("SELECT doors, fault FROM stats_risk WHERE county = '全國'").fetchall()[0] == (3, 1)
