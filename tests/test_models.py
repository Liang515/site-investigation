from itertools import pairwise

from sitefloor.models import (
    MODELS,
    cks_hall,
    national_concert_hall,
    national_theater,
    presidential_office,
    taipei101,
)
from sitefloor.render import part_extent


def test_taipei101_stacks_to_508m():
    segs = taipei101()
    assert segs[0][1] == 0 and segs[-1][2] == 508
    for (_, _, top), (_, base, _) in pairwise(segs):
        assert abs(top - base) < 1e-6  # 一段接一段，沒有縫也沒有重疊
    assert all(ring[0] == ring[-1] for ring, _, _ in segs)
    assert "osm:1159328965" in MODELS


def test_part_extent():
    assert part_extent(6, None, 30, None) == (0, 6 * 3.2)  # 知道樓層用 樓層×3.2
    assert part_extent(9, 8, None, None) == (8 * 3.2, 9 * 3.2)  # 空橋：8 樓以下是空的
    assert part_extent(None, None, 12, 4) == (4, 12)
    assert part_extent(None, None, None, None, parent_floors=5) == (0, 16)


def _span(ring):
    xs, ys = [p[0] for p in ring], [p[1] for p in ring]
    return max(xs) - min(xs), max(ys) - min(ys)


def test_cks_and_ntch_models():
    hall, theater, concert = cks_hall(), national_theater(), national_concert_hall()
    assert max(z1 for _, _, z1 in hall) == 70
    assert max(z1 for _, _, z1 in theater) == max(z1 for _, _, z1 in concert) == 37
    for segs in (hall, theater, concert):
        assert all(ring[0] == ring[-1] and z0 < z1 for ring, z0, z1 in segs)
    # 廡殿頂（戲劇院）屋頂最上層比歇山頂（音樂廳）短
    assert _span(theater[-1][0])[0] < _span(concert[-1][0])[0]
    assert {"osm:1052759757", "osm:1052759776", "osm:1052759775"} <= MODELS.keys()


def test_presidential_office_has_courtyards():
    segs = presidential_office()
    body = segs[0][0]
    assert len(body) == 3 and all(r[0] == r[-1] for r in body)  # 外圈＋兩個中庭（日字形）
    assert max(z1 for _, _, z1 in segs) == 60  # 中央塔 60 m

    def signed(ring):  # 中庭和外圈要反方向繞，MapLibre 才當成洞
        return sum(a[0] * b[1] - b[0] * a[1] for a, b in pairwise(ring))

    assert all(signed(body[0]) * signed(h) < 0 for h in body[1:])
    assert "osm:r206817" in MODELS


def test_shin_kong_tower_is_slimmer_than_its_podium():
    from shapely.geometry import Polygon

    from sitefloor.models import shin_kong_tower
    lon, lat = 121.5153, 25.046
    outline = Polygon([(lon - 2e-4, lat - 3.84e-4), (lon + 2e-4, lat - 3.84e-4), (lon + 2e-4, lat + 3.84e-4), (lon - 2e-4, lat + 3.84e-4)])
    segs = shin_kong_tower(outline)
    assert segs[0][1] == 0 and segs[-1][2] == 244.15
    assert all(top == base for (_, _, top), (_, base, _) in pairwise(segs))
    spans = [_span(ring) for ring, _, _ in segs[1:]]
    assert all(a[0] >= b[0] and a[1] > b[1] for a, b in pairwise(spans))  # 往上只會變細
    shaft = next(ring for ring, z0, z1 in segs if z1 - z0 > 100)
    assert _span(shaft)[1] < 0.6 * 7.68e-4  # 塔樓南北長不到基地的六成


def test_nanshan_plaza_tower_and_diamond_annex():
    """臺北南山廣場：西側主塔 0–272 m 東西向「合掌」收分、東側 3 層鑽石造型入口棟約 19 m。"""
    import shapely

    from sitefloor.models import nanshan_plaza
    # 西側約 60×61 m 主塔＋東側細頸與 55×34 m 鑽石入口棟
    tower_box = shapely.box(121.5668, 25.0341, 121.5674, 25.03465)
    neck_box = shapely.box(121.5674, 25.03428, 121.5676, 25.03448)
    diamond_box = shapely.box(121.5676, 25.03422, 121.5681, 25.03453)
    g = shapely.union_all([tower_box, neck_box, diamond_box])

    segs = nanshan_plaza(g)
    assert max(z1 for _, _, z1 in segs) == 272
    assert all(shapely.Polygon(ring[0]).is_valid and z0 < z1 for ring, z0, z1 in segs)

    annex = [s for s in segs if s[2] <= 20 and shapely.Polygon(s[0][0]).centroid.x > g.centroid.x]
    tower = [s for s in segs if s not in annex]
    assert annex and max(z1 for _, _, z1 in annex) == 19
    assert tower[0][1] == 0 and tower[-1][2] == 272
    for (_, _, top), (_, base, _) in pairwise(tower):
        assert abs(top - base) < 1e-6  # 主塔一段接一段

    ew_spans = [_span(ring[0])[0] for ring, _, _ in tower]
    ns_spans = [_span(ring[0])[1] for ring, _, _ in tower]
    assert ew_spans == sorted(ew_spans, reverse=True)  # 東西向逐段內收
    assert ew_spans[-1] / ew_spans[0] < ns_spans[-1] / ns_spans[0]  # 東西收分比南北明顯
    assert ew_spans[-1] > ew_spans[0] * 0.4  # 頂部維持立體冠頂，不收成細針
    assert MODELS["osm:383731054"] is nanshan_plaza

    # 單純方形外框（無東側入口棟）也能正常產出 0–272 m 塔樓
    solo = nanshan_plaza(tower_box)
    assert solo[0][1] == 0 and solo[-1][2] == 272


def test_kaohsiung_85_has_twin_legs_and_spire():
    from sitefloor.models import kaohsiung_85
    segs = kaohsiung_85()
    assert max(z1 for _, _, z1 in segs) == 378
    # 36–144 m 為左右雙塔（共兩塊，中央留空形成「高」字拱門）
    legs = [s for s in segs if s[1] == 36 and s[2] == 144]
    assert len(legs) == 2
    assert all(ring[0] == ring[-1] and z0 < z1 for ring, z0, z1 in segs)
    assert "osm:34170948" in MODELS


def test_tao_zhu_yin_yuan_twists_20_floors():
    from sitefloor.models import tao_zhu_yin_yuan
    segs = tao_zhu_yin_yuan()
    assert abs(max(z1 for _, _, z1 in segs) - 93.2) < 1e-6
    assert len(segs) == 22  # 基座＋中央核心＋20 個旋轉樓層
    assert all(ring[0] == ring[-1] and z0 < z1 for ring, z0, z1 in segs)
    assert "osm:383731055" in MODELS


def test_dome_roof_curves_inward():
    import shapely

    from sitefloor.models import dome_roof, sky_taipei
    g = shapely.box(121.558, 25.041, 121.560, 25.0425)  # 約 200×165 m
    segs = dome_roof(g, 24, 74.5, 60, n=6)
    assert segs[0][1:] == (0, 24) and abs(segs[-1][2] - 74.5) < 1e-6
    areas = [shapely.Polygon(ring[0]).area for ring, _, _ in segs]
    assert areas == sorted(areas, reverse=True)  # 越往屋頂越收窄
    sky_segs = sky_taipei(shapely.box(121.5658, 25.0360, 121.5662, 25.0369))
    assert max(z1 for _, _, z1 in sky_segs) == 280
    assert {"osm:442195153", "osm:244001544", "osm:1339580862"} <= MODELS.keys()


def test_sky_taipei_tower_on_north_lobe_with_flat_roof():
    """台北天空塔：塔樓在外框北半部（圓角那塊）、南半部是約 56 m 的裙樓；塔身微收（竹筍），頂部平切。"""
    import shapely

    from sitefloor.models import sky_taipei
    g = shapely.box(121.5658, 25.0360, 121.5662, 25.0369)  # 約 40×100 m，南北長
    segs = [(r if isinstance(r[0][0], list) else [r], z0, z1) for r, z0, z1 in sky_taipei(g)]  # 統一成 [外圈, …]
    cy = g.centroid.y
    podium = [s for s in segs if s[2] <= 60]
    tower = [s for s in segs if s[2] > 60]
    assert podium and all(shapely.Polygon(r[0]).centroid.y < cy for r, _, _ in podium)
    assert max(z1 for _, _, z1 in podium) == 56
    assert all(shapely.Polygon(r[0]).centroid.y > cy for r, _, _ in tower)
    assert max(z1 for _, _, z1 in segs) == 280
    areas = [shapely.Polygon(r[0]).area for r, _, _ in sorted(tower, key=lambda s: s[1])]
    # 最頂段還有塔身底部的 8 成以上：竹筍微收、平頂，不是階梯塔頂也沒有小機房
    assert areas[-1] > areas[0] * 0.8


def test_fubon_a25_flat_top():
    """富邦A25：玻璃帷幕直上到屋頂，頂部平切，不分段內收。"""
    import shapely

    from sitefloor.models import fubon_a25
    segs = fubon_a25(shapely.box(121.5640, 25.0400, 121.5645, 25.0404))
    assert len(segs) == 1 and segs[0][1:] == (0, 266)


def test_taipei_council_block_and_drum():
    """臺北市議會：後方方形主樓＋前方圓鼓（議事廳），圓鼓比主樓矮、底層內縮成柱廊。"""
    import shapely

    from sitefloor.models import MODEL_FLOORS, MODELS, taipei_council
    # 50×70 m 主樓，南側凸出半徑 20 m 的半圓
    block = shapely.box(121.5618, 25.0380, 121.56230, 25.03863)
    drum = shapely.Point(121.56205, 25.0380).buffer(0.0002)
    g = shapely.union(block, drum)
    segs = taipei_council(g)
    tops = sorted({z1 for _, _, z1 in segs})
    assert max(tops) == 33 and 22 in tops
    hi = [s for s in segs if s[2] == 33]
    lo = [s for s in segs if s[2] == 22]
    assert shapely.Polygon(hi[0][0][0]).centroid.y > shapely.Polygon(lo[0][0][0]).centroid.y  # 圓鼓在主樓南側
    colonnade = [s for s in segs if s[1] == 0 and s[2] < 22]
    assert colonnade and shapely.Polygon(colonnade[0][0][0]).area < shapely.Polygon(lo[0][0][0]).area
    assert MODELS["osm:229737339"] is taipei_council and "osm:229737339" not in MODEL_FLOORS  # 樓層不明，只畫外型


def test_diamond_towers_three_towers_and_podium():
    """台北之星三棟大樓：A、B 雙塔共 4 層裙樓＋中庭空橋＋左右兩座一樣大的塔樓（含冠頂約 130 m）；C 棟約 134 m。三棟冠頂同一種造型。"""
    import shapely

    from sitefloor.models import (
        MODEL_FLOORS,
        MODELS,
        diamond_towers_ab,
        diamond_towers_c,
    )

    g_ab = shapely.box(121.54142, 25.04118, 121.54236, 25.04139)  # 約 95×23 m
    segs_ab = diamond_towers_ab(g_ab)
    assert segs_ab[0][1:] == (0, 24.0)  # 1–4F 裙樓
    assert max(z1 for _, _, z1 in segs_ab) == 130.0
    shafts = [shapely.Polygon(r[0]) for r, z0, z1 in segs_ab if z0 == 24.0 and z1 > 100]
    assert len(shafts) == 2
    west, east = sorted(shafts, key=lambda p: p.centroid.x)
    assert east.bounds[0] > west.bounds[2]  # A、B 兩棟之間有明確棟距

    g_c = shapely.box(121.54255, 25.04117, 121.54277, 25.04138)  # 約 22×23 m
    segs_c = diamond_towers_c(g_c)
    assert segs_c[0][1:] == (0, 24.0)
    assert max(z1 for _, _, z1 in segs_c) == 134.0
    assert abs(west.area / east.area - 1) < 0.02  # A、B 一樣大

    def crown(segs, body_top, inside):  # 冠頂各層的外接範圍（寬、深）
        layers = {}
        for r, z0, _ in segs:
            ring = shapely.Polygon(r[0])
            if z0 >= body_top and inside.buffer(1e-6).contains(ring):
                layers.setdefault(z0, []).append(ring)
        return [shapely.union_all(v).bounds for _, v in sorted(layers.items())], [len(v) for _, v in sorted(layers.items())]

    tower_c = next(shapely.Polygon(r[0]) for r, z0, z1 in segs_c if z0 == 24.0)
    size = lambda b: ((b[2] - b[0]) * 100_900, (b[3] - b[1]) * 110_800)
    tops = []
    for segs, body_top, shaft in ((segs_ab, 118, west), (segs_ab, 118, east), (segs_c, 122, tower_c)):
        layers, counts = crown(segs, body_top, shaft)
        widths = [size(b)[0] for b in layers]
        assert widths == sorted(widths) and counts == [1, 1, 4, 4]  # 往上張開、四角翹起
        tops.append(size(layers[-1]))
    for w, d in tops:  # 三棟的冠頂差不多大，而且接近正方形
        assert abs(w - tops[0][0]) < 5 and abs(d - tops[0][1]) < 2 and 0.8 < w / d < 1.25
    assert MODELS["osm:1034076815"] is diamond_towers_ab and MODEL_FLOORS["osm:1034076815"] == 30
    assert MODELS["osm:964271873"] is diamond_towers_c and MODEL_FLOORS["osm:964271873"] == 31


def test_apple_xinyi_a13_is_low_pavilion_with_overhanging_roof():
    import shapely

    from sitefloor.models import apple_xinyi_a13
    g = shapely.MultiPolygon([shapely.box(121.56775, 25.03596, 121.56816, 25.03618)])  # 約 41×24 m
    segs = apple_xinyi_a13(g)
    assert max(z1 for _, _, z1 in segs) == 6.9
    polys = [(shapely.Polygon(ring[0], ring[1:]), z0) for ring, z0, _ in segs]
    assert all(p.is_valid and p.area > 0 for p, _ in polys)
    roof = polys[-1][0]
    walls = [p for p, z0 in polys if z0 == 0]
    assert len(walls) == 3  # 玻璃牆＋兩座石材核心
    assert all(roof.contains(w) for w in walls)  # 屋頂四邊懸挑
    assert shapely.union_all(walls).area < 0.6 * roof.area
    assert MODELS["osm:671744410"] is apple_xinyi_a13


def test_podium_blocks_clips_towers_to_outline():
    import shapely

    from sitefloor.models import podium_blocks

    g = shapely.box(121.5, 25.0, 121.501, 25.001)  # 約 101×111 m
    segs = podium_blocks(g, 30, 140, (121.5005, 25.0005), 0, [(10, -20, 40, 20), (45, -10, 90, 10), (200, 0, 220, 20)])
    assert [(z0, z1) for _, z0, z1 in segs] == [(0, 30), (30, 140), (30, 140)]  # 完全在外框外的不畫
    for rings, _, _ in segs[1:]:
        assert g.buffer(1e-9).covers(shapely.Polygon(rings[0]))


def test_grand_hyatt_pool_deck_stays_low():
    import shapely

    from sitefloor.models import grand_hyatt_taipei

    g = shapely.box(121.562, 25.0349, 121.5632, 25.0358)
    low, high = grand_hyatt_taipei(g)
    pool = shapely.Point(121.56263, 25.0355)
    assert shapely.Polygon(low[0][0]).contains(pool) and not shapely.Polygon(high[0][0]).contains(pool)


def test_vghtpe_wings_stay_inside_outline():
    import shapely

    from sitefloor.models import vghtpe_zhongzheng

    g = shapely.box(121.5194, 25.1196, 121.5209, 25.1210)
    segs = vghtpe_zhongzheng(g)
    assert segs[-1][2] == 112.2 and [z0 for _, z0, _ in segs] == [0, 18, 100]
    areas = [shapely.Polygon(r[0]).area for r, _, _ in segs]
    assert areas[0] > areas[1] > areas[2]


def test_stepped_follows_floor_areas():
    from itertools import pairwise

    import shapely

    from sitefloor.models import _meters, splendor_taichung
    g = shapely.MultiPolygon([shapely.box(120.6620, 24.1560, 120.6627, 24.15663)])  # 約 71×70 m
    segs = splendor_taichung(g)
    areas = [_meters(shapely.Polygon(ring[0]))[0].area for ring, _, _ in segs]
    assert all(abs(a - want) < 0.02 * want for a, want in zip(areas, (3500, 2900, 2110, 465)))
    assert [z1 for _, _, z1 in segs] == [56.8, 65.3, 121.0, 126.15]
    assert all(b[1] == a[2] for a, b in pairwise(segs))  # 逐段相接
    assert MODELS["osm:343612907"] is splendor_taichung
