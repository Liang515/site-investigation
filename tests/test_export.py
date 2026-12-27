import duckdb
import pytest

from sitefloor import export


def _setup(monkeypatch, tmp_path, tables):
    con = duckdb.connect()
    con.execute("CREATE TABLE coverage AS SELECT '臺北市' AS county, 10 AS doors")
    con.execute("CREATE TABLE trades AS SELECT * FROM (VALUES ('臺北市', '買賣', 100), ('臺北市', '租賃', 2)) t(county, kind, total_price)")
    monkeypatch.setattr(export, "connect", lambda: con)
    monkeypatch.setattr(export, "SERVE_DIR", tmp_path / "serve")
    monkeypatch.setattr(export, "TABLES", tables)
    monkeypatch.setattr(export, "EXPR", {"trades": {"total_price": export.SALE_ONLY.format(c="total_price")}})
    old = tmp_path / "serve" / "old_table"
    old.mkdir(parents=True)
    (old / "x.parquet").write_text("上一版")
    return tmp_path / "serve"


def test_export_replaces_serve_dir(monkeypatch, tmp_path):
    serve = _setup(monkeypatch, tmp_path, {"coverage": (None, "county"), "trades": (None, "county")})
    export.main()
    assert sorted(p.name for p in serve.iterdir()) == ["coverage", "trades"]  # 上一版整個換掉
    assert not (tmp_path / "serve.new").exists() and not (tmp_path / "serve.old").exists()
    prices = duckdb.sql(f"SELECT kind, total_price FROM '{serve}/trades/*.parquet' ORDER BY kind").fetchall()
    assert prices == [("租賃", None), ("買賣", 100)]  # 租賃價格不匯出


def test_export_failure_keeps_previous(monkeypatch, tmp_path):
    serve = _setup(monkeypatch, tmp_path, {"coverage": (None, "county"), "trades": (None, "沒有這個欄位")})
    with pytest.raises(duckdb.Error):
        export.main()
    assert (serve / "old_table" / "x.parquet").read_text() == "上一版"  # 中途失敗：上一版完整保留
    assert not (tmp_path / "serve.new").exists()


def test_export_derived_osm_meta(monkeypatch, tmp_path):
    con = duckdb.connect()
    con.execute("""CREATE TABLE osm_buildings (uid VARCHAR, name VARCHAR, levels INT, wkb BLOB)""")
    con.execute("INSERT INTO osm_buildings VALUES ('osm:2', 'B', 5, NULL), ('osm:1', 'A', 10, NULL)")
    monkeypatch.setattr(export, "connect", lambda: con)
    monkeypatch.setattr(export, "SERVE_DIR", tmp_path / "serve")
    monkeypatch.setattr(export, "TABLES", {"osm_meta": ("uid, name, levels", "uid")})
    monkeypatch.setattr(export, "SOURCE_TABLE", {"osm_meta": "osm_buildings"})
    export.main()
    rows = duckdb.sql(f"SELECT uid, name, levels FROM '{tmp_path / 'serve'}/osm_meta/*.parquet'").fetchall()
    assert rows == [("osm:1", "A", 10), ("osm:2", "B", 5)]


def test_export_splits_city_buildings(monkeypatch, tmp_path):
    """市府建物圖拆成兩張：buildings 依編號排序、不含外框；bldg_geo 只放地圖要的欄位、依位置排序。"""
    import shapely

    con = duckdb.connect()
    con.execute("""CREATE TABLE buildings (uid VARCHAR, county VARCHAR, source VARCHAR, floors_above INT, year INT,
                   minlon DOUBLE, minlat DOUBLE, maxlon DOUBLE, maxlat DOUBLE, wkb BLOB, annex BOOLEAN)""")
    for uid, x, y in (("tc:1", 121.5, 25.0), ("tc:2", 120.6, 24.1), ("tc:3", 121.5, 25.001)):
        con.execute("INSERT INTO buildings VALUES (?, '臺中市', 'city', 5, 2000, ?, ?, ?, ?, ?, false)",
                    [uid, x, y, x + .001, y + .001, shapely.to_wkb(shapely.box(x, y, x + .001, y + .001))])
    monkeypatch.setattr(export, "connect", lambda: con)
    monkeypatch.setattr(export, "SERVE_DIR", tmp_path / "serve")
    monkeypatch.setattr(export, "TABLES", {t: export.TABLES[t] for t in ("buildings", "bldg_geo")})
    export.main()
    meta = duckdb.sql(f"SELECT * FROM '{tmp_path}/serve/buildings/*.parquet'")
    geo = duckdb.sql(f"SELECT * FROM '{tmp_path}/serve/bldg_geo/*.parquet'")
    assert "wkb" not in meta.columns and {"uid", "year", "minlon", "maxlat", "annex"} <= set(meta.columns)
    assert set(geo.columns) == {"uid", "source", "floors_above", "annex", "minlon", "minlat", "maxlon", "maxlat", "wkb"}
    assert [r[0] for r in meta.fetchall()] == ["tc:1", "tc:2", "tc:3"]
    assert geo.limit(1).fetchall()[0][0] == "tc:2"  # 由南到北
