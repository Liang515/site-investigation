import pytest
import shapely
import shapely.affinity

from sitefloor.landmark_models import MODELS as SECOND
from sitefloor.landmark_models import china_steel_hq, pagoda, tiers
from sitefloor.landmark_models_more import MODELS as THIRD
from sitefloor.landmark_models_more import Site, blocks
from sitefloor.landmark_roofs import PITCHED as ROOFS
from sitefloor.landmark_roofs import (
    arch,
    columned_hall,
    double_eaves,
    fire_gable,
    flat,
    grandstand,
    lighthouse,
    pitched,
    with_courts,
)
from sitefloor.shapes import _meters, bowl

FLAT = {uid for uid, make in ROOFS.items() if make is flat}
MODELS = {uid: make for uid, make in {**SECOND, **THIRD, **ROOFS}.items() if uid not in FLAT}

SITE = shapely.box(121.5, 25.0, 121.5008, 25.0005)  # 約 81×55 m


@pytest.mark.parametrize("uid", MODELS)
def test_models_are_drawable_and_light(uid):
    segs = MODELS[uid](SITE)
    assert len(segs) <= 30 and min(z0 for _, z0, _ in segs) == 0
    assert len(segs) >= 2 or sum(len(r) for r in segs[0][0]) > 5  # 不是單純的方塊：分段，或挖了天井
    for rings, z0, z1 in segs:
        assert z0 < z1
        assert all(r[0] == r[-1] and len(r) >= 4 for r in rings)  # 封閉的一圈
    assert sum(len(r) for rings, _, _ in segs for r in rings) < 600


def test_tiers_follow_the_long_side_of_a_turned_site():
    turned = shapely.affinity.rotate(SITE, 30)
    top = _meters(shapely.Polygon(tiers(turned, 10, [(0.5, 0.2, 20)])[-1][0][0]))[0]
    assert top.area == pytest.approx(_meters(turned)[0].minimum_rotated_rectangle.area * 0.1, rel=0.05)


def test_known_heights():
    assert pagoda(SITE, 46, 8)[-1][2] == 46
    assert china_steel_hq(SITE)[-1][2] == 135


def test_arch_can_be_walked_under_and_stays_low():
    gate = shapely.box(121.5, 25.0, 121.50012, 25.00003)  # 約 12×3 m
    segs = arch(gate)
    ground = shapely.unary_union([shapely.Polygon(r[0]) for r, z0, _ in segs if z0 == 0])
    assert len(ground.geoms) == 4 and not ground.contains(gate.centroid)  # 只有四根柱子落地，中間空的
    assert 5 <= max(z1 for *_, z1 in segs) <= 11


def test_lighthouse_height_is_the_published_one():
    assert lighthouse(39.9)(SITE)[-1][2] == pytest.approx(39.9)


def test_lighthouse_with_a_broken_outline_falls_back():
    bow = shapely.Polygon([(121.5, 25.0), (121.5001, 25.0001), (121.5001, 25.0), (121.5, 25.0001)])  # 自己交叉的外框
    assert lighthouse(20)(bow) == []  # 空的＝照舊畫方塊，不能讓整個畫面出錯
    rings = [r for r, _, _ in lighthouse(20)(shapely.MultiPolygon([SITE, bow]))]
    assert all(len(p) == 2 for ring in rings for r in ring for p in r)


def test_no_landmark_is_defined_twice():
    assert len(MODELS) + len(FLAT) == len(SECOND) + len(THIRD) + len(ROOFS)


def test_blocks_follow_the_turned_site_and_stay_inside():
    turned = shapely.affinity.rotate(SITE, 30)
    ring = blocks(10, [(0.5, 1.2, 0, 1, 10, 50)])(turned)[-1][0][0]
    top = shapely.Polygon(ring)
    assert top.area == pytest.approx(turned.area / 2, rel=0.02)
    assert turned.buffer(1e-7).contains(top)


def test_stadium_keeps_the_field_empty():
    field = shapely.box(120.6, 24.2, 120.6016, 24.2014)
    segs = bowl(field)
    assert [z1 for _, _, z1 in segs] == sorted((z1 for _, _, z1 in segs), reverse=True)  # 越往場內越低
    assert not any(shapely.Polygon(r[0], r[1:]).contains(field.centroid) for r, _, _ in segs)
    assert Site(field).length > 150


def test_pitched_roof_keeps_every_block_and_courtyard():
    """分成好幾塊的院落每塊都要有屋頂；有中庭的不能把中庭蓋掉。"""
    ring = SITE.difference(shapely.box(121.5003, 25.0002, 121.5005, 25.0003))
    two = shapely.MultiPolygon([ring, shapely.box(121.501, 25.0, 121.5012, 25.0005)])
    segs = pitched(4)(two)
    walls = [s for s in segs if s[1] == 0]
    assert len(walls) == 2 and len(walls[0][0]) == 2
    assert len(segs) == 8 and max(z1 for *_, z1 in segs) < 8


def test_pitched_houses_are_not_landmark_models():
    """只換屋頂的小建物不算手工地標：點選卡片仍可用附近門牌推估樓層。"""
    from sitefloor.models import MODELS as ALL

    assert not set(ROOFS) & set(ALL)


def test_cleared_or_open_sites_are_drawn_as_ground():
    """外框是整個園區或空地的只貼地面，不會蓋住裡面的建物。"""
    assert FLAT
    for uid in FLAT:
        assert [(z0, z1) for _, z0, z1 in ROOFS[uid](SITE)] == [(0.0, 0.3)]


def test_courtyard_stays_open_under_pitched_roof():
    """外框沒挖洞的院落：天井要留空，不論牆身或屋頂都不能蓋到。"""
    segs = with_courts(4, (0.4, 0.6, 0.4, 0.6))(SITE)
    centre = SITE.centroid
    assert len(segs) > 1
    assert not any(shapely.Polygon(rings[0], rings[1:]).contains(centre) for rings, *_ in segs)


def test_with_courts_keeps_the_hole_the_outline_already_has():
    """外框本來就挖好天井時以外框為準：再挖一個位置稍微不同的，會把旁邊的廂房切斷。"""
    x0, y0, x1, y1 = SITE.bounds
    w, h = x1 - x0, y1 - y0
    hole = shapely.box(x0 + 0.3 * w, y0 + 0.1 * h, x0 + 0.7 * w, y0 + 0.6 * h)
    ring = SITE.difference(hole)
    court = (0.35, 0.75, 0.0, 0.5)
    base = [s for s in with_courts(4, court)(ring) if s[1] == 0]
    drawn = shapely.union_all([shapely.Polygon(r[0], r[1:]) for r, *_ in base])
    assert drawn.symmetric_difference(ring).area < 0.02 * ring.area
    # 外框少挖的第二個天井仍要補挖
    second = (0.69, 0.95, 0.2, 0.8)  # 只擦到外框既有天井的邊，仍是另一個天井
    base = [s for s in with_courts(4, court, second)(ring) if s[1] == 0]
    drawn = shapely.union_all([shapely.Polygon(r[0], r[1:]) for r, *_ in base])
    assert not drawn.contains(shapely.Point(x0 + 0.82 * w, y0 + 0.5 * h))
    # 外框只有一個小縫隙，不算天井，照指定的位置挖
    slit = SITE.difference(shapely.box(x0 + 0.1 * w, y0 + 0.8 * h, x0 + 0.13 * w, y0 + 0.85 * h))
    base = [s for s in with_courts(4, court)(slit) if s[1] == 0]
    drawn = shapely.union_all([shapely.Polygon(r[0], r[1:]) for r, *_ in base])
    assert drawn.area < 0.85 * slit.area


def test_stands_slope_down_when_the_field_is_already_cut_out():
    """外框已挖掉場內空地：看台仍要由外往內降低，內圈不能和外圈一樣高。"""
    field = shapely.box(121.5002, 25.0002, 121.5006, 25.0003)
    segs = grandstand(14, 6)(SITE.difference(field))
    assert [round(z1, 1) for *_, z1 in segs] == [14, 9.3, 4.7]
    assert not any(shapely.Polygon(r[0], r[1:]).contains(SITE.centroid) for r, *_ in segs)


def test_city_outline_keeps_the_roof_shape():
    """市府外框取代 OSM 外框時：同一棟才沿用外型，樓層已知就不比樓層矮。"""
    from shapely.affinity import translate

    from sitefloor.landmark_roofs import PITCHED, city_roof

    g = shapely.box(121.5, 25.0, 121.5003, 25.0002)
    uid = next(iter(PITCHED))
    original = PITCHED[uid]
    PITCHED[uid] = lambda g: [([list(g.exterior.coords)], 0, 4), ([list(g.exterior.coords)], 4, 8)]
    try:
        assert max(z for *_, z in city_roof(g, None, [(uid, None, g, None)])) == 8
        assert max(z for *_, z in city_roof(g, 2, [(uid, None, g, None)])) == 8
        assert max(z for *_, z in city_roof(g, 5, [(uid, None, g, None)])) == 16
        assert city_roof(g, 5, [(uid, None, translate(g, 0.0002), None)]) is None
        assert city_roof(g, 5, []) is None
        PITCHED[uid] = lambda g: []
        assert not city_roof(g, 5, [(uid, None, g, None)])  # 外框太小做不出外型：退回方塊，不能讓整張地圖失敗
    finally:
        PITCHED[uid] = original
    assert max(z for *_, z in city_roof(g, None, [("osm:auto", "temple", g, 20)])) == pytest.approx(20, abs=0.5)  # 沒有樓層才用 OSM 高度
    segs = city_roof(g, 1, [("osm:auto", "temple", g, 20)])
    assert len(segs) > 1 and 3.2 < max(z for *_, z in segs) < 20


def _rect(w, h):
    import shapely

    d = 111_320
    return shapely.box(121, 24, 121 + w / d / 0.9135, 24 + h / d)


def test_涼亭是細柱撐屋頂_中間是空的():
    import shapely

    from sitefloor.landmark_roofs import pavilion

    g = shapely.MultiPolygon([_rect(6, 6)])
    segs = pavilion(g)
    low = [shapely.Polygon(r[0]) for r, z0, _ in segs if z0 == 0]
    assert len(low) == 4 and sum(p.area for p in low) < g.area * 0.05
    assert not any(p.contains(g.centroid) for p in low)
    eave = min(z0 for _, z0, _ in segs if z0 > 0)
    assert shapely.Polygon(next(r[0] for r, z0, _ in segs if z0 == eave)).area > g.area * 0.95
    assert len(pavilion(shapely.Point(121, 24).buffer(0.00004, quad_segs=16))) <= 16  # 圓亭不會長出幾十根柱子


def test_煙囪往上收細_高度照給的數字():
    import shapely

    from sitefloor.landmark_roofs import chimney

    segs = chimney(150)(_rect(13, 13))
    areas = [shapely.Polygon(r[0]).area for r, *_ in segs]
    assert areas == sorted(areas, reverse=True) and areas[-1] < areas[0] * 0.5
    assert max(z1 for *_, z1 in segs) == 150


def test_神像與孤棚不是一整塊():
    import shapely

    from sitefloor.landmark_roofs import pole_stage, statue

    g = _rect(20, 20)
    segs = statue(4, 28.8, 10)(g)
    assert max(z1 for *_, z1 in segs) == 28.8
    assert all(shapely.Polygon(r[0]).area < g.area * 0.3 for r, z0, _ in segs if z0 >= 4)
    poles = pole_stage(23)(g)
    assert len(poles) == 25 and sum(shapely.Polygon(r[0]).area for r, *_ in poles) < g.area * 0.1


def test_立在廠房裡的煙囪不會被當成重複外框():
    import shapely

    from sitefloor.render import resolve_overlaps

    plant, uid = _rect(60, 40), "osm:stack"
    osm = [("osm:plant", 4, None, None, plant), (uid, None, None, None, shapely.MultiPolygon([_rect(6, 6)]))]
    assert 1 in resolve_overlaps(osm, [], set(), set(), "tp")[1]  # 一般樓層未知的小外框照舊不畫
    assert 1 not in resolve_overlaps(osm, [], set(), set(), "tp", standing={uid})[1]
    yard = [("osm:yard", None, None, None, plant), osm[1]]
    assert 1 not in resolve_overlaps(yard, [], set(), set(), "tp", standing={uid})[1]
    # 臺北建照外框取代廠房時，煙囪照畫
    city, drop = resolve_overlaps(osm, [("tp:1", 9, "tp", plant)], set(), set(), "tp", standing={uid})
    assert [c[0] for c in city] == ["tp:1"] and drop == {0}
    # 煙囪沒有樓層，不能反過來拿掉有樓層的市府外框
    city, drop = resolve_overlaps([(uid, None, None, None, plant)], [("tc:1", 5, "臺中市建物圖", plant)], set(), set(), "tp", standing={uid})
    assert [c[0] for c in city] == ["tc:1"] and not drop
    # 樓層都未知、或煙囪標了一層時也一樣
    for mine, theirs in ((None, None), (1, 2)):
        city, drop = resolve_overlaps([(uid, mine, None, None, plant)], [("tc:1", theirs, "臺中市建物圖", plant)], set(), set(), "tp", standing={uid})
        assert [c[0] for c in city] == ["tc:1"] and not drop


def _area_at(segs, z):
    return shapely.unary_union([shapely.Polygon(r[0]) for r, z0, z1 in segs if z0 <= z < z1])


def test_fire_gable_walls_rise_above_the_roof():
    """馬祖封火山牆：四周的牆高過屋頂，中間的屋面比牆低；兩端對稱（不知道正面朝哪邊）。"""
    temple = shapely.box(121.5, 25.0, 121.5002, 25.00012)  # 約 20×13 m
    segs = fire_gable(6)(temple)
    top = max(z1 for *_, z1 in segs)
    ridge = _area_at(segs, top - 0.1)
    assert not ridge.contains(temple.centroid) and len(ridge.geoms) == 2  # 最高的是兩端的牆，不是屋脊
    assert ridge.centroid.distance(temple.centroid) < 1e-6
    assert _area_at(segs, 1).area == pytest.approx(temple.area, rel=0.02)


def test_double_eaves_can_stand_on_posts():
    gate = shapely.box(121.5, 25.0, 121.50011, 25.00007)  # 約 11×8 m
    closed, opened = double_eaves(4, 6, 8.5)(gate), double_eaves(4, 6, 8.5, posts=True)(gate)
    assert max(z1 for *_, z1 in closed) == max(z1 for *_, z1 in opened) == 8.5
    assert _area_at(closed, 1).contains(gate.centroid) and not _area_at(opened, 1).contains(gate.centroid)
    assert _area_at(closed, 4.1).area > _area_at(closed, 5.5).area < _area_at(closed, 6.1).area  # 上層屋簷又挑出來


def test_columned_hall_is_open_between_columns():
    hall = shapely.box(121.5, 25.0, 121.50011, 25.00006)
    segs = columned_hall(5)(hall)
    assert len(_area_at(segs, 2).geoms) == 16 and max(z1 for *_, z1 in segs) > 5
