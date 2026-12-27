"""DuckDB → 部署用 Parquet（data/serve/<表>/part-*.parquet）。

Vercel 上傳單一檔案上限 100 MB，資料庫（1.1 GB）放不上去；改成每張表切成 80 MB 左右的 Parquet，
伺服器在部署環境用 DuckDB 直接讀這些檔案（見 db.connect）。
每張表依查詢最常用的欄位排序，讓 Parquet 的 row group 統計值可以跳過不相關的區塊。
部署檔有大小上限，所以經緯度存單精度（約 1 m）、外框座標取到小數 WKB_DECIMALS 位；資料庫本身保留原精度。
網站只用座標做範圍篩選、算距離與畫圖，不比對座標是否相等，這個精度不影響查詢結果。

用法：uv run python -m sitefloor.export   （所有建庫步驟之後；要先停掉 server）
"""

import shutil
from pathlib import Path

import numpy as np
import pyarrow as pa
import shapely

from sitefloor.db import connect

SERVE_DIR = Path(__file__).resolve().parent.parent / "data" / "serve"
FILE_SIZE = "80MB"
FLOAT_COLS = {"lon", "lat", "minlon", "minlat", "maxlon", "maxlat"}
# 外框座標的小數位數：建物 6 位（約 0.1 m）；災害潛勢圖原始解析度數十公尺，5 位（約 1 m）
WKB_DECIMALS = {"bldg_geo": 6, "osm_buildings": 6, "osm_parts": 6, "hazard_zones": 5}

# 租賃的價格、面積不放上網站（租金＋門牌會指向現任房客），只留樓層等建物資料
SALE_ONLY = "CASE WHEN kind <> '租賃' THEN \"{c}\" END"
EXPR = {"trades": {c: SALE_ONLY.format(c=c) for c in ("total_price", "unit_price", "park_price", "note")}
                  | {c: "round(" + SALE_ONLY.format(c=c) + ", 1)::FLOAT" for c in ("total_area", "main_area")}}

# 空間表用較小的 row group，讓 bbox 查詢可以跳過更多不相干的區塊
ROW_GROUP_SIZES = {"buildings": 25000, "bldg_geo": 25000, "osm_buildings": 25000, "hazard_zones": 25000, "pillars": 25000}
# 從現有表額外匯出的檢索用精簡表：輸出目錄名 → 來源表名
SOURCE_TABLE = {"osm_meta": "osm_buildings", "bldg_geo": "buildings"}

# 表 → (欄位, 排序)；欄位 None＝全部
TABLES = {
    "addresses": (None, "base, county, town"),
    # 不含外框 wkb、依 uid 排序：查地址與點選建物用。外框另存 bldg_geo、依位置排序：地圖依範圍查詢可以跳過不相干的區塊
    "buildings": (
        ("uid, county, source, floors_above, floors_below, structure, btype, year, year_kind, lon, lat, "
         "minlon, minlat, maxlon, maxlat, permit_no, annex"),
        "uid",
    ),
    "bldg_geo": (
        "uid, source, floors_above, annex, minlon, minlat, maxlon, maxlat, wkb",
        "floor(minlat / 0.02), floor(minlon / 0.02), minlon, minlat",
    ),
    "trades": (
        ("county, town, base, floor, total_floors, structure, btype, built_year, trade_date, source, kind, "
         "total_price, unit_price, park_price, note, park_n, bldg_n, total_area, main_area"),
        "base, county, town",
    ),
    "door_trade": (None, "county, town, base"),
    "trade_doors": (None, "county, town, prefix, num"),
    "same_bldg": (None, "base, county, town"),
    "trade_pts": (None, "county, gy, gx"),
    "roads": (None, "county, town, road"),
    "road_pts": (None, "county, town, road"),
    "pick_towns": (None, "county, n DESC"),
    "pillars": (None, "floor(lat / 0.02), floor(lon / 0.02), lat, lon"),
    "bldg_names": (None, "key"),
    "bldg_name_uid": (None, "uid"),
    "hover_names": (None, "uid"),
    "coverage": (None, "county"),
    "permits": (None, "base, county, town"),
    "tp_build_permits": (None, "build_permit_no"),
    "permit_area": (None, "permit_no, county"),
    "door_ratio": (None, "base, county, town"),
    "osm_buildings": (None, "floor(minlat / 0.02), floor(minlon / 0.02), minlon, minlat"),
    # 不含外框 wkb、依 uid 排序：給查地址與點選建物（WHERE uid = ?）秒跳區塊，不必掃 40 MB 的 osm_buildings
    "osm_meta": (
        ("uid, name, building, levels, trade_floors, height, minlon, maxlon, minlat, maxlat, "
         "curated_floors, curated_height, permit_floors"),
        "uid",
    ),
    "osm_parts": (None, "parent_uid"),
    "door_osm": (None, "base, county, town"),
    "corrections": (None, "base, county, town"),
    "same_osm": (None, "base, county, town"),
    "door_risk": (None, "base, county, town"),
    "risk_coverage": (None, "kind, county"),
    "hazard_zones": (None, "kind, floor(minlat / 0.05), floor(minlon / 0.05), minlon, minlat"),
    "stats_price": (None, "county, town, grp, per, t"),
    "stats_bldg": (None, "county, town, dim"),
    "stats_risk": (None, "county, town"),
}


def round_wkb(wkbs: list, decimals: int) -> list:
    """WKB 外框的座標四捨五入到 decimals 位（重複的小數位數壓縮得比較好）；None 照舊。"""
    g = shapely.from_wkb(wkbs)
    return list(shapely.to_wkb(shapely.transform(g, lambda xy: np.round(xy, decimals))))


def main():
    con = connect()
    # 多執行緒寫檔會打亂 row group 的順序（每塊的值域互相重疊，查詢就無法跳過不相關的區塊）；單執行緒才照 ORDER BY 寫出
    con.execute("SET threads = 1")
    have = {t for (t,) in con.execute("SELECT table_name FROM information_schema.tables").fetchall()}
    # 先寫到 serve.new，全部成功才換上：中途失敗（記憶體、磁碟滿）時 data/serve 仍是上一版完整的資料
    tmp = SERVE_DIR.with_name(f"{SERVE_DIR.name}.new")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    try:
        total = _export_all(con, have, tmp)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    old = SERVE_DIR.with_name(f"{SERVE_DIR.name}.old")
    shutil.rmtree(old, ignore_errors=True)
    if SERVE_DIR.exists():
        SERVE_DIR.rename(old)
    tmp.rename(SERVE_DIR)
    shutil.rmtree(old, ignore_errors=True)
    print(f"  合計 {total / 1e6:.0f} MB → {SERVE_DIR}")


def _export_all(con, have: set[str], dest: Path) -> int:
    """每張表匯出到 dest/<表>/；回傳總大小（bytes）。"""
    total = 0
    for t, (cols, order) in TABLES.items():
        src_t = SOURCE_TABLE.get(t, t)
        if src_t not in have:
            print(f"  {t}：資料庫裡沒有，略過")
            continue
        out = dest / t
        all_cols = [
            c for (c,) in con.execute("SELECT column_name FROM duckdb_columns() WHERE table_name = ?", [src_t]).fetchall()]
        names = [c.strip() for c in cols.split(",") if c.strip() in all_cols] if cols else all_cols
        expr = EXPR.get(t, {})
        select = ", ".join(f'{expr[c]} AS "{c}"' if c in expr else f'"{c}"::FLOAT AS "{c}"' if c in FLOAT_COLS
                           else f'"{c}"' for c in names)
        src = f"(SELECT {select} FROM {src_t} ORDER BY {order})"
        if t in WKB_DECIMALS:
            tbl = con.sql(src).arrow()
            if hasattr(tbl, "read_all"):  # 新版 DuckDB 回傳 RecordBatchReader
                tbl = tbl.read_all()
            i = tbl.schema.get_field_index("wkb")
            tbl = tbl.set_column(i, "wkb", pa.array(round_wkb(tbl.column(i).to_pylist(), WKB_DECIMALS[t]), pa.binary()))
            con.register("export_tbl", tbl)
            src = "export_tbl"
        rg = ROW_GROUP_SIZES.get(t, 100000)
        con.execute(f"""COPY {src}
                        TO '{out}' (FORMAT parquet, COMPRESSION zstd, FILE_SIZE_BYTES '{FILE_SIZE}',
                                    ROW_GROUP_SIZE {rg})""")
        if src == "export_tbl":
            con.unregister("export_tbl")
        files = sorted(out.glob("*.parquet"))
        size = sum(f.stat().st_size for f in files)
        total += size
        biggest = max(f.stat().st_size for f in files)
        print(f"  {t:14s} {len(files)} 檔  {size / 1e6:7.1f} MB（最大單檔 {biggest / 1e6:.1f} MB）")
    return total


if __name__ == "__main__":
    main()
