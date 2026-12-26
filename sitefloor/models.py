"""地標立體模型：外型特殊的地標，用多段疊起來的方塊畫出外型（取代該外框的單一方柱）。
高度用公開資料（官方網站、維基百科、使用執照）；各段寬度為近似值。

每個模型是一串 (外框, 底部高度 m, 頂部高度 m)，地圖用 fill-extrusion 的 base／height 疊起來。
外框是一圈座標；有中庭時是 [外圈, 中庭, …]（例：總統府日字形）。
模型函式會收到 OSM 外框（shapely，經緯度）；依外框往內收或分圈的模型（體育館屋頂、球場看台）用得到，其他不理它。
模型用真實高度（公尺），不套「樓層×3.2m」。
"""

import itertools
import math

M_PER_DEG_LAT = 110_574


def _square(lon: float, lat: float, w: float) -> list[list[float]]:
    """以 (lon, lat) 為中心、邊長 w 公尺、正南北向的正方形外框。"""
    dx = w / 2 / (111_320 * math.cos(math.radians(lat)))
    dy = w / 2 / M_PER_DEG_LAT
    return [[lon - dx, lat - dy], [lon + dx, lat - dy], [lon + dx, lat + dy], [lon - dx, lat + dy], [lon - dx, lat - dy]]


def _taper(z0: float, z1: float, w0: float, w1: float, n: int) -> list[tuple[float, float, float]]:
    """z0→z1 之間寬度由 w0 漸變到 w1，切成 n 段方塊（每段取該段中間的寬度）。"""
    step = (z1 - z0) / n
    return [(z0 + i * step, z0 + (i + 1) * step, w0 + (w1 - w0) * (i + 0.5) / n) for i in range(n)]


def taipei101(_g=None) -> list[tuple[list[list[float]], float, float]]:
    """台北101 塔樓（不含商場棟；商場棟用 OSM 分棟 台北101購物中心 畫）。
    高度：屋頂 449 m、尖塔頂 508 m（官方數據）。
    塔基（約 1–26 樓，0–116 m）往上收窄；8 節竹節各 8 層（約 27–90 樓，到 387 m），每節上寬下窄；
    91–101 樓往上分段內縮；尖塔 449–508 m。每層約 44 m 見方（總樓地板面積約 19.3 萬 m²／101 層）。"""
    lon, lat = 121.56489, 25.03359
    segs = _taper(0, 116, 50, 42, 4)
    z, module = 116, (387 - 116) / 8
    for _ in range(8):
        segs += _taper(z, z + module, 40, 47, 3)
        z += module
    segs += [(387, 408, 34), (408, 430, 27), (430, 449, 20)]
    segs += _taper(449, 508, 6, 2, 3)
    return [(_square(lon, lat, w), z0, z1) for z0, z1, w in segs]


def _local(lon: float, lat: float, deg: float, pts: list[tuple[float, float]]) -> list[list[float]]:
    """園區座標（公尺；u 沿著中軸往東、v 往北，中軸從正東逆時針轉 deg 度）→ 經緯度外框（頭尾相接）。"""
    c, s = math.cos(math.radians(deg)), math.sin(math.radians(deg))
    kx = 111_320 * math.cos(math.radians(lat))
    ring = [[lon + (u * c - v * s) / kx, lat + (u * s + v * c) / M_PER_DEG_LAT] for u, v in pts]
    return ring + [ring[0]]


def _rect(l: float, w: float, du: float = 0) -> list[tuple[float, float]]:
    """沿中軸長 l、橫向寬 w 的長方形，中心往中軸方向移 du 公尺。"""
    return [(du - l / 2, -w / 2), (du + l / 2, -w / 2), (du + l / 2, w / 2), (du - l / 2, w / 2)]


def _octagon(w: float, du: float = 0) -> list[tuple[float, float]]:
    """對邊距離 w 的正八邊形，四個邊正對中軸與橫向。"""
    r = w / 2 / math.cos(math.pi / 8)
    return [(du + r * math.cos(math.pi / 8 + i * math.pi / 4), r * math.sin(math.pi / 8 + i * math.pi / 4)) for i in range(8)]


# 中正紀念堂園區的中軸（自由廣場門 → 紀念堂）：三棟的 OSM 外框都是從正東轉 -28.5 度
CKS_AXIS = -28.5


def _local_shift(pts: list[tuple[float, float]], du: float) -> list[tuple[float, float]]:
    """把外框西緣往東收 du 公尺（階梯越高越靠近台基）。"""
    u0 = min(u for u, _ in pts)
    return [(u + du if u == u0 else u, v) for u, v in pts]


def cks_hall(_g=None) -> list[tuple[list[list[float]], float, float]]:
    """中正紀念堂（坐東朝西）。總高 70 m（中文維基、管理處；英文維基寫 76 m）。
    台基 124 m 見方、高 14.5 m，西側大階梯；堂身 49 m 見方到 38.5 m；重簷八角攢尖頂到 70 m。"""
    lon, lat = 121.521821, 25.034638
    stairs = [(-85.6, -20), (-62, -20), (-62, 20), (-85.6, 20)]  # 西側大階梯：分 4 段往上
    segs = [(_rect(124, 124), 0, 14.5)]
    segs += [(_local_shift(stairs, 5.9 * i), 14.5 * i / 4, 14.5 * (i + 1) / 4) for i in range(4)]
    segs += [(_rect(49, 49), 14.5, 38.5), (_octagon(56), 38.5, 41.5), (_octagon(40), 41.5, 49)]
    segs += [(_octagon(w), z0, z1) for z0, z1, w in _taper(49, 70, 44, 4, 6)]
    return [(_local(lon, lat, CKS_AXIS, pts), z0, z1) for pts, z0, z1 in segs]


def _palace(lon: float, lat: float, hip: bool) -> list[tuple[list[list[float]], float, float]]:
    """兩廳院（1987，楊卓成）：宮殿式，紅柱、黃琉璃瓦，總高 37 m（OSM height）。
    台基約 105×103 m；堂身沿中軸 84 m、橫向 62 m；重簷屋頂到 37 m。
    廡殿頂（戲劇院）四面坡：長寬同時內縮，屋脊長＝長−寬；歇山頂（音樂廳）上半是山牆，長邊收得少。"""
    segs = [(_rect(104, 102), 0, 9), (_rect(84, 62), 9, 25), (_rect(92, 70), 25, 27.5), (_rect(76, 54), 27.5, 30)]
    l0, w0, ridge_w = 82, 60, 6
    l1 = l0 - w0 + ridge_w if hip else l0 - 26  # 屋頂最上層的長
    n = 5
    for i in range(n):
        t = (i + 0.5) / n
        segs.append((_rect(l0 + (l1 - l0) * t, w0 + (ridge_w - w0) * t), 30 + 7 * i / n, 30 + 7 * (i + 1) / n))
    return [(_local(lon, lat, CKS_AXIS, pts), z0, z1) for pts, z0, z1 in segs]


def national_theater(_g=None) -> list[tuple[list[list[float]], float, float]]:
    """國家戲劇院（自由廣場南側）：重簷廡殿頂。中心＝OSM 外框中心。"""
    return _palace(121.518203, 25.035284, hip=True)


def national_concert_hall(_g=None) -> list[tuple[list[list[float]], float, float]]:
    """國家音樂廳（自由廣場北側）：重簷歇山頂。中心＝OSM 外框中心。"""
    return _palace(121.519237, 25.037031, hip=False)


def presidential_office(_g=None) -> list[tuple[list, float, float]]:
    """總統府（1919 年完工，坐西朝東）：日字形 5 層，中央塔 11 層、高 60 m（總統府網站、維基）。
    主體 132×92 m（南北長），兩個中庭各約 42×34 m；中央塔在東側正面中間。"""
    lon, lat, deg = 121.511975, 25.039992, -6
    body = [_local(lon, lat, deg, pts) for pts in (
        [(-45, -66), (47, -66), (47, 66), (-45, 66)],  # 外圈
        [(-20, -46), (-20, -12), (22, -12), (22, -46)],  # 南中庭（中庭要和外圈反方向繞，MapLibre 才當成洞）
        [(-20, 13), (-20, 46), (22, 46), (22, 13)],  # 北中庭
    )]
    segs: list[tuple[list, float, float]] = [(body, 0, 22)]
    tower = [(22, 36, 18), (36, 48, 14), (48, 55, 10), *_taper(55, 60, 6, 2, 2)]
    segs += [(_local(lon, lat, deg, _rect(w, w, 38)), z0, z1) for z0, z1, w in tower]
    return segs


def _meters(g):
    """經緯度外框 → 以外框中心為原點的公尺座標（回傳外框與反轉換）。"""
    import shapely

    c = g.centroid
    kx, ky = 111_320 * math.cos(math.radians(c.y)), M_PER_DEG_LAT
    fwd = shapely.transform(g, lambda a: (a - [c.x, c.y]) * [kx, ky])
    return fwd, lambda m: shapely.transform(m, lambda a: a / [kx, ky] + [c.x, c.y])


def _coords(g) -> list:
    """shapely 面 → 模型外框（[外圈, 洞…]；多塊時取最大塊）。"""
    import shapely

    if g.geom_type == "MultiPolygon":
        g = max(g.geoms, key=lambda p: p.area)
    g = shapely.geometry.polygon.orient(g, 1.0)  # 外圈逆時針、洞順時針（MapLibre 依繞行方向認洞）
    return [[list(p) for p in g.exterior.coords]] + [[list(p) for p in r.coords] for r in g.interiors]


def gym_roof(g, wall: float, top: float, inset: float, n: int = 5) -> list[tuple[list, float, float]]:
    """外框當牆身到 wall 公尺，屋頂分 n 段往內收 inset 公尺，收到 top（體育館的拱形屋頂）。"""
    m, back = _meters(g)
    segs = [(_coords(g), 0, wall)]
    for i in range(n):
        shrunk = m.buffer(-inset * (i + 1) / n, join_style="mitre")
        if shrunk.is_empty:
            break
        segs.append((_coords(back(shrunk)), wall + (top - wall) * i / n, wall + (top - wall) * (i + 1) / n))
    return segs


def xinzhuang_gym(g) -> list[tuple[list, float, float]]:
    """新莊體育館（2002）：使照 91莊使字第00124號 地上 3 層、地下 2 層、建物高度 30.55 m。
    牆身到 16 m，屋頂往內收到 30.55 m。"""
    return gym_roof(g, 16, 30.55, 34)


def stadium_stands(g, top: float, n: int = 3) -> list[tuple[list, float, float]]:
    """環形看台（外框中間的洞＝球場）：從球場往外分 n 圈，越外圈越高，最外圈到 top 公尺。"""
    import shapely

    m, back = _meters(g)
    poly = max(getattr(m, "geoms", [m]), key=lambda p: p.area)
    if not poly.interiors:
        return [(_coords(g), 0, top)]
    field = shapely.Polygon(poly.interiors[0])
    width = poly.area / field.exterior.length * 1.5  # 平均看台寬度（放寬一點，讓最外圈蓋到外框）
    segs = []
    for i in range(n):
        band = poly.intersection(field.buffer(width * (i + 1) / n + 1)).difference(field.buffer(width * i / n))
        if not band.is_empty:
            segs.append((_coords(back(band)), 0, top * (i + 1) / n))
    return segs


def xinzhuang_baseball_stands(g) -> list[tuple[list, float, float]]:
    """新莊棒球場看台（1997 啟用；2014 年使照 103莊使字第00469號 建物高度 13.94 m）：環形看台分三圈升高到 14 m。"""
    return stadium_stands(g, 14)


def tower_crown(g, body_top: float, roof: float, inset: float, n: int, spire_top: float | None = None,
                spire_w: float = 4) -> list[tuple[list, float, float]]:
    """依 OSM 外框的塔樓：外框到 body_top 公尺，頂部分 n 段往內收 inset 公尺到 roof，中央尖塔到 spire_top。"""
    m, back = _meters(g)
    segs = [(_coords(g), 0, body_top)]
    for i in range(n):
        shrunk = m.buffer(-inset * (i + 1) / n, join_style="mitre")
        if shrunk.is_empty:
            break
        segs.append((_coords(back(shrunk)), body_top + (roof - body_top) * i / n,
                     body_top + (roof - body_top) * (i + 1) / n))
    if spire_top:
        c = g.centroid
        segs.append((_square(c.x, c.y, spire_w), roof, spire_top))
    return segs


def podium_tower(g, podium: float, inset: float, body_top: float, roof: float, crown_inset: float,
                 n: int = 3) -> list[tuple[list, float, float]]:
    """裙樓＋塔樓：外框是整個基地，裙樓到 podium 公尺；塔樓為外框往內收 inset 公尺（位置取基地中央），
    到 body_top 後分 n 段再往內收 crown_inset 到 roof。"""
    m, back = _meters(g)
    tower = m.buffer(-inset, join_style="mitre")
    segs = [(_coords(g), 0, podium)]
    if tower.is_empty:
        return segs
    for ring, z0, z1 in tower_crown(back(tower), body_top, roof, crown_inset, n):
        segs.append((ring, z0 if z0 else podium, z1))
    return segs


def nanshan_plaza(g) -> list[tuple[list, float, float]]:
    """臺北南山廣場（2017，三菱地所設計）：地上 48 層、高 272 m（維基百科）。
    OSM 外框把西側 60×61 m 辦公塔樓與東側 3 層鑽石造型入口棟（藝文中心）畫成同一塊：
    先在兩棟交界細頸處切開——東側入口棟畫成 19 m 高的鑽石切割量體；
    西側主塔保留外框南北兩側的雙峰凹槽與多角形切面，東西立面自下而上逐段內收成「雙手合掌」收分輪廓至 272 m。
    西側裙樓微風南山（7 層）是另一個 OSM 外框。"""
    import shapely
    import shapely.affinity

    m, back = _meters(g)
    x0, y0, x1, y1 = m.bounds
    full_ns = y1 - y0

    def ns_span(x: float) -> float:
        cut = m.intersection(shapely.box(x, y0 - 1, x + 0.5, y1 + 1))
        return 0.0 if cut.is_empty else cut.bounds[3] - cut.bounds[1]

    # 塔樓在西側、鑽石入口棟在東側：從主塔最寬處往東找南北寬度驟降的細頸位置
    tower, annex = m, shapely.Polygon()
    if (x1 - x0) > 1.3 * full_ns:
        xs = [x0 + i * 0.5 for i in range(int((x1 - x0) * 2))]
        peak_x = max(xs[: max(1, len(xs) // 2)], key=ns_span)
        tower_x = next((x for x in xs if x > peak_x and ns_span(x) < 0.78 * full_ns), None)
        neck_x = next((x for x in xs if x > peak_x and ns_span(x) < 0.55 * full_ns), None)
        if tower_x is not None and neck_x is not None:
            tower = m.intersection(shapely.box(x0 - 1, y0 - 1, tower_x, y1 + 1))
            east = m.intersection(shapely.box(neck_x, y0 - 1, x1 + 1, y1 + 1))
            neck = m.intersection(shapely.box(neck_x, y0 - 1, neck_x + 0.5, y1 + 1))
            if not neck.is_empty:
                _, ny0, _, ny1 = neck.bounds
                bridge = shapely.box(tower_x - 0.5, ny0, neck_x + 0.5, ny1)
                annex = shapely.union(east, bridge)
            else:
                annex = east
        else:
            cut_x = x0 + (x1 - x0) * 0.47
            tower = m.intersection(shapely.box(x0 - 1, y0 - 1, cut_x, y1 + 1))
            annex = m.intersection(shapely.box(cut_x, y0 - 1, x1 + 1, y1 + 1))

    segs: list[tuple[list, float, float]] = []

    # 東側 3 層鑽石造型入口棟（藝文中心，約 19 m）：底層微內縮、中段外展、屋頂斜切收分
    if not annex.is_empty and annex.area > 1:
        base = annex.buffer(-2.2, join_style="mitre")
        segs.append((_coords(back(annex if base.is_empty else base)), 0.0, 5.0))
        segs.append((_coords(back(annex)), 5.0, 13.5))
        for inset, z0, z1 in ((3.0, 13.5, 16.5), (6.5, 16.5, 19.0)):
            top = annex.buffer(-inset, join_style="mitre")
            if not top.is_empty and top.area > 1:
                segs.append((_coords(back(top)), z0, z1))

    # 主塔樓（0–272 m）：保留多角形與南北雙峰凹槽。
    # 下中段（0–220 m）東西立面微傾內收呼應台北 101 底部斜率（60 m → 47 m），維持辦公標準層厚實量體；
    # 上段（220–272 m，43–48F 與頂部透明帷幕冠頂）收分加快成「雙手合掌」輪廓（47 m → 30 m），
    # 南北向則維持挺拔並於上段微收（61 m → 44 m）。
    tx0, ty0, tx1, ty1 = tower.bounds
    origin = ((tx0 + tx1) / 2, (ty0 + ty1) / 2)
    z_breaks = [
        0, 20, 40, 60, 80, 100, 120, 140, 160, 180, 200, 220,
        232, 244, 254, 262, 268, 272,
    ]
    for z0, z1 in itertools.pairwise(z_breaks):
        zc = (z0 + z1) / 2
        if z0 == 0:
            sx = sy = 1.0
        elif zc <= 220:
            u = zc / 220.0
            sx = 1.0 - 0.14 * u - 0.08 * (u ** 2)
            sy = 1.0 - 0.05 * u - 0.04 * (u ** 2)
        else:
            v = (zc - 220.0) / 52.0
            sx = 0.78 - 0.28 * (v ** 1.25)
            sy = 0.91 - 0.19 * (v ** 1.25)
        sliced = shapely.affinity.scale(tower, xfact=sx, yfact=sy, origin=origin)
        segs.append((_coords(back(sliced)), float(z0), float(z1)))
    return segs


def cathay_landmark(g) -> list[tuple[list, float, float]]:
    """國泰置地廣場（2015）：地上 46 層、高 212 m，B1–4F 裙樓（維基百科）。
    OSM 只有整個基地的外框，塔樓位置取基地中央（近似）。"""
    return podium_tower(g, 24, 20, 200, 212, 4)


def fubon_a25_podium(g) -> list[tuple[list, float, float]]:
    """富邦A25 園區塔樓旁的裙樓（宴會廳等），高度近似 20 m；使照 54 層是整個園區的最高樓層。"""
    return [(_coords(g), 0, 20)]


def dome_roof(g, wall: float, top: float, inset: float, n: int = 7) -> list[tuple[list, float, float]]:
    """外框當牆身到 wall 公尺，上方以橢圓弧線分 n 段往內收 inset 公尺到 top（巨蛋圓頂）。"""
    m, back = _meters(g)
    segs = [(_coords(g), 0, wall)]
    for i in range(n):
        t0, t1 = i / n, (i + 1) / n
        z0 = wall + (top - wall) * math.sin(t0 * math.pi / 2)
        z1 = wall + (top - wall) * math.sin(t1 * math.pi / 2)
        shrink = inset * (1 - math.cos((t0 + t1) / 2 * math.pi / 2))
        shrunk = m.buffer(-shrink, join_style="mitre") if shrink > 0 else m
        if shrunk.is_empty:
            break
        segs.append((_coords(back(shrunk)), z0, z1))
    return segs


def taipei_dome(g) -> list[tuple[list, float, float]]:
    """臺北大巨蛋（2023）：橢圓形巨蛋屋頂，總高約 74.5 m。"""
    return dome_roof(g, 24, 74.5, 70, n=8)


def taipei_arena(g) -> list[tuple[list, float, float]]:
    """臺北小巨蛋（2005）：弧形圓頂體育館，總高約 38 m。"""
    return dome_roof(g, 16, 38, 52, n=6)


def kaohsiung_85(_g=None) -> list[tuple[list[list[float]], float, float]]:
    """高雄八五大樓（1997，李祖原）：「高」字形雙塔結構，地上 85 層，屋頂 347.5 m、尖塔 378 m。
    底層裙樓 0–36 m；雙側塔樓 36–144 m（中央留出標誌性鏤空拱門）；35–41 樓空中橋接層 144–168 m；
    中央主塔 168–310 m；金字塔收分冠頂 310–347.5 m；天線尖塔 347.5–378 m。"""
    lon, lat, deg = 120.300160, 22.611616, -71.2
    segs: list[tuple[list[tuple[float, float]], float, float]] = [
        (_rect(128, 56), 0, 36),
        (_rect(38, 52, -41), 36, 144),
        (_rect(38, 52, 41), 36, 144),
        (_rect(118, 52), 144, 168),
        (_rect(52, 50), 168, 310),
    ]
    segs += [(_rect(w, w * 0.96), z0, z1) for z0, z1, w in _taper(310, 347.5, 48, 18, 4)]
    segs += [(_rect(w, w), z0, z1) for z0, z1, w in _taper(347.5, 378, 5, 1.8, 2)]
    return [(_local(lon, lat, deg, pts), z0, z1) for pts, z0, z1 in segs]


def tao_zhu_yin_yuan(_g=None) -> list[tuple[list[list[float]], float, float]]:
    """陶朱隱園（2018，Vincent Callebaut）：地上 21 層、高 93.2 m。
    雙螺旋 DNA 扭轉結構：每層繞中央核心旋轉 4.5 度，20 層共旋轉 90 度。"""
    lon, lat, base_deg = 121.570361, 25.038539, -45.0
    segs: list[tuple[list[list[float]], float, float]] = [
        (_local(lon, lat, base_deg, _octagon(42)), 0, 8),
        (_local(lon, lat, base_deg, _octagon(16)), 8, 93.2),
    ]
    n_floors = 20
    step = (93.2 - 8) / n_floors
    for i in range(n_floors):
        z0 = 8 + i * step
        z1 = 8 + (i + 1) * step
        segs.append((_local(lon, lat, base_deg + i * 4.5, _rect(56, 17)), z0, z1))
    return segs


def sky_taipei(g) -> list[tuple[list, float, float]]:
    """台北天空塔 The Sky Taipei（Citterio-Viel）：地上 47 層（臺北市使用執照）、屋頂 280 m。
    OSM 外框南北兩塊：北半部圓角那塊是塔樓（約 40×42 m），南半部是商場／辦公裙樓，
    屋頂約 56 m（Skyscraper Center 184 ft）。塔身是竹筍造型：下段直上，上段分節微微收窄
    （每邊約 2 m）；頂部是整圈格柵包住的平頂。"""
    import shapely

    m, back = _meters(g)
    x0, y0, x1, y1 = m.bounds
    split = y0 + (y1 - y0) * 0.55  # 塔樓與裙樓之間的細腰（外框兩側內凹處）
    tower = m.intersection(shapely.box(x0 - 1, split, x1 + 1, y1 + 1))
    podium = m.difference(tower)
    segs = [] if podium.is_empty else [(_coords(back(podium)), 0, 56)]
    roof, n = 280, 5
    z = [0, 140] + [140 + (roof - 140) * (i + 1) / n for i in range(n)]
    for i, (z0, z1) in enumerate(itertools.pairwise(z)):
        shrink = 2 * (i / n) ** 1.5  # 越往上收得越多，但幅度小
        body = tower.buffer(-shrink) if shrink > 0 else tower
        segs.append((_coords(back(body)), z0, z1))
    return segs


def fubon_a25(g) -> list[tuple[list, float, float]]:
    """富邦人壽大樓（富邦A25，2022）：地上 54 層、高 266 m（維基百科）。玻璃帷幕直上到屋頂，頂部平切。"""
    return [(_coords(g), 0, 266)]


def shin_kong_tower(g) -> list[tuple[list, float, float]]:
    """新光人壽保險摩天大樓（1993）：地上 51 層，屋頂 238.15 m、尖頂 244.15 m（維基百科）。
    OSM 外框（約 40 × 85 m）是整個裙樓；上緣逐階退縮，塔樓較細，頂部四面往中央收成尖頂。
    裙樓高度、塔樓與各階寬度沒有公開尺寸，依實景照比例估計，塔樓假設位在基地中央。"""
    c = g.centroid
    tiers = [(38, 74, 38), (46, 64, 37), (53, 55, 36),  # （頂部高度、南北長、東西寬）裙樓退縮
             (205, 46, 35),  # 塔樓
             (219, 40, 30), (229, 28, 20), (235, 16, 13), (238.15, 8, 8), (244.15, 3, 3)]  # 收頂與尖頂
    segs, z = [(_coords(g), 0, 30)], 30
    for top, length, width in tiers:
        segs.append((_local(c.x, c.y, 90.5, _rect(length, width)), z, top))
        z = top
    return segs


def _diamond_tower(poly, z_base: float, body_top: float, roof: float, inset: float = 1.2) -> list[tuple]:
    """台北之星單座塔樓（公尺座標）：由裙樓頂 z_base 內縮起塔至 body_top，頂部兩階收分形成鑽石冠頂至 roof。"""
    shaft = poly.buffer(-inset, join_style="mitre")
    if shaft.is_empty:
        shaft = poly
    mid_z = body_top + (roof - body_top) * 0.5
    crown1 = shaft.buffer(-1.8, join_style="mitre")
    crown2 = shaft.buffer(-3.8, join_style="mitre")
    segs = [(shaft, z_base, body_top)]
    segs.append((shaft if crown1.is_empty else crown1, body_top, mid_z))
    segs.append((shaft if crown2.is_empty else crown2, mid_z, roof))
    return segs


def diamond_towers_ab(g) -> list[tuple[list, float, float]]:
    """台北之星 Diamond Towers 一館（A、B 雙塔，2021 竣工，丹下憲孝）：臺北市使用執照 111使字第0039號，
    地上 30 層、地下 7 層、建物高度 124.2 m。1–4F 連通商場裙樓（新光三越一館，0–24 m），
    5F 轉換公設層附中庭空中廊道（24–30 m），上方分立西側 A 棟與東側 B 棟兩座獨立塔樓（中央留約 17 m 棟距）。"""
    import shapely

    m, back = _meters(g)
    x0, y0, x1, y1 = m.bounds
    w, h = x1 - x0, y1 - y0
    # 依 OSM 外框實測分界：A 棟占西側 39%、中央留 19% 棟距（約 17.5 m）、B 棟占東側 42%
    a_poly = m.intersection(shapely.box(x0 - 1, y0 - 1, x0 + w * 0.39, y1 + 1))
    b_poly = m.intersection(shapely.box(x0 + w * 0.58, y0 - 1, x1 + 1, y1 + 1))
    cy = (y0 + y1) / 2
    bridge = m.intersection(shapely.box(x0 + w * 0.38, cy - min(3.5, h * 0.16), x0 + w * 0.59, cy + min(3.5, h * 0.16)))
    segs: list[tuple[list, float, float]] = [(_coords(g), 0, 24.0)]
    if not bridge.is_empty:
        segs.append((_coords(back(bridge)), 24.0, 30.0))
    for tower in (a_poly, b_poly):
        if not tower.is_empty:
            for poly, z0, z1 in _diamond_tower(tower, 24.0, 112.0, 124.2):
                segs.append((_coords(back(poly)), z0, z1))
    return segs


def diamond_towers_c(g) -> list[tuple[list, float, float]]:
    """台北之星 Diamond Towers 二館／台北星鑽（C 棟，2021 竣工，丹下憲孝）：臺北市使用執照 111使字第0040號，
    地上 31 層、地下 7 層、建物高度 125.4 m。1–4F 商場裙樓（0–24 m），5–31F 獨立住宅塔樓與鑽石冠頂。"""
    m, back = _meters(g)
    segs: list[tuple[list, float, float]] = [(_coords(g), 0, 24.0)]
    for poly, z0, z1 in _diamond_tower(m, 24.0, 113.0, 125.4):
        segs.append((_coords(back(poly)), z0, z1))
    return segs


def taipei_council(g) -> list[tuple[list, float, float]]:
    """臺北市議會（1990）：後方方形主樓約 33 m、平頂；南側圓鼓（議事廳）約 22 m，底層柱廊內縮約 9 m 高。
    高度依街景照片以外框寬度比例估算；樓層數無公開資料，只畫外型。
    外框是方形主樓南側凸出一個半圓：由南往北找到寬度接近全寬的位置當主樓南緣，凸出部分的寬度當圓鼓直徑。"""
    import shapely

    m, back = _meters(g)
    x0, y0, x1, y1 = m.bounds
    full = x1 - x0

    def width(y: float) -> float:
        cut = m.intersection(shapely.box(x0 - 1, y, x1 + 1, y + 0.5))
        return 0 if cut.is_empty else cut.bounds[2] - cut.bounds[0]

    south = next((y0 + i * 0.5 for i in range(int((y1 - y0) * 2)) if width(y0 + i * 0.5) > 0.9 * full), y0)
    block = m.intersection(shapely.box(x0 - 1, south, x1 + 1, y1 + 1))
    segs = [(_coords(back(block)), 0, 33)]
    bulge = m.intersection(shapely.box(x0 - 1, y0 - 1, x1 + 1, south - 2))  # 避開主樓南緣的小缺角
    if bulge.area > 1:
        bx0, _, bx1, _ = bulge.bounds
        r = (bx1 - bx0) / 2
        centre = shapely.Point((bx0 + bx1) / 2, y0 + r)  # 圓鼓最南端貼齊外框
        segs.append((_coords(back(centre.buffer(r * 0.75))), 0, 9))  # 底層柱廊
        segs.append((_coords(back(centre.buffer(r))), 9, 22))
    return segs


def apple_xinyi_a13(g) -> list[tuple[list, float, float]]:
    """Apple 信義A13（2019，Foster + Partners）：地上 1 層的玻璃展館，碳纖維薄屋頂四邊懸挑。
    OSM 外框是屋頂範圍（約 41×24 m、圓角）；玻璃牆往內縮約 5 m，東西兩端各一座石材核心撐住屋頂。
    玻璃牆高 20 英尺（約 6.1 m，開幕報導）；屋頂厚度與內縮距離依照片比例估算，屋頂邊緣比中間薄，分兩層畫。"""
    import shapely

    m, back = _meters(g)
    m = m.buffer(-4, join_style="mitre").buffer(4)  # 外框的斜切角改成圓角
    glass = m.buffer(-5)
    segs = [(_coords(back(glass)), 0, 6.1)]
    x0, _, x1, _ = glass.bounds
    core_w, core_d, out = 6, 10, 0.8  # 石材核心：寬、深、凸出玻璃牆外的距離
    for a, b in ((x0 - out, x0 - out + core_w), (x1 + out - core_w, x1 + out)):
        segs.append((_coords(back(shapely.box(a, -core_d / 2, b, core_d / 2))), 0, 6.1))
    segs += [(_coords(back(m.buffer(-2.5))), 6.1, 6.5), (_coords(back(m)), 6.5, 6.9)]
    return segs


def podium_blocks(g, podium: float, top: float, origin: tuple[float, float], deg: float,
                  towers: list[tuple[float, float, float, float]]) -> list[tuple[list, float, float]]:
    """裙樓＋位置已知的塔樓：外框到 podium 公尺，塔樓是一個以上的長方形（到 top 公尺）。
    towers：相對 origin 經緯度的 (西, 南, 東, 北) 公尺，再繞 origin 逆時針轉 deg 度；超出外框的部分切掉。
    位置是從國土測繪中心正射影像量的近似值（高樓屋頂在影像上會偏移，已依露出的牆面大致修正）。"""
    import shapely

    segs = [(_coords(g), 0, podium)]
    for x0, y0, x1, y1 in towers:
        ring = _local(*origin, deg, [(x0, y0), (x1, y0), (x1, y1), (x0, y1)])
        block = shapely.Polygon(ring).intersection(g)
        if not block.is_empty:
            segs.append((_coords(block), podium, top))
    return segs


def stepped(g, tiers: list[tuple[float, float]]) -> list[tuple[list, float, float]]:
    """依使用執照的逐層面積畫退縮：tiers＝[(樓地板面積 m², 頂部高度 m)…] 由下往上。
    外框往內縮到面積相符（形狀沿用外框、置中；實際偏哪一側執照沒有寫）。"""
    m, back = _meters(g)
    segs, z = [], 0.0
    for area, top in tiers:
        lo, hi = 0.0, 100.0
        for _ in range(30):  # 二分搜尋內縮距離
            mid = (lo + hi) / 2
            lo, hi = (mid, hi) if m.buffer(-mid, join_style="mitre").area > area else (lo, mid)
        segs.append((_coords(back(m.buffer(-hi, join_style="mitre"))), z, top))
        z = top
    return segs


def splendor_taichung(g) -> list[tuple[list, float, float]]:
    """台中金典酒店：裙樓 13 層約 3,500 m²、16 層以上塔樓約 2,100 m²，總高 126.15 m（使用執照 087中工建使字第00600號逐層概要）。"""
    return stepped(g, [(3500, 56.8), (2900, 65.3), (2110, 121.0), (465, 126.15)])


def taipei_city_hall_station(g) -> list[tuple[list, float, float]]:
    """市府轉運站（統一時代百貨＋W 飯店）：總高 150 m（中文維基）；飯店塔樓在東側，西側是 7 層左右的百貨裙樓。"""
    return podium_blocks(g, 35, 150, (121.5651, 25.04054), -2, [(28, -22, 78, 29)])


def nangang_station(g) -> list[tuple[list, float, float]]:
    """南港車站大樓：東西兩座塔樓，高 138.3 m（中文維基）；裙樓依 OSM 標註 7 層。"""
    return podium_blocks(g, 30, 138.3, (121.60657, 25.05289), 10, [(-54, -24, 6, 11), (46, -19, 104, 16)])


def taipei_marriott(g) -> list[tuple[list, float, float]]:
    """台北萬豪酒店：高 145 m（OSM）；塔樓在西翼，東側是屋頂有庭園的宴會廳裙樓（高度約略）。"""
    return podium_blocks(g, 45, 145, (121.55928, 25.08053), 0, [(-56, -28, -16, 41)])


def vghtpe_zhongzheng(g) -> list[tuple[list, float, float]]:
    """臺北榮總中正樓（1989）：地上 24 層、總高 112.2 m（院史館、維基百科）；1–4 樓是滿版裙樓，5 樓以上為病房，
    平面是中央方塔加四個風車狀側翼。位置量自正射影像，側翼比中央塔略低（高度約略）。"""
    import shapely

    origin = (121.52013, 25.12035)

    def box(x0, y0, x1, y1):
        return shapely.Polygon(_local(*origin, -4, [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]))

    core = box(-35, -21, 31, 49)
    wings = shapely.union_all([core, box(-47, 18, 8, 68), box(7, 23, 55, 60), box(-55, -35, -3, -4), box(15, -51, 50, 7)])
    return [(_coords(g), 0, 18), (_coords(wings.intersection(g)), 18, 100), (_coords(core), 100, 112.2)]


def grand_hyatt_taipei(g) -> list[tuple[list, float, float]]:
    """君悅酒店：高 85 m（OSM）；ㄇ字形主樓，中間是屋頂泳池的低樓層（高度約略）。"""
    import shapely

    low = shapely.Polygon(_local(121.56263, 25.0353, -1, [(-23, -16), (21, -16), (21, 60), (-23, 60)]))
    return [(_coords(g), 0, 15), (_coords(g.difference(low)), 15, 85)]


# 模型已經畫進去的 OSM 分棟，地圖不另外畫
REPLACED_PARTS = {"osm:1052759759", "osm:r19378990"}

# OSM 建物本身還沒填樓層時的已知地標地上樓層（讓地圖 Hover 與點選卡片一致，不顯示「樓層未知」）
MODEL_FLOORS = {
    "osm:1339580862": 47,  # 台北天空塔（臺北市使用執照 地上 47 層、地下 5 層）
    "osm:1034076815": 30,  # 台北之星 Diamond Towers A、B 棟（臺北市使用執照 111使字第0039號）
    "osm:420492856": 34,   # 台北萬豪酒店（臺北市使用執照 103使字第0335號）
    "osm:312729918": 31,   # 市府轉運站（臺北市使用執照）
    "osm:233331393": 30,   # 南港車站（臺北市使用執照 104使字第0105號）
    "osm:964271873": 31,   # 台北之星 Diamond Towers C 棟／台北星鑽（臺北市使用執照 111使字第0040號）
    # 沒有立體模型、只補樓層的醫院：外框含大面積裙樓，整塊拉到最高樓層會失真，地圖維持樓層未知的畫法，點選卡片顯示樓層
    "osm:1052304743": 15,  # 臺大癌醫中心醫院（https://www.twarchitect.org.tw 作品頁：地上 15 層、地下 4 層）
    "osm:305544904": 15,   # 台北慈濟醫院（院址登記 地上 1–15 樓、地下 1–3 樓）
    "osm:659119879": 15,   # 新北市立土城醫院（https://www.cgmh.org.tw/cgmn/cgmn_file/2003003.pdf）
    "osm:1070574383": 9,   # 屏東榮民總醫院醫療大樓（https://news.ltn.com.tw/news/life/breakingnews/3742591）
}

# OSM 建物 uid → 模型
MODELS = {
    "osm:1159328965": taipei101,
    "osm:1052759757": cks_hall,
    "osm:1052759776": national_theater,
    "osm:1052759775": national_concert_hall,
    "osm:r206817": presidential_office,
    "osm:204711206": shin_kong_tower,
    "osm:383731054": nanshan_plaza,
    "osm:378443967": cathay_landmark,
    "osm:1010525370": fubon_a25,
    "osm:1131522119": fubon_a25_podium,
    "osm:383731055": tao_zhu_yin_yuan,
    "osm:1339580862": sky_taipei,
    "osm:1034076815": diamond_towers_ab,
    "osm:964271873": diamond_towers_c,
    "osm:229737339": taipei_council,
    "osm:671744410": apple_xinyi_a13,
    "osm:343612907": splendor_taichung,
    "osm:312729918": taipei_city_hall_station,
    "osm:233331393": nangang_station,
    "osm:420492856": taipei_marriott,
    "osm:137077760": grand_hyatt_taipei,
    "osm:243435193": vghtpe_zhongzheng,
    "osm:442195153": taipei_dome,
    "osm:244001544": taipei_arena,
    "osm:34170948": kaohsiung_85,
    "osm:230984631": xinzhuang_gym,
    "osm:r9106110": xinzhuang_baseball_stands,
    "osm:665628025": lambda _g=None: [],  # 球場整座外框（含草皮）不畫，看台另外畫
}
