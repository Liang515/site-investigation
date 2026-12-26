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
    assert roof_segments(shapely.box(121.0, 25.0, 121.0006, 25.0006), "temple") is None  # 整個廟埕
    u = BOX.difference(shapely.box(121.00005, 25.00003, 121.00015, 25.0001))  # ㄇ字形
    assert roof_segments(u, "temple") is None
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
