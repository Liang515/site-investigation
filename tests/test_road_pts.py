import geopandas as gpd
import pytest
from shapely.geometry import LineString, box

from sitefloor.road_pts import road_points


def test_road_points_per_town_on_line():
    """跨兩區的道路各區各取一點，點落在該區那一段路上；L 形道路的點在線上而不是轉角內側的重心。"""
    towns = gpd.GeoDataFrame({"COUNTYNAME": ["某縣", "某縣"], "TOWNNAME": ["甲鄉", "乙鄉"]},
                             geometry=[box(0, 0, 1000, 1000), box(1000, 0, 2000, 1000)], crs=3826)
    roads = gpd.GeoDataFrame({"name": ["直路", "彎路"]},
                             geometry=[LineString([(100, 500), (1900, 500)]),
                                       LineString([(100, 100), (100, 900), (900, 900)])], crs=3826)
    df = road_points(roads, towns).set_index(["town", "road"])
    assert set(df.index) == {("甲鄉", "直路"), ("乙鄉", "直路"), ("甲鄉", "彎路")}
    pts = gpd.GeoSeries.from_xy(df.lon, df.lat, crs=4326).to_crs(3826)
    pts.index = df.index
    assert pts[("甲鄉", "直路")].y == pytest.approx(500, abs=1) and pts[("甲鄉", "直路")].x < 1000
    assert pts[("乙鄉", "直路")].x > 1000
    bend = roads.geometry[1]
    assert bend.distance(pts[("甲鄉", "彎路")]) < 1  # 在線上
