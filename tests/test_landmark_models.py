import pytest
import shapely
import shapely.affinity

from sitefloor.landmark_models import MODELS, china_steel_hq, pagoda, tiers
from sitefloor.shapes import _meters

SITE = shapely.box(121.5, 25.0, 121.5008, 25.0005)  # 約 81×55 m


@pytest.mark.parametrize("uid", MODELS)
def test_models_are_drawable_and_light(uid):
    segs = MODELS[uid](SITE)
    assert 2 <= len(segs) <= 18 and min(z0 for _, z0, _ in segs) == 0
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
