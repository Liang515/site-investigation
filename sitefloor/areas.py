"""建物面積：使用執照的總樓地板面積、實價登錄算出的公設比。

- permit_area：一列＝一張使照（county, permit_no）的總樓地板面積 m²、棟數（新北的資料沒有棟數欄，留空）、
  各樓層面積（floor_areas，文字；只有臺北的資料有逐層面積）。
  各縣市的數字都是整張使照合計，含地下層、屋突；臺北的資料沒有總數，用各樓層面積加總。
  臺南的清冊沒有面積，依使照字號向臺南使照資料取（只有 100 年後、有管委會的公寓大廈）。
  變更使用、雜項使照的面積常是空白或只有變更的那一戶：改用同門牌、同樓層的原使照面積。
  和「建築面積 × 總層數」差太多的（原始資料誤植、只列局部樓層）不採用。
- door_ratio：一列＝一個門牌在某個總樓層下的公設比（%，各筆買賣的中位數）與筆數。
  公設比＝1 −（主建物＋附屬建物＋陽台）÷（建物總面積 − 車位面積）。
  只算分層的型態（透天、農舍、工廠、店面、車位不算）；有車位但沒申報車位面積的算不準，不採用。
  依總樓層分開存，查詢時只取和建物樓層相同的：原址改建前的舊成交、隔壁棟的成交不會混進來。

用法：uv run python -m sitefloor.areas   （trades、permits 之後；要先停掉 server）
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

import duckdb

from sitefloor.db import connect

if TYPE_CHECKING:
    import pandas as pd

PERMIT_COUNTIES = {"臺北市", "新北市", "新竹市", "臺南市"}  # 使照有總樓地板面積的縣市
SANE = (0.15, 3.0)  # 總樓地板面積 ÷（建築面積 × 地上＋地下層數）的合理範圍（中位數 0.9–1.0）
MIN_LEVEL = 10  # 沒有建築面積可比時（新竹市），平均每層小於這個數（m²）的多半是局部增建或誤植
RATIO_TYPES = "公寓|華廈|住宅大樓|套房|辦公商業大樓|廠辦"
RATIO_MAX = 0.6  # 超過的多半是面積申報錯誤

RATIO_SQL = f"""
CREATE OR REPLACE TABLE door_ratio AS
WITH t AS (
    SELECT county, town, base, total_floors AS floors,
           1 - (main_area + coalesce(aux_area, 0)) / nullif(total_area - coalesce(park_area, 0), 0) AS r
    FROM trades
    WHERE kind = '買賣' AND town IS NOT NULL AND base LIKE '%號' AND total_floors IS NOT NULL
      AND main_area > 0 AND total_area > coalesce(park_area, 0) AND regexp_matches(coalesce(btype, ''), '{RATIO_TYPES}')
      AND (coalesce(park_n, 0) = 0 OR park_area > 0)
)
SELECT county, town, base, floors, round(100 * greatest(median(r), 0), 1)::FLOAT AS ratio, count(*)::INTEGER AS n
FROM t WHERE r BETWEEN -0.005 AND {RATIO_MAX} GROUP BY ALL
"""


def permit_areas(df: pd.DataFrame) -> pd.DataFrame:
    """使照門牌列（permits.SOURCES 的輸出）→ 每張使照一列：county, permit_no, total_area, bldg_n, floor_areas。"""
    import pandas as pd

    df = df[df.permit_no.notna()].copy()
    df["town"] = df.town.fillna("")
    area = pd.to_numeric(df.total_area)
    levels = pd.to_numeric(df.floors_above).fillna(0) + pd.to_numeric(df.floors_below).fillna(0)
    k = area / (pd.to_numeric(df.bldg_area) * levels.where(levels > 0))
    df["total_area"] = area.where(k.between(*SANE) | (k.isna() & (area >= MIN_LEVEL * levels.clip(lower=1))))
    other = df.permit_no.str.contains("變|雜")
    main = df[~other & (df.total_area > 0)]
    key = ["county", "permit_no"]
    # 新北有重複的照號：面積不一致時分不出是哪一張，不採用
    g = main.groupby(key)
    cols = {c: (c, "first") for c in ("total_area", "bldg_n", "floor_areas")}
    out = g.agg(**cols)[g.total_area.nunique() == 1]
    out = out.reset_index()
    # 變更使用、雜項：找同門牌、同樓層、不比它新的原使照
    door = ["county", "town", "base", "floors_above"]
    j = df.loc[other, [*key, "town", "base", "floors_above", "year"]].merge(
        main.merge(out[key], on=key)[[*door, "year", "total_area", "bldg_n", "floor_areas"]], on=door, suffixes=("", "_m"))
    j = j[~(j.year_m > j.year)].sort_values("year_m", na_position="first").drop_duplicates([*key, "town", "base"], keep="last")
    g = j.groupby(key)
    alt = g.agg(**cols)[g.total_area.nunique() == 1]
    return pd.concat([out, alt.reset_index()], ignore_index=True).astype({"total_area": float, "bldg_n": "Int16"})


def area_fields(total_area, bldg_n, permit_no, floor_areas=None) -> dict:
    """查詢結果的總樓地板面積與各樓層面積欄位；沒有面積時回空 dict。"""
    if total_area is None or math.isnan(total_area):
        return {}
    scope = "整張使照合計，" if bldg_n is None else "" if int(bldg_n) == 1 else f"{int(bldg_n)} 棟合計，"
    out = {"total_area": round(float(total_area), 1), "total_area_note": f"使用執照 {permit_no}，{scope}含地下層與屋突"}
    return out | ({"floor_areas": floor_areas} if isinstance(floor_areas, str) else {})


def permit_total(con: duckdb.DuckDBPyConnection, county: str | None, permit_no: str | None) -> dict:
    """一張使照的總樓地板面積欄位（見 area_fields）；部署檔還沒有 permit_area 時回空 dict。"""
    if not county or not permit_no:
        return {}
    try:
        # 用 * 取欄位：舊部署檔沒有 floor_areas 也能查
        cur = con.execute("SELECT * EXCLUDE (county, permit_no) FROM permit_area WHERE permit_no = ? AND county = ? LIMIT 1",
                          [permit_no, county])
        r = cur.fetchone()
    except duckdb.CatalogException:
        return {}
    return area_fields(**dict(zip([c[0] for c in cur.description], r)), permit_no=permit_no) if r else {}


def building_ratio(con: duckdb.DuckDBPyConnection, doors: list[tuple], floors: int | None) -> dict:
    """棟內門牌（county, town, base）合併的公設比：總樓層和本棟相同的各門牌，以筆數加權取中位數。
    之號自己沒有時退回主號（和查地址一致）；幾個之號退到同一個主號時只算一次。"""
    if not doors or floors is None:
        return {}
    try:
        rows = con.execute("""
            WITH d AS (SELECT DISTINCT unnest(?::VARCHAR[]) AS county, unnest(?::VARCHAR[]) AS town,
                                       unnest(?::VARCHAR[]) AS base),
            k AS (SELECT *, base AS orig, 0 AS pri FROM d
                  UNION ALL SELECT county, town, regexp_replace(base, '之\\d+號$', '號'), base, 1
                  FROM d WHERE regexp_matches(base, '之\\d+號$')),
            m AS (SELECT k.county, k.town, k.base, r.ratio, r.n FROM k JOIN door_ratio r USING (county, town, base)
                  WHERE r.floors = ? QUALIFY k.pri = min(k.pri) OVER (PARTITION BY k.county, k.town, k.orig))
            SELECT ratio, n FROM (SELECT DISTINCT * FROM m) ORDER BY 1""", [*([d[i] for d in doors] for i in range(3)), int(floors)]).fetchall()
    except duckdb.CatalogException:
        return {}
    total = sum(n for _, n in rows)
    seen = 0
    for ratio, n in rows:
        seen += n
        if seen * 2 >= total:
            return {"public_ratio": round(float(ratio), 1), "public_ratio_n": int(total)}
    return {}


def fetch_tainan():
    """臺南使照缺檔時補下載（平常由每週更新下載）；失敗時照常建表，只是少了臺南的面積。"""
    from sitefloor.permits import RAW
    from sitefloor.update import PERMITS, download

    for name, (_ds, url) in PERMITS.items():
        if name.startswith("tn_use_") and not (RAW / name).exists():
            try:
                download(url, RAW / name)
            except OSError as e:
                print(f"  臺南使照 {name} 下載失敗，略過（{e}）")


def main():
    import pandas as pd

    from sitefloor.permits import SOURCES, fill_town

    fetch_tainan()
    rows = pd.DataFrame([r for f in SOURCES.values() for r in f()])
    con = connect(write=True)
    pa = permit_areas(fill_town(con, rows))  # 補區：原使照與變更使照一張有寫區、一張沒寫時才對得上
    con.register("pa", pa)
    con.execute("CREATE OR REPLACE TABLE permit_area AS SELECT * FROM pa")
    con.execute(RATIO_SQL)
    for c, n in con.execute("SELECT county, count(*) FROM permit_area GROUP BY 1 ORDER BY 2 DESC").fetchall():
        print(f"  總樓地板面積：{c} {n:,} 張使照")
    n, doors, p50 = con.execute(
        "SELECT sum(n), count(DISTINCT (county, town, base)), median(ratio) FROM door_ratio").fetchall()[0]
    print(f"  公設比：{doors:,} 門牌、{n or 0:,} 筆買賣，中位數 {p50}%")
    con.close()


if __name__ == "__main__":
    main()
