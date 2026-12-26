"""立體模型共用的幾何函式：公尺座標換算、長方形／八角形外框、屋頂收分。models、landmark_models、roofs 都用。"""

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


def bowl(g, top: float = 14, step: float = 7, n: int = 3) -> list[tuple[list, float, float]]:
    """球場看台：外框往內 n 階、每階寬 step 公尺，越往場內越低，中間留空。"""
    m, back = _meters(g)
    segs, outer = [], m.simplify(0.5)
    for i in range(n):
        inner = outer.buffer(-step, join_style="mitre")
        ring = outer.difference(inner)
        for p in getattr(ring, "geoms", [ring]):
            if p.geom_type == "Polygon" and p.area > 20:
                segs.append((_coords(back(p)), 0.0, top * (n - i) / n))
        if inner.is_empty:
            break
        outer = inner
    return segs


def frame(poly):
    """外框的最小外接長方形：中心、長、寬、長邊方向（度，正東逆時針）。"""
    p = list(poly.minimum_rotated_rectangle.exterior.coords)
    (l1, a1), (l2, a2) = [(math.dist(p[i], p[i + 1]), math.degrees(math.atan2(p[i + 1][1] - p[i][1], p[i + 1][0] - p[i][0])))
                          for i in (0, 1)]
    c = ((p[0][0] + p[2][0]) / 2, (p[0][1] + p[2][1]) / 2)
    return (c, l1, l2, a1) if l1 >= l2 else (c, l2, l1, a2)
