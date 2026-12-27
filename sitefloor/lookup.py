"""地址 → 建物樓層查詢。單筆與批次共用同一段 SQL（批次一次 join，不逐筆查）。

兩條線索各自比對、最後合併：
- 圖資：addresses（門牌點）→ buildings（建物圖樓層）
- 實價：trades（實價登錄／週報的總樓層、建材、建築完成年）
"""
from __future__ import annotations

import math
import re
from typing import TYPE_CHECKING

import duckdb

if TYPE_CHECKING:
    import pandas as pd

from sitefloor import areas, business, firecode, landmarks, names, permit_split, stats
from sitefloor.address import parse
from sitefloor.derive import (
    BTYPE_UNIT_SKIP,
    CONTRADICT_SQL,
    DOOR_RE,
    NEAR_GRID,
    btype_mode_sql,
    btype_order_sql,
)
from sitefloor.models import MODEL_FLOORS, MODELS

LEVEL_NAME = {1: "完整地址（含樓層）", 2: "門牌號", 3: "主號推估"}
# 鄰居類推估（同巷、附近、同路）的準確率是拿有實價的門牌驗證的；改用使照驗證近年新建物時低很多（docs/permit-validation.md）
NEW_BLDG_NOTE = "近年新建的房子常比周圍的舊房子高，可能低估（以使用執照驗證 2001 年後的新建物，完全相符只有 3–5 成）"

_MATCH = """(q.county = '' OR {t}.county = q.county) AND (q.town = '' OR {t}.town = q.town)"""
# 實價紀錄可能缺鄉鎮（同縣市多區都有此門牌、無法補），此時只比縣市＋門牌
_TMATCH = """(q.county = '' OR t.county = q.county) AND (q.town = '' OR t.town IS NULL OR t.town = q.town)"""

_SQL = f"""
WITH m AS (
    SELECT q.idx, 1 AS lvl, a.* FROM q JOIN addresses a
      ON q.floor IS NOT NULL AND a.base = q.base AND a."full" = q."full" AND {_MATCH.format(t="a")}
    UNION ALL
    SELECT q.idx, 2, a.* FROM q JOIN addresses a ON a.base = q.base AND {_MATCH.format(t="a")}
    UNION ALL
    SELECT q.idx, 3, a.* FROM q JOIN addresses a
      ON q.base_main <> q.base AND a.base = q.base_main AND {_MATCH.format(t="a")}
),
best AS (SELECT * FROM m QUALIFY lvl = min(lvl) OVER (PARTITION BY idx)),
amb AS (SELECT idx, count(DISTINCT county || '/' || town) AS n_town FROM best GROUP BY idx),
per AS (
    SELECT idx, lvl, bldg_uid, count(*) AS n,
           min(CASE match WHEN 'within' THEN 0 WHEN 'nearest' THEN 1 ELSE 2 END) AS mrank,
           min(dist_m) AS dist_m, avg(lon) AS lon, avg(lat) AS lat,
           any_value(county) AS county, any_value(town) AS town
    FROM best GROUP BY idx, lvl, bldg_uid
),
pick AS (
    SELECT * FROM per
    QUALIFY row_number() OVER (PARTITION BY idx ORDER BY (bldg_uid IS NULL), mrank, n DESC) = 1
)
SELECT pick.*, amb.n_town,
       b.floors_above AS b_floors, b.floors_below, b.structure AS b_structure, b.btype AS b_btype,
       b.year AS b_year, b.year_kind AS b_year_kind, b.source AS b_source
FROM pick JOIN amb USING (idx)
LEFT JOIN buildings b ON b.uid = pick.bldg_uid
"""

def latest_mode(col: str) -> str:
    """眾數；筆數相同時取最近一筆成交的（mode() 平手取最先讀到的，不排序的話每次結果不同）。"""
    return f"mode({col} ORDER BY trade_date DESC NULLS LAST, {col})"


# 構造、型態、年份優先只看總樓層相符的成交：原址改建的門牌也有舊屋的成交紀錄
_FIT = "total_floors = fl.fl_floors"
_BTYPE_MODE = f"mode(btype {btype_order_sql()})"
_TRADE_SQL = f"""
WITH m AS (
    SELECT q.idx, 2 AS tlvl, t.* FROM q JOIN trades t ON t.base = q.base AND {_TMATCH}
    UNION ALL
    SELECT q.idx, 3, t.* FROM q JOIN trades t
      ON q.base_main <> q.base AND t.base = q.base_main AND {_TMATCH}
),
best AS (SELECT * FROM m QUALIFY tlvl = min(tlvl) OVER (PARTITION BY idx)),
-- 總樓層眾數：有其他紀錄時不採型態和樓層矛盾的；平手取有記載所在樓層的、再取最近一筆成交、再取較高（與 derive.door_trade 相同，結果固定）
fl AS (
    SELECT idx, total_floors AS fl_floors FROM (
        SELECT idx, total_floors, count(*) AS k, count(floor) AS kf, max(trade_date) AS d,
               bool_and(coalesce({CONTRADICT_SQL}, false)) AS bad FROM best
        WHERE total_floors IS NOT NULL GROUP BY ALL)
    QUALIFY row_number() OVER (PARTITION BY idx ORDER BY bad, k DESC, kf DESC, d DESC NULLS LAST, total_floors DESC) = 1
)
SELECT idx, min(tlvl) AS tlvl, count(*) AS t_n,
       count(DISTINCT county || '/' || coalesce(town, '')) FILTER (WHERE town IS NOT NULL) AS t_ntown,
       any_value(fl.fl_floors) AS t_floors,
       count(DISTINCT total_floors) AS t_nfloors,
       coalesce({latest_mode("structure")} FILTER (WHERE {_FIT}), {latest_mode("structure")}) AS t_structure,
       coalesce({_BTYPE_MODE} FILTER (WHERE {_FIT} AND btype <> '其他'),
                {_BTYPE_MODE} FILTER (WHERE btype <> '其他'), {_BTYPE_MODE}) AS t_btype,
       coalesce({latest_mode("built_year")} FILTER (WHERE {_FIT}), max(built_year)) AS t_year,
       max(trade_date) AS t_last,
       any_value(county) AS t_county, any_value(town) AS t_town,
       string_agg(DISTINCT source, '、') AS t_source
FROM best LEFT JOIN fl USING (idx) GROUP BY idx
"""

# 同棟：查詢門牌所在建物多邊形／同點位的其他門牌實價（derive.py 預先算好）
_SAME_SQL = f"""
SELECT q.idx, s.floors AS s_floors, s.n AS s_n, s.spread AS s_spread, s.method AS s_method, s.btype AS s_btype
FROM q JOIN same_bldg s ON s.base = q.base AND {_MATCH.format(t="s")}
QUALIFY row_number() OVER (PARTITION BY q.idx ORDER BY s.spread, s.n DESC) = 1
"""

# 同巷：同前綴（路巷弄）、同側（單雙號）、±6 號內，排除自己；至少 2 個鄰居且彼此差 ≤1 層
# 留一驗證（2026-11-04，20 萬門牌）：可推估 54%，完全相符 92.7%，差一層內 98.2%
NB_WINDOW, NB_MIN, NB_SPREAD = 6, 2, 1
# 工廠／倉庫的推估準確率較低（留一驗證 2026-11-04）：同棟一致 82%（其他 96%）、
# 同巷 工廠 80%／倉庫 58%（全部 93%）→ 信心各降一級。廠辦（分層出售的工業大樓）與一般建物相當，不降。
# 同巷以「鄰居過半是工廠／倉庫」判斷
FACTORY_PAT = "工廠|倉庫"
_NB_SQL = f"""
WITH qq AS (
    SELECT idx, county, town, base,
           regexp_extract(base, '{DOOR_RE}', 1) AS prefix,
           TRY_CAST(regexp_extract(base, '{DOOR_RE}', 2) AS INTEGER) AS num
    FROM q WHERE regexp_matches(base, '{DOOR_RE}')
)
SELECT qq.idx, round(median(d.floors)) AS nb_floors, count(*) AS nb_n,
       max(d.floors) - min(d.floors) AS nb_spread,
       avg(regexp_matches(coalesce(d.btype, ''), '{FACTORY_PAT}')::int) >= 0.5 AS nb_factory
FROM qq JOIN trade_doors d
  ON d.county = qq.county AND (qq.town = '' OR d.town = qq.town) AND d.prefix = qq.prefix
 AND d.num % 2 = qq.num % 2 AND abs(d.num - qq.num) <= {NB_WINDOW} AND d.base <> qq.base
GROUP BY qq.idx
HAVING count(*) >= {NB_MIN} AND max(d.floors) - min(d.floors) <= {NB_SPREAD}
"""

# 附近實價：門牌點 NEAR_M 公尺內最近 NEAR_K 個有實價的門牌（至少 NEAR_MIN 個），取總樓層眾數。
# 留一驗證（2026-11-10，現行邏輯查不到的 9,226 門牌，3/4 是透天）：全部一致 完全相符 91%、差一層內 97% → 中；
# 眾數占 70–99% 完全相符 64%、差一層內 83% → 低；不到 70% 只有 4 成，不推估
NEAR_M, NEAR_K, NEAR_MIN, NEAR_SHARE = 100, 7, 3, 0.7
_NEAR_SQL = f"""
WITH g AS (
    SELECT idx, county, lon, lat, floor(lat / {NEAR_GRID})::INTEGER AS gy, floor(lon / {NEAR_GRID})::INTEGER AS gx
    FROM qp
),
k AS (
    SELECT g.idx, p.floors,
           111320 * sqrt(power(p.lat - g.lat, 2) + power((p.lon - g.lon) * cos(radians(g.lat)), 2)) AS d
    FROM g JOIN trade_pts p
      ON p.county = g.county AND p.gy BETWEEN g.gy - 1 AND g.gy + 1 AND p.gx BETWEEN g.gx - 1 AND g.gx + 1
    WHERE d <= {NEAR_M}
    QUALIFY row_number() OVER (PARTITION BY g.idx ORDER BY d, p.floors) <= {NEAR_K}
),
m AS (SELECT idx, floors, count(*) AS c, min(d) AS dmin, sum(count(*)) OVER (PARTITION BY idx) AS n FROM k GROUP BY idx, floors)
SELECT idx, floors AS ar_floors, c AS ar_k, n AS ar_n FROM m WHERE n >= {NEAR_MIN}
QUALIFY row_number() OVER (PARTITION BY idx ORDER BY c DESC, dmin, floors DESC) = 1
"""

# 同路：同前綴（路街巷弄）、不分單雙號、±ROAD_WINDOW 號內最近 NEAR_K 個有實價的門牌（至少 NEAR_MIN 個），全部一致才用。
# 不需要座標，給門牌點位資料沒收的縣市用（宜蘭、南投、嘉義市）。
# 留一驗證（2026-11-12，同巷、附近 100 公尺都查不到的 9,307 門牌）：可推估 12%，完全相符 82%、差一層內 92% → 低；
# 宜蘭、南投、嘉義市可推估約 2 成。不一致的只有 46%，不推估
ROAD_WINDOW = 40
_ROAD_SQL = f"""
WITH qq AS (
    SELECT idx, county, town, base,
           regexp_extract(base, '{DOOR_RE}', 1) AS prefix,
           TRY_CAST(regexp_extract(base, '{DOOR_RE}', 2) AS INTEGER) AS num
    FROM q WHERE town <> '' AND regexp_matches(base, '{DOOR_RE}')
),
k AS (
    SELECT qq.idx, d.floors FROM qq JOIN trade_doors d
      ON d.county = qq.county AND d.town = qq.town AND d.prefix = qq.prefix
     AND abs(d.num - qq.num) <= {ROAD_WINDOW} AND d.base <> qq.base
    QUALIFY row_number() OVER (PARTITION BY qq.idx ORDER BY abs(d.num - qq.num), d.num, d.base) <= {NEAR_K}
)
SELECT idx, any_value(floors) AS rd_floors, count(*) AS rd_n FROM k
GROUP BY idx HAVING count(*) >= {NEAR_MIN} AND min(floors) = max(floors)
"""


def _is_factory(*btypes) -> bool:
    return any(not _na(b) and re.search(FACTORY_PAT, str(b)) for b in btypes)


TP_PERMIT_SOURCE = "臺北市建照"

_KMATCH = """(k.county = '' OR {t}.county = k.county) AND (k.town = '' OR {t}.town = k.town)"""

# OSM building 標籤 → 中文建物型態（僅在實價登錄與建物圖都沒有型態時當備援；yes 等泛稱不填）
OSM_BTYPE = {
    "apartments": "集合住宅",
    "house": "透天／住宅", "detached": "透天／住宅", "terrace": "連棟住宅", "semidetached_house": "雙併住宅",
    "residential": "住宅", "dormitory": "宿舍",
    "school": "學校", "university": "學校", "college": "學校", "kindergarten": "學校",
    "hospital": "醫院／醫療", "clinic": "醫院／醫療",
    "hotel": "旅館／飯店", "office": "辦公大樓",
    "commercial": "商業／商場", "retail": "商業／商場", "supermarket": "商業／商場",
    "industrial": "工廠／倉庫", "warehouse": "工廠／倉庫", "factory": "工廠／倉庫",
    "temple": "宗教建築", "church": "宗教建築", "shrine": "宗教建築", "chapel": "宗教建築", "religious": "宗教建築",
    "stadium": "體育場館", "sports_hall": "體育場館", "sports_centre": "體育場館", "grandstand": "體育場館",
    "public": "公共建築", "civic": "公共建築", "government": "公共建築", "library": "公共建築", "museum": "公共建築",
    "train_station": "車站／交通設施", "transportation": "車站／交通設施",
}


def osm_btype(raw) -> str | None:
    """解析 OSM building 標籤（容忍大小寫、空白、分號多值如 yes;office）；泛稱或未知回 None。"""
    if _na(raw):
        return None
    for part in str(raw).lower().split(";"):
        if v := OSM_BTYPE.get(part.strip()):
            return v
    return None


# OSM：門牌落在哪棟 OSM 建物（osm.py 預先算好）；之號沒有點位時退回主號
# 門牌與主號拆成兩列再用等值 join，讓 DuckDB 可以用 Parquet 統計值跳過不相關的區塊
_OSM_SQL_TMPL = f"""
WITH k AS (
    SELECT idx, county, town, base AS b, 0 AS pri FROM q
    UNION ALL SELECT idx, county, town, base_main, 1 FROM q WHERE base_main <> base
)
SELECT k.idx, b.uid AS osm_uid, b.levels AS o_floors, b.permit_floors AS o_permit, b.name AS o_name, b.building AS o_btype
FROM k JOIN door_osm o ON o.base = k.b AND {_KMATCH.format(t="o")}
JOIN {{tbl}} b ON b.uid = o.osm_uid
QUALIFY row_number() OVER (PARTITION BY k.idx ORDER BY k.pri, (b.levels IS NULL)) = 1
"""
_OSM_SQL = _OSM_SQL_TMPL.format(tbl="osm_buildings")
_OSM_META_SQL = _OSM_SQL_TMPL.format(tbl="osm_meta")


# OSM 同棟：同一 OSM 外框內其他門牌的實價（osm.py 預先算好）
_SAME_OSM_SQL = f"""
SELECT q.idx, s.floors AS so_floors, s.n AS so_n, s.spread AS so_spread, s.btype AS so_btype
FROM q JOIN same_osm s ON s.base = q.base AND {_MATCH.format(t="s")}
QUALIFY row_number() OVER (PARTITION BY q.idx ORDER BY s.spread, s.n DESC) = 1
"""

# 人工校正（curated/floor_corrections.csv）：門牌直接指定，或門牌落在指定的 OSM 建物裡
_CORR_SQL = f"""
SELECT idx, c_floors, c_below, c_year, c_source FROM (
    SELECT q.idx, c.floors_above AS c_floors, c.floors_below AS c_below, c.year AS c_year, c.source AS c_source,
           0 AS pri
    FROM q JOIN corrections c ON c.base = q.base AND {_MATCH.format(t="c")}
    UNION ALL
    SELECT q.idx, c.floors_above, c.floors_below, c.year, c.source, 1
    FROM q JOIN door_osm o ON o.base = q.base AND {_MATCH.format(t="o")}
    JOIN corrections c ON c.osm_uid = o.osm_uid
) QUALIFY row_number() OVER (PARTITION BY idx ORDER BY pri) = 1
"""

# 使用執照：門牌直接比對；之號沒有使照時退回主號
_PERMIT_SQL = f"""
WITH k AS (
    SELECT idx, county, town, base AS orig, base AS b, 0 AS pri FROM q
    UNION ALL SELECT idx, county, town, base, base_main, 1 FROM q WHERE base_main <> base
)
SELECT k.idx, p.floors_above AS p_floors, p.floors_below AS p_below, p.structure AS p_structure, p.year AS p_year,
       p.permit_no AS p_no, p.source AS p_source, (k.pri = 0) AS p_exact
FROM k JOIN permits p ON p.base = k.b AND {_KMATCH.format(t="p")} AND NOT p.small
WHERE {permit_split.may_borrow('p', 'k.orig')}
QUALIFY row_number() OVER (PARTITION BY k.idx ORDER BY k.pri, p.year DESC) = 1
"""
# 使照樓層對實價完全相符（2026-11-04）：臺北 95.8%、臺南公寓大廈 94.6% → 高；新北、新竹市 91.6% → 中
PERMIT_HIGH = ("臺北市使用執照", "臺南市公寓大廈清冊")


def _optional(con: duckdb.DuckDBPyConnection, sql: str, cols: list[str]) -> pd.DataFrame:
    """選配的資料表（例如還沒跑 osm.py）不存在時回空表，不讓查詢失敗。"""
    import pandas as pd

    try:
        return con.execute(sql).df()
    except duckdb.CatalogException:
        return pd.DataFrame(columns=cols)


COLUMNS = {
    "input": "輸入地址", "normalized": "標準化地址", "county": "縣市", "town": "鄉鎮市區",
    "floors_above": "地上樓層", "floors_below": "地下樓層", "unit_floor": "所在樓層",
    "structure": "構造", "btype": "建物型態", "btype_source": "型態來源", "year": "年份", "year_kind": "年份類型",
    "source": "資料來源", "level": "比對方式", "confidence": "信心", "note": "說明",
    "t_n": "實價筆數", "lon": "經度", "lat": "緯度",
    # 面積（sitefloor/areas.py）
    "total_area": "總樓地板面積（m²，使照）", "total_area_note": "總樓地板面積說明",
    "floor_areas": "各樓層面積（使照，臺北）",
    "public_ratio": "公設比（%，買賣中位數）", "public_ratio_n": "公設比筆數",
    # 建物風險資訊（sitefloor/risk.py）
    "usage": "主要用途", "usage_floors": "各樓層用途", "usage_source": "用途來源", "zoning": "使用分區",
    "flood500": "淹水潛勢（24小時500mm）", "flood650": "淹水潛勢（24小時650mm）", "liquefaction": "土壤液化潛勢",
    "fault": "活動斷層地質敏感區", "landslide": "山崩與地滑地質敏感區", "debris": "土石流潛勢溪流影響範圍",
    "fire_station": "最近消防分隊", "fire_station_m": "消防分隊直線距離（公尺）",
    "hydrant_m": "最近消防栓直線距離（公尺）", "hydrants_100m": "100公尺內消防栓數",
    "neighbor_m": "最近鄰棟距離（公尺）", "neighbors_10m": "10公尺內鄰棟數",
    # 登記工廠（sitefloor/factory.py）
    "factory_n": "登記工廠數", "factory_ind": "工廠產業類別", "factory_hazard": "製程危害（參考分級）",
    "factory_flags": "特殊危害產品",
    # 營業登記（sitefloor/business.py）：只算現場營業類行業
    "biz_n": "營業登記家數（現場營業類）", "biz_ind": "營業類別（家數、樓層）", "biz_fire": "用火／高風險營業",
    "shed_flag": "疑似鐵皮廠房（需現勘庫板）",
    # 依樓層推定的法定消防設備（sitefloor/firecode.py），不代表實際設置
    "code_sprinkler": "自動撒水（依法推定）", "code_power": "緊急電源（依法推定）",
}
RISK_HAZARDS = ["flood500", "flood650", "liquefaction", "fault", "landslide", "debris"]
NOT_IN_ZONE, NO_MAP = "未在範圍內", "此區無圖資"
_CLEAR_ON_AMBIGUOUS = ["town", "bldg_uid", "floors_above", "floors_below", "structure", "btype", "btype_source",
                       "year", "year_kind", "source", "lon", "lat", "t_n", "osm_uid"]


def _queries(texts: list[str]) -> pd.DataFrame:
    import pandas as pd

    rows = []
    for i, t in enumerate(texts):
        lm = landmarks.resolve(t) if t is not None else None
        a = parse(lm[0] if lm else str(t) if t is not None else "")
        if not a.base.endswith("號"):  # 沒有門牌號就不比對（否則空字串會對到資料裡的殘缺門牌）
            rows.append({"idx": i, "input": t, "county": a.county, "town": a.town or "", "base": a.base,
                         "base_main": None, "full": None, "floor": None, "normalized": f"{a.county}{a.town}{a.base}"})
            continue
        rows.append({
            "idx": i, "input": t, "county": a.county, "town": a.town or "",
            "base": a.base, "base_main": re.sub(r"之\d+(?=號$)", "", a.base) if a.base.endswith("號") else a.base,
            "full": a.full, "floor": a.floor,
            "normalized": f"{a.county}{a.town}{a.full}", "landmark": lm[1] if lm else None,
        })
    cols = ["idx", "input", "county", "town", "base", "base_main", "full", "floor", "normalized", "landmark"]
    return pd.DataFrame(rows, columns=cols).astype({"floor": "Int16"})


def _na(x) -> bool:
    if x is None:
        return True
    if isinstance(x, float):
        return math.isnan(x)
    import pandas as pd

    return bool(pd.isna(x))


def _same_btype(btype, spread, s_floors, floors) -> str | None:
    """同棟實價的建物型態：僅在棟內樓層一致、與最終樓層吻合、且非「其他／店面／套房」時採用，
    避免混棟多邊形、舊屋重建前的歷史成交或一樓店面汙染整棟型態。"""
    if _na(btype) or btype in BTYPE_UNIT_SKIP or _na(spread) or spread != 0:
        return None
    if not _na(floors) and not _na(s_floors) and int(s_floors) != int(floors):
        return None
    return btype


def _rebuilt(p_floors, p_year, p_no, t_floors, t_year, *, p_exact: bool = True, t_exact: bool = True) -> bool:
    """同門牌有非變更使照的新建使用執照：竣工年明顯晚於實價建築完成年且樓層增加，
    代表原址已拆除重建，實價屬於改建前舊建物，不應蓋掉新大樓使照。"""
    if _na(p_floors) or _na(p_year) or _na(t_floors) or _na(t_year):
        return False
    if not p_exact and t_exact:
        return False
    if "變使" in str(p_no or ""):
        return False
    pf, tf = int(p_floors), int(t_floors)
    if int(p_year) <= int(t_year) + 5:
        return False
    return pf >= tf + 2 or (pf > tf and pf >= 1.4 * tf)


def _stale_permit(p_floors, p_year, floors, year) -> bool:
    """使照是改建前舊建物的：樓層和採用的樓層不同，又比現在的建物早 5 年以上。面積、用途、地下樓層、構造都不套用。
    只差樓層的不算：一張使照有好幾棟時只記最高棟的樓層，較矮的棟也適用。"""
    if _na(p_floors) or _na(p_year) or _na(floors) or _na(year):
        return False
    return int(p_floors) != int(floors) and int(year) > int(p_year) + 5


def taller_permit(p_floors, floors) -> bool:
    """使照記的樓層是這棟的兩倍以上：同一張使照裡另一棟高樓的，逐層用途不套用到較矮的這棟（主要用途仍可參考）。"""
    return not _na(p_floors) and not _na(floors) and int(p_floors) >= 2 * int(floors)


def _resolve_btype(r, floors, b_attr: bool, *, skip_trade: bool = False) -> tuple[str | None, str | None]:
    """建物型態優先序：本門牌實價（非「其他」）> 同棟實價 > 建物圖資 > OSM 明確標籤 > 本門牌「其他」。"""
    if not skip_trade and not _na(r.t_btype) and r.t_btype != "其他":
        return r.t_btype, "實價登錄"
    if sb := _same_btype(r.s_btype, r.s_spread, r.s_floors, floors):
        return sb, "同棟實價"
    if sob := _same_btype(r.so_btype, r.so_spread, r.so_floors, floors):
        return sob, "同棟實價"
    if b_attr and not _na(r.b_btype):
        return r.b_btype, "建物圖資"
    if ob := osm_btype(r.o_btype):
        return ob, "OSM"
    if not skip_trade and not _na(r.t_btype):
        return r.t_btype, "實價登錄"
    return None, None


def _resolve(r, covered: set[str]) -> dict:
    """合併圖資與實價兩條線索，決定最終欄位、信心與說明。"""
    has_addr, has_trade = not _na(r.lvl), not _na(r.tlvl)
    # 門牌點位資料沒有、自己也沒有實價的門牌，同巷或同路鄰居一致時仍可推估：宜蘭、南投、嘉義市的點位資料幾乎沒收，
    # 其他縣市也有舊門牌不在點位裡（留一驗證 2026-11-09：這類門牌同巷推估完全相符 92%，和一般門牌相同）。
    # 沒寫鄉鎮市區時鄰居可能跨區，不推估
    nb_only = (not has_addr and not has_trade and not (_na(r.nb_floors) and _na(r.rd_floors))
               and isinstance(r.town_q, str) and r.town_q)
    if not has_addr and not has_trade and not nb_only:
        if r.county_q and r.county_q not in covered:
            return {"confidence": "無", "note": f"{r.county_q}尚未建置"}
        if not str(r.base).endswith("號"):
            return {"confidence": "無", "note": "地址缺少門牌號"}
        return {"confidence": "無", "note": "查無此門牌"}
    if (has_addr and r.n_town > 1) or (has_trade and r.t_ntown > 1):
        n = int(max(r.n_town if has_addr else 0, r.t_ntown if has_trade else 0))
        return {"confidence": "待確認", "note": f"{n} 個行政區都有此門牌，請補鄉鎮市區", "ambiguous": True}

    b_attr = r.mrank == 0 or _na(r.osm_uid)  # 門牌已落在 OSM 建物內時，不跨巷借用鄰近（nearest）建照外框的年份與構造
    rebuilt = _rebuilt(r.p_floors, r.p_year, r.p_no, r.t_floors, r.t_year,
                       p_exact=not _na(r.p_exact) and bool(r.p_exact), t_exact=(r.tlvl == 2))
    t_str = None if rebuilt else r.t_structure
    t_yr = None if rebuilt else r.t_year
    out = {
        "county": r.county if has_addr else r.t_county, "town": r.town if has_addr else r.t_town,
        "floors_below": next((x for x in (r.c_below, r.p_below, r.floors_below if b_attr else None) if not _na(x)), None),
        "structure": next((x for x in (t_str, r.p_structure, r.b_structure if b_attr else None) if not _na(x)), None),
        "year": next((x for x in (r.c_year, t_yr, r.p_year, r.b_year if b_attr else None) if not _na(x)), None),
        "year_kind": "竣工年（人工校正）" if not _na(r.c_year) else "建築完成年" if not _na(t_yr) else (
            "竣工年（使照）" if not _na(r.p_year) else None if (not b_attr or _na(r.b_year)) else r.b_year_kind),
        "level": LEVEL_NAME.get(min((x for x in (r.lvl, r.tlvl) if not _na(x)), default=2)),
    }
    b, t = r.b_floors, None if rebuilt else r.t_floors
    notes = ["門牌點位資料沒有此門牌，請確認門牌存在"] if nb_only else []
    if not _na(t) and r.t_nfloors > 1:
        notes.append("實價登錄紀錄的總樓層不一致，取眾數")
    same_ok = not _na(r.s_floors) and r.s_spread == 0
    # 依實測準確率排序（2026-11-04 驗證，見 scripts/validate*.py）：
    #   人工校正 > 新建使照（原址改建）> 自己的實價 > 同棟／同點位一致（94–98%）> OSM 同棟一致（97%）> 使用執照（92–96%）> 臺北建照套繪圖、門牌點在外框內（96%）> 同巷（93%）
    #   > OSM 樓層（72%）> 同棟不一致（62%）> 其他建物圖（臺中 53%）
    #   > 附近 100 公尺實價（以上都沒有的門牌，多為透天：一致 91%、七成以上 64%；2026-11-10）> 同路 ±40 號一致（82%）
    tp_ok = (not _na(b) and str(r.b_source).startswith(TP_PERMIT_SOURCE) and r.mrank == 0 and r.lvl in (1, 2))
    own_permit = r.p_floors if not _na(r.p_floors) and r.p_exact else r.o_permit  # 門牌自己的，或同一棟其他門牌的使照
    p_minor = permit_split.minor(*(None if _na(x) else int(x) for x in (r.p_floors, r.o_floors)), r.o_btype)
    # 借主號的使照和所在建物差很多：別棟的（osm.py 同一規則，該棟的 permit_floors 已是空的）
    p_other = _na(r.o_permit) and permit_split.borrowed(*(None if _na(x) else int(x) for x in (r.p_floors, r.o_floors)),
                                                        own=not _na(r.p_exact) and bool(r.p_exact))
    if not _na(r.c_floors):
        floors, src, conf = r.c_floors, "人工校正", "高"
        notes.append(f"人工校正（依據：{r.c_source or '未註明'}）")
        if not _na(t) and int(t) != int(r.c_floors):
            notes.append(f"實價登錄記 {int(t)} 層，已校正")
    elif rebuilt:
        floors, src = r.p_floors, r.p_source
        conf = "高" if r.p_source in PERMIT_HIGH and r.p_exact else "中"
        notes.append(f"取較新的使用執照 {r.p_no}（實價登錄為改建前舊建物：{int(r.t_year)} 年、{int(r.t_floors)} 層）")
    elif permit_split.outvoted(*(None if _na(x) else int(x) for x in (t, own_permit, r.o_floors))):
        floors, src, conf = own_permit, "使用執照" if _na(r.p_source) else r.p_source, "中"
        notes.append(f"使用執照與所在 OSM 建物都約 {int(own_permit)} 層，實價登錄記 {int(t)} 層，採使照"
                     "（實價的總樓層有時記成同社區別棟或改建前的樓層）")
    elif not _na(t):
        floors, src = t, r.t_source
        if not _na(b) and int(b) != int(t):
            notes.append(f"建物圖 {int(b)} 層、實價登錄 {int(t)} 層，採實價登錄")
        conf = "高" if r.tlvl == 2 else "中"
        if r.tlvl == 3:
            notes.append("用主號的實價登錄推估")
    elif same_ok:
        floors, src, conf = r.s_floors, f"推估：{r.s_method}", "高"
        notes.append(f"本門牌無實價，取{r.s_method} {int(r.s_n)} 個門牌的實價（一致）")
        if _is_factory(r.b_btype, r.s_btype):
            conf = "中"
            notes.append("工廠／倉庫的同棟推估準確率約 8 成，信心降一級")
    elif not _na(r.so_floors) and r.so_spread == 0:
        floors, src, conf = r.so_floors, "推估：同棟（OSM 外框）", "高"
        notes.append(f"本門牌無實價，取同一棟（OSM 建物外框）{int(r.so_n)} 個門牌的實價（一致）")
        if _is_factory(r.b_btype, r.so_btype):
            conf = "中"
            notes.append("工廠／倉庫的同棟推估準確率約 8 成，信心降一級")
    elif not _na(r.p_floors) and not p_minor and not p_other:
        floors, src = r.p_floors, r.p_source
        conf = "高" if r.p_source in PERMIT_HIGH and r.p_exact else "中"
        notes.append(f"本門牌無實價，取使用執照 {r.p_no}" + ("" if r.p_exact else "（主號）"))
        if not _na(b) and int(b) != int(r.p_floors):
            notes.append(f"建物圖 {int(b)} 層、使照 {int(r.p_floors)} 層，採使照")
    elif tp_ok and not (p_minor and permit_split.minor(int(b), int(r.o_floors), r.o_btype)):
        # 臺北建照套繪圖對實價完全相符 95.8%（2026-11-04，6,676 門牌）；但一張建照一個外框，
        # 同建照裡較低的附屬建物（例：富邦 A25 美術館）會拿到最高樓層，所以給「中」不給「高」
        floors, src, conf = b, r.b_source, "中"
        notes.append("本門牌無實價，取臺北市建照套繪圖（對實價驗證完全相符約 96%；同一建照的低矮附屬建物可能被高估）")
    elif p_other:
        floors, src, conf = r.o_floors, "OpenStreetMap", "低"
        notes.append(f"主號的使用執照 {r.p_no} 是 {int(r.p_floors)} 層，和所在建物差很多，應是同地址的別棟；取所在 OSM 建物標註的樓層")
    elif p_minor:
        floors, src, conf = r.o_floors, "OpenStreetMap", "低"
        notes.append(f"使用執照 {r.p_no} 只有 {int(r.p_floors)} 層，應是後來的小增建；取所在 OSM 建物標註的樓層")
    elif not _na(r.nb_floors):
        floors, src, conf = r.nb_floors, "推估：同巷鄰近門牌", "中"
        notes.append(f"本門牌無實價，取同側 ±{NB_WINDOW} 號內 {int(r.nb_n)} 個門牌的實價")
        notes.append(NEW_BLDG_NOTE)
        if (not _na(r.nb_factory) and bool(r.nb_factory)) or _is_factory(r.b_btype):
            conf = "低"
            notes.append("工廠／倉庫的同巷推估準確率約 6–8 成，信心降一級")
    elif not _na(r.o_floors):
        floors, src, conf = r.o_floors, "OpenStreetMap", "低"
        name = f"「{r.o_name}」" if isinstance(r.o_name, str) and r.o_name else ""
        notes.append(f"本門牌無實價，取所在 OSM 建物{name}標註的樓層；對實價驗證完全相符約 7 成、差一層內約 9 成")
    elif not _na(r.s_floors):
        floors, src, conf = r.s_floors, f"推估：{r.s_method}", "低"
        notes.append(f"取{r.s_method} {int(r.s_n)} 個門牌實價的眾數（彼此差 {int(r.s_spread)} 層）")
    elif not _na(b):
        floors, src, conf = b, r.b_source, "低"
        if r.lvl == 3:
            notes.append("用主號推估（之號門牌不在點位資料中）")
        elif r.mrank == 1:
            notes.append(f"門牌點不在建物內，取 {r.dist_m:.0f}m 內最近建物")
        notes.append("僅建物圖資：臺中建物圖對實價完全相符約 5 成、差一層內約 9 成，高樓常被低估"
                     if not str(r.b_source).startswith(TP_PERMIT_SOURCE) else "門牌點不在臺北建照外框內，準確度較低")
    elif not _na(r.ar_floors) and r.ar_k / r.ar_n >= NEAR_SHARE:
        floors, src = r.ar_floors, f"推估：附近 {NEAR_M} 公尺實價"
        k, n = int(r.ar_k), int(r.ar_n)
        conf = "中" if k == n else "低"
        notes.append(f"本門牌無實價，取附近 {NEAR_M} 公尺內最近 {n} 個有實價的門牌，"
                     + (f"都是 {int(floors)} 層" if k == n else f"其中 {k} 個是 {int(floors)} 層")
                     + "（對實價驗證完全相符約 "
                     + ("9 成）" if k == n else "6 成、差一層內約 8 成）"))
        notes.append(NEW_BLDG_NOTE)
    elif not _na(r.rd_floors):
        floors, src, conf = r.rd_floors, "推估：同路門牌", "低"
        notes.append(f"本門牌無實價，取同一條路（巷弄）±{ROAD_WINDOW} 號內最近 {int(r.rd_n)} 個有實價的門牌，都是 {int(floors)} 層"
                     "（對實價驗證完全相符約 8 成）")
        notes.append(NEW_BLDG_NOTE)
    else:
        floors, src = None, None
        conf = "無"
        notes.append("建物圖資缺樓層數" if not _na(r.bldg_uid) else "門牌存在，但無實價登錄也無法推估")
    btype, btype_source = _resolve_btype(r, floors, b_attr, skip_trade=rebuilt)
    out.update(floors_above=floors, source=src, btype=btype, btype_source=btype_source)
    if _stale_permit(r.p_floors, r.p_year, floors, out["year"]):
        out["floors_below"] = next((x for x in (r.c_below, r.floors_below if b_attr else None) if not _na(x)), None)
        out["structure"] = next((x for x in (t_str, r.b_structure if b_attr else None) if not _na(x)), None)
    out.update(confidence=conf, note="；".join(notes))
    return out


def _landmark_floors(df: pd.DataFrame) -> None:
    """門牌落在有手工模型的地標裡、樓層只靠推估時：推估取的是周邊建物，不套到地標上
    （改用地標樓層表，沒有就當未知；和點選地圖上的地標一致）。"""
    guess = df.source.fillna("").str.startswith("推估")
    est = df.osm_uid.isin(list(MODELS)) & guess | df.osm_uid.isin(list(MODEL_FLOORS)) & (guess | df.source.isna())
    for i in df.index[est]:
        f = MODEL_FLOORS.get(df.at[i, "osm_uid"])
        df.loc[i, ["floors_above", "source", "confidence"]] = [f, "地標資料" if f else None, "中" if f else "無"]
        df.at[i, "note"] = "所在地標建物" + (f"地上 {f} 層" if f else "沒有公開的樓層資料；周邊門牌的推估不適用")


def _has_definitive_floor(hit, trade, same, same_osm, corr, permit) -> set[int]:
    """已由高優先來源確定樓層的 idx（不必再跑同巷、附近、同路推估 SQL）。
    注意：完全沒對到門牌也沒對到實價的列（nb_only 情境）不可跳過，仍須跑同巷／同路。"""
    has_base = set(hit["idx"].tolist()) | set(trade["idx"].tolist())
    if not has_base:
        return set()
    done: set[int] = set()
    if len(corr):
        done |= set(corr.loc[corr.c_floors.notna(), "idx"].tolist())
    if len(trade):
        done |= set(trade.loc[trade.t_floors.notna(), "idx"].tolist())
    if len(same):
        done |= set(same.loc[same.s_floors.notna() & (same.s_spread == 0), "idx"].tolist())
    if len(same_osm):
        done |= set(same_osm.loc[same_osm.so_floors.notna() & (same_osm.so_spread == 0), "idx"].tolist())
    if len(permit):
        done |= set(permit.loc[permit.p_floors.notna(), "idx"].tolist())
    if len(hit):
        tp_ok = (hit.b_floors.notna() & hit.b_source.fillna("").astype(str).str.startswith(TP_PERMIT_SOURCE)
                 & (hit.mrank == 0) & hit.lvl.isin([1, 2]))
        done |= set(hit.loc[tp_ok, "idx"].tolist())
    return done & has_base


def lookup_many(
    con: duckdb.DuckDBPyConnection,
    texts: list[str],
    *,
    covered: set[str] | None = None,
    use_osm_meta: bool = False,
) -> pd.DataFrame:
    import pandas as pd

    q = _queries(texts)
    valid = q.loc[q.base.str.endswith("號"), ["idx", "county", "town", "base", "base_main", "full", "floor"]]
    con.register("q", valid)
    hit = con.execute(_SQL).df()
    trade = con.execute(_TRADE_SQL).df()
    same = con.execute(_SAME_SQL).df()
    osm = _optional(con, _OSM_META_SQL if use_osm_meta else _OSM_SQL, ["idx", "osm_uid", "o_floors", "o_permit", "o_name", "o_btype"])
    corr = _optional(con, _CORR_SQL, ["idx", "c_floors", "c_below", "c_year", "c_source"])
    same_osm = _optional(con, _SAME_OSM_SQL, ["idx", "so_floors", "so_n", "so_spread", "so_btype"])
    permit = _optional(con, _PERMIT_SQL, ["idx", "p_floors", "p_below", "p_structure", "p_year", "p_no", "p_source",
                                          "p_exact"])
    con.unregister("q")

    # 推估類 SQL（同巷、附近 100 m、同路）只在尚未取得樓層的列才執行，省去大量 trade_doors／trade_pts 掃描
    done_nb = _has_definitive_floor(hit, trade, same, same_osm, corr, permit)
    nb_q = valid.loc[~valid.idx.isin(done_nb)]
    if len(nb_q):
        con.register("q", nb_q)
        nb = con.execute(_NB_SQL).df()
        con.unregister("q")
    else:
        nb = pd.DataFrame(columns=["idx", "nb_floors", "nb_n", "nb_spread", "nb_factory"])

    has_base = set(hit["idx"].tolist()) | set(trade["idx"].tolist())
    done_mid = done_nb | (set(nb["idx"].tolist()) if len(nb) else set())
    if len(osm):
        done_mid |= set(osm.loc[osm.o_floors.notna(), "idx"].tolist()) & has_base
    if len(same):
        done_mid |= set(same.loc[same.s_floors.notna(), "idx"].tolist()) & has_base
    if len(hit):
        done_mid |= set(hit.loc[hit.b_floors.notna(), "idx"].tolist()) & has_base

    near = pd.DataFrame(columns=["idx", "ar_floors", "ar_k", "ar_n"])
    pts = hit.loc[hit.lon.notna() & hit.county.notna() & ~hit.idx.isin(done_mid), ["idx", "county", "lon", "lat"]]
    if len(pts):
        con.register("qp", pts)
        near = _optional(con, _NEAR_SQL, list(near.columns))
        con.unregister("qp")

    done_road = set(done_mid)
    if len(near):
        ar_ok = near.ar_floors.notna() & ((near.ar_k / near.ar_n) >= NEAR_SHARE)
        done_road |= set(near.loc[ar_ok, "idx"].tolist())
    road_q = valid.loc[~valid.idx.isin(done_road)]
    if len(road_q):
        con.register("q", road_q)
        road = con.execute(_ROAD_SQL).df()
        con.unregister("q")
    else:
        road = pd.DataFrame(columns=["idx", "rd_floors", "rd_n"])

    if covered is None:
        covered = {c for (c,) in con.execute(
            "SELECT county FROM addresses UNION SELECT county FROM trades").fetchall()}
    df = (q.merge(hit, on="idx", how="left", suffixes=("_q", ""))
          .merge(trade, on="idx", how="left").merge(same, on="idx", how="left").merge(nb, on="idx", how="left")
          .merge(osm, on="idx", how="left").merge(permit, on="idx", how="left")
          .merge(same_osm, on="idx", how="left").merge(corr, on="idx", how="left")
          .merge(near, on="idx", how="left").merge(road, on="idx", how="left"))
    df["unit_floor"] = df.floor
    resolved = pd.DataFrame([_resolve(r, covered) for r in df.itertuples()], index=df.index)
    for c in ("county", "town"):
        resolved[c] = resolved.get(c, pd.Series(index=df.index, dtype=object)).fillna(df[f"{c}_q"])
    df = df.drop(columns=[c for c in resolved.columns if c in df.columns]).join(resolved)
    for c in ("source", "floors_above", "structure", "btype", "btype_source"):
        if c not in df:
            df[c] = None
    _landmark_floors(df)
    # 輸入沒寫縣市（或只寫了多縣市同名的區）時，標準化地址補上查到的縣市、區
    fill = df.county.notna() & df.county_q.fillna("").eq("") & df.normalized.notna()
    df.loc[fill, "normalized"] = [
        c + t + (n[len(t):] if t and n.startswith(t) else n)
        for c, t, n in zip(df.county[fill], df.town[fill].fillna(""), df.normalized[fill])]
    # 地標名稱查詢：說明欄註明換成了哪個門牌
    lm = df.landmark.notna()
    df.loc[lm, "note"] = [
        f"地標「{n}」→ {a}" + (f"；{x}" if isinstance(x, str) and x else "")
        + ("（公共建物很少買賣，實價登錄常沒有資料）" if c == "無" else "")
        for n, a, x, c in zip(df.landmark[lm], df.normalized[lm], df.note[lm], df.confidence[lm])]
    # 多個行政區都有此門牌時，不給任何一棟的結果，避免被誤用
    if "ambiguous" in df:
        df.loc[df.ambiguous.fillna(False).astype(bool), [c for c in _CLEAR_ON_AMBIGUOUS if c in df]] = None
    df = _add_risk(con, df)
    df = _add_areas(con, df)
    biz = pd.DataFrame([business.summarize([b], [n]) for b, n in zip(
        df.get("biz", pd.Series(index=df.index, dtype=object)), df.get("biz_n", pd.Series(index=df.index, dtype=object)))],
        index=df.index, columns=["biz_n", "biz_ind", "biz_fire"])
    df[list(biz.columns)] = biz
    code = pd.DataFrame([firecode.required(f) for f in df.floors_above], index=df.index)
    df[list(code.columns)] = code
    df["shed_flag"] = [firecode.shed(*x) for x in zip(
        df.structure, df.floors_above, df.btype, df.get("usage", pd.Series(index=df.index, dtype=object)),
        df.get("factory_n", pd.Series(index=df.index, dtype=object)))]
    for c in COLUMNS:
        if c not in df:
            df[c] = None
    return df.sort_values("idx").reset_index(drop=True)


# 總樓地板面積：和樓層用同一張使照；公設比：門牌自己的買賣（之號沒有時退回主號），總樓層要和查到的樓層相同
_AREA_SQL = """SELECT k.i, p.* EXCLUDE (county, permit_no) FROM ak k JOIN permit_area p ON p.permit_no = k.p_no AND p.county = k.county"""
_RATIO_SQL = """
WITH k AS (
    SELECT i, county, town, base AS b, floors, 0 AS pri FROM ak
    UNION ALL SELECT i, county, town, base_main, floors, 1 FROM ak WHERE base_main <> base
)
SELECT k.i, r.ratio, r.n FROM k JOIN door_ratio r
  ON r.base = k.b AND r.county = k.county AND r.town = k.town AND r.floors = k.floors
QUALIFY row_number() OVER (PARTITION BY k.i ORDER BY k.pri) = 1"""


def _stale_mask(df: pd.DataFrame, p: pd.DataFrame) -> pd.Series:
    """各列的使照（p：p_floors、p_year，索引同 df）是不是改建前的（見 _stale_permit）。"""
    import pandas as pd

    none = pd.Series(index=df.index, dtype=object)
    vals = [t.get(c, none).reindex(df.index) for t, c in ((p, "p_floors"), (p, "p_year"), (df, "floors_above"), (df, "year"))]
    return pd.Series([_stale_permit(*x) for x in zip(*vals)], index=df.index, dtype=bool)


def _add_areas(con: duckdb.DuckDBPyConnection, df: pd.DataFrame) -> pd.DataFrame:
    """使照的總樓地板面積與實價登錄算出的公設比（areas.py）；部署檔還沒有這兩張表時留空。"""
    import pandas as pd

    stale = _stale_mask(df, df)
    keys = pd.DataFrame({"i": df.index, "county": df.county, "town": df.town,
                         "base": df.base_q if "base_q" in df else df.base, "base_main": df.base_main,
                         "p_no": df.p_no.where(df.town.notna() & ~stale),  # 多個行政區都有此門牌時不知道是哪一張
                         "floors": pd.to_numeric(df.floors_above)})
    con.register("ak", keys.astype({c: "string" for c in ("county", "town", "base", "base_main", "p_no")}))
    area = _optional(con, _AREA_SQL, ["i", "total_area", "bldg_n", "floor_areas"])
    ratio = _optional(con, _RATIO_SQL, ["i", "ratio", "n"])
    con.unregister("ak")
    for c in ("total_area", "total_area_note", "floor_areas", "public_ratio", "public_ratio_n"):
        df[c] = None
    for r in area.itertuples():
        for c, v in areas.area_fields(r.total_area, None if _na(r.bldg_n) else r.bldg_n, df.at[r.i, "p_no"],
                                      getattr(r, "floor_areas", None)).items():
            df.at[r.i, c] = v
    for r in ratio.itertuples():
        df.at[r.i, "public_ratio"], df.at[r.i, "public_ratio_n"] = round(float(r.ratio), 1), int(r.n)
    return df


_PERMIT_USE_SQL = f"""
WITH k AS (
    SELECT i, county, town, base AS orig, base AS b, 0 AS pri FROM rk
    UNION ALL SELECT i, county, town, base, base_main, 1 FROM rk WHERE base_main <> base
)
SELECT k.i, p.usage AS p_usage, p.usage_floors AS p_usage_floors, p.zoning AS p_zoning,
       p.floors_above AS p_floors, p.year AS p_year FROM k
JOIN permits p ON p.county = k.county AND p.town = k.town AND p.base = k.b
WHERE (p.usage IS NOT NULL OR p.zoning IS NOT NULL) AND NOT p.small
  AND {permit_split.may_borrow('p', 'k.orig')}
QUALIFY row_number() OVER (PARTITION BY k.i ORDER BY k.pri, (p.usage IS NULL), p.year DESC) = 1"""


def _add_usage(con: duckdb.DuckDBPyConnection, df: pd.DataFrame) -> pd.DataFrame:
    """使用性質：使用執照核准用途（臺北逐層、新北、新竹市）優先，其次實價登錄的主要用途眾數。
    使照是整棟的核准用途（可分到每一層），實價只看得到成交那幾戶。
    改建前的舊使照不採用用途；使用分區屬於土地，實價沒有時仍可參考。"""
    p = _optional(con, _PERMIT_USE_SQL, ["i", "p_usage", "p_usage_floors", "p_zoning", "p_floors", "p_year"]).set_index("i")
    stale = _stale_mask(df, p)
    for c in ("usage", "zoning"):
        if c not in df:
            df[c] = None
    df["usage_source"] = None
    df.loc[df.usage.notna(), "usage_source"] = "實價登錄"
    df["usage_floors"] = None
    if len(p):
        u_idx = df.index[df.index.isin(p.index[p.p_usage.notna()]) & ~stale]
        if len(u_idx):
            rows = p.loc[u_idx]
            df.loc[u_idx, "usage"] = rows.p_usage.to_numpy()
            floors = df["floors_above"].reindex(u_idx) if "floors_above" in df else [None] * len(u_idx)
            df.loc[u_idx, "usage_floors"] = [None if taller_permit(pf, f) else uf for uf, pf, f
                                             in zip(rows.p_usage_floors, rows.p_floors, floors)]
            df.loc[u_idx, "usage_source"] = "使用執照"
        z_idx = df.index[df.index.isin(p.index[p.p_zoning.notna()]) & ~(stale & df.zoning.notna())]
        if len(z_idx):
            df.loc[z_idx, "zoning"] = p.loc[z_idx, "p_zoning"].to_numpy()
    return df


def _add_risk(con: duckdb.DuckDBPyConnection, df: pd.DataFrame) -> pd.DataFrame:
    """建物風險資訊：門牌（找不到用主號）的災害潛勢與使用性質。
    災害欄位：在範圍內＝等級／名稱；不在範圍內＝「未在範圍內」；該縣市沒有圖資＝「此區無圖資」；沒有座標＝空白。"""
    import pandas as pd

    keys = pd.DataFrame({"i": df.index, "county": df.county, "town": df.town,
                         "base": df.base_q if "base_q" in df else df.base, "base_main": df.base_main})
    con.register("rk", keys)
    try:
        cov = con.execute("SELECT kind, county FROM risk_coverage").fetchall()
    except duckdb.CatalogException:
        df = _add_usage(con, df)
        con.unregister("rk")
        return df
    # 門牌與主號拆成兩列再用「等於」join（IN 兩個欄位時 DuckDB 無法用門牌跳過不相關的資料區塊，整張表都要讀）
    hit = con.execute("""
        WITH k AS (SELECT i, county, town, base AS b, 0 AS pri FROM rk
                   UNION ALL SELECT i, county, town, base_main, 1 FROM rk WHERE base_main <> base)
        SELECT k.i, r.* EXCLUDE (county, town, base) FROM k
        JOIN door_risk r ON r.county = k.county AND r.town = k.town AND r.base = k.b
        QUALIFY row_number() OVER (PARTITION BY k.i ORDER BY k.pri) = 1""").df()
    df = df.drop(columns=[c for c in hit.columns if c in df and c != "i"]).join(hit.set_index("i"))
    df = _add_usage(con, df)
    con.unregister("rk")
    covered = {k: {c for kk, c in cov if kk == k} for k in RISK_HAZARDS}
    has_xy = df["lon"].notna() if "lon" in df else pd.Series(False, index=df.index)
    for k in RISK_HAZARDS:
        if k not in df:
            df[k] = None
        empty = df[k].isna() & has_xy
        df.loc[empty, k] = [NOT_IN_ZONE if c in covered[k] else NO_MAP for c in df.county[empty]]
    return df


def lookup(
    con: duckdb.DuckDBPyConnection,
    text: str,
    *,
    covered: set[str] | None = None,
    use_osm_meta: bool = False,
    has_price: bool | None = None,
) -> dict:
    # 建物／建案名稱（不在地標清單、沒有門牌號碼）：名稱完全相符而且只對到一個門牌時，改查那個門牌
    named = None
    if names.maybe_name(text) and not landmarks.resolve(text):
        named = names.resolve(con, text)
    r = lookup_many(con, [named[1] if named else text], covered=covered, use_osm_meta=use_osm_meta).iloc[0]
    out = {k: (None if _na(r[k]) else r[k]) for k in COLUMNS}
    out["bldg_uid"] = None if _na(r.bldg_uid) else r.bldg_uid
    out["osm_uid"] = None if _na(r.osm_uid) else r.osm_uid
    for k in ("floors_above", "floors_below", "unit_floor", "year", "t_n", "fire_station_m", "hydrant_m", "hydrants_100m",
              "neighbors_10m", "factory_n", "biz_n"):
        if out[k] is not None:
            out[k] = int(out[k])
    # 其餘 numpy 數值轉成 Python 型別（FastAPI 不會序列化 numpy.int32）
    out = {k: (v.item() if hasattr(v, "item") else v) for k, v in out.items()}
    if named:
        out["input"] = text
        out["note"] = "；".join(x for x in (f"「{named[0]}」→ {named[1]}", out.get("note")) if x)
    if not _na(r.tlvl) and out["county"]:
        base = r.get("base_q", r.base) if r.tlvl == 2 else r.base_main
        # 沒寫鄉鎮市區但查到了是哪一區：用查到的區，避免列入同縣市別區的同名門牌
        town = out.get("town") or (r.town_q if isinstance(r.town_q, str) else "")
        out["trades"] = trade_records(con, [(out["county"], town, base)], has_price=has_price)
        out["trades_base"] = base
    return out


TRADE_RECORDS_MAX = 300  # 價格圖要用到歷年紀錄；表格只先列最新幾筆
# 同一筆買賣可能同時出現在實價登錄與臺北市實價週報：門牌、日期、樓層、總價（萬元）相同就只留實價登錄那筆
_RECORDS_SQL = f"""
WITH tr AS (SELECT unnest(?::VARCHAR[]) AS county, unnest(?::VARCHAR[]) AS town, unnest(?::VARCHAR[]) AS base)
SELECT t.base, t.trade_date, t.floor, t.total_floors, t.btype, t.kind, t.total_price, t.unit_price, t.park_price,
       t.note, t.source, t.total_area, t.main_area, t.bldg_n,
       {stats.GROUP.replace("btype", "t.btype")} AS grp,  -- 價格圖：和區域統計同一套建物型態與特殊交易規則
       regexp_matches(coalesce(t.note, ''), '{stats.SPECIAL}') AS special,
       {stats.PARK_UNSPLIT.replace("park_", "t.park_")} AS park_unsplit
FROM (SELECT DISTINCT county, coalesce(town, '') AS town, base FROM tr) d
JOIN trades t ON t.county = d.county AND t.base = d.base AND (d.town = '' OR t.town IS NULL OR t.town = d.town)
WHERE t.kind IN ('買賣', '預售屋') AND t.total_price IS NOT NULL
QUALIFY row_number() OVER (PARTITION BY t.base, t.trade_date, t.floor, round(t.total_price / 1e4)
                           ORDER BY t.source = '實價登錄' DESC) = 1
    -- 沒寫鄉鎮市區：同縣市不同區都有這個門牌時分不出是哪一區，不列
    AND (d.town <> '' OR count(DISTINCT t.town) OVER (PARTITION BY d.county, d.base) <= 1)
ORDER BY t.trade_date DESC NULLS LAST, t.base, t.floor, t.total_price
LIMIT {TRADE_RECORDS_MAX}
"""
# 舊部署檔缺欄位時依序退回：沒有建物筆數（留空）→ 也沒有面積（留空）→ 連車位個數也沒有（不標車位價格未拆分）
_RECORDS_SQL_NO_BLDG = _RECORDS_SQL.replace("t.bldg_n", "NULL AS bldg_n")
_RECORDS_SQL_NO_AREA = _RECORDS_SQL_NO_BLDG.replace("t.total_area, t.main_area", "NULL AS total_area, NULL AS main_area")
_RECORDS_SQL_NO_PARK = _RECORDS_SQL_NO_AREA.replace(stats.PARK_UNSPLIT.replace("park_", "t.park_"), "false")


def _clean_val(v):
    if v is None:
        return None
    if isinstance(v, float) and math.isnan(v):
        return None
    return v.item() if hasattr(v, "item") else v


def _door_rows(doors) -> list[tuple]:
    """支援傳入 list[tuple]（純 Python，免載入 pandas）或 DataFrame（既有呼叫端／測試相容）。"""
    if hasattr(doors, "itertuples"):
        if doors.empty:
            return []
        cols = ["county", "town", "base", *(["lon"] if "lon" in doors else [])]
        return [tuple(_clean_val(x) for x in r) for r in doors[cols].itertuples(index=False, name=None)]
    return list(doors)


def trade_records(con: duckdb.DuckDBPyConnection, doors, *, has_price: bool | None = None) -> list[dict]:
    """門牌（doors：county, town, base；town 可空白）的買賣成交紀錄，新到舊、最多 TRADE_RECORDS_MAX 筆。
    租賃不列：租金＋門牌會指向現任房客。"""
    rows = _door_rows(doors)
    if not rows:
        return []
    if has_price is None:
        has_price = "total_price" in {c for (c,) in con.execute(
            "SELECT column_name FROM duckdb_columns() WHERE table_name = 'trades'").fetchall()}
    if not has_price:
        return []  # 舊資料庫或部署檔還沒有價格欄位
    cs = [r[0] for r in rows]
    ts = [r[1] or "" for r in rows]
    bs = [r[2] for r in rows]
    for sql in (_RECORDS_SQL, _RECORDS_SQL_NO_BLDG, _RECORDS_SQL_NO_AREA, _RECORDS_SQL_NO_PARK):
        try:
            cur = con.execute(sql, [cs, ts, bs])
            break
        except duckdb.BinderException:
            if sql is _RECORDS_SQL_NO_PARK:
                raise
    cols = [c[0] for c in cur.description]
    out = []
    for rec in cur.fetchall():
        d = {k: _clean_val(v) for k, v in zip(cols, rec)}
        if d["trade_date"] is not None:
            d["trade_date"] = d["trade_date"].isoformat() if hasattr(d["trade_date"], "isoformat") else str(d["trade_date"])
        for k in ("total_area", "main_area"):  # 部署檔存單精度，去掉多餘的小數
            if d[k] is not None:
                d[k] = round(d[k], 1)
        out.append(d)
    return out


# 同一棟建物有多個門牌時，災害潛勢取最嚴重的（在範圍內優先；淹水取最深、液化取最高）
_SEVERITY = {"flood500": ["0.3-0.5", "0.5-1.0", "1.0-2.0", "2.0-3.0", ">3.0"],
             "flood650": ["0.3-0.5", "0.5-1.0", "1.0-2.0", "2.0-3.0", ">3.0"],
             "liquefaction": ["低潛勢", "中潛勢", "高潛勢"]}
RISK_FIELDS = [*RISK_HAZARDS, "usage", "usage_floors", "usage_source", "zoning", "fire_station", "fire_station_m", "hydrant_m",
               "hydrants_100m", "neighbor_m", "neighbors_10m", "factory_n", "factory_ind", "factory_hazard",
               "factory_flags", "biz_n", "biz_ind", "biz_fire"]


def _mode(vals: list):
    if not vals:
        return None
    counts: dict = {}
    for v in vals:
        counts[v] = counts.get(v, 0) + 1
    top = max(counts.values())
    return min(k for k, c in counts.items() if c == top)


def building_attrs(con: duckdb.DuckDBPyConnection, doors, floors: int | None = None,
                   *, min_year: int | None = None) -> dict:
    """一棟建物的構造、建物型態、年份、地下樓層，從棟內門牌（doors：county, town, base）的實價登錄與使照取。
    和查地址同一套優先序：實價登錄（棟內各筆成交取眾數；型態先排除「店面」「套房」這類單位類別與無資訊的「其他」）> 使用執照（排除附屬小使照，樓層吻合本棟的優先，再取最新一張）。
    之號門牌本身沒有實價／使照時退回主號（與查地址一致）。沒有的欄位不回傳。
    floors：本棟地上樓層；有總樓層吻合的成交時只用那些取眾數，避免建物圖混進隔壁矮公寓的門牌、被其成交筆數蓋掉。
    min_year：本棟已知的建照／竣工年份；若棟內沒有與 floors 吻合的成交，且成交屬於更早的舊屋（比使照或 min_year 早逾 5 年且樓層不符），不拿改建前舊實價蓋掉新大樓。"""
    rows = _door_rows(doors)
    if not rows:
        return {}
    args = [[r[0] for r in rows], [r[1] or "" for r in rows], [r[2] for r in rows]]
    keys = (
        "WITH d AS (SELECT DISTINCT unnest(?::VARCHAR[]) AS county, unnest(?::VARCHAR[]) AS town, "
        "unnest(?::VARCHAR[]) AS base), "
        "k AS (SELECT county, town, base AS orig, base, 0 AS pri FROM d "
        "UNION ALL SELECT county, town, base AS orig, regexp_replace(base, '之\\d+號$', '號'), 1 "
        "FROM d WHERE regexp_matches(base, '之\\d+號$'))"
    )
    out: dict = {}
    t_floors = t_year = None
    has_fit = False
    try:
        t = con.execute(f"""{keys},
            m AS (SELECT k.county, k.town, k.orig, k.pri, t.structure, t.btype, t.built_year, t.total_floors, t.trade_date,
                         coalesce(t.total_floors = ?::INTEGER, false) AS fit
                  FROM k JOIN trades t ON t.county = k.county AND t.base = k.base
                   AND (k.town = '' OR t.town IS NULL OR t.town = k.town)),
            best AS (SELECT * FROM m QUALIFY pri = min(pri) OVER (PARTITION BY county, town, orig)),
            sel AS (SELECT * FROM best WHERE fit OR NOT EXISTS (SELECT 1 FROM best WHERE fit))
            SELECT {latest_mode("structure")},
                   {btype_mode_sql("btype", btype_order_sql())},
                   {latest_mode("built_year")},
                   -- 樓層和年份要來自同一批成交：改建後只登記樓層、沒有年份的成交，不能和舊屋的年份湊在一起
                   coalesce({latest_mode("total_floors")} FILTER (WHERE built_year IS NOT NULL), {latest_mode("total_floors")}),
                   coalesce(bool_or(fit), false)
            FROM sel""", [*args, floors]).fetchone()
    except duckdb.CatalogException:
        t = None
    if t:
        for key, v in zip(("structure", "btype", "year"), t[:3]):
            if _clean_val(v) is not None:
                out[key] = _clean_val(v)
        t_year = out.get("year")
        t_floors = _clean_val(t[3])
        has_fit = bool(t[4])
        if "btype" in out:
            out["btype_source"] = "實價登錄"
        if "year" in out:
            out["year_kind"] = "建築完成年"
    p_sql = (f"""{keys}
        SELECT p.structure, p.year, p.floors_below, p.floors_above, {{pno}} FROM k
        JOIN permits p ON p.county = k.county AND p.town = k.town AND p.base = k.base
        WHERE NOT p.small AND {permit_split.may_borrow('p', 'k.orig')}
        ORDER BY k.pri, coalesce(p.floors_above = ?::INTEGER, false) DESC, p.year DESC NULLS LAST LIMIT 1""")
    try:
        p = con.execute(p_sql.format(pno="p.permit_no"), [*args, floors]).fetchone()
    except duckdb.BinderException:
        p = con.execute(p_sql.format(pno="NULL"), [*args, floors]).fetchone()
    except duckdb.CatalogException:
        p = None
    stale_trade = False
    if p and not has_fit:
        p_year, p_floors, p_no = _clean_val(p[1]), _clean_val(p[3]), _clean_val(p[4])
        if _rebuilt(p_floors, p_year, p_no, t_floors, t_year) or (
            floors is not None and p_floors is not None and int(p_floors) == int(floors)
            and p_year is not None and t_year is not None and int(p_year) > int(t_year) + 5
            and "變使" not in str(p_no or "")
        ):
            stale_trade = True
    if not stale_trade and not has_fit and floors is not None and min_year is not None:
        if (t_year is not None and int(min_year) > int(t_year) + 5
                and t_floors is not None and abs(int(t_floors) - int(floors)) >= 2):
            stale_trade = True
    if stale_trade:
        for k in ("structure", "btype", "btype_source", "year", "year_kind"):
            out.pop(k, None)
    if p and _stale_permit(_clean_val(p[3]), _clean_val(p[1]), floors, t_year if has_fit else min_year):
        p = None
    if p:
        structure, year, below = (_clean_val(x) for x in p[:3])
        if structure is not None:
            out.setdefault("structure", structure)
        if year is not None and "year" not in out:
            out.update(year=year, year_kind="竣工年（使照）")
        if below is not None:
            out["floors_below"] = below
        # 使照樓層和本棟不同時多半是隔壁棟的使照，面積不套用
        p_floors = _clean_val(p[3])
        if floors is None or p_floors is None or int(p_floors) == int(floors):
            out.update(areas.permit_total(con, rows[0][0], _clean_val(p[4])))
    out.update(areas.building_ratio(con, rows, floors))
    return out


def building_risk(con: duckdb.DuckDBPyConnection, doors, floors: int | None = None, year: int | None = None) -> dict:
    """一棟建物的建物風險資訊（doors：棟內門牌 county, town, base, lon）。沒有門牌就回空 dict。純 Python 免載入 pandas。
    floors、year：本棟樓層與年份，用來排除改建前舊使照的用途。"""
    rows = _door_rows(doors)
    if not rows:
        return {}
    n = len(rows)
    idxs = list(range(n))
    cs = [r[0] for r in rows]
    ts = [r[1] for r in rows]
    bs = [r[2] for r in rows]
    lons = [r[3] if len(r) > 3 else None for r in rows]

    recs: list[dict] = [{"county": cs[i], "town": ts[i], "base": bs[i], "lon": lons[i],
                         "usage": None, "zoning": None, "usage_source": None, "zoning_source": None,
                         "usage_floors": None}
                        for i in range(n)]
    rk_cte = (
        "WITH rk0 AS (SELECT unnest(?::INTEGER[]) AS i, unnest(?::VARCHAR[]) AS county, "
        "unnest(?::VARCHAR[]) AS town, unnest(?::VARCHAR[]) AS base), "
        "rk AS (SELECT i, county, town, base AS orig, base, 0 AS pri FROM rk0 "
        "UNION ALL SELECT i, county, town, base, regexp_replace(base, '之\\d+號$', '號'), 1 "
        "FROM rk0 WHERE regexp_matches(base, '之\\d+號$'))"
    )
    cov: list[tuple[str, str]] | None = None
    try:
        cov = con.execute("SELECT kind, county FROM risk_coverage").fetchall()
    except duckdb.CatalogException:
        pass
    if cov is not None:
        cur = con.execute(f"""{rk_cte}
            SELECT rk.i, r.* EXCLUDE (county, town, base) FROM rk
            JOIN door_risk r ON r.county = rk.county AND r.town = rk.town AND r.base = rk.base
            QUALIFY row_number() OVER (PARTITION BY rk.i ORDER BY rk.pri) = 1""",
            [idxs, cs, ts, bs])
        rcols = [c[0] for c in cur.description]
        for row in cur.fetchall():
            i = row[0]
            for k, v in zip(rcols[1:], row[1:]):
                recs[i][k] = _clean_val(v)
    for rec in recs:
        if rec.get("usage") is not None:
            rec["usage_source"] = "實價登錄"
        if rec.get("zoning") is not None:
            rec["zoning_source"] = "實價登錄"
    try:
        prows = con.execute(f"""{rk_cte}
            SELECT rk.i, p.usage, p.usage_floors, p.zoning, p.floors_above, p.year FROM rk
            JOIN permits p ON p.county = rk.county AND p.town = rk.town AND p.base = rk.base
            WHERE (p.usage IS NOT NULL OR p.zoning IS NOT NULL) AND NOT p.small
              AND {permit_split.may_borrow('p', 'rk.orig')}
            QUALIFY row_number() OVER (PARTITION BY rk.i ORDER BY rk.pri, (p.usage IS NULL), p.year DESC) = 1""",
            [idxs, cs, ts, bs]).fetchall()
    except duckdb.CatalogException:
        prows = []
    for i, p_usage, p_uf, p_zoning, p_floors, p_year in prows:
        stale = _stale_permit(_clean_val(p_floors), _clean_val(p_year), floors, year)
        if _clean_val(p_usage) is not None and not stale:
            recs[i]["usage"] = _clean_val(p_usage)
            recs[i]["usage_floors"] = None if taller_permit(_clean_val(p_floors), floors) else _clean_val(p_uf)
            recs[i]["usage_source"] = "使用執照"
        if _clean_val(p_zoning) is not None and not (stale and recs[i].get("zoning") is not None):
            recs[i]["zoning"] = _clean_val(p_zoning)
            recs[i]["zoning_source"] = "使用執照"
    if cov is not None:
        covered_map = {k: {c for kk, c in cov if kk == k} for k in RISK_HAZARDS}
        for rec in recs:
            has_xy = rec["lon"] is not None
            for k in RISK_HAZARDS:
                if rec.get(k) is None and has_xy:
                    rec[k] = NOT_IN_ZONE if rec["county"] in covered_map[k] else NO_MAP

    out: dict = {}
    for k in RISK_HAZARDS:
        vals = [rec.get(k) for rec in recs if rec.get(k) is not None]
        hits = [v for v in vals if v not in (NOT_IN_ZONE, NO_MAP)]
        if hits:
            order = _SEVERITY.get(k)
            out[k] = max(hits, key=lambda v: order.index(v) if order and v in order else 0)
        elif vals:
            out[k] = NOT_IN_ZONE if any(v == NOT_IN_ZONE for v in vals) else NO_MAP
        else:
            out[k] = None
    # 使用性質與使用分區各自獨立優先取使照（整棟核准），沒有再退回實價登錄眾數
    use_src = [rec for rec in recs if rec.get("usage_source") == "使用執照"] or recs
    out["usage"] = _mode([rec["usage"] for rec in use_src if rec.get("usage") is not None])
    pick = [rec for rec in use_src if out["usage"] is not None and rec.get("usage") == out["usage"]]
    out["usage_source"] = pick[0]["usage_source"] if pick else None
    out["usage_floors"] = _mode([rec["usage_floors"] for rec in pick if rec.get("usage_floors") is not None])
    zon_src = [rec for rec in recs if rec.get("zoning_source") == "使用執照"] or recs
    out["zoning"] = _mode([rec["zoning"] for rec in zon_src if rec.get("zoning") is not None])
    fs = [(float(rec["fire_station_m"]), rec.get("fire_station")) for rec in recs if rec.get("fire_station_m") is not None]
    if fs:
        fm, fname = min(fs, key=lambda x: x[0])
        out["fire_station"], out["fire_station_m"] = fname, int(fm)
    hyd_m = [int(rec["hydrant_m"]) for rec in recs if rec.get("hydrant_m") is not None]
    out["hydrant_m"] = min(hyd_m) if hyd_m else None
    hyd_n = [int(rec["hydrants_100m"]) for rec in recs if rec.get("hydrants_100m") is not None]
    out["hydrants_100m"] = max(hyd_n) if hyd_n else None
    # 鄰棟距：棟內門牌最近的那個（同一個 OSM 外框的門牌都一樣；跨外框時取最近）
    nb_m = [float(rec["neighbor_m"]) for rec in recs if rec.get("neighbor_m") is not None]
    out["neighbor_m"] = min(nb_m) if nb_m else None
    nb_n = [int(rec["neighbors_10m"]) for rec in recs if rec.get("neighbors_10m") is not None]
    out["neighbors_10m"] = max(nb_n) if nb_n else None
    # 登記工廠：棟內各門牌加總；產業類別依出現順序不重複、危害取最高
    fac = [rec for rec in recs if rec.get("factory_n") is not None]
    out["factory_n"] = sum(int(rec["factory_n"]) for rec in fac) if fac else None
    inds = list(dict.fromkeys(x for rec in fac if isinstance(rec.get("factory_ind"), str)
                              for x in rec["factory_ind"].split("、")))
    out["factory_ind"] = "、".join(inds[:3]) or None
    lv = [rec["factory_hazard"] for rec in fac if isinstance(rec.get("factory_hazard"), str)]
    out["factory_hazard"] = max(lv, key=["低", "中", "高"].index) if lv else None
    fl = sorted({x for rec in fac if isinstance(rec.get("factory_flags"), str)
                 for x in rec["factory_flags"].split("、")})
    out["factory_flags"] = "、".join(fl) or None
    # 營業登記：棟內各門牌的類別家數相加、樓層合併
    out.update(business.summarize([rec.get("biz") for rec in recs], [rec.get("biz_n") for rec in recs]))
    return out
