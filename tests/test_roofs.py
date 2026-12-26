from itertools import pairwise

import pytest
import shapely

from sitefloor.roofs import MAX_SEGS, roof_kind, roof_segments

BOX = shapely.box(121.0, 25.0, 121.0002, 25.0001)  # 約 20×11 m


@pytest.mark.parametrize(("args", "kind"), [
    (("福德宮", "yes", "place_of_worship", "taoist", None), "temple"),
    (("福德宮", "yes", None, None, None), None),  # 只有名稱像廟、沒有其他標籤：可能是社區名
    ((None, "temple", None, None, None), "temple"),
    (("某某宮香客大樓", "temple", "place_of_worship", "taoist", None), None),
    (("某某教會", "church", None, None, None), "church"),
    (("某某講堂", "church", "place_of_worship", "buddhist", None), "temple"),
    (("二城南門福德宮", "yes", "place_of_worship", "taoist", None), "temple"),
    ((None, "yes", None, None, "gabled"), "gabled"),
    (("某某宮", "temple", None, "taoist", "flat"), None),  # OSM 標平頂的優先
    (("臺北府城北門", "yes", None, None, None), "gate"),
    (("北門", "train_station", None, None, None), None),  # 同名車站
    (("龍塔", "pagoda", None, None, None), "pagoda"),
    (("鵝鑾鼻燈塔", "yes", None, None, None), "lighthouse"),
])
def test_roof_kind(args, kind):
    assert roof_kind(*args) == kind


@pytest.mark.parametrize("kind", ["gabled", "hipped", "pyramidal", "round", "dome", "temple", "gate", "church", "lighthouse"])
def test_segments_stack_without_gaps(kind):
    segs = roof_segments(BOX, kind)
    assert segs[0][1] == 0 and 1 < len(segs) <= MAX_SEGS
    assert all(abs(top - base) < 1e-6 for (_, _, top), (_, base, _) in pairwise(segs))
    assert all(z0 < z1 for _, z0, z1 in segs)


def test_known_floors_set_the_wall_and_height_is_total():
    assert roof_segments(BOX, "gabled", floors=3)[0][2] == pytest.approx(9.6)
    assert roof_segments(BOX, "gabled", height=8)[-1][2] == pytest.approx(8)


def test_skips_outlines_that_are_not_one_hall():
    assert roof_segments(shapely.box(121.0, 25.0, 121.001, 25.001), "temple") is None  # 超過 7,000 m² 的是整個園區
    u = BOX.difference(shapely.box(121.00005, 25.00003, 121.00015, 25.0001))  # ㄇ字形
    assert roof_segments(u, "gate") is None  # 城門不方正的看不出城樓在哪裡
    assert roof_segments(shapely.box(121.0, 25.0, 121.00002, 25.00002), "temple") is None  # 小祠


def test_pagoda_has_one_roof_per_floor():
    assert roof_segments(BOX, "pagoda", floors=7)[-1][2] == pytest.approx(28)
    assert len(roof_segments(BOX, "pagoda", floors=7)) == 15


def test_every_part_of_a_split_outline_is_drawn():
    """外框分成好幾塊（前殿、後殿）：每塊都要畫；套不了屋頂的那塊畫成平頂，不能消失。"""
    small = shapely.box(121.0003, 25.0, 121.00032, 25.00002)
    segs = roof_segments(shapely.MultiPolygon([BOX, shapely.box(121.0, 25.0003, 121.0002, 25.0004), small]), "temple")
    assert [z0 for _, z0, _ in segs].count(0) == 3
    assert len(segs) == 2 * len(roof_segments(BOX, "temple")) + 1


def test_large_temple_court_has_wings_and_a_main_hall():
    court = shapely.box(121.0, 25.0, 121.0006, 25.0005)  # 約 60×55 m
    segs = roof_segments(court, "temple")
    assert 5 <= len(segs) <= MAX_SEGS and len(segs[0][0]) == 2  # 廂房是中間挖空的一圈
    assert max(z1 for _, _, z1 in segs) > 10  # 正殿最高
    assert roof_segments(court, "temple", floors=5) is None  # 五層的是大樓型廟宇，照樓層畫


@pytest.mark.parametrize("name, kind", [("某市立棒球場", "stadium"), ("某縣立體育場", "stadium"), ("某國小風雨球場", "arena"), ("某鎮體育館", "arena"),
                                        ("某某高爾夫球場", None), ("民航局網球場", None), ("運動場看台", None), ("某公園室外游泳池", None),
                                        ("某區室內溫水游泳池", "arena"), ("某區溫水游泳池", "arena")])
def test_sports_venues(name, kind):
    assert roof_kind(name, "yes", None, None, None) == kind


def test_arena_only_replaces_unknown_heights():
    gym = shapely.box(121.0, 25.0, 121.0005, 25.0004)
    segs = roof_segments(gym, "arena")
    assert segs[0][2] == 8 and segs[-1][2] > 9
    assert roof_segments(gym, "arena", floors=4) is None and roof_segments(gym, "arena", height=20) is None


def test_stadium_needs_a_field_sized_outline():
    assert roof_segments(shapely.box(121.0, 25.0, 121.0018, 25.0016), "stadium")
    assert roof_segments(shapely.box(121.0, 25.0, 121.0005, 25.0004), "stadium") is None


def test_flat_roof_tag_wins_over_pagoda():
    assert roof_kind(None, "pagoda", None, None, "flat") is None
    assert roof_kind(None, "pagoda", None, None, None) == "pagoda"


def _covered(segs, z):
    return shapely.union_all([shapely.Polygon(r[0], r[1:]) for r, z0, z1 in segs if z0 <= z < z1])


@pytest.mark.parametrize("kind", ["temple", "church", "gabled", "hipped"])
def test_odd_outlines_get_a_roof_that_follows_them(kind):
    """ㄇ字形、有天井的套不了長方形屋頂：沿外框往內收，不蓋到院子，也不要退回平頂方塊。"""
    hole = shapely.box(121.00013, 25.00013, 121.00027, 25.00022)
    for g in (shapely.box(121.0, 25.0, 121.0004, 25.0003).difference(shapely.box(121.0001, 25.0001, 121.0003, 25.0003)),
              shapely.box(121.0, 25.0, 121.0004, 25.00035).difference(hole)):
        segs = roof_segments(g, kind)
        assert 3 <= len(segs) <= 12
        assert _covered(segs, 1).area == pytest.approx(g.area, rel=0.01)
        top = max(z1 for *_, z1 in segs)
        assert 4 < top < 9 and _covered(segs, top - 0.01).area < g.area * 0.8
        assert roof_segments(g, kind, floors=8) is None  # 樓層多的是大樓，照樓層畫


def test_odd_roof_keeps_the_known_height():
    g = shapely.box(121.0, 25.0, 121.0004, 25.0003).difference(shapely.box(121.0001, 25.0001, 121.0003, 25.0003))
    assert roof_segments(g, "church", floors=2)[0][2] == pytest.approx(6.4)
    assert max(z1 for *_, z1 in roof_segments(g, "church", height=9)) == pytest.approx(9)
