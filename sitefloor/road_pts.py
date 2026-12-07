"""路段概略位置（road_pts）：每個鄉鎮市區裡每條有名字的 OSM 道路，取一個落在路上、接近路段中央的點。

沒有門牌座標的地址（南投、宜蘭、嘉義市等沒有開放門牌點位的縣市，或門牌點位沒收的門牌），
查詢時改把地圖移到同區同名道路的這個點（只移地圖，不當門牌座標用：不插圖釘、不算風險或鄰棟距離）。

用法：uv run python -m sitefloor.road_pts   （OSM 資料更新後；約 40 秒）
"""
import time
from pathlib import Path

import geopandas as gpd
import pandas as pd
import pyogrio
import shapely

from sitefloor.db import connect

OSM_PBF = Path("data/raw/osm/taiwan-latest.osm.pbf")
TOWN_SHP = "data/raw/town/TOWN_MOI_1140318.shp"


def road_points(roads: gpd.GeoDataFrame, towns: gpd.GeoDataFrame) -> pd.DataFrame:
    """roads（name, geometry）、towns（COUNTYNAME, TOWNNAME, geometry），同一投影座標系（公尺）。
    回傳 county, town, road, lon, lat：道路在該區範圍內的部分合起來，取線上最接近其重心的點。"""
    seg = gpd.overlay(roads[["name", "geometry"]], towns[["COUNTYNAME", "TOWNNAME", "geometry"]],
                      how="intersection", keep_geom_type=True)
    g = seg.dissolve(by=["COUNTYNAME", "TOWNNAME", "name"]).reset_index()
    near = shapely.get_point(shapely.shortest_line(g.geometry.values, g.geometry.centroid.values), 0)
    pt = gpd.GeoSeries(near, crs=g.crs).to_crs(4326)
    return pd.DataFrame({"county": g.COUNTYNAME.values, "town": g.TOWNNAME.values, "road": g.name.values,
                         "lon": pt.x.values.astype("float32"), "lat": pt.y.values.astype("float32")})


def main():
    t = time.time()
    roads = pyogrio.read_dataframe(OSM_PBF, layer="lines", columns=["name", "highway"],
                                   where="highway IS NOT NULL AND name IS NOT NULL").to_crs(3826)
    towns = pyogrio.read_dataframe(TOWN_SHP, columns=["COUNTYNAME", "TOWNNAME"]).to_crs(3826)
    df = road_points(roads, towns)
    con = connect(write=True)
    con.execute("CREATE OR REPLACE TABLE road_pts AS SELECT * FROM df")
    print(f"  road_pts {len(df):,}（OSM 道路 {len(roads):,} 段）（{time.time() - t:.0f}s）")
    con.close()


if __name__ == "__main__":
    main()
