import duckdb
import pandas as pd

from sitefloor import names


def _con():
    con = duckdb.connect()
    rows = [  # key, name, county, town, base, source, n
        ("臺北之星", "台北之星", "臺北市", "大安區", "忠孝東路三段252號", "alias", 0),
        ("臺北之星", "台北之星", "臺北市", "大同區", "民樂街1號", "osm", 3),
        ("遠雄首府", "遠雄首府", "臺北市", "中山區", "林森北路587號", "osm", 40),
        ("遠雄新都", "遠雄新都", "新北市", "汐止區", "大同路1號", "presale", 5),
        ("體育館", "體育館", "新竹縣", "竹北市", "成功八路99號", "osm", 1),
        ("體育館", "體育館", "基隆市", "安樂區", "安一路360號", "osm", 2),
    ]
    con.register("r", pd.DataFrame(rows, columns=["key", "name", "county", "town", "base", "source", "n"]))
    con.execute("CREATE TABLE bldg_names AS SELECT * FROM r")
    return con


def test_search_orders_exact_alias_and_trades():
    con = _con()
    got = names.search(con, "台北 之星")  # 正規化：去空白、台→臺
    assert [x["addr"] for x in got] == ["臺北市大安區忠孝東路三段252號", "臺北市大同區民樂街1號"]  # 人工別名優先
    assert [x["name"] for x in names.search(con, "遠雄")] == ["遠雄首府", "遠雄新都"]  # 實價筆數多的優先
    assert names.search(con, "遠") == []  # 太短不找


def test_resolve_only_when_unambiguous():
    con = _con()
    assert names.resolve(con, "台北之星") == ("台北之星", "臺北市大安區忠孝東路三段252號")  # 同名時人工別名優先
    assert names.resolve(con, "遠雄首府") == ("遠雄首府", "臺北市中山區林森北路587號")
    assert names.resolve(con, "體育館") is None  # 同名好幾棟：不猜
    assert names.resolve(con, "遠雄") is None  # 只有部分相符：不算
    assert names.resolve(duckdb.connect(), "遠雄首府") is None  # 沒有名稱表


def test_presale_address_cleanup():
    assert names.MULTI_NO.sub(r"\1號", "臺北市大同區寧夏路144、146、148號") == "臺北市大同區寧夏路144號"
    assert names.ODD_BASE.search("臺泥段14地號") and names.ODD_BASE.search("泰安二街與茄苳路一段轉角171號")
    assert not names.ODD_BASE.search("忠孝東路三段252號")


def test_build_after_unfinished_result(monkeypatch):
    """呼叫端留下沒讀完的查詢結果（fetchone）時也要能建表（DuckDB 2.0 會拒絕同一連線的 register）。"""
    con = duckdb.connect()
    con.execute("CREATE TABLE osm_buildings (uid VARCHAR, name VARCHAR)")
    con.execute("CREATE TABLE door_osm (osm_uid VARCHAR, county VARCHAR, town VARCHAR, base VARCHAR)")
    con.execute("CREATE TABLE door_trade (county VARCHAR, town VARCHAR, base VARCHAR, n INT)")
    con.execute("INSERT INTO osm_buildings VALUES ('w1', '遠雄首府')")
    con.execute("INSERT INTO door_osm VALUES ('w1', '臺北市', '中山區', '林森北路587號')")
    empty = pd.DataFrame(columns=["name", "county", "town", "base"])
    monkeypatch.setattr(names, "_presale", lambda: empty)
    monkeypatch.setattr(names, "_aliases", lambda: empty)
    con.execute("SELECT count(*) FROM range(10)").fetchone()  # 沒讀完
    assert names.build(con) == 1
    assert names.resolve(con, "遠雄首府") == ("遠雄首府", "臺北市中山區林森北路587號")


def test_uid_aliases(monkeypatch, tmp_path, capsys):
    """別名表「建物」欄：寫進 bldg_name_uid；地址空白的不進名稱搜尋；對不到建物的編號列出來。"""
    f = tmp_path / "names.csv"
    f.write_text("名稱,地址,建物\n某建案,臺北市大安區某路1號\n某大樓,,osm:w1\n某大樓,,osm:w1\n舊編號,,tp:9\n",
                 encoding="utf-8")
    monkeypatch.setattr(names, "CURATED", f)
    monkeypatch.setattr(names, "_presale", lambda: pd.DataFrame(columns=["name", "county", "town", "base"]))
    assert names._aliases()["name"].tolist() == ["某建案"]
    con = duckdb.connect()
    con.execute("CREATE TABLE osm_buildings (uid VARCHAR, name VARCHAR)")
    con.execute("CREATE TABLE door_osm (osm_uid VARCHAR, county VARCHAR, town VARCHAR, base VARCHAR)")
    con.execute("CREATE TABLE door_trade (county VARCHAR, town VARCHAR, base VARCHAR, n INT)")
    con.execute("INSERT INTO osm_buildings VALUES ('osm:w1', NULL)")
    assert names.build(con) == 1
    assert con.execute("SELECT uid, name FROM bldg_name_uid ORDER BY uid").fetchall() == [
        ("osm:w1", "某大樓"), ("tp:9", "舊編號")]
    assert "tp:9" in capsys.readouterr().out


def test_maybe_name_allows_digits_without_door_number():
    assert names.maybe_name("雙橡園2925") and names.maybe_name("摩天31") and names.maybe_name("台北之星")
    assert names.maybe_name("市政1號院") and names.maybe_name("富邑皇邸23號苑")
    assert not names.maybe_name("市政路27號") and not names.maybe_name("仁平街 99 号") and not names.maybe_name("")
    assert not names.maybe_name("忠孝東路四段100號5樓") and not names.maybe_name("中正東路二段27號之1")


def test_search_dedups_same_name_same_town():
    """同一建案在同一個行政區有多個代表門牌（多棟別名）時，建議清單只列一筆，不佔滿下拉空間。"""
    con = duckdb.connect()
    rows = [
        ("摩天31", "摩天31", "新北市", "淡水區", "新春街180號", "alias", 0),
        ("摩天31", "摩天31", "新北市", "淡水區", "新春街190號", "alias", 0),
        ("摩天31", "摩天31", "新北市", "淡水區", "中山北路一段255號", "alias", 0),
    ]
    con.register("r", pd.DataFrame(rows, columns=["key", "name", "county", "town", "base", "source", "n"]))
    con.execute("CREATE TABLE bldg_names AS SELECT * FROM r")
    assert len(names.search(con, "摩天31")) == 1


def test_build_includes_osm_hotels(monkeypatch):
    """osm_hotels：棟內有門牌用棟內代表門牌，無門牌落點則解析 OSM 地址標籤；同名同址時 osm 優先於 hotel。"""
    con = duckdb.connect()
    con.execute("CREATE TABLE osm_buildings (uid VARCHAR, name VARCHAR)")
    con.execute("CREATE TABLE door_osm (osm_uid VARCHAR, county VARCHAR, town VARCHAR, base VARCHAR)")
    con.execute("CREATE TABLE door_trade (county VARCHAR, town VARCHAR, base VARCHAR, n INT)")
    con.execute("CREATE TABLE osm_hotels (osm_uid VARCHAR, name VARCHAR, raw_addr VARCHAR)")
    con.execute("INSERT INTO osm_buildings VALUES ('osm:1', '某轉運站'), ('osm:2', '某獨棟飯店')")
    con.execute("INSERT INTO door_osm VALUES ('osm:1', '臺北市', '信義區', '某路10號'), ('osm:2', '臺北市', '中山區', '某路20號')")
    con.execute("""INSERT INTO osm_hotels VALUES
        ('osm:1', '某共構飯店', ''),
        ('osm:2', '某獨棟飯店', ''),
        ('osm:3', '無門牌點位飯店', '臺北市中正區某路12號')""")
    empty = pd.DataFrame(columns=["name", "county", "town", "base"])
    monkeypatch.setattr(names, "_presale", lambda: empty)
    monkeypatch.setattr(names, "_aliases", lambda: empty)
    monkeypatch.setattr(names, "_uid_aliases", lambda: pd.DataFrame(columns=["uid", "name"]))
    assert names.build(con) == 4
    assert names.resolve(con, "某共構飯店") == ("某共構飯店", "臺北市信義區某路10號")
    assert names.resolve(con, "無門牌點位飯店") == ("無門牌點位飯店", "臺北市中正區某路12號")
    # 某共構飯店標成 hotel，某獨棟飯店保留 osm
    srcs = dict(con.execute("SELECT name, source FROM bldg_names").fetchall())
    assert srcs["某共構飯店"] == "hotel" and srcs["某獨棟飯店"] == "osm"


def test_build_hover_names(monkeypatch):
    """地圖 Hover 用的名稱建庫時先算好：人工別名 > 預售建案 > OSM 名稱；飯店點位不算；OSM 自己有名稱的不收。"""
    con = duckdb.connect()
    con.execute("CREATE TABLE osm_buildings (uid VARCHAR, name VARCHAR)")
    con.execute("CREATE TABLE door_osm (osm_uid VARCHAR, county VARCHAR, town VARCHAR, base VARCHAR)")
    con.execute("CREATE TABLE door_trade (county VARCHAR, town VARCHAR, base VARCHAR, n INT)")
    con.execute("CREATE TABLE osm_hotels (osm_uid VARCHAR, name VARCHAR, raw_addr VARCHAR)")
    con.execute("CREATE TABLE addresses (county VARCHAR, town VARCHAR, base VARCHAR, bldg_uid VARCHAR)")
    con.execute("INSERT INTO osm_buildings VALUES ('osm:1', NULL), ('osm:2', '某大樓'), ('osm:3', NULL)")
    con.execute("""INSERT INTO door_osm VALUES ('osm:1', '臺北市', '信義區', '某路1號'), ('osm:1', '臺北市', '信義區', '某路2號'),
        ('osm:2', '臺北市', '信義區', '某路3號'), ('osm:3', '臺北市', '信義區', '某路4號')""")
    con.execute("INSERT INTO osm_hotels VALUES ('osm:3', '某飯店', '')")
    con.execute("""INSERT INTO addresses VALUES ('臺北市', '信義區', '某路1號', 'tp:1'), ('臺北市', '信義區', '某路3號', 'tp:2'),
        ('臺北市', '信義區', '某路4號', 'tp:3'), ('臺北市', '信義區', '某路2號', NULL)""")
    cols = ["name", "county", "town", "base"]
    monkeypatch.setattr(names, "_presale", lambda: pd.DataFrame(
        [("預售名", "臺北市", "信義區", "某路1號")] * 3, columns=cols))
    monkeypatch.setattr(names, "_aliases", lambda: pd.DataFrame([("別名", "臺北市", "信義區", "某路2號")], columns=cols))
    monkeypatch.setattr(names, "_uid_aliases", lambda: pd.DataFrame(columns=["uid", "name"]))
    names.build(con)
    assert con.execute("SELECT uid, name FROM hover_names ORDER BY uid").fetchall() == [
        ("osm:1", "別名"), ("tp:1", "預售名"), ("tp:2", "某大樓")]


def test_hover_name_tie_prefers_more_rows():
    """同分的名稱取門牌資料筆數多的那個（整排都叫「某新村」，其中一戶是幼兒園）；筆數也一樣才照名稱排，結果固定。"""
    con = duckdb.connect()
    con.execute("CREATE TABLE osm_buildings (uid VARCHAR, name VARCHAR)")
    con.execute("CREATE TABLE door_osm (osm_uid VARCHAR, county VARCHAR, town VARCHAR, base VARCHAR)")
    con.execute("CREATE TABLE addresses AS SELECT '臺北市' AS county, '信義區' AS town, '某路' || i || '號' AS base, 'tp:1' AS bldg_uid "
                "FROM range(1, 4) t(i)")
    con.execute("""CREATE TABLE bldg_names AS SELECT * FROM (VALUES ('A幼兒園', '臺北市', '信義區', '某路1號', 'osm', 0),
        ('某新村', '臺北市', '信義區', '某路2號', 'osm', 0), ('某新村', '臺北市', '信義區', '某路3號', 'osm', 0))
        t(name, county, town, base, source, n)""")
    names.build_hover(con)
    assert con.execute("SELECT uid, name FROM hover_names").fetchall() == [("tp:1", "某新村")]
