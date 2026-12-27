import asyncio
import io
import subprocess
import sys
import threading

import duckdb
import pytest
from fastapi import HTTPException
from starlette.datastructures import UploadFile
from starlette.requests import Request

from app import server
from app.server import MAX_BLDG_SPAN, _parse_bbox, api_buildings, api_hazards


def test_parse_bbox_ok():
    assert _parse_bbox("121.5,25.0,121.51,25.01", 0.25) == (121.5, 25.0, 121.51, 25.01)


@pytest.mark.parametrize("bbox", ["", "1,2,3", "a,b,c,d", "1,2,3,4,5"])
def test_parse_bbox_bad_format(bbox):
    with pytest.raises(HTTPException) as e:
        _parse_bbox(bbox, 0.25)
    assert e.value.status_code == 400


@pytest.mark.parametrize("bbox", ["-180,-90,180,90", "121.6,25,121.5,25.1", "nan,25,121.5,25.1", "121,25,inf,25.1"])
def test_parse_bbox_rejects_range(bbox):
    assert _parse_bbox(bbox, MAX_BLDG_SPAN) is None


def test_endpoints_skip_query_for_huge_bbox():
    # 範圍過大時不查資料庫，直接回空集合
    empty = {"type": "FeatureCollection", "features": [], "too_large": True}
    assert api_buildings("-180,-90,180,90") == empty
    assert api_hazards("flood500", "-180,-90,180,90") == empty
    with pytest.raises(HTTPException):
        api_buildings("x")


# ── 整批查詢、回報：壞檔回 400；阻塞的工作不在 event loop 執行緒上跑 ──
def _upload(name: str, raw: bytes) -> UploadFile:
    return UploadFile(file=io.BytesIO(raw), filename=name)


@pytest.mark.parametrize("name,raw", [("壞.xlsx", b"not a zip"), ("空.csv", b""), ("空.xlsx", b"PK\x03\x04garbage"),
                                      ("只有標題.csv", "地址\n".encode())])
def test_batch_bad_file_is_400(name, raw, monkeypatch):
    monkeypatch.setattr(server, "BATCH_ENABLED", True)
    with pytest.raises(HTTPException) as e:
        asyncio.run(server.api_batch(_upload(name, raw)))
    assert e.value.status_code == 400


def test_batch_disabled_is_503(monkeypatch):
    monkeypatch.setattr(server, "BATCH_ENABLED", False)
    with pytest.raises(HTTPException) as e:
        asyncio.run(server.api_batch(_upload("a.csv", "地址\n臺中市西屯區市政路390號\n".encode())))
    assert e.value.status_code == 503


def test_feedback_posts_off_event_loop(monkeypatch):
    seen = []
    monkeypatch.setattr(server, "_post_json", lambda *a, **k: seen.append(threading.current_thread()))
    monkeypatch.setattr(server, "_feedback_config", lambda: {"github_repo": None, "github_token": None,
                                                            "ntfy_server": "https://ntfy.invalid", "ntfy_topic": "t"})
    body = '{"address": "新北市五股區凌雲路一段83巷1之5號", "floors_above": "10"}'.encode()

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def run():
        req = Request({"type": "http", "method": "POST", "path": "/api/feedback", "headers": []}, receive)
        return await server.api_feedback(req), threading.current_thread()

    res, loop_thread = asyncio.run(run())
    assert res == {"ok": True, "number": None} and seen and seen[0] is not loop_thread


def test_vendor_files():
    r = server.vendor("maplibre-gl-6.16.0", "maplibre-gl.mjs")
    assert r.media_type == "text/javascript" and "immutable" in r.headers["cache-control"]
    assert server.vendor("maplibre-gl-6.16.0", "maplibre-gl.css").media_type == "text/css"
    assert server.common_css().media_type == "text/css"
    assert server.theme_js().media_type == "text/javascript"
    for pkg, name in [("maplibre-gl-6.16.0", "LICENSE.txt"), ("..", "server.py"), ("maplibre-gl-6.16.0", "nope.mjs"),
                      ("..", "charts.mjs")]:
        with pytest.raises(HTTPException):
            server.vendor(pkg, name)


def test_security_headers():
    from starlette.responses import Response

    async def call_next(req):
        return Response("ok")

    req = Request({"type": "http", "method": "GET", "path": "/", "headers": []})
    resp = asyncio.run(server.security_headers(req, call_next))
    assert resp.headers["x-content-type-options"] == "nosniff"
    csp = resp.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in csp
    assert "default-src 'self'" in csp
    assert "https://wmts.nlsc.gov.tw" in csp
    assert "worker-src 'self' blob:" in csp
    script_part = next(p for p in csp.split("; ") if p.startswith("script-src "))
    assert "'unsafe-inline'" not in script_part and "'sha256-" in script_part


def test_lazy_imports_on_startup():
    """冷啟動不預先載入 pandas 與 shapely，省雲端 CPU。"""
    code = "import sys, app.server; print('pandas' in sys.modules, 'shapely' in sys.modules)"
    out = subprocess.check_output([sys.executable, "-c", code], text=True, timeout=60).strip()
    assert out == "False False"


def test_pick_towns_precomputed_and_fallback(monkeypatch):
    con = duckdb.connect()
    con.execute("CREATE TABLE addresses (county VARCHAR, town VARCHAR, base VARCHAR)")
    con.execute("CREATE TABLE door_trade (county VARCHAR, town VARCHAR, base VARCHAR)")
    con.execute("INSERT INTO addresses VALUES ('臺北市', '大安區', '仁愛路1號'), ('臺北市', '信義區', '市府路1號')")
    con.execute("INSERT INTO door_trade VALUES ('臺北市', '大安區', '仁愛路2號')")
    monkeypatch.setattr(server, "_cur", con.cursor)
    server._has_table.cache_clear()
    server._counties.cache_clear()
    server._towns.cache_clear()
    try:
        # 沒有 pick_towns 表時退回即時彙整
        assert server._counties() == [{"name": "臺北市", "n": 2}]
        assert server._towns("臺北市") == [{"name": "大安區", "n": 2}, {"name": "信義區", "n": 1}]
        # 有 pick_towns 表時直接查預先算好的表
        con.execute("CREATE TABLE pick_towns AS SELECT '臺北市' AS county, '大安區' AS town, 99 AS n")
        server._has_table.cache_clear()
        server._counties.cache_clear()
        server._towns.cache_clear()
        assert server._counties() == [{"name": "臺北市", "n": 1}]
        assert server._towns("臺北市") == [{"name": "大安區", "n": 99}]
    finally:
        server._has_table.cache_clear()
        server._counties.cache_clear()
        server._towns.cache_clear()


def test_cdn_cache_covers_static_and_api():
    from starlette.responses import Response

    async def call_next(req):
        return Response("ok")

    for path in ("/", "/stats", "/about", "/reports", "/common.css", "/charts.js", "/theme.js", "/api/dashboard", "/api/pick"):
        req = Request({"type": "http", "method": "GET", "path": path, "headers": []})
        resp = asyncio.run(server.cdn_cache(req, call_next))
        assert "max-age=" in resp.headers.get("vercel-cdn-cache-control", ""), path
    # 查詢要記使用次數，不快取
    req = Request({"type": "http", "method": "GET", "path": "/api/lookup", "headers": []})
    resp = asyncio.run(server.cdn_cache(req, call_next))
    assert "vercel-cdn-cache-control" not in resp.headers


def test_cron_requires_secret_when_set(monkeypatch):
    monkeypatch.setenv("CRON_SECRET", "s3cret")

    def req(headers):
        return Request({"type": "http", "method": "GET", "path": "/api/cron/weekly",
                        "headers": [(k.encode(), v.encode()) for k, v in headers.items()]})

    with pytest.raises(HTTPException) as e:
        server.api_cron_weekly(req({"user-agent": "vercel-cron/1.0"}))  # 有設密鑰時只看 User-Agent 不夠
    assert e.value.status_code == 401
    with pytest.raises(HTTPException) as e:
        server.api_cron_weekly(req({"authorization": "Bearer wrong"}))
    assert e.value.status_code == 401


def test_project_name_priority(monkeypatch):
    con = duckdb.connect()
    con.execute("CREATE TABLE bldg_names (key VARCHAR, name VARCHAR, county VARCHAR, town VARCHAR, base VARCHAR, source VARCHAR, n INT)")
    con.execute("""INSERT INTO bldg_names VALUES
        ('k1', 'OSM名', '臺北市', '大安區', '忠孝東路三段268號', 'osm', 50),
        ('k2', '預售名', '臺北市', '大安區', '忠孝東路三段268號', 'presale', 10),
        ('k3', '台北之星', '臺北市', '大安區', '忠孝東路三段268號', 'alias', 0)""")
    monkeypatch.setattr(server, "_cur", con.cursor)
    server._has_table.cache_clear()
    try:
        assert server._project_name(con.cursor(), "臺北市", "大安區", ["忠孝東路三段268號"]) == "台北之星"
        con.execute("DELETE FROM bldg_names WHERE source = 'alias'")
        assert server._project_name(con.cursor(), "臺北市", "大安區", ["忠孝東路三段268號"]) == "預售名"
        con.execute("DELETE FROM bldg_names WHERE source = 'presale'")
        assert server._project_name(con.cursor(), "臺北市", "大安區", ["忠孝東路三段268號"]) == "OSM名"
    finally:
        server._has_table.cache_clear()


def test_model_landmark_skips_nearby_floor_estimate(monkeypatch):
    """有手工模型、沒有樓層資料的地標：點選卡片不拿附近門牌推估的樓層（和地圖 Hover 一致顯示未知）；一般建物照舊推估。"""
    con = duckdb.connect()
    con.execute("""CREATE TABLE osm_buildings (uid VARCHAR, name VARCHAR, building VARCHAR, levels INT, trade_floors INT,
                   height DOUBLE, minlon DOUBLE, maxlon DOUBLE, minlat DOUBLE, maxlat DOUBLE,
                   curated_floors INT, permit_floors INT)""")
    con.execute("CREATE TABLE door_osm (osm_uid VARCHAR, county VARCHAR, town VARCHAR, base VARCHAR)")
    for uid in ("osm:model", "osm:plain"):
        con.execute("INSERT INTO osm_buildings VALUES (?, '某地標', 'yes', NULL, NULL, NULL, 121.5, 121.5, 25, 25, NULL, NULL)",
                    [uid])
        con.execute("INSERT INTO door_osm VALUES (?, '臺北市', '信義區', '某路1號')", [uid])
    monkeypatch.setattr(server, "_cur", con.cursor)
    monkeypatch.setitem(server.MODELS, "osm:model", lambda g=None: [])
    monkeypatch.setattr(server, "_floors_from_doors", lambda full: {
        "floors_above": 12, "floors_below": None, "source": "推估：附近 100 公尺實價", "note": "推估"})
    model = server._osm_building("osm:model", risk=False)
    assert model["floors_above"] is None and "沒有公開的樓層資料" in model["note"]
    assert server._osm_building("osm:plain", risk=False)["floors_above"] == 12


def test_api_buildings_without_osm_table(monkeypatch):
    """沒有 osm_buildings 表時不應拋 UnboundLocalError，且回傳合法 GeoJSON Response。"""
    import json

    con = duckdb.connect()
    con.execute("""CREATE TABLE buildings (uid VARCHAR, floors_above INT, source VARCHAR,
                   minlon DOUBLE, maxlon DOUBLE, minlat DOUBLE, maxlat DOUBLE, wkb BLOB, annex BOOLEAN)""")
    con.execute("CREATE TABLE addresses (county VARCHAR, town VARCHAR, base VARCHAR, lon DOUBLE, lat DOUBLE, bldg_uid VARCHAR)")
    con.execute("CREATE TABLE door_trade (county VARCHAR, town VARCHAR, base VARCHAR, floors INT)")
    monkeypatch.setattr(server, "_cur", con.cursor)
    server._has_table.cache_clear()
    server._has_column.cache_clear()
    try:
        resp = api_buildings("121.50,25.00,121.51,25.01")
        data = json.loads(resp.body)
        assert data == {"type": "FeatureCollection", "features": [], "truncated": False}
    finally:
        server._has_table.cache_clear()
        server._has_column.cache_clear()


def test_osm_building_prefers_osm_meta(monkeypatch):
    """存在 osm_meta 時優先讀 osm_meta（依 uid 排序、不含 wkb），點建物不需掃 40 MB osm_buildings。"""
    con = duckdb.connect()
    con.execute("""CREATE TABLE osm_meta (uid VARCHAR, name VARCHAR, building VARCHAR, levels INT, trade_floors INT,
                   height DOUBLE, minlon DOUBLE, maxlon DOUBLE, minlat DOUBLE, maxlat DOUBLE,
                   curated_floors INT, permit_floors INT)""")
    con.execute("CREATE TABLE door_osm (osm_uid VARCHAR, county VARCHAR, town VARCHAR, base VARCHAR)")
    con.execute("INSERT INTO osm_meta VALUES ('osm:77', '測試大樓', 'yes', 10, 12, NULL, 121.5, 121.5, 25, 25, NULL, NULL)")
    con.execute("INSERT INTO door_osm VALUES ('osm:77', '臺北市', '信義區', '市府路1號')")
    monkeypatch.setattr(server, "_cur", con.cursor)
    server._has_table.cache_clear()
    try:
        got = server._osm_building("osm:77", risk=False)
        assert got["floors_above"] == 12 and got["name"] == "測試大樓" and got["n_units"] == 1
    finally:
        server._has_table.cache_clear()


def test_osm_building_attrs_from_door_trades(monkeypatch):
    """點 OSM 建物：構造、型態、年份要從棟內門牌的實價登錄補上（和查地址一致），沒實價的欄位改用使照。
    例：陶朱隱園點建物時構造、屋齡顯示「—」，查地址卻有。"""
    con = duckdb.connect()
    con.execute("""CREATE TABLE osm_meta (uid VARCHAR, name VARCHAR, building VARCHAR, levels INT, trade_floors INT,
                   height DOUBLE, minlon DOUBLE, maxlon DOUBLE, minlat DOUBLE, maxlat DOUBLE,
                   curated_floors INT, permit_floors INT)""")
    con.execute("CREATE TABLE door_osm (osm_uid VARCHAR, county VARCHAR, town VARCHAR, base VARCHAR)")
    con.execute("CREATE TABLE addresses (county VARCHAR, town VARCHAR, base VARCHAR, lon DOUBLE, lat DOUBLE, bldg_uid VARCHAR)")
    con.execute("""CREATE TABLE trades (county VARCHAR, town VARCHAR, base VARCHAR, structure VARCHAR, btype VARCHAR,
                   built_year SMALLINT, kind VARCHAR, total_floors SMALLINT, trade_date DATE)""")
    con.execute("""CREATE TABLE permits (county VARCHAR, town VARCHAR, base VARCHAR, floors_below SMALLINT,
                   structure VARCHAR, year SMALLINT, usage VARCHAR, usage_floors VARCHAR, zoning VARCHAR,
                   small BOOLEAN, floors_above SMALLINT, lend VARCHAR[], no_lend VARCHAR[])""")
    con.execute("INSERT INTO osm_meta VALUES ('osm:1', '陶朱隱園', 'yes', NULL, 21, NULL, 121.5, 121.5, 25, 25, NULL, NULL)")
    con.execute("""INSERT INTO door_osm VALUES
        ('osm:1', '臺北市', '信義區', '松高路66號'), ('osm:1', '臺北市', '信義區', '松高路68號')""")
    con.execute("""INSERT INTO trades (county, town, base, structure, btype, built_year, kind, total_floors) VALUES
        ('臺北市', '信義區', '松高路66號', '鋼骨／鋼構', '住宅大樓(11層含以上有電梯)', 2018, '買賣', 21),
        ('臺北市', '信義區', '松高路68號', '鋼骨／鋼構', '住宅大樓(11層含以上有電梯)', 2018, '買賣', 21),
        ('臺北市', '信義區', '松高路68號', NULL, '其他', NULL, '買賣', NULL)""")
    con.execute("INSERT INTO permits VALUES ('臺北市', '信義區', '松高路66號', 4, '鋼筋混凝土', 2017, NULL, NULL, NULL, false, NULL, NULL, NULL)")
    monkeypatch.setattr(server, "_cur", con.cursor)
    server._has_table.cache_clear()
    try:
        got = server._osm_building("osm:1")
        assert got["structure"] == "鋼骨／鋼構" and got["year"] == 2018 and got["year_kind"] == "建築完成年"
        assert got["btype"] == "住宅大樓(11層含以上有電梯)" and got["floors_below"] == 4
    finally:
        server._has_table.cache_clear()


def test_osm_building_attrs_prefer_trades_matching_floors():
    """OSM 建物多邊形混進隔壁矮公寓的門牌時，型態／年份要取總樓層吻合本棟的成交，不被筆數多的別棟蓋掉。
    例：仁愛路四段520之1號 12 層大樓，混進基隆路一段350號（6 層公寓）而顯示「公寓(5樓含以下無電梯)」、1973 年。"""
    from sitefloor.lookup import building_attrs
    con = duckdb.connect()
    con.execute("""CREATE TABLE trades (county VARCHAR, town VARCHAR, base VARCHAR, structure VARCHAR, btype VARCHAR,
                   built_year SMALLINT, kind VARCHAR, total_floors SMALLINT, trade_date DATE)""")
    con.execute("""INSERT INTO trades (county, town, base, structure, btype, built_year, kind, total_floors) VALUES
        ('臺北市', '信義區', '仁愛路四段520之1號', '鋼筋混凝土造', '住宅大樓(11層含以上有電梯)', 1980, '買賣', 12),
        ('臺北市', '信義區', '基隆路一段350號', '鋼筋混凝土造', '公寓(5樓含以下無電梯)', 1973, '買賣', 6),
        ('臺北市', '信義區', '基隆路一段350號', '鋼筋混凝土造', '公寓(5樓含以下無電梯)', 1973, '買賣', 6),
        ('臺北市', '信義區', '基隆路一段350號', '鋼筋混凝土造', '公寓(5樓含以下無電梯)', 1973, '買賣', 6)""")
    doors = [("臺北市", "信義區", "仁愛路四段520之1號"), ("臺北市", "信義區", "基隆路一段350號")]
    got = building_attrs(con, doors, floors=12)
    assert got["btype"] == "住宅大樓(11層含以上有電梯)" and got["year"] == 1980
    # 沒有吻合樓層的成交時退回全部取眾數
    assert building_attrs(con, doors, floors=30)["btype"] == "公寓(5樓含以下無電梯)"
    assert building_attrs(con, doors)["btype"] == "公寓(5樓含以下無電梯)"


def test_building_attrs_btype_skips_unit_categories():
    """棟的型態不取「店面」「套房」這類單位類別：大社區吻合樓層的成交多是一樓店面，不該讓整棟變成店面。"""
    from sitefloor.lookup import building_attrs
    con = duckdb.connect()
    con.execute("""CREATE TABLE trades (county VARCHAR, town VARCHAR, base VARCHAR, structure VARCHAR, btype VARCHAR,
                   built_year SMALLINT, kind VARCHAR, total_floors SMALLINT, trade_date DATE)""")
    con.execute("""INSERT INTO trades (county, town, base, structure, btype, built_year, kind, total_floors) VALUES
        ('臺中市', '南屯區', '南順五街1號', 'RC', '店面(店鋪)', 2012, '買賣', 12),
        ('臺中市', '南屯區', '南順五街3號', 'RC', '店面(店鋪)', 2012, '買賣', 12),
        ('臺中市', '南屯區', '南順五街5號', 'RC', '住宅大樓(11層含以上有電梯)', 2012, '買賣', 12)""")
    doors = [("臺中市", "南屯區", b) for b in ("南順五街1號", "南順五街3號", "南順五街5號")]
    assert building_attrs(con, doors, floors=12)["btype"] == "住宅大樓(11層含以上有電梯)"
    # 只有單位類別時照舊顯示
    assert building_attrs(con, doors[:2], floors=12)["btype"] == "店面(店鋪)"


def test_building_attrs_permit_prefers_matching_floors():
    """沒有實價時退回使照：棟內門牌有多張使照，先取樓層吻合本棟的，不取隔壁較新的矮樓使照。"""
    from sitefloor.lookup import building_attrs
    con = duckdb.connect()
    con.execute("""CREATE TABLE permits (county VARCHAR, town VARCHAR, base VARCHAR, floors_above SMALLINT,
                   floors_below SMALLINT, structure VARCHAR, year SMALLINT, small BOOLEAN, lend VARCHAR[], no_lend VARCHAR[])""")
    con.execute("""INSERT INTO permits VALUES
        ('臺北市', '信義區', '甲路1號', 12, 2, '鋼筋混凝土造', 1980, false, NULL, NULL),
        ('臺北市', '信義區', '甲路3號', 4, 0, '加強磚造', 1995, false, NULL, NULL)""")
    doors = [("臺北市", "信義區", "甲路1號"), ("臺北市", "信義區", "甲路3號")]
    got = building_attrs(con, doors, floors=12)
    assert got["year"] == 1980 and got["floors_below"] == 2 and got["structure"] == "鋼筋混凝土造"
    assert building_attrs(con, doors)["year"] == 1995


def test_tp_building_enriched_by_tp_build_permits(monkeypatch):
    """無門牌的臺北建照套繪圖（例：tp:4270 北科大宏裕大樓）：以 permit_no 對 tp_build_permits 補上
    地下樓層、竣工年（取代建照年）、用途、逐層用途、使用分區與使照門牌。"""
    con = duckdb.connect()
    con.execute("""CREATE TABLE buildings (uid VARCHAR, county VARCHAR, source VARCHAR, floors_above SMALLINT,
                   floors_below SMALLINT, structure VARCHAR, btype VARCHAR, year SMALLINT, year_kind VARCHAR,
                   lon DOUBLE, lat DOUBLE, annex BOOLEAN, permit_no VARCHAR)""")
    con.execute("CREATE TABLE addresses (county VARCHAR, town VARCHAR, base VARCHAR, lon DOUBLE, lat DOUBLE, bldg_uid VARCHAR)")
    con.execute("""CREATE TABLE tp_build_permits (build_permit_no VARCHAR, permit_no VARCHAR, floors_above SMALLINT,
                   floors_below SMALLINT, structure VARCHAR, year SMALLINT, usage VARCHAR, usage_floors VARCHAR,
                   zoning VARCHAR, town VARCHAR, base VARCHAR)""")
    con.execute("""CREATE TABLE door_risk (county VARCHAR, town VARCHAR, base VARCHAR, liquefaction VARCHAR,
                   fire_station VARCHAR, fire_station_m INT, usage VARCHAR, zoning VARCHAR)""")
    con.execute("CREATE TABLE risk_coverage (kind VARCHAR, county VARCHAR)")
    con.execute("""INSERT INTO buildings VALUES
        ('tp:4270', '臺北市', '臺北市建照套繪圖', 16, NULL, 'RC 鋼筋混凝土', NULL, 2003, '建照年', 121.534, 25.043, false, '92.0333')""")
    con.execute("""INSERT INTO tp_build_permits VALUES
        ('92.0333', '097使字第0326號', 16, 5, '鋼骨／鋼構', 2008, '學校', 'B5–16F 學校', '公共設施用地（大專用地）', '大安區', '忠孝東路三段1號')""")
    con.execute("""INSERT INTO door_risk VALUES
        ('臺北市', '大安區', '忠孝東路三段1號', '中潛勢', '松江分隊', 380, NULL, NULL)""")
    con.execute("INSERT INTO risk_coverage VALUES ('liquefaction', '臺北市')")
    monkeypatch.setattr(server, "_cur", con.cursor)
    server._has_table.cache_clear()
    server._has_column.cache_clear()
    try:
        got = server._building("tp:4270")
        assert got["floors_below"] == 5 and got["year"] == 2008 and got["year_kind"] == "竣工年（使照）"
        assert got["usage"] == "學校" and got["usage_floors"] == "B5–16F 學校"
        con.execute("UPDATE buildings SET floors_above = 2")  # 同一張使照的矮棟：不列高棟的逐層用途
        low = server._building("tp:4270")
        assert low["usage"] == "學校" and low["usage_floors"] is None
        assert got["zoning"] == "公共設施用地（大專用地）"
        assert got["addresses"] == ["大安區忠孝東路三段1號"] and got["liquefaction"] == "中潛勢"
        assert "risk_note" not in got
    finally:
        server._has_table.cache_clear()
        server._has_column.cache_clear()


def test_subdoor_fallback_and_borrowed_door_isolation(monkeypatch):
    """之號門牌退回主號取得實價／使照屬性（排除「其他」與小使照、保留無用途但有分區的使照）；
    零門牌建物借用鄰近門牌時只取災害與消防，不錯套別棟的用途與分區。"""
    con = duckdb.connect()
    con.execute("""CREATE TABLE osm_meta (uid VARCHAR, name VARCHAR, building VARCHAR, levels INT, trade_floors INT,
                   height DOUBLE, minlon DOUBLE, maxlon DOUBLE, minlat DOUBLE, maxlat DOUBLE,
                   curated_floors INT, permit_floors INT)""")
    con.execute("CREATE TABLE osm_parts (uid VARCHAR, parent_uid VARCHAR, levels SMALLINT)")
    con.execute("CREATE TABLE corrections (osm_uid VARCHAR, floors_above SMALLINT, floors_below SMALLINT, year SMALLINT, source VARCHAR, note VARCHAR)")
    con.execute("CREATE TABLE door_osm (osm_uid VARCHAR, county VARCHAR, town VARCHAR, base VARCHAR)")
    con.execute("CREATE TABLE addresses (county VARCHAR, town VARCHAR, base VARCHAR, lon DOUBLE, lat DOUBLE, bldg_uid VARCHAR)")
    con.execute("""CREATE TABLE trades (county VARCHAR, town VARCHAR, base VARCHAR, structure VARCHAR, btype VARCHAR,
                   built_year SMALLINT, kind VARCHAR, total_floors SMALLINT, trade_date DATE)""")
    con.execute("""CREATE TABLE permits (county VARCHAR, town VARCHAR, base VARCHAR, floors_below SMALLINT,
                   structure VARCHAR, year SMALLINT, usage VARCHAR, usage_floors VARCHAR, zoning VARCHAR,
                   small BOOLEAN, floors_above SMALLINT, lend VARCHAR[], no_lend VARCHAR[])""")
    con.execute("""CREATE TABLE door_risk (county VARCHAR, town VARCHAR, base VARCHAR, liquefaction VARCHAR,
                   fire_station VARCHAR, fire_station_m INT, usage VARCHAR, zoning VARCHAR, neighbor_m DOUBLE)""")
    con.execute("CREATE TABLE risk_coverage (kind VARCHAR, county VARCHAR)")

    # 1. osm:sub 只有之號門牌，實價與使照記在主號上；兩筆「其他」與一筆真實型態並存；使照只有使用分區、無用途
    con.execute("INSERT INTO osm_meta VALUES ('osm:sub', '測試社區', 'apartments', 12, 12, NULL, 121.5, 121.5, 25.0, 25.0, NULL, NULL)")
    con.execute("INSERT INTO osm_parts VALUES ('osm:part1', 'osm:sub', 4)")
    con.execute("INSERT INTO door_osm VALUES ('osm:sub', '臺北市', '大安區', '測試路10之1號')")
    con.execute("""INSERT INTO trades (county, town, base, structure, btype, built_year, kind, total_floors) VALUES
        ('臺北市', '大安區', '測試路10號', 'RC 鋼筋混凝土', '其他', 2015, '買賣', NULL),
        ('臺北市', '大安區', '測試路10號', 'RC 鋼筋混凝土', '其他', 2015, '買賣', NULL),
        ('臺北市', '大安區', '測試路10號', 'RC 鋼筋混凝土', '住宅大樓(11層含以上有電梯)', 2015, '買賣', NULL)""")
    con.execute("INSERT INTO permits VALUES ('臺北市', '大安區', '測試路10號', 3, 'RC 鋼筋混凝土', 2014, NULL, NULL, '第三種住宅區', false, NULL, NULL, NULL)")
    con.execute("INSERT INTO permits VALUES ('臺北市', '大安區', '測試路10號', 0, '木造', 2020, '倉庫', NULL, '工業區', true, NULL, NULL, NULL)")

    # 2. osm:school 零門牌，對街鄰近門牌是旅館（不能把旅館用途／商三特分區套到學校上）
    con.execute("INSERT INTO osm_meta VALUES ('osm:school', '共同科館', 'university', 9, NULL, NULL, 121.53, 121.53, 25.04, 25.04, NULL, NULL)")
    con.execute("INSERT INTO addresses VALUES ('臺北市', '大安區', '忠孝東路三段28號', 121.5301, 25.0401, NULL)")
    con.execute("INSERT INTO door_risk VALUES ('臺北市', '大安區', '忠孝東路三段28號', '中潛勢', '松江分隊', 300, '旅館', '商三特', 2.5)")
    con.execute("INSERT INTO risk_coverage VALUES ('liquefaction', '臺北市')")

    monkeypatch.setattr(server, "_cur", con.cursor)
    server._has_table.cache_clear()
    server._has_column.cache_clear()
    try:
        sub = server._osm_building("osm:sub")
        assert sub["structure"] == "RC 鋼筋混凝土" and sub["btype"] == "住宅大樓(11層含以上有電梯)"
        assert sub["btype_source"] == "實價登錄"
        assert sub["year"] == 2015 and sub["floors_below"] == 3 and sub["zoning"] == "第三種住宅區"
        # 分棟無人工校正時保留主體的竣工年與地下樓層
        part = server._osm_part("osm:part1")
        assert part["floors_above"] == 4 and part["year"] == 2015 and part["floors_below"] == 3
        # 零門牌學校：有 OSM 型態「學校」、有液化與消防分隊，但不誤套對街旅館的用途／分區／鄰棟距
        sch = server._osm_building("osm:school")
        assert sch["btype"] == "學校" and sch["btype_source"] == "OSM"
        assert sch["liquefaction"] == "中潛勢" and sch["fire_station"] == "松江分隊"
        assert sch.get("usage") is None and sch.get("zoning") is None and sch.get("neighbor_m") is None
        assert "risk_note" in sch
        # 實價只有「其他」時，不蓋掉 OSM 已有的具體型態
        con.execute("INSERT INTO osm_meta VALUES ('osm:oth', '測試校舍', 'school', 5, NULL, NULL, 121.5, 121.5, 25.0, 25.0, NULL, NULL)")
        con.execute("INSERT INTO door_osm VALUES ('osm:oth', '臺北市', '大安區', '測試路99號')")
        con.execute("INSERT INTO trades (county, town, base, structure, btype, built_year, kind, total_floors) VALUES ('臺北市', '大安區', '測試路99號', 'RC 鋼筋混凝土', '其他', 2010, '買賣', 5)")
        oth = server._osm_building("osm:oth")
        assert oth["btype"] == "學校" and oth["btype_source"] == "OSM"
    finally:
        server._has_table.cache_clear()
        server._has_column.cache_clear()


def test_api_buildings_hover_names(monkeypatch):
    """地圖 Hover 的名稱和點開卡片一致：市府建物圖與沒標名稱的 OSM 建物，從 bldg_names 補建案名稱。"""
    import json

    import shapely

    sq = shapely.to_wkb(shapely.box(121.501, 25.001, 121.502, 25.002))
    sq2 = shapely.to_wkb(shapely.box(121.505, 25.005, 121.506, 25.006))
    con = duckdb.connect()
    con.execute("""CREATE TABLE buildings (uid VARCHAR, floors_above INT, source VARCHAR,
                   minlon DOUBLE, maxlon DOUBLE, minlat DOUBLE, maxlat DOUBLE, wkb BLOB, annex BOOLEAN)""")
    con.execute("INSERT INTO buildings VALUES ('tp:1', 20, 'city', 121.501, 121.502, 25.001, 25.002, ?, false)", [sq])
    con.execute("""CREATE TABLE osm_buildings (uid VARCHAR, name VARCHAR, levels INT, trade_floors INT, permit_floors INT,
                   curated_floors INT, curated_height DOUBLE, height DOUBLE,
                   minlon DOUBLE, maxlon DOUBLE, minlat DOUBLE, maxlat DOUBLE, wkb BLOB)""")
    con.execute("INSERT INTO osm_buildings VALUES ('osm:w1', NULL, 15, NULL, NULL, NULL, NULL, NULL, "
                "121.505, 121.506, 25.005, 25.006, ?)", [sq2])
    con.execute("CREATE TABLE addresses (county VARCHAR, town VARCHAR, base VARCHAR, lon DOUBLE, lat DOUBLE, bldg_uid VARCHAR)")
    con.execute("INSERT INTO addresses VALUES ('臺北市', '松山區', '某路8號', 121.5015, 25.0015, 'tp:1')")
    con.execute("CREATE TABLE door_osm (county VARCHAR, town VARCHAR, base VARCHAR, osm_uid VARCHAR)")
    con.execute("INSERT INTO door_osm VALUES ('臺北市', '松山區', '某路1號', 'osm:w1')")
    con.execute("CREATE TABLE door_trade (county VARCHAR, town VARCHAR, base VARCHAR, floors INT)")
    con.execute("CREATE TABLE bldg_names (key VARCHAR, name VARCHAR, county VARCHAR, town VARCHAR, base VARCHAR, source VARCHAR, n INT)")
    con.execute("""INSERT INTO bldg_names VALUES
        ('a', 'OSM名', '臺北市', '松山區', '某路8號', 'osm', 99),
        ('b', '預售名', '臺北市', '松山區', '某路8號', 'presale', 5),
        ('c', '某建案', '臺北市', '松山區', '某路1號', 'presale', 3)""")
    monkeypatch.setattr(server, "_cur", con.cursor)
    server._has_table.cache_clear()
    server._has_column.cache_clear()
    try:
        data = json.loads(api_buildings("121.50,25.00,121.51,25.01").body)
        names = {f["properties"]["uid"]: f["properties"].get("name") for f in data["features"]}
        assert names == {"tp:1": "預售名", "osm:w1": "某建案"}
        # OSM 外框蓋掉市府外框、自己的門牌查不到名稱 → 借重疊那棟的
        con.execute("DELETE FROM door_osm")
        con.execute("UPDATE osm_buildings SET minlon = 121.501, maxlon = 121.502, minlat = 25.001, maxlat = 25.002, "
                    "levels = 20, wkb = ?", [sq])
        data = json.loads(api_buildings("121.50,25.00,121.51,25.01").body)
        assert {f["properties"]["uid"]: f["properties"].get("name") for f in data["features"]} == {"osm:w1": "預售名"}
        # 點開卡片也一樣借得到
        assert server._overlap_city_name(con.cursor(), "osm:w1") == "預售名"
        con.execute("DELETE FROM bldg_names")
        assert server._overlap_city_name(con.cursor(), "osm:w1") is None
        # 別名表直接指定建物（門牌對不到時）：Hover 優先用它
        con.execute("CREATE TABLE bldg_name_uid (uid VARCHAR, name VARCHAR)")
        con.execute("INSERT INTO bldg_name_uid VALUES ('osm:w1', '指定名')")
        server._has_table.cache_clear()
        data = json.loads(api_buildings("121.50,25.00,121.51,25.01").body)
        assert {f["properties"]["uid"]: f["properties"].get("name") for f in data["features"]} == {"osm:w1": "指定名"}
    finally:
        server._has_table.cache_clear()
        server._has_column.cache_clear()


def test_api_buildings_city_borrows_osm_name(monkeypatch):
    """市府建物外框蓋掉沒樓層的有名稱 OSM 建物時，Hover 與建物卡片都借用該 OSM 名稱（但不借只佔一小角的小設施）。"""
    import json

    import shapely

    big = shapely.to_wkb(shapely.box(121.501, 25.001, 121.502, 25.002))
    osm_main = shapely.to_wkb(shapely.box(121.5011, 25.0011, 121.5019, 25.0019))
    big2 = shapely.to_wkb(shapely.box(121.505, 25.005, 121.506, 25.006))
    osm_tiny = shapely.to_wkb(shapely.box(121.5051, 25.0051, 121.5053, 25.0053))
    con = duckdb.connect()
    con.execute("""CREATE TABLE buildings (uid VARCHAR, floors_above INT, source VARCHAR,
                   minlon DOUBLE, maxlon DOUBLE, minlat DOUBLE, maxlat DOUBLE, wkb BLOB, annex BOOLEAN)""")
    con.execute("INSERT INTO buildings VALUES ('tp:1', 6, '臺北市建照套繪圖', 121.501, 121.502, 25.001, 25.002, ?, false)", [big])
    con.execute("INSERT INTO buildings VALUES ('tp:2', 6, '臺北市建照套繪圖', 121.505, 121.506, 25.005, 25.006, ?, false)", [big2])
    con.execute("""CREATE TABLE osm_buildings (uid VARCHAR, name VARCHAR, levels INT, trade_floors INT, permit_floors INT,
                   curated_floors INT, curated_height DOUBLE, height DOUBLE,
                   minlon DOUBLE, maxlon DOUBLE, minlat DOUBLE, maxlat DOUBLE, wkb BLOB)""")
    con.execute("INSERT INTO osm_buildings VALUES ('osm:arena', '某場館', NULL, NULL, NULL, NULL, NULL, NULL, "
                "121.5011, 121.5019, 25.0011, 25.0019, ?)", [osm_main])
    con.execute("INSERT INTO osm_buildings VALUES ('osm:booth', '某小亭', NULL, NULL, NULL, NULL, NULL, NULL, "
                "121.5051, 121.5053, 25.0051, 25.0053, ?)", [osm_tiny])
    con.execute("CREATE TABLE addresses (county VARCHAR, town VARCHAR, base VARCHAR, lon DOUBLE, lat DOUBLE, bldg_uid VARCHAR)")
    con.execute("CREATE TABLE door_osm (county VARCHAR, town VARCHAR, base VARCHAR, osm_uid VARCHAR)")
    con.execute("CREATE TABLE door_trade (county VARCHAR, town VARCHAR, base VARCHAR, floors INT)")
    con.execute("CREATE TABLE bldg_names (key VARCHAR, name VARCHAR, county VARCHAR, town VARCHAR, base VARCHAR, source VARCHAR, n INT)")
    monkeypatch.setattr(server, "_cur", con.cursor)
    server._has_table.cache_clear()
    server._has_column.cache_clear()
    try:
        data = json.loads(api_buildings("121.50,25.00,121.51,25.01").body)
        names = {f["properties"]["uid"]: f["properties"].get("name") for f in data["features"]}
        assert names == {"tp:1": "某場館", "tp:2": None}
        con.execute("CREATE TABLE bldg_name_uid (uid VARCHAR, name VARCHAR)")
        con.execute("INSERT INTO bldg_name_uid VALUES ('tp:2', '指定名')")
        server._has_table.cache_clear()
        data = json.loads(api_buildings("121.50,25.00,121.51,25.01").body)
        assert {f["properties"]["uid"]: f["properties"].get("name") for f in data["features"]}["tp:2"] == "指定名"
        assert server._overlap_osm_name(con.cursor(), "tp:1") == "某場館"
        assert server._overlap_osm_name(con.cursor(), "tp:2") is None
    finally:
        server._has_table.cache_clear()
        server._has_column.cache_clear()


def test_lookup_road_point_fallback(monkeypatch):
    """沒有門牌座標時回傳同區同名道路的概略位置（巷弄、號去掉）；別區同名道路、沒有 road_pts 表都回 None。"""
    con = duckdb.connect()
    monkeypatch.setattr(server, "_cur", con.cursor)
    server._has_table.cache_clear()
    r = {"county": "某縣", "town": "甲鄉", "normalized": "某縣甲鄉某路12巷3號"}
    try:
        assert server._road_point(r) is None  # 舊部署沒有 road_pts 表
        con.execute("CREATE TABLE road_pts (county VARCHAR, town VARCHAR, road VARCHAR, lon FLOAT, lat FLOAT)")
        con.execute("INSERT INTO road_pts VALUES ('某縣', '甲鄉', '某路', 120.5, 23.5), ('某縣', '乙鄉', '別路', 121, 24)")
        server._has_table.cache_clear()
        assert server._road_point(r) == {"lon": 120.5, "lat": 23.5, "road": "某路"}
        # 路名對不到（別區的路、不規則門牌）：退到鄉鎮，取該區路段點的中位數
        con.execute("INSERT INTO road_pts VALUES ('某縣', '甲鄉', '新路', 120.75, 23.75), ('某縣', '甲鄉', '遠路', 122, 25)")
        assert server._road_point({**r, "normalized": "某縣甲鄉別路1號"}) == {"lon": 120.75, "lat": 23.75, "road": None}
        assert server._road_point({**r, "normalized": "某縣甲鄉某地號"})["road"] is None
        assert server._road_point({**r, "town": "沒有路的鄉"}) is None
        assert server._road_point({**r, "town": None}) is None
    finally:
        server._has_table.cache_clear()


def test_lookup_fills_year_zoning_from_same_building(monkeypatch):
    # 門牌自己沒有實價時，屋齡、使用分區、用途改用同一棟其他門牌的，並標明「同棟」；自己有的不蓋掉
    doors = [("臺中市", "西屯區", "某路1號", 120.6), ("臺中市", "西屯區", "某路3號", 120.6)]
    monkeypatch.setattr(server, "_building_doors", lambda uid, lon, lat: (doors, None))
    monkeypatch.setattr(server, "building_attrs", lambda cur, d, floors=None: {"year": 2010, "year_kind": "建築完成年"})
    monkeypatch.setattr(server, "building_risk", lambda cur, d, *_: {
        "zoning": "商業區", "usage": "辦公用", "usage_floors": None, "usage_source": "實價登錄"})
    monkeypatch.setattr(server, "_cur", lambda: None)

    r = {"year": None, "zoning": None, "usage": None, "floors_above": 38, "lon": 120.6, "lat": 24.1}
    server._fill_from_building(r, "osm:1")
    assert (r["year"], r["year_kind"]) == (2010, "建築完成年（同棟）")
    assert (r["zoning"], r["usage"], r["usage_source"]) == ("商業區", "辦公用", "同棟實價登錄")

    own = {"year": 1999, "year_kind": "建築完成年", "zoning": "住宅區", "usage": "住家用", "floors_above": 5}
    server._fill_from_building(own, "osm:1")
    assert (own["year"], own["zoning"], own["usage"]) == (1999, "住宅區", "住家用")

    # 借用附近別棟門牌、或整棟只有自己一個門牌時不帶入
    monkeypatch.setattr(server, "_building_doors", lambda uid, lon, lat: (doors[:1], None))
    lone = {"year": None, "zoning": None, "usage": None}
    server._fill_from_building(lone, "osm:1")
    assert lone["year"] is None and lone["zoning"] is None
    monkeypatch.setattr(server, "_building_doors", lambda uid, lon, lat: (doors, "這棟建物沒有門牌"))
    server._fill_from_building(lone, "osm:1")
    assert lone["year"] is None and lone["zoning"] is None


def test_lookup_fill_falls_back_to_city_outline(monkeypatch):
    # OSM 外框只對到自己一個門牌時，改用門牌所在市府外框的同棟門牌；「圖資更新年」不是屋齡，同棟有建築完成年就換掉
    doors = [("臺中市", "西屯區", "某路1號", 120.6), ("臺中市", "西屯區", "某路3號", 120.6)]
    by_uid = {"osm:1": doors[:1], "tc:1": doors}
    monkeypatch.setattr(server, "_building_doors", lambda uid, lon, lat: (by_uid[uid], None))
    monkeypatch.setattr(server, "building_attrs", lambda cur, d, floors=None: {"year": 2015, "year_kind": "建築完成年"})
    monkeypatch.setattr(server, "building_risk", lambda cur, d, *_: {
        "zoning": "商業區", "usage": "辦公室", "usage_floors": None, "usage_source": "實價登錄"})
    monkeypatch.setattr(server, "_cur", lambda: None)

    r = {"year": 2025, "year_kind": "圖資更新年", "zoning": None, "usage": None, "floors_above": 38,
         "lon": 120.6, "lat": 24.1, "bldg_uid": "tc:1"}
    server._fill_from_building(r, "osm:1")
    assert (r["year"], r["year_kind"]) == (2015, "建築完成年（同棟）")
    assert (r["zoning"], r["usage"]) == ("商業區", "辦公室")

    # 市府外框也只有這個門牌：不補，也不動原本的值
    by_uid["tc:1"] = doors[:1]
    lone = {"year": 2025, "year_kind": "圖資更新年", "zoning": None, "usage": None, "bldg_uid": "tc:1"}
    server._fill_from_building(lone, "osm:1")
    assert (lone["year"], lone["zoning"]) == (2025, None)


def test_osm_building_borrows_doors_from_same_city_outline(monkeypatch):
    """點 OSM 建物：自己只對到一個門牌、同一棟的市府外框門牌較多時，同棟門牌改用市府外框的；
    市府外框只是蓋住一大片（例如整個街廓）時不借。"""
    import shapely

    osm_a = shapely.to_wkb(shapely.box(120.6000, 24.1000, 120.6010, 24.1010))
    city_a = shapely.to_wkb(shapely.box(120.6001, 24.1001, 120.6012, 24.1012))  # 同一棟，略有偏移
    osm_b = shapely.to_wkb(shapely.box(120.6100, 24.1100, 120.6102, 24.1102))
    city_b = shapely.to_wkb(shapely.box(120.6090, 24.1090, 120.6120, 24.1120))  # 整個街廓
    con = duckdb.connect()
    con.execute("""CREATE TABLE osm_meta (uid VARCHAR, name VARCHAR, building VARCHAR, levels INT, trade_floors INT,
                   height DOUBLE, minlon DOUBLE, maxlon DOUBLE, minlat DOUBLE, maxlat DOUBLE,
                   curated_floors INT, permit_floors INT)""")
    con.execute("""CREATE TABLE osm_buildings (uid VARCHAR, minlon DOUBLE, maxlon DOUBLE, minlat DOUBLE, maxlat DOUBLE,
                   wkb BLOB)""")
    con.execute("CREATE TABLE door_osm (osm_uid VARCHAR, county VARCHAR, town VARCHAR, base VARCHAR)")
    con.execute("""CREATE TABLE buildings (uid VARCHAR, minlon DOUBLE, maxlon DOUBLE, minlat DOUBLE, maxlat DOUBLE,
                   wkb BLOB)""")
    con.execute("CREATE TABLE addresses (county VARCHAR, town VARCHAR, base VARCHAR, lon DOUBLE, lat DOUBLE, bldg_uid VARCHAR)")
    for u, nm, w, b in (("osm:a", "某大樓", osm_a, (120.6000, 120.6010, 24.1000, 24.1010)),
                        ("osm:b", "某小樓", osm_b, (120.6100, 120.6102, 24.1100, 24.1102))):
        con.execute("INSERT INTO osm_meta VALUES (?, ?, 'yes', 30, NULL, NULL, ?, ?, ?, ?, NULL, NULL)", [u, nm, *b])
        con.execute("INSERT INTO osm_buildings VALUES (?, ?, ?, ?, ?, ?)", [u, *b, w])
    con.execute("INSERT INTO buildings VALUES ('tc:a', 120.6001, 120.6012, 24.1001, 24.1012, ?)", [city_a])
    con.execute("INSERT INTO buildings VALUES ('tc:b', 120.6090, 120.6120, 24.1090, 24.1120, ?)", [city_b])
    con.execute("""INSERT INTO door_osm VALUES ('osm:a', '臺中市', '西屯區', '某路8號'),
                   ('osm:b', '臺中市', '西屯區', '別路1號')""")
    con.execute("""INSERT INTO addresses VALUES
        ('臺中市', '西屯區', '某路8號', 120.6005, 24.1005, 'tc:a'), ('臺中市', '西屯區', '某路10號', 120.6011, 24.1011, 'tc:a'),
        ('臺中市', '西屯區', '某路12號', 120.6011, 24.1011, 'tc:a'),
        ('臺中市', '西屯區', '別路1號', 120.6101, 24.1101, 'tc:b'), ('臺中市', '西屯區', '別路3號', 120.6110, 24.1110, 'tc:b')""")
    monkeypatch.setattr(server, "_cur", con.cursor)
    server._has_table.cache_clear()
    try:
        got = server._osm_building("osm:a", risk=False)
        assert got["n_units"] == 3 and "西屯區某路12號" in got["addresses"]
        assert "門牌依重疊的市府建物外框" in got["note"]
        assert server._building_doors("osm:a", None, None, uids=["tc:a"])[0]  # 風險與屬性也用市府外框的門牌
        other = server._osm_building("osm:b", risk=False)
        assert other["n_units"] == 1 and other["addresses"] == ["西屯區別路1號"]
    finally:
        server._has_table.cache_clear()


def test_city_building_n_units_counts_distinct_bases_not_floor_rows(monkeypatch):
    """addresses 是每戶／每樓層一列：n_units 要算不重複門牌數，不把同一個門牌的 40 戶算成 40 個門牌，
    也不會因此讓 OSM 外框誤借只有同一個門牌的市府外框。"""
    import shapely

    poly = shapely.to_wkb(shapely.box(120.6000, 24.1000, 120.6010, 24.1010))
    con = duckdb.connect()
    con.execute("""CREATE TABLE osm_meta (uid VARCHAR, name VARCHAR, building VARCHAR, levels INT, trade_floors INT,
                   height DOUBLE, minlon DOUBLE, maxlon DOUBLE, minlat DOUBLE, maxlat DOUBLE,
                   curated_floors INT, permit_floors INT)""")
    con.execute("CREATE TABLE osm_buildings (uid VARCHAR, minlon DOUBLE, maxlon DOUBLE, minlat DOUBLE, maxlat DOUBLE, wkb BLOB)")
    con.execute("CREATE TABLE door_osm (osm_uid VARCHAR, county VARCHAR, town VARCHAR, base VARCHAR)")
    con.execute("""CREATE TABLE buildings (uid VARCHAR, county VARCHAR, source VARCHAR, floors_above INT, floors_below INT,
                   structure VARCHAR, btype VARCHAR, year INT, year_kind VARCHAR, lon DOUBLE, lat DOUBLE,
                   minlon DOUBLE, maxlon DOUBLE, minlat DOUBLE, maxlat DOUBLE, wkb BLOB)""")
    con.execute("CREATE TABLE addresses (county VARCHAR, town VARCHAR, base VARCHAR, lon DOUBLE, lat DOUBLE, bldg_uid VARCHAR)")
    con.execute("CREATE TABLE bldg_name_uid (uid VARCHAR, name VARCHAR)")
    con.execute("INSERT INTO osm_meta VALUES ('osm:1', NULL, 'yes', 26, NULL, NULL, 120.6, 120.601, 24.1, 24.101, NULL, NULL)")
    con.execute("INSERT INTO osm_buildings VALUES ('osm:1', 120.6, 120.601, 24.1, 24.101, ?)", [poly])
    con.execute("INSERT INTO door_osm VALUES ('osm:1', '臺中市', '西屯區', '市政北二路61號')")
    con.execute("""INSERT INTO buildings VALUES
        ('tc:1', '臺中市', '臺中市建物圖114', 25, NULL, NULL, NULL, NULL, NULL, 120.6005, 24.1005,
         120.6, 120.601, 24.1, 24.101, ?)""", [poly])
    con.execute("INSERT INTO bldg_name_uid VALUES ('tc:1', '寶輝花園廣場')")
    # 同一個門牌有 10 層／戶列
    con.executemany("INSERT INTO addresses VALUES ('臺中市', '西屯區', '市政北二路61號', 120.6005, 24.1005, 'tc:1')",
                    [() for _ in range(10)])
    monkeypatch.setattr(server, "_cur", con.cursor)
    server._has_table.cache_clear()
    server._has_column.cache_clear()
    try:
        city = server._building("tc:1", risk=False)
        assert city["n_units"] == 1 and city["addresses"] == ["西屯區市政北二路61號"]
        osm = server._osm_building("osm:1", risk=False)
        # OSM 本身已有 1 個門牌、市府外框也只有 1 個不重複門牌：不誤借；但重疊名稱要能借到 bldg_name_uid
        assert osm["n_units"] == 1
        assert "門牌依重疊的市府建物外框" not in osm["note"]
        assert osm["name"] == "寶輝花園廣場"
    finally:
        server._has_table.cache_clear()
        server._has_column.cache_clear()


def test_hotel_search_names_do_not_hijack_hover_or_project_name(monkeypatch):
    """bldg_names 裡 source='hotel' 僅供名稱搜尋，不套用到地圖 Hover 與 _project_name。"""
    con = duckdb.connect()
    con.execute("CREATE TABLE bldg_names (key VARCHAR, name VARCHAR, county VARCHAR, town VARCHAR, base VARCHAR, source VARCHAR, n INT)")
    con.execute("CREATE TABLE addresses (county VARCHAR, town VARCHAR, base VARCHAR, lon DOUBLE, lat DOUBLE, bldg_uid VARCHAR)")
    con.execute("CREATE TABLE door_osm (osm_uid VARCHAR, county VARCHAR, town VARCHAR, base VARCHAR)")
    con.execute("""INSERT INTO bldg_names VALUES
        ('某共構飯店', '某共構飯店', '臺北市', '信義區', '某路10號', 'hotel', 5),
        ('某商辦大樓', '某商辦大樓', '臺北市', '信義區', '某路10號', 'osm', 1),
        ('某多旅社棟', '旅社甲', '臺北市', '萬華區', '某路20號', 'hotel', 3)""")
    con.execute("""INSERT INTO addresses VALUES
        ('臺北市', '信義區', '某路10號', 121.56, 25.04, 'tp:1'),
        ('臺北市', '萬華區', '某路20號', 121.50, 25.04, 'tp:2')""")
    con.execute("INSERT INTO door_osm VALUES ('osm:1', '臺北市', '信義區', '某路10號'), ('osm:2', '臺北市', '萬華區', '某路20號')")
    monkeypatch.setattr(server, "_cur", con.cursor)
    server._has_table.cache_clear()
    try:
        assert server._project_name(con, "臺北市", "信義區", ["某路10號"]) == "某商辦大樓"
        assert server._project_name(con, "臺北市", "萬華區", ["某路20號"]) is None
        hover = server._hover_names(con, [121.4, 121.6, 25.0, 25.1], ["osm:1", "osm:2"])
        assert hover.get("tp:1") == "某商辦大樓" and hover.get("osm:1") == "某商辦大樓"
        assert "tp:2" not in hover and "osm:2" not in hover
    finally:
        server._has_table.cache_clear()


def test_public_place_only_known_road_or_lane(monkeypatch):
    con = duckdb.connect()
    con.execute("CREATE TABLE roads AS SELECT '新北市' AS county, '板橋區' AS town, '中正路' AS road, 9 AS n")
    monkeypatch.setattr(server, "_cur", con.cursor)
    assert server._public_place("新北市板橋區中正路275巷3弄8號5樓") == "新北市板橋區中正路275巷"
    assert server._public_place("新北市板橋區中正路8號") == "新北市板橋區中正路"
    assert server._public_place("新北市板橋區廣告請加我路1號") == "新北市板橋區"  # 查不到的路名不照抄
    assert server._public_place("廣告 https://evil.example") == "" and server._public_place("") == ""


def test_reports_cached_and_stale_on_error(monkeypatch):
    calls = []

    def fetch(cfg):
        calls.append(1)
        if len(calls) > 1:
            raise OSError("down")
        return []

    monkeypatch.setattr(server, "_feedback_config", lambda: {"github_repo": "a/b", "github_token": "t"})
    monkeypatch.setattr(server, "_fetch_issues", fetch)
    monkeypatch.setattr(server, "_reports", {"at": float("-inf"), "items": None})
    assert server.api_reports().headers["vercel-cdn-cache-control"] == "max-age=600"
    server.api_reports()
    assert len(calls) == 1  # 快取期間不再問 GitHub
    server._reports["at"] = float("-inf")
    assert server.api_reports().body == b"[]" and len(calls) == 2  # GitHub 失敗時沿用舊清單
    server._reports["items"] = None
    with pytest.raises(HTTPException) as e:
        server.api_reports()
    assert e.value.status_code == 502


def test_issue_number():
    assert server._issue_number(b'{"number": 7}') == 7
    assert server._issue_number(None) is None and server._issue_number(b"oops") is None


def test_api_buildings_same_result_at_view_edge(monkeypatch):
    """畫面範圍只碰到園區外框的邊、沒包含裡面的塔樓：不能把整個園區畫成塔樓的高度。"""
    import json

    import shapely

    site, tower = (121.5099, 25.001, 121.5115, 25.002), (121.5101, 25.0011, 121.5113, 25.0019)
    con = duckdb.connect()
    con.execute("""CREATE TABLE buildings (uid VARCHAR, floors_above INT, source VARCHAR,
                   minlon DOUBLE, maxlon DOUBLE, minlat DOUBLE, maxlat DOUBLE, wkb BLOB, annex BOOLEAN)""")
    con.execute("INSERT INTO buildings VALUES ('tp:1', 54, '臺北市建照套繪圖', ?, ?, ?, ?, ?, false)",
                [site[0], site[2], site[1], site[3], shapely.to_wkb(shapely.box(*site))])
    con.execute("""CREATE TABLE osm_buildings (uid VARCHAR, name VARCHAR, levels INT, trade_floors INT, permit_floors INT,
                   curated_floors INT, curated_height DOUBLE, height DOUBLE,
                   minlon DOUBLE, maxlon DOUBLE, minlat DOUBLE, maxlat DOUBLE, wkb BLOB)""")
    con.execute("INSERT INTO osm_buildings VALUES ('osm:tower', '塔樓', 54, NULL, NULL, 54, 266, NULL, ?, ?, ?, ?, ?)",
                [tower[0], tower[2], tower[1], tower[3], shapely.to_wkb(shapely.box(*tower))])
    con.execute("CREATE TABLE addresses (county VARCHAR, town VARCHAR, base VARCHAR, lon DOUBLE, lat DOUBLE, bldg_uid VARCHAR)")
    con.execute("CREATE TABLE door_osm (county VARCHAR, town VARCHAR, base VARCHAR, osm_uid VARCHAR)")
    con.execute("CREATE TABLE door_trade (county VARCHAR, town VARCHAR, base VARCHAR, floors INT)")
    monkeypatch.setattr(server, "_cur", con.cursor)
    server._has_table.cache_clear()
    server._has_column.cache_clear()
    try:
        def uids(bbox):
            return [f["properties"]["uid"] for f in json.loads(api_buildings(bbox).body)["features"]]
        assert uids("121.505,25.000,121.515,25.005") == ["osm:tower"]
        assert uids("121.505,25.000,121.510,25.005") == []  # 範圍的東緣切在園區上
        # 連環重疊：範圍內的矮房和範圍外的園區外框重疊，園區又因為更外面的塔樓而不畫 → 矮房照畫
        con.execute("DELETE FROM buildings")
        con.execute("DELETE FROM osm_buildings")
        chain = {"tp:2": (121.5101, 25.001, 121.5150, 25.003), "osm:low": (121.5099, 25.0012, 121.5110, 25.0018),
                 "osm:far": (121.5120, 25.0012, 121.5145, 25.0028)}
        for uid, b in chain.items():
            row = [uid, b[0], b[2], b[1], b[3], shapely.to_wkb(shapely.box(*b))]
            if uid == "tp:2":
                con.execute("INSERT INTO buildings VALUES (?, 54, '臺北市建照套繪圖', ?, ?, ?, ?, ?, false)", row)
            else:
                fl = "4, NULL, NULL, NULL" if uid == "osm:low" else "NULL, NULL, NULL, 54"
                con.execute(f"INSERT INTO osm_buildings VALUES (?, 'x', {fl}, NULL, NULL, ?, ?, ?, ?, ?)", row)
        assert uids("121.505,25.000,121.516,25.005") == ["osm:far", "osm:low"]  # 大棟在前
        assert uids("121.505,25.000,121.510,25.005") == ["osm:low"]
    finally:
        server._has_table.cache_clear()
        server._has_column.cache_clear()


def test_broken_part_outline_does_not_fail_the_whole_view():
    """分棟外框自己打結（OSM 常見）時照樣扣得掉，不能讓整個畫面的建物都載入失敗。"""
    import shapely

    from app.server import _minus_parts

    whole = shapely.box(0, 0, 10, 10)
    bowtie = shapely.Polygon([(1, 1), (5, 5), (5, 1), (1, 5)])
    left = _minus_parts(whole, [bowtie, shapely.box(6, 6, 8, 8)])
    assert left.is_valid and left.area == 100 - 8 - 4


def test_spiked_outline_and_collapsed_part_stay_polygons():
    """外框帶尖刺、分棟退化成一條線時，修正後只留面，不能混進線段（相減會丟例外）。"""
    import shapely

    from app.server import _minus_parts

    spiked = shapely.Polygon([(0, 0), (10, 0), (10, 10), (0, 10), (0, 5), (15, 5), (0, 5), (0, 0)])
    line = shapely.Polygon([(1, 1), (5, 5), (1, 1)])
    left = _minus_parts(spiked, [line, shapely.box(6, 6, 8, 8)])
    assert left.geom_type in ("Polygon", "MultiPolygon")
    assert left.area == pytest.approx(96)


def test_hover_names_from_prebuilt_table(monkeypatch):
    """有預先算好的 hover_names 時直接用，不掃門牌表。"""
    con = duckdb.connect()
    con.execute("CREATE TABLE hover_names AS SELECT * FROM (VALUES ('tp:1', '某商辦大樓'), ('osm:1', '某建案')) t(uid, name)")
    monkeypatch.setattr(server, "_cur", con.cursor)
    server._has_table.cache_clear()
    server._prebuilt_hover_names.cache_clear()
    try:
        got = server._hover_names(con, [121.4, 121.6, 25.0, 25.1], ["osm:1"])
        assert got == {"tp:1": "某商辦大樓", "osm:1": "某建案"}
        got["tp:1"] = "改過"  # 呼叫端會加名稱進去，不能動到共用的那份
        assert server._hover_names(con, [121.4, 121.6, 25.0, 25.1], [])["tp:1"] == "某商辦大樓"
    finally:
        server._has_table.cache_clear()
        server._prebuilt_hover_names.cache_clear()


def test_overlong_query_is_rejected():
    """超長輸入（例：五千位數的門牌號）不查，回清楚的訊息，不是 500。"""
    from fastapi.testclient import TestClient

    c = TestClient(server.app, raise_server_exceptions=False)
    q = "臺北市大安區忠孝東路" + "1" * 5000 + "號"
    assert c.get("/api/suggest", params={"q": q}).json() == []
    r = c.get("/api/lookup", params={"q": q})
    assert r.status_code == 400 and "太長" in r.json()["detail"]


def test_city_outlines_from_split_table(monkeypatch):
    """部署檔的 buildings 不含外框：地圖與借名稱都改讀 bldg_geo，結果和沒拆表時一樣。"""
    import json

    import shapely

    g = shapely.to_wkb(shapely.box(121.501, 25.001, 121.502, 25.002))
    box = "121.501::DOUBLE AS minlon, 121.502::DOUBLE AS maxlon, 25.001::DOUBLE AS minlat, 25.002::DOUBLE AS maxlat"

    def run(split):
        con = duckdb.connect()
        con.execute(f"""CREATE TABLE b AS SELECT 'tp:1' AS uid, 20 AS floors_above, 'city' AS source, {box},
                        ?::BLOB AS wkb, false AS annex""", [g])
        con.execute(f"""CREATE TABLE osm_buildings AS SELECT 'osm:1' AS uid, '某館' AS name, NULL::INT AS levels, NULL::INT AS trade_floors,
                        NULL::INT AS permit_floors, NULL::INT AS curated_floors, NULL::DOUBLE AS curated_height, NULL::DOUBLE AS height,
                        {box}, ?::BLOB AS wkb""", [g])
        con.execute("CREATE TABLE addresses (county VARCHAR, town VARCHAR, base VARCHAR, lon DOUBLE, lat DOUBLE, bldg_uid VARCHAR)")
        con.execute("CREATE TABLE door_osm (county VARCHAR, town VARCHAR, base VARCHAR, osm_uid VARCHAR)")
        con.execute("CREATE TABLE door_trade (county VARCHAR, town VARCHAR, base VARCHAR, floors INT)")
        if split:
            con.execute("CREATE TABLE buildings AS SELECT * EXCLUDE (wkb) FROM b")
            con.execute("CREATE TABLE bldg_geo AS SELECT * FROM b")
        else:
            con.execute("CREATE TABLE buildings AS SELECT * FROM b")
        monkeypatch.setattr(server, "_cur", con.cursor)
        server._has_table.cache_clear()
        server._has_column.cache_clear()
        feats = json.loads(api_buildings("121.50,25.00,121.51,25.01").body)["features"]
        return (sorted((f["properties"]["uid"], f["properties"].get("name"), f["properties"]["h"]) for f in feats),
                server._overlap_osm_name(con.cursor(), "tp:1"), server._overlap_city(con.cursor(), "osm:1"))

    try:
        assert run(True) == run(False)
        assert run(True)[1] == "某館" and run(True)[2]
    finally:
        server._has_table.cache_clear()
        server._has_column.cache_clear()
