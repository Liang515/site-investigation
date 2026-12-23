import os
from pathlib import Path

import duckdb

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "db" / "sitefloor.duckdb"
# 部署用 Parquet（export.py 產生）；Vercel 上或設 SITEFLOOR_PARQUET=1 時讀這裡
SERVE_DIR = Path(__file__).resolve().parent.parent / "data" / "serve"

SCHEMA = """
CREATE TABLE IF NOT EXISTS buildings (
    uid VARCHAR PRIMARY KEY, county VARCHAR, source VARCHAR,
    floors_above SMALLINT, floors_below SMALLINT,
    structure VARCHAR, btype VARCHAR, year SMALLINT, year_kind VARCHAR,
    lon DOUBLE, lat DOUBLE, minlon DOUBLE, minlat DOUBLE, maxlon DOUBLE, maxlat DOUBLE,
    wkb BLOB,
    permit_no VARCHAR,  -- 臺北建照套繪圖的建照號（同一張建照常拆成好幾個外框）
    annex BOOLEAN  -- 同一張建照拆出來的小外框（附屬建物）：套繪圖只記整張建照的最高樓層，不能當成它的樓層
);
CREATE TABLE IF NOT EXISTS addresses (
    county VARCHAR, town VARCHAR, base VARCHAR, "full" VARCHAR, floor SMALLINT,
    lon DOUBLE, lat DOUBLE,
    bldg_uid VARCHAR, match VARCHAR, dist_m DOUBLE
);
-- 實價登錄（全國批次）與臺北實價週報共用；一列＝一筆交易／租賃
CREATE TABLE IF NOT EXISTS trades (
    county VARCHAR, town VARCHAR, base VARCHAR, "full" VARCHAR, floor SMALLINT,
    total_floors SMALLINT, structure VARCHAR, btype VARCHAR, built_year SMALLINT,
    trade_date DATE, kind VARCHAR, source VARCHAR, raw_address VARCHAR,
    usage VARCHAR, zoning VARCHAR,  -- 主要用途（住家用、商業用…）、都市土地使用分區
    unit_price DOUBLE,  -- 單價（元／m²；租賃為租金單價）
    total_price DOUBLE, park_price DOUBLE,  -- 總價、車位總價（元；租賃為月租金）
    note VARCHAR,  -- 備註（特殊交易、含增建等）
    park_n SMALLINT, park_area DOUBLE,  -- 車位個數（交易筆棟數）、車位面積（m²）
    bldg_n SMALLINT,  -- 建物筆數（交易筆棟數；一筆＝一個建號，不等於戶數）
    total_area DOUBLE, main_area DOUBLE, aux_area DOUBLE  -- 建物總面積（含公設、車位）、主建物、附屬建物＋陽台（m²）
);
-- 舊資料庫補欄位（CREATE TABLE IF NOT EXISTS 不會加新欄位）
ALTER TABLE trades ADD COLUMN IF NOT EXISTS usage VARCHAR;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS zoning VARCHAR;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS unit_price DOUBLE;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS total_price DOUBLE;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS park_price DOUBLE;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS note VARCHAR;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS park_n SMALLINT;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS bldg_n SMALLINT;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS park_area DOUBLE;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS total_area DOUBLE;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS main_area DOUBLE;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS aux_area DOUBLE;
ALTER TABLE buildings ADD COLUMN IF NOT EXISTS permit_no VARCHAR;
ALTER TABLE buildings ADD COLUMN IF NOT EXISTS annex BOOLEAN;
"""


def use_parquet() -> bool:
    return bool(os.environ.get("SITEFLOOR_PARQUET") or os.environ.get("VERCEL"))


def connect(write: bool = False) -> duckdb.DuckDBPyConnection:
    if not write and use_parquet():
        return _connect_parquet()
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(DB_PATH), read_only=not write)
    if write:
        con.execute(SCHEMA)
    return con


def _connect_parquet() -> duckdb.DuckDBPyConnection:
    """記憶體 DuckDB，每張表是指向 data/serve/<表>/*.parquet 的 view（唯讀環境：暫存目錄改到 /tmp）。"""
    # threads=2：查詢多半很小，開滿核心只是多花 CPU 時間（雲端依 CPU 時間計費），速度幾乎不變
    # 部署檔唯讀、不會變：Parquet 中繼資料與讀過的區塊都留在記憶體，不再每次驗證檔案（雲端讀檔比本機慢很多）
    # parquet_metadata_cache 改在連線後用 SET：DuckDB 2.0 在 connect(config=...) 裡傳擴充設定會觸發 autoload
    con = duckdb.connect(config={"temp_directory": "/tmp/duckdb", "home_directory": "/tmp",
                                 "cache_local_files": True,
                                 "validate_external_file_cache": "NO_VALIDATION", "memory_limit": "1500MB",
                                 "threads": 2})
    con.execute("SET parquet_metadata_cache = true")
    tables = sorted(p for p in SERVE_DIR.iterdir() if p.is_dir()) if SERVE_DIR.exists() else []
    if not tables:
        raise FileNotFoundError(f"找不到部署用 Parquet：{SERVE_DIR}（先跑 python -m sitefloor.export）")
    for d in tables:
        con.execute(f"CREATE VIEW {d.name} AS SELECT * FROM read_parquet('{d}/*.parquet')")
    return con
