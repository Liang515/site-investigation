"""地標立體模型第二批（格式和 models.py 相同，會併進 models.MODELS）。

總高有公開資料的寫在各模型說明；分段高度、寬度沒有公開尺寸，都是對照實景照（Wikimedia Commons）的估計值。
每棟盡量在 10 段左右，形狀簡單，避免拖慢地圖。
"""

import math

from sitefloor.shapes import _coords, _meters, _octagon, dome_roof, frame, gym_roof

Segs = list[tuple[list, float, float]]


def tiers(g, base: float, rows: list[tuple[float, float, float]], *, own_shape: bool = False,
          shift: tuple[float, float] = (0, 0)) -> Segs:
    """外框直上到 base 公尺，再往上疊 rows＝[(長邊比例, 短邊比例, 頂部高度 m)…]。
    預設疊長方形；own_shape＝疊縮小的外框本身。shift：塔樓中心沿長邊、短邊移動的公尺數。"""
    import shapely.affinity

    m, back = _meters(g)
    c, length, width, deg = frame(m)
    turned = shapely.affinity.rotate(m, -deg, origin=c)  # 轉成長邊朝正東，縮放後再轉回去
    if not own_shape:
        turned = shapely.box(c[0] - length / 2, c[1] - width / 2, c[0] + length / 2, c[1] + width / 2)
    segs, z = [(_coords(g), 0.0, base)], base
    for lf, wf, top in rows:
        s = shapely.affinity.translate(shapely.affinity.scale(turned, lf, wf, origin=c), *shift)
        segs.append((_coords(back(shapely.affinity.rotate(s, deg, origin=c))), z, top))
        z = top
    return segs


def pagoda(g, height: float, n: int, spire: float = 0.12) -> Segs:
    """n 層寶塔：每層塔身內縮、屋簷外挑，往上漸窄，頂端有塔剎。"""
    m, back = _meters(g)
    c, _, width, _ = frame(m)
    import shapely
    import shapely.affinity

    segs, step = [], height * (1 - spire) / n
    for i in range(n):
        w = width * (1 - 0.35 * i / n)
        for k, z0, z1 in ((0.78, i * step, (i + 0.8) * step), (1.0, (i + 0.8) * step, (i + 1) * step)):
            ring = shapely.affinity.translate(shapely.Polygon(_octagon(w * k)), *c)
            segs.append((_coords(back(ring)), z0, z1))
    top = shapely.affinity.translate(shapely.Polygon(_octagon(width * 0.12)), *c)
    return [*segs, (_coords(back(top)), n * step, height)]


def grand_hotel(g) -> Segs:
    """圓山大飯店主樓（1973）：地上 14 層、高 87 m（維基百科）；重簷歇山頂，外框南北側凸出的是門廳與後廊。"""
    return tiers(g, 9, [(0.9, 0.62, 58), (0.98, 0.72, 61), (0.9, 0.6, 65), (0.84, 0.5, 70), (0.94, 0.62, 73),
                        (0.84, 0.42, 78), (0.76, 0.22, 84), (0.7, 0.06, 87)])


def sun_yat_sen_hall(g) -> Segs:
    """國父紀念館（1972，王大閎）：約 110 m 見方、高 30.4 m；柱廊內縮，大屋頂外挑後往上收。"""
    return tiers(g, 2, [(0.86, 0.86, 16), (1, 1, 18.5), (0.86, 0.86, 21), (0.66, 0.66, 24.5), (0.44, 0.44, 28), (0.2, 0.2, 30.4)])


def palace_museum(g) -> Segs:
    """國立故宮博物院正館（1965）：量體往上收，中央主樓是重簷屋頂。"""
    return tiers(g, 15, [(0.42, 0.42, 21), (0.48, 0.5, 23), (0.38, 0.36, 27), (0.4, 0.4, 28.5), (0.28, 0.2, 31), (0.2, 0.05, 33)])


def taipei_main_station(g) -> Segs:
    """臺北車站（1989）：約 150 m 見方，四坡大屋頂、中央是採光天井，高 30 m（OSM height）。"""
    return gym_roof(g, 20, 30, 48, 4)


def chung_tai_chan(g) -> Segs:
    """中台禪寺（2001，李祖原）：高 136 m（維基百科）；兩側斜屋面往中央主塔集中，頂端是金色寶頂。"""
    rows = [(0.72, 0.8, 40), (0.5, 0.66, 58), (0.32, 0.52, 78), (0.2, 0.4, 100), (0.24, 0.46, 103), (0.15, 0.3, 112),
            (0.1, 0.2, 121), (0.06, 0.12, 129), (0.02, 0.04, 136)]
    return tiers(g, 22, rows)


def _ball(centre, r: float, z_mid: float, back, n: int = 7) -> Segs:
    """球體：n 段圓盤。"""
    import shapely

    p = shapely.Point(centre)
    out = []
    for i in range(n):
        a, b = -1 + 2 * i / n, -1 + 2 * (i + 1) / n
        out.append((_coords(back(p.buffer(r * math.sqrt(1 - ((a + b) / 2) ** 2), quad_segs=4))), z_mid + r * a, z_mid + r * b))
    return out


def taipei_performing_arts(g) -> Segs:
    """臺北表演藝術中心（2022，OMA）：中央玻璃方塊，南北兩側是相對的大劇院與藍盒子，東側是懸空的球劇場。
    高度沒有查到公開數字，依 12 層樓與實景照估計。"""
    import shapely

    m, back = _meters(g)
    cube = m.intersection(shapely.box(-32, -24, 24, 38))
    lobes = m.intersection(shapely.union_all([shapely.box(-32, 38, 6, 70), shapely.box(-22, -70, 16, -24)]))
    segs = [(_coords(back(cube)), 0, 54)]
    for p in getattr(lobes, "geoms", [lobes]):
        if p.area > 100:
            segs.append((_coords(back(p)), 14, 38))
    return segs + _ball((35, 8), 15, 30, back)


def chiayi_sun_shooting_tower(g) -> Segs:
    """嘉義射日塔（1999）：地上 10 層、高 62 m（OSM）；圓柱形塔身、中央一線天，頂層空中花園外挑。"""
    return tiers(g, 7, [(0.8, 0.8, 47), (0.88, 0.88, 51), (0.7, 0.7, 57), (0.76, 0.76, 58.5), (0.4, 0.4, 62)], own_shape=True)


def chimei_museum(g) -> Segs:
    """奇美博物館（2014）：西洋古典式，中央是圓頂大廳。高度依實景照估計。"""
    import shapely

    m, back = _meters(g)
    c = m.centroid
    segs = [(_coords(g), 0, 17)]
    for r, z0, z1 in ((19, 17, 22), (13, 22, 30), (14, 30, 31), (12.5, 31, 35), (9.5, 35, 38), (5.5, 38, 40.5), (1.8, 40.5, 46)):
        segs.append((_coords(back(shapely.Point(c.x, c.y).buffer(r, quad_segs=3))), z0, z1))
    return segs


def china_steel_hq(g) -> Segs:
    """中鋼總部大樓（2012，仲觀設計）：地上 29 層、高 135 m（OSM height）；四個方形管束，每個模組扭轉 12.5 度再轉回來。"""
    import shapely.affinity

    m, back = _meters(g)
    twist = [0, 5, 10, 5] * 2
    step = 135 / len(twist)
    return [(_coords(back(shapely.affinity.rotate(m, a, origin="centroid"))), i * step, (i + 1) * step) for i, a in enumerate(twist)]


def farglory_financial(g) -> Segs:
    """遠雄金融中心（2013）：地上 32 層、高 208 m（OSM height）；方正塔身，頂部分階收成圓弧冠頂。"""
    return tiers(g, 160, [(0.9, 0.9, 172), (0.8, 0.8, 182), (0.66, 0.66, 191), (0.5, 0.5, 198), (0.28, 0.28, 203), (0.05, 0.05, 208)],
                 own_shape=True)


def chang_gu(g) -> Segs:
    """長谷世貿聯合國大樓（1992，李祖原）：地上 50 層、高 222 m（OSM height）；仿寶塔分節，每節頂端外挑。"""
    rows = [(0.8, 0.8, 72), (0.9, 0.9, 77), (0.74, 0.74, 117), (0.84, 0.84, 122), (0.68, 0.68, 162), (0.78, 0.78, 167),
            (0.58, 0.58, 192), (0.68, 0.68, 196), (0.42, 0.42, 209), (0.22, 0.22, 216), (0.05, 0.05, 222)]
    return tiers(g, 30, rows)


def luce_chapel(g) -> Segs:
    """東海大學路思義教堂（1963，陳其寬、貝聿銘）：四片雙曲面牆往上收到屋脊，高 19.2 m（維基百科）。"""
    prof = [(0.96, 0.8, 1.8), (0.92, 0.62, 4), (0.88, 0.46, 7), (0.84, 0.32, 10.5), (0.8, 0.2, 14.5), (0.77, 0.09, 19.2)]
    return tiers(g, 0.6, prof, own_shape=True)


def kaohsiung_arena(g) -> Segs:
    """高雄巨蛋（2008）：高 42 m（OSM height），弧形屋頂。"""
    return dome_roof(g, 18, 42, 48, n=6)


def kaohsiung_stadium(g) -> Segs:
    """高雄國家體育場（2009，伊東豊雄）：開口的 C 形看臺，太陽能屋頂沿看臺捲曲。高度依實景照估計。"""
    return gym_roof(g, 14, 28, 14, 4)


def juguang_tower(g) -> Segs:
    """金門莒光樓（1952）：城樓式三層建築，每層有屋簷。高度依實景照估計。"""
    return tiers(g, 5, [(0.82, 0.82, 8.5), (1, 1, 9.3), (0.7, 0.7, 12), (0.88, 0.88, 12.8), (0.6, 0.6, 15), (0.7, 0.7, 15.8), (0.45, 0.3, 17.5),
                        (0.36, 0.05, 18.5)])


def taipei_mosque(g) -> Segs:
    """臺北清真寺（1960，楊卓成）：主堂圓頂直徑約 15 m。宣禮塔位置外框看不出來，沒有畫。"""
    import shapely

    m, back = _meters(g)
    c = m.centroid
    segs = [(_coords(g), 0, 8)]
    for r, z0, z1 in ((8, 8, 10.5), (7.6, 10.5, 13), (6.4, 13, 15), (4.2, 15, 16.6), (1.2, 16.6, 19)):
        segs.append((_coords(back(shapely.Point(c.x, c.y).buffer(r, quad_segs=3))), z0, z1))
    return segs


def cathay_landmark(g) -> Segs:
    """國泰置地廣場（2015）：地上 46 層、高 212 m，B1–4F 裙樓（維基百科）；塔樓細長，上段分階收窄。塔樓位置取基地中央（近似）。"""
    return tiers(g, 24, [(0.62, 0.52, 150), (0.56, 0.49, 178), (0.5, 0.46, 200), (0.42, 0.4, 212)])


MODELS = {
    "osm:25202548": grand_hotel,
    "osm:189788192": sun_yat_sen_hall,
    "osm:203799171": palace_museum,
    "osm:23641610": taipei_main_station,
    "osm:287892695": chung_tai_chan,
    "osm:449040993": taipei_performing_arts,
    "osm:280671718": chiayi_sun_shooting_tower,
    "osm:273394749": chimei_museum,
    "osm:198038582": china_steel_hq,
    "osm:289834528": farglory_financial,
    "osm:93571693": chang_gu,
    "osm:227101621": luce_chapel,
    "osm:r5663918": kaohsiung_arena,
    "osm:199139767": kaohsiung_stadium,
    "osm:363490447": juguang_tower,
    "osm:r9078558": taipei_mosque,
    "osm:1198896246": lambda g: pagoda(g, 46, 8),  # 日月潭慈恩塔：8 層、46 m（OSM）
    "osm:81161399": lambda g: pagoda(g, 28, 7),  # 左營龍虎塔的虎塔：7 層，高度依每層 4 m 估計
    "osm:378443967": cathay_landmark,
}
