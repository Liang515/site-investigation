"""建物風險資訊（第一期）：每個門牌的災害潛勢（E）與使用性質（O），構造（C）沿用查詢結果。

災害潛勢圖（政府資料開放授權第 1 版），都是 TWD97 (EPSG:3826)：
- 淹水潛勢：經濟部水利署 淹水潛勢圖（data.gov.tw/dataset/25766）全國版，定量降雨 24 小時 500mm、650mm 兩種情境。
  水利署說明：僅供防救災參考，不適用於土地使用管制或土地利用之依據。
- 活動斷層地質敏感區、山崩與地滑地質敏感區：經濟部地質調查及礦業管理中心 地質敏感區範圍數值檔
  （data.gov.tw/dataset/27744）。實際範圍以公告圖資為準。
- 土石流潛勢溪流影響範圍：農業部農村發展及水土保持署（data.gov.tw/dataset/176526，115 年度 1,753 條）。
- 土壤液化潛勢：地調所 土壤液化潛勢查詢系統（liquefaction.gsmma.gov.tw）的全國圖層，data.gov.tw/dataset/28708
  列的下載頁已失效，改用其 ArcGIS 查詢服務下載（download_liquefaction）。澎湖、金門、連江沒有圖資。

使用性質：門牌所有實價紀錄的「主要用途」「都市土地使用分區」眾數（trades.usage／zoning）。

安全防護（第二期）：
- 最近的消防分隊（名稱、直線距離）：內政部消防署 救援與應變單位點位（data.gov.tw/dataset/5969），只取「分隊」。
- 最近的消防栓距離、100 公尺內消防栓數：台灣自來水公司（data.gov.tw/dataset/44642，臺北自來水事業處轄區以外）
  ＋臺北自來水事業處 大臺北地區消防栓（data.gov.tw/dataset/128639）。金門、連江沒有資料。
距離都是直線距離，不是道路距離。

鄰棟距（曝險）：門牌所在的 OSM 建物外框（door_osm）到最近其他外框的距離、10 公尺內的鄰棟數。
共用牆或外框重疊＝0（連棟）；一棟包著另一棟的巢狀外框不算鄰棟。OSM 把一棟切成幾塊時，大部分落在同一個臺北建照
套繪外框（5 層以上）裡的先合併成一棟。其他縣市沒有可用的依據（OSM 本身的名稱、樓層、共用邊都分不出來；
臺中建物圖把整排連棟透天畫成一塊），仍可能把同一棟的另一塊當成貼鄰。OSM 鄉村地區常缺建物，距離可能高估。

輸出：
- door_risk：county, town, base, flood500, flood650, liquefaction, fault, landslide, debris, usage, zoning,
  fire_station, fire_station_m, hydrant_m, hydrants_100m, neighbor_m, neighbors_10m,
  factory_n, factory_ind, factory_hazard, factory_flags（登記工廠，見 factory.py）, biz_n, biz（營業登記，見 business.py）,
  on_map（門牌有座標；只有工廠或營業登記、不在門牌點位裡的門牌＝false，區域統計不算）
  （neighbor_m 空白但 neighbors_10m 有值＝NEIGHBOR_MAX 公尺內沒有其他建物；兩個都空白＝門牌不在 OSM 建物裡）
  （災害欄位：落在範圍內才有值；沒有值＝不在範圍內或該區沒有圖資，見 risk_coverage）
- hazard_zones：kind, value, rank, 外接矩形, wkb — 地圖圖層用（外框簡化 5 公尺、經緯度）
- risk_coverage：kind, county — 各圖資涵蓋的縣市（查詢時區分「不在範圍內」與「此區無圖資」）
用法：uv run python -m sitefloor.risk   （土壤液化圖資先跑 uv run python -m sitefloor.risk --download-liquefaction；trades、addresses 之後；資料放在 data/raw/hazards/，見 README）
"""

import csv
import io
import time
import zipfile
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import pyogrio
import shapely

from sitefloor import business, factory
from sitefloor.db import connect
from sitefloor.lookup import NO_MAP

RAW = Path("data/raw/hazards")
CRS = 3826  # TWD97 TM2（121°）
FLOOD = {"flood500": "定量降雨24小時500mm", "flood650": "定量降雨24小時650mm"}
FLOOD_ORDER = ["0.3-0.5", "0.5-1.0", "1.0-2.0", "2.0-3.0", ">3.0"]
LIQ_LEVELS = ["低潛勢", "中潛勢", "高潛勢"]
ALL_COUNTIES = ["基隆市", "臺北市", "新北市", "桃園市", "新竹市", "新竹縣", "苗栗縣", "臺中市", "彰化縣", "南投縣",
                "雲林縣", "嘉義市", "嘉義縣", "臺南市", "高雄市", "屏東縣", "宜蘭縣", "花蓮縣", "臺東縣", "澎湖縣",
                "金門縣", "連江縣"]
# 山崩與地滑地質敏感區的劃定範圍名稱 → 縣市（有劃定的縣市才算有圖資）
NO_INFO = ("見其他登記事項", "見其它登記事項", "其他", "")  # 主要用途／使用分區裡沒有資訊的值
_LANDSLIDE_AREA = {"嘉義縣市": ["嘉義縣", "嘉義市"], "新竹縣市": ["新竹縣", "新竹市"]}


def _geosens_list() -> list[dict]:
    with open(RAW / "geosens" / "list.csv", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _read(path, crs: int = CRS, **kw) -> gpd.GeoDataFrame:
    """crs：檔案沒附 .prj 時用的座標系統（地質敏感區有幾個檔沒附，清單註明 TWD97）。"""
    g = pyogrio.read_dataframe(path, **kw)
    g = (g.set_crs(crs, allow_override=True) if g.crs is None else g).to_crs(CRS)
    g["geometry"] = g.geometry.force_2d()
    return g.explode(index_parts=False).reset_index(drop=True)  # 拆成單一多邊形，空間索引才有效率


def flood_layer(name: str) -> gpd.GeoDataFrame:
    scen = FLOOD[name]
    folder = scen.replace("定量降雨24小時", "Flood_").replace("mm", "mm_24HR")
    # 深度用 Class（1–5）換算：原始 flood_dept 文字有 15 筆是亂碼（例：「0.3-0.>3.0」），Class 都正確
    g = _read(f"/vsizip/{RAW}/flood/{scen}.zip/{folder}/{folder}.shp", columns=["Class"])
    g["rank"] = g.Class.astype(int) - 1
    g["value"] = g["rank"].map(dict(enumerate(FLOOD_ORDER)))
    return g[["value", "rank", "geometry"]]


def geosens_layer(prefix: str) -> gpd.GeoDataFrame:
    """F＝活動斷層（value＝斷層名稱，例：車籠埔斷層）、L＝山崩與地滑（value＝「位於地質敏感區」）。"""
    names = {r["地質敏感區編號"]: r["地質敏感區名稱"] for r in _geosens_list()}
    parts = []
    for d in sorted(p for p in (RAW / "geosens").iterdir() if p.is_dir() and p.name.startswith(prefix)):
        for shp in d.rglob("*.shp"):
            g = _read(shp, read_geometry=True, columns=[])
            code = d.name.split("-")[0]
            g["value"] = names.get(code, code) if prefix == "F" else "位於地質敏感區"
            parts.append(g[["value", "geometry"]])
    g = pd.concat(parts, ignore_index=True)
    return gpd.GeoDataFrame(g, crs=CRS).assign(rank=0)


def debris_layer() -> gpd.GeoDataFrame:
    shp = next((RAW / "debris").rglob("*.shp"))
    g = _read(shp, columns=["Debrisno", "Risk"])
    g["value"] = g.Debrisno + "（" + g.Risk.fillna("") + "風險）"
    return g.assign(rank=g.Risk.map({"低": 0, "中": 1, "高": 2}).fillna(0))[["value", "rank", "geometry"]]


# 地調所全國土壤液化潛勢圖（土壤液化潛勢查詢系統的 ArcGIS 圖層，2026-09-21 版，含 2021 與 2026 年產製範圍）
# TYPE：HIGH／MED／LOW＝高／中／低潛勢，NOT＝已調查、非液化區；沒被任何區塊蓋到＝沒有圖資
LIQ_URL = "https://gis.liquid.net.tw/arcgis/rest/services/P04032/Soil_cgs_2026/MapServer/0/query"
LIQ_FILE = RAW / "liquefaction" / "cgs" / "cgs_2026.geojson"
LIQ_TYPES = {"LOW": "低潛勢", "MED": "中潛勢", "HIGH": "高潛勢"}
LIQ_COUNTIES = [c for c in ALL_COUNTIES if c not in ("澎湖縣", "金門縣", "連江縣")]  # 離島沒有圖資


def download_liquefaction(page: int = 25):
    """下載地調所全國土壤液化潛勢圖（約 490 塊、7 MB，經緯度 GeoJSON）。"""
    import json
    import urllib.parse
    import urllib.request

    from sitefloor.update import CTX

    feats: list = []
    while True:
        q = urllib.parse.urlencode({"where": "1=1", "outFields": "TYPE,Yr", "outSR": 4326, "f": "geojson",
                                    "orderByFields": "OBJECTID", "resultOffset": len(feats),
                                    "resultRecordCount": page})
        req = urllib.request.Request(f"{LIQ_URL}?{q}", headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, context=CTX, timeout=300) as r:
            got = json.load(r)["features"]
        feats += got
        if len(got) < page:
            break
    LIQ_FILE.parent.mkdir(parents=True, exist_ok=True)
    LIQ_FILE.write_text(json.dumps({"type": "FeatureCollection", "features": feats}))
    print(f"  土壤液化 {len(feats)} 塊 → {LIQ_FILE}")


def _liq_all() -> gpd.GeoDataFrame:
    g = _read(LIQ_FILE, columns=["TYPE"])
    g["geometry"] = g.make_valid()  # 有 26 塊自我交錯
    return g


def liquefaction_layer() -> gpd.GeoDataFrame:
    rank = {v: i for i, v in enumerate(LIQ_LEVELS)}
    g = _liq_all()
    g["value"] = g.TYPE.map(LIQ_TYPES)
    g = g.dropna(subset=["value"])
    return g.assign(rank=g.value.map(rank))[["value", "rank", "geometry"]]


HYDRANT_RADIUS = 100  # 公尺
_NO_HYDRANT_DATA = ("金門縣", "連江縣")


def _csv(raw: bytes) -> pd.DataFrame:
    for enc in ("utf-8-sig", "cp950"):
        try:
            return pd.read_csv(io.BytesIO(raw), dtype=str, encoding=enc)
        except UnicodeDecodeError:
            continue
    raise ValueError("無法判斷編碼")


def fire_stations() -> gpd.GeoDataFrame:
    """消防分隊（座標欄名寫 TWD97，實際是經緯度）。"""
    u = _csv((RAW / "fire" / "units.csv").read_bytes()).iloc[:, :5]
    u.columns = ["name", "addr", "tel", "x", "y"]
    u = u[u.name.str.contains("分隊", na=False)].dropna(subset=["x", "y"])
    g = gpd.GeoDataFrame(u[["name"]], geometry=gpd.points_from_xy(u.x.astype(float), u.y.astype(float)), crs=4326)
    return g.to_crs(CRS).reset_index(drop=True)


def hydrants() -> gpd.GeoSeries:
    pts = []
    with zipfile.ZipFile(RAW / "fire" / "hydrant_twc.zip") as z:
        for n in z.namelist():
            if n.endswith("消防栓.csv") and not n.startswith("schema"):
                d = _csv(z.read(n))
                pts.append(gpd.points_from_xy(d["栓位X坐標(TWD97)"].astype(float), d["栓位Y坐標(TWD97)"].astype(float)))
    tp = _csv((RAW / "fire" / "hydrant_taipei.csv").read_bytes())
    pts.append(gpd.points_from_xy(tp["97X座標"].astype(float), tp["97Y座標"].astype(float)))
    return gpd.GeoSeries(np.concatenate([np.asarray(p) for p in pts]), crs=CRS)


def protection(pts: gpd.GeoDataFrame) -> pd.DataFrame:
    """每個門牌：最近消防分隊與距離、最近消防栓距離、100 公尺內消防栓數（直線距離，公尺）。"""
    geoms = pts.geometry.values
    st = fire_stations()
    i, d = shapely.STRtree(st.geometry.values).query_nearest(geoms, return_distance=True, all_matches=False)
    out = pd.DataFrame(index=pts.index)
    out.loc[pts.index[i[0]], "fire_station"] = st.name.values[i[1]]
    out.loc[pts.index[i[0]], "fire_station_m"] = np.round(d).astype(int)
    hy = hydrants()
    tree = shapely.STRtree(hy.values)
    i, d = tree.query_nearest(geoms, return_distance=True, all_matches=False, max_distance=2000)
    out.loc[pts.index[i[0]], "hydrant_m"] = np.round(d).astype(int)
    near = tree.query(geoms, predicate="dwithin", distance=HYDRANT_RADIUS)
    out["hydrants_100m"] = np.bincount(near[0], minlength=len(pts))
    no_data = pts.county.isin(_NO_HYDRANT_DATA).values
    out.loc[no_data, ["hydrant_m", "hydrants_100m"]] = None
    return out.astype({"fire_station_m": "Int32", "hydrant_m": "Int32", "hydrants_100m": "Int32"})


NEIGHBOR_MAX = 30  # 公尺；更遠視為沒有鄰棟
NEIGHBOR_CLOSE = 10  # 公尺；鄰棟數的範圍


def neighbors(geoms: np.ndarray) -> pd.DataFrame:
    """每個外框（TWD97 公尺）到最近其他外框的距離（公尺，一位小數；NEIGHBOR_MAX 內沒有＝空白）、
    NEIGHBOR_CLOSE 公尺內的鄰棟數。巢狀外框（一個蓋住另一個）不算鄰棟。"""
    tree = shapely.STRtree(geoms)
    i, j = tree.query(geoms, predicate="dwithin", distance=NEIGHBOR_MAX)
    keep = i < j  # 每對只算一次，之後兩邊都記
    i, j = i[keep], j[keep]
    nested = shapely.covers(geoms[i], geoms[j]) | shapely.covers(geoms[j], geoms[i])
    i, j = i[~nested], j[~nested]
    d = shapely.distance(geoms[i], geoms[j])
    a, d = np.concatenate([i, j]), np.concatenate([d, d])
    nearest = np.full(len(geoms), np.inf)
    np.minimum.at(nearest, a, d)
    out = pd.DataFrame({"neighbor_m": np.where(np.isfinite(nearest), np.round(nearest, 1), np.nan),
                        "neighbors_10m": np.bincount(a[d <= NEIGHBOR_CLOSE], minlength=len(geoms))})
    return out.astype({"neighbors_10m": "Int32"})


SAME_BUILDING = 0.5  # OSM 外框有這個比例以上的面積落在同一個建照套繪外框裡，就視為同一棟的一部分
MERGE_MIN_FLOORS = 5  # 4 層以下的建照常是一張建照蓋好幾戶的連棟／雙併透天，那是真的貼鄰，不合併


def merge_split(geoms: np.ndarray, footprints: np.ndarray, floors: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """OSM 常把一棟大樓畫成好幾塊並排的外框（不是巢狀），算鄰棟距會變成「共用牆」。
    用建照套繪外框（footprints，地上樓層 floors）當同一棟的依據：大部分面積落在同一個 MERGE_MIN_FLOORS 層以上
    套繪外框裡的 OSM 外框合併成一個。回傳（合併後的外框, 每個原外框對應的合併後索引）。"""
    group = np.arange(len(geoms))
    footprints = footprints[np.nan_to_num(np.asarray(floors, dtype=float)) >= MERGE_MIN_FLOORS]
    if len(footprints):
        i, j = shapely.STRtree(footprints).query(geoms, predicate="intersects")
        frac = shapely.area(shapely.intersection(geoms[i], footprints[j])) / shapely.area(geoms[i])
        ok = frac >= SAME_BUILDING  # 比例過半，每個 OSM 外框最多對到一個套繪外框
        group[i[ok]] = len(geoms) + j[ok]
    labels, idx = np.unique(group, return_inverse=True)
    merged = np.array([shapely.union_all(geoms[idx == k]) if lab >= len(geoms) else geoms[lab]
                       for k, lab in enumerate(labels)], dtype=object)
    return merged, idx


def door_neighbors(con) -> pd.DataFrame:
    """每個門牌（door_osm）所在 OSM 建物的鄰棟距。同一張建照被 OSM 切成幾塊的先合併（merge_split）。
    沒有 OSM 表時回空表。"""
    cols = ["county", "town", "base", "neighbor_m", "neighbors_10m"]
    has = con.execute("SELECT count(*) FROM information_schema.tables "
                      "WHERE table_name IN ('osm_buildings', 'door_osm')").fetchone()[0]
    if has < 2:
        return pd.DataFrame(columns=cols)
    b = con.execute("SELECT uid, wkb FROM osm_buildings").df()
    geoms = np.asarray(gpd.GeoSeries.from_wkb(b.wkb.map(bytes), crs=4326).to_crs(CRS).values)
    f = con.execute("SELECT floors_above, wkb FROM buildings WHERE permit_no IS NOT NULL AND wkb IS NOT NULL").df()
    fp = shapely.make_valid(np.asarray(gpd.GeoSeries.from_wkb(f.wkb.map(bytes), crs=4326).to_crs(CRS).values))
    merged, idx = merge_split(geoms, fp, f.floors_above.to_numpy(dtype=float, na_value=np.nan))
    nb = neighbors(merged).iloc[idx].reset_index(drop=True).assign(osm_uid=b.uid.values)
    d = con.execute("SELECT county, town, base, osm_uid FROM door_osm").df()
    return d.merge(nb, on="osm_uid")[cols]


def coverage() -> pd.DataFrame:
    """各圖資涵蓋的縣市。"""
    ls = []
    for r in _geosens_list():
        if r["地質敏感區編號"].startswith("L"):
            area = r["地質敏感區名稱"].split("-")[0]
            ls += _LANDSLIDE_AREA.get(area, [area])
    cov = {k: ALL_COUNTIES for k in (*FLOOD, "fault", "debris")}
    cov["landslide"] = sorted(set(ls))
    cov["liquefaction"] = LIQ_COUNTIES
    cov["hydrant"] = [c for c in ALL_COUNTIES if c not in _NO_HYDRANT_DATA]
    return pd.DataFrame([(k, c) for k, cs in cov.items() for c in cs], columns=["kind", "county"])


ZONE_LAYERS = ["flood500", "liquefaction", "fault", "landslide", "debris"]  # 地圖圖層（淹水只畫 500mm 情境）
SIMPLIFY_M = 5  # 地圖用外框簡化的容許誤差（公尺）


def zones(layers: dict) -> pd.DataFrame:
    """地圖圖層用的範圍：簡化外框、轉經緯度，附外接矩形供依畫面範圍查詢。"""
    parts = []
    for k in ZONE_LAYERS:
        g = layers[k]()
        g["geometry"] = g.geometry.simplify(SIMPLIFY_M, preserve_topology=True)
        g = g[~g.geometry.is_empty].to_crs(4326)
        b = g.geometry.bounds
        parts.append(pd.DataFrame({"kind": k, "value": g.value.values, "rank": g["rank"].astype(int).values,
                                   "minlon": b.minx.values, "minlat": b.miny.values,
                                   "maxlon": b.maxx.values, "maxlat": b.maxy.values,
                                   "wkb": shapely.to_wkb(g.geometry.values)}))
    st = fire_stations().to_crs(4326)  # 消防分隊（點）
    parts.append(pd.DataFrame({"kind": "fire_station", "value": st.name.values, "rank": 0,
                               "minlon": st.geometry.x.values, "minlat": st.geometry.y.values,
                               "maxlon": st.geometry.x.values, "maxlat": st.geometry.y.values,
                               "wkb": shapely.to_wkb(st.geometry.values)}))
    return pd.concat(parts, ignore_index=True)


def _match(pts: gpd.GeoDataFrame, layer: gpd.GeoDataFrame) -> pd.Series:
    """每個門牌落在哪個範圍；同時落在多個時取最嚴重的（rank 最大），一樣嚴重時取名稱在前的（每次重建結果才會一樣）。"""
    j = gpd.sjoin(pts[["geometry"]], layer[["value", "rank", "geometry"]], predicate="within")
    j = j.sort_values(["rank", "value"], ascending=[False, True])
    return j[~j.index.duplicated()].value


def main():
    t = time.time()
    con = connect(write=True)
    doors = con.execute("""
        SELECT county, town, base, avg(lon) AS lon, avg(lat) AS lat FROM addresses
        WHERE lon IS NOT NULL AND town IS NOT NULL GROUP BY ALL""").df()
    pts = gpd.GeoDataFrame(doors, geometry=gpd.points_from_xy(doors.lon, doors.lat), crs=4326).to_crs(CRS)
    print(f"  門牌 {len(pts):,}（{time.time() - t:.0f}s）")
    layers = {"flood500": lambda: flood_layer("flood500"), "flood650": lambda: flood_layer("flood650"),
              "fault": lambda: geosens_layer("F"), "landslide": lambda: geosens_layer("L"),
              "debris": debris_layer, "liquefaction": liquefaction_layer}
    out = doors[["county", "town", "base"]].copy()
    out["on_map"] = True
    for k, load in layers.items():
        layer = load()
        out[k] = _match(pts, layer)
        if k == "liquefaction":  # 有圖資的縣市裡，沒被任何區塊（含非液化區）蓋到的門牌＝此區無圖資
            mapped = pts.index.isin(gpd.sjoin(pts[["geometry"]], _liq_all()[["geometry"]], predicate="within").index)
            out.loc[~mapped & pts.county.isin(LIQ_COUNTIES).values, k] = NO_MAP
        print(f"  {k:12s} 範圍 {len(layer):,} 塊 → 門牌 {out[k].notna().sum():,}（{time.time() - t:.0f}s）")

    prot = protection(pts)
    for c in prot.columns:
        out[c] = prot[c]
    print(f"  安全防護：最近分隊中位數 {prot.fire_station_m.median():.0f} m、"
          f"100m 內有消防栓 {(prot.hydrants_100m > 0).mean():.0%}（{time.time() - t:.0f}s）")

    try:
        fac = factory.load()
    except (OSError, ValueError, KeyError, StopIteration) as e:  # 下載失敗又沒有舊檔：這次先不放工廠資料，不擋其他欄位
        print(f"  登記工廠：無法取得（{e}），略過")
        fac = factory.door_factory(pd.DataFrame(columns=["工廠地址", "工廠登記狀態", "產業類別", "主要產品"]))
    out = out.merge(fac, on=["county", "town", "base"], how="outer")  # 不在門牌點位裡的工廠門牌也收（查詢用門牌文字比對）
    print(f"  登記工廠：門牌 {len(fac):,}（製程危害高 {(fac.factory_hazard == '高').sum():,}）（{time.time() - t:.0f}s）")
    try:
        biz = business.load()
    except (OSError, ValueError, KeyError, StopIteration, zipfile.BadZipFile) as e:  # 下載失敗又沒有舊檔：先不放
        print(f"  營業登記：無法取得（{e}），略過")
        biz = business.empty()
    out = out.merge(biz, on=["county", "town", "base"], how="outer")  # 同工廠：不在門牌點位裡的也收
    print(f"  營業登記：門牌 {len(biz):,}（現場營業 {biz.biz_n.sum():,} 家，"
          f"有用火／高風險類 {biz.biz.str.contains('|'.join(business.FIRE_CATS), regex=True).sum():,}）（{time.time() - t:.0f}s）")

    nb = door_neighbors(con)
    out = out.merge(nb, on=["county", "town", "base"], how="left")
    print(f"  鄰棟距：有外框的門牌 {len(nb):,}、10m 內有鄰棟 {(nb.neighbors_10m > 0).mean():.0%}（{time.time() - t:.0f}s）")

    # 使用性質：門牌所有實價紀錄的主要用途、使用分區眾數（平手取筆數多、再取字典序，結果固定）
    # 「見其他登記事項」「其他」沒有資訊；使用分區縮寫（住、商…）與「都市：其他:住宅區」統一成「住宅區」
    use = con.execute(f"""
        WITH t AS (
            SELECT county, town, base,
                   CASE WHEN usage IN {NO_INFO} THEN NULL ELSE usage END AS usage,
                   CASE WHEN z IN {NO_INFO} THEN NULL WHEN z = '住' THEN '住宅區' WHEN z = '商' THEN '商業區'
                        WHEN z = '工' THEN '工業區' WHEN z = '農' THEN '農業區' ELSE z END AS zoning
            FROM (SELECT *, regexp_replace(trim(zoning), '^(都市|非都市)：其他:', '') AS z FROM trades)
            WHERE town IS NOT NULL),
        u AS (SELECT county, town, base, usage, count(*) AS k FROM t
                   WHERE usage IS NOT NULL GROUP BY 1, 2, 3, 4
                   QUALIFY row_number() OVER (PARTITION BY county, town, base ORDER BY k DESC, usage) = 1),
             z AS (SELECT county, town, base, zoning, count(*) AS k FROM t
                   WHERE zoning IS NOT NULL GROUP BY 1, 2, 3, 4
                   QUALIFY row_number() OVER (PARTITION BY county, town, base ORDER BY k DESC, zoning) = 1)
        SELECT county, town, base, u.usage, z.zoning FROM u FULL JOIN z USING (county, town, base)""").df()
    out = out.merge(use, on=["county", "town", "base"], how="outer")
    out["on_map"] = out["on_map"].fillna(False).astype(bool)
    hazard = [*layers]
    # 有座標的門牌都有安全防護資料，所以全部都存
    con.execute("CREATE OR REPLACE TABLE door_risk AS SELECT * FROM out")
    z = zones(layers)
    con.register("zones_df", z)
    con.execute("CREATE OR REPLACE TABLE hazard_zones AS SELECT * FROM zones_df")
    print(f"  hazard_zones {len(z):,} 塊（地圖圖層，{z.wkb.map(len).sum() / 1e6:.0f} MB）")
    con.register("cov_df", coverage())
    con.execute("CREATE OR REPLACE TABLE risk_coverage AS SELECT * FROM cov_df")
    print(f"  door_risk {len(out):,} 筆（有災害潛勢 {out[hazard].notna().any(axis=1).sum():,}、"
          f"有使用性質 {out.usage.notna().sum():,}）（{time.time() - t:.0f}s）")


if __name__ == "__main__":
    import sys

    if "--download-liquefaction" in sys.argv:
        download_liquefaction()
        sys.exit()
    main()
