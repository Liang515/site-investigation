import geopandas as gpd
import pandas as pd
from shapely.geometry import box

from sitefloor.gaps import category
from sitefloor.osm import _num, _tag, assign_doors, underground


def test_tag():
    s = '"building:levels"=>"52","height"=>"266","name:en"=>"Fubon A25"'
    assert _tag(s, "building:levels") == "52"
    assert _tag(s, "height") == "266"
    assert _tag(s, "building:min_level") == ""
    assert _tag(None, "height") == ""


def test_num():
    got = _num(pd.Series(["52", "93.2m", "12;14", "", "abc"])).tolist()
    assert got[:3] == [52, 93.2, 12]
    assert all(pd.isna(x) for x in got[3:])


def test_gap_category():
    assert category("大葉高島屋", "retail", None, None, None, None, None) == "百貨／購物中心"
    assert category("好市多北投店", "retail", "wholesale", None, None, None, None) == "量販／賣場"
    assert category("小北百貨軍校店", "retail", "department_store", None, None, None, None) == "量販／賣場"
    assert category("好鄰居五金百貨白河店", "retail", None, None, None, None, None) == "量販／賣場"
    assert category("南門市場", "yes", None, None, None, None, None) == "市場"
    assert category("板橋果菜批發市場", "retail", None, None, None, None, None) == "市場"
    assert category(None, "retail", None, "marketplace", None, None, None) == "市場"
    assert category("宜濠超級市場", "yes", None, None, None, None, None) == "其他／未分類"  # 超級市場不算
    assert category("天母棒球場", "stadium", None, None, "stadium", None, None) == "運動場館"
    assert category("臺南火車站", "train_station", None, None, None, None, "station") == "交通（車站／航廈）"
    assert category(None, "apartments", None, None, None, None, None) == "住宅"


def test_underground():
    tags = pd.Series([
        '"layer"=>"-2","location"=>"underground"',  # 捷運站
        '"layer"=>"-1"',
        '"height"=>"14.5","layer"=>"-1","location"=>"surface"',  # 中正紀念堂：台基有地下樓層，建物在地面上
        '"building:levels"=>"5"',
    ])
    assert underground(tags).tolist() == [True, True, False, False]


def test_priority_categories():
    from sitefloor.gaps import category
    assert category("台北福華大飯店", "commercial", None, None, None, None, None) == "飯店"
    assert category("某某", "yes", None, None, None, None, None, "hotel") == "飯店"
    assert category("劍湖山世界樂園", "yes", None, None, None, None, None) == "樂園"
    assert category("威秀影城", "yes", None, None, None, None, None) == "電影院"
    assert category("南港展覽館", "yes", None, None, None, None, None) == "展覽館"
    assert category("國立故宮博物院", "yes", None, None, None, None, None) == "博物館／美術館"
    assert category("台大醫院", "hospital", None, None, None, None, None) == "醫院"


def test_curated_buildings_geojson():
    import geopandas as gpd

    from sitefloor.osm import CURATED_GEOJSON
    assert CURATED_GEOJSON.exists()
    gdf = gpd.read_file(CURATED_GEOJSON)
    assert len(gdf) >= 50
    assert gdf.uid.is_unique
    assert gdf.geometry.is_valid.all()
    assert (gdf.levels >= 1).all()


def test_assign_doors_innermost():
    # 園區大外框裡有塔樓外框：塔樓裡的門牌算塔樓，只在大外框裡的算大外框
    b = gpd.GeoDataFrame({"uid": ["osm:mall", "osm:tower"]},
                         geometry=[box(0, 0, 10, 10), box(1, 1, 3, 3)], crs=4326)
    doors = pd.DataFrame({"county": ["X", "X"], "town": ["Y", "Y"], "base": ["1號", "2號"],
                          "lon": [2.0, 8.0], "lat": [2.0, 8.0]})
    got = assign_doors(doors, b)
    assert dict(zip(got.base, got.osm_uid)) == {"1號": "osm:tower", "2號": "osm:mall"}


def test_assign_near_doors_zero_door_only_and_floor_check():
    from sitefloor.osm import assign_near_doors

    # 兩棟相隔約 20 m 的 OSM 建物（0.0001° ≈ 10 m）
    b = gpd.GeoDataFrame(
        {"uid": ["osm:zero", "osm:has"], "building": ["apartments", "apartments"], "levels": [11, 5]},
        geometry=[box(121.5350, 25.0420, 121.5352, 25.0422), box(121.5355, 25.0420, 121.5357, 25.0422)],
        crs=4326,
    )
    # 1 號距 osm:zero 約 1.5 m 且 11 層相符；2 號距 osm:zero 約 1.5 m 但 3 層不符；3 號距已有門牌的 osm:has 約 1 m
    doors = pd.DataFrame({
        "county": ["臺北市"] * 3, "town": ["大安區"] * 3, "base": ["1號", "2號", "3號"],
        "lon": [121.5351, 121.5351, 121.5356], "lat": [25.042214, 25.042214, 25.042209],
        "t_floors": [11, 3, 5],
    })
    matched = pd.DataFrame({"county": ["臺北市"], "town": ["大安區"], "base": ["既有號"], "osm_uid": ["osm:has"]})
    got = assign_near_doors(doors, b, matched, max_m=2.5)
    assert list(got.base) == ["1號"] and list(got.osm_uid) == ["osm:zero"]


def test_round_wkb():
    import shapely

    from sitefloor.export import round_wkb

    sq = shapely.box(121.5000004, 25.0000006, 121.5001, 25.0001)
    got = round_wkb([shapely.to_wkb(sq), None], 6)
    assert got[1] is None
    assert shapely.from_wkb(got[0]).bounds == (121.5, 25.000001, 121.5001, 25.0001)
