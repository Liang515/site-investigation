import pytest
import shapely
import shapely.affinity

from sitefloor.landmark_models import MODELS as SECOND
from sitefloor.landmark_models import china_steel_hq, pagoda, tiers
from sitefloor.landmark_models_more import MODELS as THIRD
from sitefloor.landmark_models_more import Site, blocks
from sitefloor.shapes import _meters, bowl

MODELS = {**SECOND, **THIRD}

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


def test_no_landmark_is_defined_twice():
    assert not set(SECOND) & set(THIRD)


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
