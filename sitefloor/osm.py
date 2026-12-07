"""OpenStreetMap 建物 → DuckDB（osm_buildings、door_osm）。

- osm_buildings：OSM 建物外框（全部，含樓層不明的；地下構造除外）。levels＝OSM 標註的地上樓層（building:levels）；
  height＝OSM 標註高度（公尺）；trade_floors＝落在這棟裡的門牌的實價總樓層眾數；permit_floors＝這些門牌的使用執照樓層眾數。
  height 換算樓層只有 30% 相符（樓高差異大），所以只拿來畫地圖，不當樓層。
- osm_parts：OSM 分棟（building:part，例：塔樓下的購物中心）。parent_uid＝所在的建物外框；
  地圖把分棟用各自的高度畫，外框只畫扣掉分棟的部分（見 render.split_parts）。
- door_osm：門牌號（county, town, base）落在哪棟 OSM 建物裡。
- same_osm：OSM 同棟推估。同一 OSM 外框內有實價的門牌的總樓層眾數（n＝有實價的門牌數、spread＝最大減最小、
  btype＝建物型態眾數）。留一驗證（2026-11-04，17.9 萬門牌）：spread=0 時完全相符 97.0%、差一層內 98.6%；
  spread>0 時 62.4%。查詢只用 spread=0 的（見 lookup.py）。

OSM building:levels 的準確度（2026-11-04，6.4 萬個有實價的門牌）：完全相符 71.5%、差一層內 89%。
查詢時當信心「低」的備援，排在同巷推估之後、建物圖之前（見 lookup.py）。

來源：Geofabrik taiwan-latest.osm.pbf（© OpenStreetMap 貢獻者，ODbL）
用法：uv run python -m sitefloor.osm   （放在 derive 之後、coverage 之前；要先停掉 server）
"""

import re
import time
import warnings
from pathlib import Path

import geopandas as gpd
import pandas as pd
import pyogrio
import shapely

from sitefloor.db import connect
from sitefloor.derive import btype_mode_sql

PBF = Path("data/raw/osm/taiwan-latest.osm.pbf")
CURATED_GEOJSON = Path("curated/buildings.geojson")


def _tag(s: str, k: str) -> str:
    m = re.search(r'"' + re.escape(k) + r'"=>"([^"]*)"', s or "")
    return m[1] if m else ""


def _num(s: pd.Series) -> pd.Series:
    return pd.to_numeric(s.str.extract(r"^\s*(\d+(?:\.\d+)?)")[0], errors="coerce")


def underground(tags: pd.Series) -> pd.Series:
    """地下構造：location=underground／underwater，或 layer<0 而且沒標 location=surface
    （中正紀念堂標 layer=-1、location=surface：台基裡有地下樓層，但建物在地面上）。"""
    location = tags.map(lambda s: _tag(s, "location"))
    layer = pd.to_numeric(tags.map(lambda s: _tag(s, "layer")), errors="coerce")
    return location.isin(["underground", "underwater"]) | ((layer < 0) & (location != "surface"))


def read_buildings() -> gpd.GeoDataFrame:
    """OSM 建物外框＋運動場館（leisure=stadium，OSM 不算 building，例：天母棒球場）。
    地下構造（見 underground，例：捷運松江南京站）不收：它們不是地面上的建物，
    外框又常蓋住上方大樓的門牌，會把大樓的實價樓層套到整個車站上。"""
    df = pyogrio.read_dataframe(
        PBF,
        layer="multipolygons",
        columns=["osm_id", "osm_way_id", "name", "building", "leisure", "other_tags"],
        where="building IS NOT NULL OR leisure = 'stadium'",
    )
    df = df[~underground(df.other_tags.fillna(""))].copy()
    tags = df.other_tags.fillna("")
    df["building"] = df.building.fillna("stadium")
    levels = _num(tags.map(lambda s: _tag(s, "building:levels")))
    height = _num(tags.map(lambda s: _tag(s, "height")))
    # 不合理的值當作沒標
    df["levels"] = levels.where((levels >= 1) & (levels <= 110)).round().astype("Int16")
    df["height"] = height.where((height >= 2) & (height <= 600))
    df["uid"] = "osm:" + df.osm_way_id.fillna("r" + df.osm_id.astype(str)).astype(str)
    out = df[["uid", "name", "building", "levels", "height", "geometry"]].set_crs(4326, allow_override=True)
    if CURATED_GEOJSON.exists():
        extra = gpd.read_file(CURATED_GEOJSON).set_crs(4326, allow_override=True)
        for col in ("name", "building", "levels", "height"):
            if col not in extra:
                extra[col] = None
        extra["levels"] = pd.to_numeric(extra["levels"], errors="coerce").round().astype("Int16")
        extra["height"] = pd.to_numeric(extra["height"], errors="coerce")
        out = pd.concat([out, extra[["uid", "name", "building", "levels", "height", "geometry"]]], ignore_index=True)
    return out


def read_parts(b: gpd.GeoDataFrame) -> pd.DataFrame:
    """OSM 分棟（building:part）＋所在的建物外框（代表點落在哪個外框裡；多個時取面積最小的）。
    只收有高度或樓層的分棟。"""
    df = pyogrio.read_dataframe(PBF, layer="multipolygons", columns=["osm_id", "osm_way_id", "other_tags"],
                                where="other_tags LIKE '%\"building:part\"%'")
    tags = df.other_tags.fillna("")
    lv = {k: _num(tags.map(lambda s, k=k: _tag(s, k))) for k in
          ("building:levels", "building:min_level", "height", "min_height")}
    df["levels"] = lv["building:levels"].where(lambda x: (x >= 1) & (x <= 110)).round().astype("Int16")
    df["min_level"] = lv["building:min_level"].where(lambda x: (x >= 0) & (x <= 110)).round().astype("Int16")
    df["height"] = lv["height"].where(lambda x: (x >= 1) & (x <= 600))
    df["min_height"] = lv["min_height"].where(lambda x: (x >= 0) & (x <= 600))
    df = df[df.levels.notna() | df.height.notna()].copy()
    df["uid"] = "osm:" + df.osm_way_id.fillna("r" + df.osm_id.astype(str)).astype(str)
    df = df.set_crs(4326, allow_override=True)
    pt = gpd.GeoDataFrame(df[["uid"]], geometry=df.geometry.representative_point(), crs=4326)
    parents = b[["uid", "geometry"]].rename(columns={"uid": "parent_uid"})
    with warnings.catch_warnings():  # 經緯度面積只用來比大小
        warnings.simplefilter("ignore", UserWarning)
        parents["area"] = parents.geometry.area
    j = gpd.sjoin(pt, parents, predicate="within").sort_values("area")
    j = j[j.uid != j.parent_uid]  # 同時標 building 與 building:part 的不算自己的分棟
    j = j[~j.index.duplicated()]
    df["parent_uid"] = j.parent_uid
    df = df[df.parent_uid.notna()]
    bounds = df.geometry.bounds
    return pd.DataFrame({"uid": df.uid, "parent_uid": df.parent_uid, "levels": df.levels, "min_level": df.min_level,
                         "height": df.height, "min_height": df.min_height, "minlon": bounds.minx,
                         "minlat": bounds.miny, "maxlon": bounds.maxx, "maxlat": bounds.maxy,
                         "wkb": df.geometry.to_wkb()})


# 不接收棟內門牌實價樓層的建物類型：雨遮、停車棚等（外框可能蓋到旁邊大樓的門牌）
NO_TRADE_FLOORS = ("roof", "carport", "parking", "stadium", "construction", "ruins", "bridge")


# OSM 同棟推估（scripts/validate_phase1.py 留一驗證時用拿掉樣本的 door_trade 重算）
# 地圖方柱候選：沒有市府建物外框、有實價總樓層的門牌（所在 OSM 建物已知樓層的不算，那棟會畫出來）。
# 地圖依畫面範圍查，事先算好並依緯度排序，查詢只需讀一小段（直接從 addresses 篩要讀整張表）
PILLARS_SQL = """
CREATE OR REPLACE TABLE pillars AS
SELECT a.county || a.town || a.base AS addr, avg(a.lon) AS lon, avg(a.lat) AS lat, any_value(t.floors) AS floors
FROM addresses a JOIN door_trade t USING (county, town, base)
WHERE a.bldg_uid IS NULL AND a.lon IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM door_osm o JOIN osm_buildings ob ON ob.uid = o.osm_uid
    WHERE o.county = a.county AND o.town = a.town AND o.base = a.base
      AND coalesce(ob.curated_floors, ob.trade_floors, ob.permit_floors, ob.levels) IS NOT NULL)
GROUP BY a.county, a.town, a.base
"""

SAME_OSM_SQL = f"""
CREATE OR REPLACE TABLE same_osm AS
SELECT o.county, o.town, o.base, g.floors, g.n, g.spread, g.btype
FROM door_osm o JOIN (
    SELECT o.osm_uid, mode(t.floors) AS floors, count(DISTINCT o.county || o.town || o.base) AS n,
           max(t.floors) - min(t.floors) AS spread, {btype_mode_sql("t.btype")} AS btype
    FROM door_osm o JOIN door_trade t USING (county, town, base)
    JOIN osm_buildings ob ON ob.uid = o.osm_uid AND ob.building NOT IN {NO_TRADE_FLOORS}
    GROUP BY 1
) g USING (osm_uid)
"""


SMALL_PERMIT = 0.25  # 使照建築面積不到 OSM 外框面積的這個比例 → 使照講的是附屬小建物


def mark_small_permits(con, b: gpd.GeoDataFrame):
    """permits.small：使照的建築面積遠小於門牌所在的 OSM 建物、而且樓層和這棟對不上（同一門牌後來
    增建的附屬小建物，例如一層的風雨走廊；原本主建物的使照在開放資料範圍之前）。
    這種使照的樓層、年份、構造、用途都不套用到這個門牌。樓層對得上的照用（例：OSM 一個外框圈了整個社區）。"""
    if not con.execute("SELECT count(*) FROM information_schema.columns "
                       "WHERE table_name = 'permits' AND column_name = 'small'").fetchall()[0][0]:
        return
    area = pd.DataFrame({"osm_uid": b.uid, "osm_area": b.geometry.to_crs(3826).area,
                         "osm_floors": b.trade_floors.fillna(b.levels)})
    con.register("area", area)
    con.execute("""
        UPDATE permits p SET small = (p.bldg_area < ? * a.osm_area AND p.floors_above IS DISTINCT FROM a.osm_floors)
        FROM door_osm o JOIN area a USING (osm_uid)
        WHERE p.county = o.county AND p.town = o.town AND p.base = o.base AND p.bldg_area IS NOT NULL""",
                [SMALL_PERMIT])
    con.unregister("area")
    n = con.execute("SELECT count(*) FROM permits WHERE small").fetchall()[0][0]
    print(f"  使照建築面積不到 OSM 外框 {SMALL_PERMIT:.0%}（不套用）：{n:,} 門牌")


def assign_doors(doors: pd.DataFrame, b: gpd.GeoDataFrame) -> pd.DataFrame:
    """門牌（county, town, base, lon, lat）落在哪棟 OSM 建物。落在好幾個外框裡（園區或裙樓的大外框裡
    還有塔樓外框）時算最內層的那棟，否則塔樓的實價樓層會套到整個大外框。"""
    pts = gpd.GeoDataFrame(doors, geometry=gpd.points_from_xy(doors.lon, doors.lat), crs=4326)
    j = gpd.sjoin(pts, b[["uid", "geometry"]], predicate="within")
    with warnings.catch_warnings():  # 經緯度面積只用來比大小
        warnings.simplefilter("ignore", UserWarning)
        j["area"] = b.geometry.area.loc[j.index_right].to_numpy()
    j = j.sort_values("area", kind="stable")
    j = j[~j.index.duplicated()].sort_index()
    return pd.DataFrame({"county": j.county, "town": j.town, "base": j.base, "osm_uid": j.uid})


NEAR_DOOR_MAX_M = 2.5  # 門牌點常落在騎樓／建築線（外框外 1–2.5m）；只補「完全沒有框內門牌」的 OSM 建物


def assign_tp_overlap_doors(con, doors: pd.DataFrame, b: gpd.GeoDataFrame, matched: pd.DataFrame) -> pd.DataFrame:
    """未落入任何 OSM 外框、但已對到臺北建照外框（tp:*）的門牌：若 OSM 外框與該建照外框高度重疊（osm>=50%、tp>=30%，
    實測樓層一致率 97%），補歸入該 OSM 建物。解決台北之星、統創龍騰等主門牌落在騎樓外 4–7m 導致 OSM 建物缺門牌的問題。"""
    cols = ["county", "town", "base", "osm_uid"]
    if "bldg_uid" not in doors or doors.bldg_uid.isna().all():
        return pd.DataFrame(columns=cols)
    tp = con.execute("""SELECT uid, wkb FROM buildings
                        WHERE permit_no IS NOT NULL AND NOT coalesce(annex, false) AND wkb IS NOT NULL""").df()
    if tp.empty:
        return pd.DataFrame(columns=cols)
    tpg = gpd.GeoDataFrame(tp[["uid"]].rename(columns={"uid": "bldg_uid"}),
                           geometry=gpd.GeoSeries.from_wkb(tp.wkb.map(bytes), crs=4326), crs=4326).to_crs(3826)
    ob = b[~b.building.isin(NO_TRADE_FLOORS)][["uid", "geometry"]].copy()
    x0, y0, x1, y1 = tpg.to_crs(4326).total_bounds
    ob = ob.cx[x0:x1, y0:y1].to_crs(3826)
    if ob.empty:
        return pd.DataFrame(columns=cols)
    j = gpd.sjoin(ob, tpg, predicate="intersects")
    if j.empty:
        return pd.DataFrame(columns=cols)
    og = shapely.make_valid(ob.geometry.loc[j.index].values)
    tg = shapely.make_valid(tpg.geometry.loc[j.index_right].values)
    ia = shapely.area(shapely.intersection(og, tg))
    good = j[(ia / shapely.area(og) >= 0.5) & (ia / shapely.area(tg) >= 0.3)].copy()
    if good.empty:
        return pd.DataFrame(columns=cols)
    good["ia"] = ia[(ia / shapely.area(og) >= 0.5) & (ia / shapely.area(tg) >= 0.3)]
    # 一個建照外框若涵蓋多個 OSM 外框，取重疊面積最大的那棟（通常是主建物）
    best = good.sort_values("ia", ascending=False).drop_duplicates("bldg_uid")[["bldg_uid", "uid"]]
    done = set(zip(matched.county, matched.town, matched.base))
    cand = doors[doors.bldg_uid.notna()]
    miss = cand[[k not in done for k in zip(cand.county, cand.town, cand.base)]]
    m = miss.merge(best, on="bldg_uid")
    return m[["county", "town", "base", "uid"]].rename(columns={"uid": "osm_uid"})


def assign_near_doors(doors: pd.DataFrame, b: gpd.GeoDataFrame, matched: pd.DataFrame,
                      max_m: float = NEAR_DOOR_MAX_M) -> pd.DataFrame:
    """仍未歸屬的門牌若在「目前零門牌」的 OSM 建物邊界 max_m 公尺內，且兩邊都有樓層時相差 <=1 層，
    補歸入該 OSM 建物（不影響已有框內門牌的建物，也不污染 same_osm 準確率）。"""
    cols = ["county", "town", "base", "osm_uid"]
    done_doors = set(zip(matched.county, matched.town, matched.base))
    done_osm = set(matched.osm_uid)
    miss = doors[[k not in done_doors for k in zip(doors.county, doors.town, doors.base)]].reset_index(drop=True)
    cand = b[(~b.uid.isin(done_osm)) & (~b.building.isin(NO_TRADE_FLOORS))][["uid", "levels", "geometry"]]
    if miss.empty or cand.empty:
        return pd.DataFrame(columns=cols)
    pts = gpd.GeoDataFrame(miss, geometry=gpd.points_from_xy(miss.lon, miss.lat), crs=4326).to_crs(3826)
    bg = cand.to_crs(3826)
    j = gpd.sjoin_nearest(pts, bg, how="left", max_distance=max_m, distance_col="d")
    j = j[~j.index.duplicated()]
    j = j[j.uid.notna()]
    if "t_floors" in j:
        ok = j.t_floors.isna() | j.levels.isna() | ((j.t_floors - j.levels).abs() <= 1)
        j = j[ok]
    return j[["county", "town", "base", "uid"]].rename(columns={"uid": "osm_uid"})


def main():
    t = time.time()
    con = connect(write=True)
    b = read_buildings()
    print(f"  OSM 建物 {len(b):,}，有樓層 {b.levels.notna().sum():,}（{time.time() - t:.0f}s）")

    doors = con.execute("""
        SELECT a.county, a.town, a.base, any_value(a.lon) AS lon, any_value(a.lat) AS lat,
               any_value(a.bldg_uid) AS bldg_uid, any_value(t.floors) AS t_floors
        FROM addresses a LEFT JOIN door_trade t USING (county, town, base)
        WHERE a.lon IS NOT NULL AND a.town IS NOT NULL GROUP BY 1, 2, 3""").df()
    d_within = assign_doors(doors, b)
    d_tp = assign_tp_overlap_doors(con, doors, b, d_within)
    d_mid = pd.concat([d_within, d_tp], ignore_index=True)
    d_near = assign_near_doors(doors, b, d_mid)
    d_df = pd.concat([d_mid, d_near], ignore_index=True).drop_duplicates(["county", "town", "base"])
    con.execute("CREATE OR REPLACE TABLE door_osm AS SELECT * FROM d_df")
    print(f"  門牌對應 OSM {len(d_df):,} / {len(doors):,}（框內 {len(d_within):,}、臺北建照重疊 +{len(d_tp):,}、臨邊 {NEAR_DOOR_MAX_M:g}m +{len(d_near):,}）")

    # 棟內門牌的實價樓層眾數；平手取較高（mode() 平手每次結果不同）
    tf = con.execute("""
        SELECT uid, floors AS trade_floors FROM (
            SELECT uid, floors, count(*) AS k FROM (
                -- 門牌本身沒有實價時用主號（5之1號 → 5號），和地址查詢與使照的規則一樣
                SELECT o.osm_uid AS uid, o.base, t.floors
                FROM door_osm o JOIN door_trade t ON t.county = o.county AND t.town = o.town
                     AND t.base IN (o.base, regexp_replace(o.base, '之\\d+號$', '號'))
                QUALIFY row_number() OVER (PARTITION BY o.county, o.town, o.base
                                           ORDER BY (t.base = o.base) DESC) = 1)
            GROUP BY ALL)
        QUALIFY row_number() OVER (PARTITION BY uid ORDER BY k DESC, floors DESC) = 1""").df()
    b = b.merge(tf, on="uid", how="left")
    b.loc[b.building.isin(NO_TRADE_FLOORS), "trade_floors"] = None
    mark_small_permits(con, b)
    # 棟內門牌的使用執照樓層眾數（permits.py 要先跑；地圖上色和建物卡片用，和地址查詢的使照樓層一致）
    has_permits = con.execute(
        "SELECT count(*) FROM information_schema.tables WHERE table_name = 'permits'").fetchall()[0][0]
    pf = con.execute("""
        SELECT uid, floors AS permit_floors FROM (
            SELECT uid, floors, count(*) AS k FROM (
                -- 門牌本身沒有使照時用主號（201之19號 → 201號），和地址查詢的規則一樣
                SELECT o.osm_uid AS uid, o.base, p.floors_above AS floors
                FROM door_osm o JOIN permits p ON p.county = o.county AND p.town = o.town
                     AND p.base IN (o.base, regexp_replace(o.base, '之\\d+號$', '號'))
                WHERE p.floors_above BETWEEN 1 AND 110 AND NOT p.small
                QUALIFY row_number() OVER (PARTITION BY o.county, o.town, o.base
                                           ORDER BY (p.base = o.base) DESC, p.year DESC) = 1)
            GROUP BY ALL)
        QUALIFY row_number() OVER (PARTITION BY uid ORDER BY k DESC, floors DESC) = 1""").df() if has_permits \
        else pd.DataFrame(columns=["uid", "permit_floors"])
    b = b.merge(pf, on="uid", how="left")
    b.loc[b.building.isin(NO_TRADE_FLOORS), "permit_floors"] = None
    # 人工校正（curated.py）：指定 OSM 建物的樓層
    has_corr = con.execute("SELECT count(*) FROM information_schema.tables WHERE table_name = 'corrections'").fetchall()[0][0]
    cur = (con.execute("SELECT osm_uid AS uid, any_value(floors_above) AS curated_floors, any_value(height_m) AS curated_height "
                       "FROM corrections "
                       "WHERE osm_uid IS NOT NULL GROUP BY 1").df() if has_corr else pd.DataFrame(columns=["uid", "curated_floors", "curated_height"]))
    b = b.merge(cur, on="uid", how="left")
    # 樓層不明的外框也收（地圖畫成灰色「樓層未知」），例：大葉高島屋、美麗華百樂園
    bounds = b.geometry.bounds
    odf = pd.DataFrame(
        {
            "uid": b.uid,
            "name": b.name,
            "building": b.building,
            "levels": b.levels,
            "height": b.height,
            "trade_floors": b.trade_floors.astype("Int16"),
            "permit_floors": b.permit_floors.astype("Int16"),
            "curated_floors": b.curated_floors.astype("Int16"),
            "curated_height": pd.to_numeric(b.curated_height, errors="coerce"),
            "minlon": bounds.minx,
            "minlat": bounds.miny,
            "maxlon": bounds.maxx,
            "maxlat": bounds.maxy,
            "wkb": b.geometry.to_wkb(),
        }
    )
    con.execute("CREATE OR REPLACE TABLE osm_buildings AS SELECT * FROM odf")
    print(
        f"  寫入 osm_buildings {len(odf):,}（OSM 樓層 {odf.levels.notna().sum():,}、"
        f"有實價樓層 {odf.trade_floors.notna().sum():,}、有使照樓層 {odf.permit_floors.notna().sum():,}）（{time.time() - t:.0f}s）"
    )

    parts = read_parts(b)
    con.execute("CREATE OR REPLACE TABLE osm_parts AS SELECT * FROM parts")
    print(f"  osm_parts {len(parts):,}（分棟，落在 {parts.parent_uid.nunique():,} 棟建物裡）")

    con.execute(SAME_OSM_SQL)
    n = con.execute("SELECT count(*), count(*) FILTER (WHERE spread = 0) FROM same_osm").fetchall()[0]
    print(f"  same_osm {n[0]:,}（棟內樓層一致 {n[1]:,}）")

    con.execute(PILLARS_SQL)
    print(f"  pillars {con.execute('SELECT count(*) FROM pillars').fetchall()[0][0]:,}（地圖方柱候選門牌）")

    from sitefloor import names  # 名稱搜尋：代表門牌要用 door_osm
    print(f"  bldg_names {names.build(con):,}（建物／建案名稱搜尋）")


if __name__ == "__main__":
    main()
