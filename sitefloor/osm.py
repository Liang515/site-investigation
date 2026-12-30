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

from sitefloor import permit_split
from sitefloor.db import connect
from sitefloor.derive import btype_mode_sql
from sitefloor.roofs import roof_kind

PBF = Path("data/raw/osm/taiwan-latest.osm.pbf")
CURATED_GEOJSON = Path("curated/buildings.geojson")


def _tag(s: str, k: str) -> str:
    if not isinstance(s, str) or not s:
        return ""
    m = re.search(r'"' + re.escape(k) + r'"=>"([^"]*)"', s)
    return m[1] if m else ""


def _osm_addr(tags: str) -> str:
    """從 OSM other_tags 拼出地址字串（供旅館等無門牌落點建物查代表門牌）。"""
    if not isinstance(tags, str) or not tags:
        return ""
    full = _tag(tags, "addr:full").strip()
    city, dist = _tag(tags, "addr:city").strip(), _tag(tags, "addr:district").strip()
    street, no = _tag(tags, "addr:street").strip(), _tag(tags, "addr:housenumber").strip()
    if no and no[-1].isdigit():
        no += "號"
    if full and re.search(r"[市縣].*?[區鄉鎮市]", full) and "號" in full:
        return full
    if city and dist and street and no:
        return f"{city}{dist}{street}{no}"
    if full and "號" in full:
        return full
    return f"{city}{dist}{street}{no}" if (street and no) else ""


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
        columns=["osm_id", "osm_way_id", "name", "building", "leisure", "amenity", "man_made", "other_tags"],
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
    df["roof"] = [roof_kind(*x) for x in zip(df.name, df.building, df.amenity, tags.map(lambda s: _tag(s, "religion") or None),
                                             tags.map(lambda s: _tag(s, "roof:shape") or None), df.man_made)]
    out = df[["uid", "name", "building", "levels", "height", "roof", "geometry"]].set_crs(4326, allow_override=True)
    if CURATED_GEOJSON.exists():
        extra = gpd.read_file(CURATED_GEOJSON).set_crs(4326, allow_override=True)
        for col in ("name", "building", "levels", "height", "roof"):
            if col not in extra:
                extra[col] = None
        extra["levels"] = pd.to_numeric(extra["levels"], errors="coerce").round().astype("Int16")
        extra["height"] = pd.to_numeric(extra["height"], errors="coerce")
        out = pd.concat([out, extra[["uid", "name", "building", "levels", "height", "roof", "geometry"]]], ignore_index=True)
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
# 無名稱建物內若僅有一處 OSM 旅館點位，僅對這些類型補上旅館名稱（避免把住宅大樓／醫院標成小旅社）
HOTEL_NAME_BLDG = ("hotel", "commercial", "office", "retail", "yes")
RESIDENTIAL_BTYPE_PAT = "住宅|華廈|公寓|套房|透天"


def read_hotel_points() -> gpd.GeoDataFrame:
    """OSM 旅館點位（tourism=hotel 且有名稱），供搜尋與無名建物補名用。"""
    df = pyogrio.read_dataframe(
        PBF,
        layer="points",
        columns=["osm_id", "name", "other_tags"],
        where="other_tags LIKE '%\"tourism\"=>\"hotel\"%' AND name IS NOT NULL",
    )
    df = df[df.name.astype(str).str.strip() != ""].copy()
    df["name"] = df.name.astype(str).str.strip()
    df["raw_addr"] = df.other_tags.fillna("").map(_osm_addr)
    return df[["name", "raw_addr", "geometry"]].set_crs(4326, allow_override=True)


def read_hotel_polygons() -> pd.DataFrame:
    """OSM 旅館多邊形（tourism=hotel 或 building=hotel 且有名稱、有地址標籤），
    補上沒有門牌落入外框的飯店與園區型渡假飯店，僅供名稱搜尋，不改變 3D 建物外框。"""
    df = pyogrio.read_dataframe(
        PBF,
        layer="multipolygons",
        columns=["osm_id", "osm_way_id", "name", "other_tags"],
        where="(tourism = 'hotel' OR building = 'hotel') AND name IS NOT NULL",
        read_geometry=False,
    )
    df = df[df.name.astype(str).str.strip() != ""].copy()
    df["osm_uid"] = "osm:" + df.osm_way_id.fillna("r" + df.osm_id.astype(str)).astype(str)
    df["name"] = df.name.astype(str).str.strip()
    df["raw_addr"] = df.other_tags.fillna("").map(_osm_addr)
    df = df[df.raw_addr != ""]
    return df[["osm_uid", "name", "raw_addr"]].drop_duplicates()


def assign_hotel_points(hotels: gpd.GeoDataFrame, b: gpd.GeoDataFrame) -> pd.DataFrame:
    """將 OSM 旅館點位對應到所在的最內層 OSM 建物（沒落入外框的保留 osm_uid=None）。"""
    cols = ["osm_uid", "name", "raw_addr"]
    if hotels.empty:
        return pd.DataFrame(columns=cols)
    h = hotels.reset_index(drop=True)
    if b.empty:
        return pd.DataFrame({"osm_uid": None, "name": h.name, "raw_addr": h.raw_addr})
    j = gpd.sjoin(h[["geometry"]], b[["uid", "geometry"]], predicate="within")
    if not j.empty:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            j["area"] = b.geometry.area.loc[j.index_right].to_numpy()
        j = j.sort_values("area", kind="stable")
        j = j[~j.index.duplicated()]
        uid_map = j["uid"]
    else:
        uid_map = pd.Series(dtype=object)
    return pd.DataFrame({"osm_uid": h.index.map(uid_map), "name": h.name, "raw_addr": h.raw_addr})


def backfill_hotel_names(b: gpd.GeoDataFrame, hotel_pts: pd.DataFrame,
                         res_uids: set[str] | None = None) -> int:
    """無名稱的 OSM 建物若棟內剛好只有一家旅館點位、且非住宅型建物，補上該旅館名稱。"""
    if b.empty or hotel_pts.empty:
        return 0
    in_b = hotel_pts.dropna(subset=["osm_uid"])
    if in_b.empty:
        return 0
    counts = in_b.groupby("osm_uid")["name"].nunique()
    single = counts[counts == 1].index
    hmap = in_b[in_b.osm_uid.isin(single)].drop_duplicates("osm_uid").set_index("osm_uid")["name"]
    res = res_uids or set()
    unnamed = b.name.isna() | (b.name.astype(str).str.strip() == "")
    ok_type = b.building.isin(HOTEL_NAME_BLDG) & ~((b.building == "yes") & b.uid.isin(res))
    cand = b.uid.map(hmap)
    mask = unnamed & ok_type & cand.notna()
    b.loc[mask, "name"] = cand[mask]
    return int(mask.sum())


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


STANDING_SALES = 2  # 新使照發出後舊屋的買賣筆數達到這個數：舊屋還在，不是原址重建
SMALL_PERMIT = 0.25  # 使照建築面積不到 OSM 外框面積的這個比例 → 使照講的是附屬小建物


def outline_info(b: gpd.GeoDataFrame) -> dict[str, tuple]:
    """{uid: (名稱, OSM 樓層, 外框 m²)}，缺值一律轉成 None（permit_split 不用 pandas）。"""
    return {u: (n if isinstance(n, str) else None, None if pd.isna(lv) else int(lv), a)
            for u, n, lv, a in zip(b.uid, b.name, b.levels, b.geometry.to_crs(3826).area)}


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


# 外框以大樓為主、但也框到隔壁矮房的門牌：棟內實價是一個門牌一票，矮房門牌多就把大樓壓成矮房。
# 逐棟對過正射影像才列入（2026-12-30）；整排或整個街廓畫成一個外框、大樓只占一小塊的不列（改了會把矮房畫成大樓）。
# 只改地圖上這棟的樓層。不用 floor_corrections.csv：那張表會連框內矮房的地址查詢一起改掉。
TOWER_FLOORS = {
    "osm:1189553879": 9,  # 臺中沙鹿 世界1景
    "osm:1216794124": 7,  # 彰化北斗 松順園邸
    "osm:1221975060": 8,  # 彰化溪湖 泰榮榮華富貴大樓
    "osm:1483800960": 10,  # 臺中龍井 林維洄東海
    "osm:443561780": 10,  # 新北樹林 大福大貴
    "osm:764156980": 10,  # 臺北松山 八德路三段156號
    "osm:902641090": 15,  # 高雄小港 康莊大道
}


def tower_floors(b: pd.DataFrame, seen: set[tuple[str, int]]) -> pd.Series:
    """套用 TOWER_FLOORS 後的 trade_floors。seen＝棟內門牌實價出現過的 (uid, 樓層)；
    外框日後重畫、框內已經沒有這個樓層的門牌時不套用。"""
    fix = b.uid.map({u: f for u, f in TOWER_FLOORS.items() if (u, f) in seen})
    return b.trade_floors.where(fix.isna(), fix)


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
            SELECT uid, floors, count(*) AS k, own FROM (
                -- 門牌本身沒有實價時用主號（5之1號 → 5號），和地址查詢與使照的規則一樣；
                -- 同棟有門牌自己的實價時只看自己的（和使照相符 24／37，連借來的一起投票 11／37，2026-12-25）
                SELECT o.osm_uid AS uid, o.base, t.floors, (t.base = o.base) AS own
                FROM door_osm o JOIN door_trade t ON t.county = o.county AND t.town = o.town
                     AND t.base IN (o.base, regexp_replace(o.base, '之\\d+號$', '號'))
                QUALIFY row_number() OVER (PARTITION BY o.county, o.town, o.base
                                           ORDER BY (t.base = o.base) DESC) = 1)
            GROUP BY ALL)
        QUALIFY row_number() OVER (PARTITION BY uid ORDER BY own DESC, k DESC, floors DESC) = 1""").df()
    b = b.merge(tf, on="uid", how="left")
    b.loc[b.building.isin(NO_TRADE_FLOORS), "trade_floors"] = None
    mark_small_permits(con, b)
    if con.execute("SELECT count(*) FROM information_schema.tables WHERE table_name = 'permits'").fetchall()[0][0]:
        n_same, n_far = permit_split.mark_lend(con)
        print(f"  之號借主號使照：臺北同一外框可借 {n_same:,}、新北太遠不借 {n_far:,} 個門牌")
    n_split = permit_split.apply(con, outline_info(b))
    print(f"  一張使照好幾棟：{n_split:,} 門牌改用所在那棟的樓層")
    # 棟內門牌的使用執照樓層眾數（permits.py 要先跑；地圖上色和建物卡片用，和地址查詢的使照樓層一致）
    has_permits = con.execute(
        "SELECT count(*) FROM information_schema.tables WHERE table_name = 'permits'").fetchall()[0][0]
    pf = con.execute(f"""
        SELECT uid, floors AS permit_floors, own AS permit_own FROM (
            SELECT uid, floors, count(*) AS k, own FROM (
                -- 門牌本身沒有使照時用主號（201之19號 → 201號），和地址查詢的規則一樣
                SELECT o.osm_uid AS uid, o.base, p.floors_above AS floors, (p.base = o.base) AS own
                FROM door_osm o JOIN permits p ON p.county = o.county AND p.town = o.town
                     AND p.base IN (o.base, regexp_replace(o.base, '之\\d+號$', '號'))
                WHERE p.floors_above BETWEEN 1 AND 110 AND NOT p.small
                  AND {permit_split.may_borrow('p', 'o.base')}
                QUALIFY row_number() OVER (PARTITION BY o.county, o.town, o.base
                                           ORDER BY (p.base = o.base) DESC, p.year DESC) = 1)
            GROUP BY ALL)
        QUALIFY row_number() OVER (PARTITION BY uid ORDER BY own DESC, k DESC, floors DESC) = 1""").df() if has_permits \
        else pd.DataFrame(columns=["uid", "permit_floors", "permit_own"])
    b = b.merge(pf, on="uid", how="left")
    b.loc[b.building.isin(NO_TRADE_FLOORS), "permit_floors"] = None
    # 原址拆除重建：非變更使照竣工年明顯晚於實價建築完成年且樓層增加時，不採舊屋實價樓層，改用新使照樓層
    if has_permits:
        rebuilt_uids = {u for (u,) in con.execute("""
            WITH ob_p AS (
                SELECT o.osm_uid AS uid, max(p.year) AS pyr
                FROM door_osm o JOIN permits p USING (county, town, base)
                WHERE NOT p.small AND p.floors_above BETWEEN 1 AND 110
                  AND coalesce(p.permit_no, '') NOT LIKE '%變使%' AND p.year IS NOT NULL
                GROUP BY 1
            ),
            ob_t AS (
                SELECT o.osm_uid AS uid, mode(tr.built_year) AS tyr
                FROM door_osm o JOIN trades tr USING (county, town, base)
                WHERE tr.built_year IS NOT NULL GROUP BY 1
            )
            SELECT p.uid FROM ob_p p JOIN ob_t t USING (uid) WHERE p.pyr > t.tyr + 5""").fetchall()}
        # 新使照之後還有好幾筆舊屋買賣，表示舊屋還在（新大樓蓋在旁邊、門牌點落進同一個外框），不算重建；
        # OSM 標的就是新使照樓層時照樣採新使照
        standing = {u for (u,) in con.execute(f"""
            WITH ob_p AS (
                SELECT o.osm_uid AS uid, max(p.year) AS pyr
                FROM door_osm o JOIN permits p USING (county, town, base)
                WHERE NOT p.small AND coalesce(p.permit_no, '') NOT LIKE '%變使%' AND p.year IS NOT NULL GROUP BY 1
            )
            SELECT o.osm_uid FROM door_osm o JOIN trades tr USING (county, town, base) JOIN ob_p p ON p.uid = o.osm_uid
            WHERE tr.kind = '買賣' AND tr.built_year < p.pyr - 5 AND year(tr.trade_date) > p.pyr
            GROUP BY 1 HAVING count(*) >= {STANDING_SALES}""").fetchall()}
        rebuilt_uids -= standing - set(b.uid[b.levels.notna() & (b.levels == b.permit_floors)])
        if rebuilt_uids:
            rmask = (b.uid.isin(rebuilt_uids) & b.trade_floors.notna() & b.permit_floors.notna()
                     & (b.permit_floors >= b.trade_floors + 2))
            if rmask.any():
                b.loc[rmask, "trade_floors"] = None
                print(f"  重建建物改採新使照樓層（略過舊屋實價）：{int(rmask.sum()):,} 棟")
    if has_permits:
        ba = dict(con.execute("""SELECT o.osm_uid, max(p.bldg_area) FROM door_osm o JOIN permits p USING (county, town, base)
                                 WHERE NOT p.small GROUP BY 1""").fetchall())
        yard = [f is not None and not pd.isna(f) and permit_split.campus(n, k, a, ba.get(u))
                for u, n, k, f, a in zip(b.uid, b.name, b.building, b.permit_floors, b.geometry.to_crs(3826).area)]
        b.loc[yard, "permit_floors"] = None
        print(f"  整個校園的使照套到小外框、不採用：{sum(yard):,} 棟")
    other = [permit_split.borrowed(None if pd.isna(p) else int(p), None if pd.isna(lv) else int(lv), own=not pd.isna(o) and bool(o))
             for p, lv, o in zip(b.permit_floors, b.levels, b.permit_own)]
    b.loc[other, "permit_floors"] = None
    print(f"  主號的使照是別棟、改用 OSM 樓層：{sum(other):,} 棟")
    small = [permit_split.minor(*(None if pd.isna(x) else int(x) for x in v), k)
             for *v, k in zip(b.permit_floors, b.levels, b.building)]
    b.loc[small, "permit_floors"] = None
    print(f"  使照只是小增建、改用 OSM 樓層：{sum(small):,} 棟")
    lose = [permit_split.outvoted(*(None if pd.isna(x) else int(x) for x in v))
            for v in zip(b.trade_floors, b.permit_floors, b.levels)]
    b.loc[lose, "trade_floors"] = None
    print(f"  使照與 OSM 一致、實價不同，採使照：{sum(lose):,} 棟")
    seen = set(con.execute("""SELECT DISTINCT o.osm_uid, t.floors FROM door_osm o JOIN door_trade t USING (county, town, base)
                              WHERE list_contains(?, o.osm_uid)""", [list(TOWER_FLOORS)]).fetchall())
    b["trade_floors"] = tower_floors(b, seen)
    print(f"  外框混到矮房門牌、改用大樓樓層：{sum((u, f) in seen for u, f in TOWER_FLOORS.items()):,} 棟")
    # 旅館點位與多邊形：補上無名非住宅建物的單一旅館名稱，並寫入 osm_hotels 供 names.build() 納入搜尋
    h_pts = assign_hotel_points(read_hotel_points(), b)
    res_uids = {u for (u,) in con.execute(f"""
        SELECT DISTINCT o.osm_uid FROM door_osm o JOIN door_trade t USING (county, town, base)
        WHERE regexp_matches(coalesce(t.btype, ''), '{RESIDENTIAL_BTYPE_PAT}')""").fetchall()}
    n_hfill = backfill_hotel_names(b, h_pts, res_uids)
    h_df = pd.concat([h_pts, read_hotel_polygons()], ignore_index=True).drop_duplicates(["osm_uid", "name", "raw_addr"])
    con.execute("CREATE OR REPLACE TABLE osm_hotels AS SELECT osm_uid::VARCHAR AS osm_uid, "
                "name::VARCHAR AS name, raw_addr::VARCHAR AS raw_addr FROM h_df")
    print(f"  osm_hotels {len(h_df):,}（無名建物補上旅館名稱 +{n_hfill:,} 棟）")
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
            "roof": b.roof,  # 自動套的屋頂類型（roofs.py），NULL＝平頂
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
