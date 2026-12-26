"""依建物類型自動套的屋頂外型：廟宇、城門、教堂、燈塔、寶塔，以及 OSM 標了 roof:shape 的建物。

有手工模型（models.py）的不用這裡的。外型是示意：斜度、屋簷依類型取常見比例，不是量測值；樓層顏色與卡片不受影響
（樓層未知的廟宇仍是「未知」的顏色，只是畫出屋頂）。每棟最多 MAX_SEGS 段（沿外框收的 EAVE_SEGS 段），避免拖慢地圖。
"""

import math
import re

from sitefloor.landmark_models import pagoda
from sitefloor.shapes import (
    _coords,
    _local,
    _meters,
    _octagon,
    _rect,
    bowl,
    frame,
    gym_roof,
)

FLOOR_M = 3.2
MAX_SEGS = 7
MIN_SIDE = 4  # 短邊不到這麼寬的（小祠、涼亭）看不出屋頂，照舊畫方塊
MAX_AREA = {"temple": 1500, "church": 1500, "gate": 1500}  # 更大的外框是整個廟埕、院區，套一個大屋頂反而不像
EAVE_WALL = {"temple": 4.0, "church": 4.5, "gabled": FLOOR_M, "hipped": FLOOR_M, "pyramidal": FLOOR_M}  # 沿外框收屋頂時，樓層未知的牆高
EAVE_STEPS = 3
EAVE_SEGS = 12  # 收到後來斷成很多小塊的不套，避免拖慢地圖
EAVE_AREA = 7000  # 更大的是整個園區
EAVE_FLOORS = 3  # 樓層更多的是大樓，照樓層畫
RECT_RATIO = 0.75  # 外框占最小外接長方形的比例低於這個就不當長方形
OSM_SHAPES = {"gabled": "gabled", "hipped": "hipped", "half-hipped": "hipped", "hipped-and-gabled": "hipped", "mansard": "hipped",
              "pyramidal": "pyramidal", "cone": "pyramidal", "round": "round", "dome": "dome", "saltbox": "gabled"}
_TEMPLE = re.compile(r"(宮|廟|寺|祠|殿|壇|岩|巖|禪院|精舍)$")
_GATE = re.compile(r"(城門|迎曦門|兌悅門|靖波門|[府城].{0,4}門|^[東西南北]門(樓)?$)")
_STADIUM = re.compile(r"(棒球場|棒主球場|棒副球場|田徑場|體育場)$")
_ARENA = re.compile(r"(體育館|巨蛋|風雨[籃排]?球場|室內[籃排網]?球場|(室內|溫水)游泳[池館]|游泳館)$")
_NOT_TEMPLE = re.compile(r"辦公|香客|停車|廁|餐|宿舍|活動中心|大樓|納骨|金爐|戲臺|戲台")


def roof_kind(name, building, amenity, religion, roof_shape, man_made=None) -> str | None:
    """建物要套哪種屋頂；None＝照舊畫平頂。OSM 標的屋頂形狀優先。"""
    name = name if isinstance(name, str) else ""
    religion = religion if isinstance(religion, str) else None  # pandas 的 NaN
    if man_made == "lighthouse" or building == "lighthouse" or name.endswith("燈塔"):
        return "lighthouse"
    if roof_shape == "flat":
        return None
    if building == "pagoda":
        return "pagoda"
    if roof_shape in OSM_SHAPES:
        return OSM_SHAPES[roof_shape]
    if _GATE.search(name) and not _TEMPLE.search(name) and building in ("yes", "gate", "city_gate", "historic", "gatehouse", "public"):
        return "gate"
    if _NOT_TEMPLE.search(name):
        return None
    if _STADIUM.search(name):
        return "stadium"
    if _ARENA.search(name):
        return "arena"
    if religion == "christian" and amenity == "place_of_worship" or religion in (None, "christian") and building in ("church", "chapel", "cathedral"):
        return "church"
    if building in ("temple", "shrine", "church") or (_TEMPLE.search(name) and (amenity == "place_of_worship" or religion in ("taoist", "buddhist"))):
        return "temple"
    return None


def _profile(kind: str, n: int) -> list[tuple[float, float, float]]:
    """屋頂由下往上 n 段：（底部比例, 頂部比例, 內縮比例 0–1）。"""
    if kind in ("round", "dome"):  # 圓弧：等高切段，寬度＝弧線
        return [(i / n, (i + 1) / n, 1 - math.sqrt(1 - ((i + 0.5) / n) ** 2)) for i in range(n)]
    return [(i / n, (i + 1) / n, (i + 0.5) / n) for i in range(n)]


def roof_segments(g, kind: str, floors=None, height=None) -> list[tuple[list, float, float]] | None:
    """外框＋屋頂類型 → 模型（和 models.py 同格式）；不適合套的回 None（照舊畫方塊）。
    高度：知道樓層時牆身＝樓層×3.2 m、屋頂加在上面；只有 OSM height 時總高＝height；都沒有時牆身用一層。"""
    if len(getattr(g, "geoms", [])) > 1:  # 外框分成好幾塊（前殿、後殿）：各自套，套不了的那塊畫平頂
        parts = [(p, roof_segments(p, kind, floors, height)) for p in g.geoms]
        if not any(segs for _, segs in parts):
            return None
        flat = floors * FLOOR_M if floors else height or FLOOR_M
        return [s for p, segs in parts for s in (segs or [(_coords(p), 0, flat)])]
    return _one_roof(g, kind, floors, height) or _eaves(g, kind, floors, height)


def _eaves(g, kind: str, floors, height) -> list[tuple[list, float, float]] | None:
    """套不了長方形屋頂的（ㄇ字、L 形、有天井、大院落）：牆身照外框，屋頂沿外框往內收 EAVE_STEPS 段，院子留空。"""
    import shapely

    if kind not in EAVE_WALL or (floors or 1) > EAVE_FLOORS:
        return None
    m, back = _meters(g)
    poly = max(getattr(m, "geoms", [m]), key=lambda p: p.area)
    if not poly.is_valid or not 0 < poly.area < EAVE_AREA:
        return None
    half = shapely.maximum_inscribed_circle(poly).length  # 最寬那一翼的一半
    if half * 2 < MIN_SIDE:
        return None
    inset = min(half * 0.85, 5)
    rise = inset * 0.55
    if floors:
        wall = float(floors) * FLOOR_M
    elif height:
        rise = min(rise, height * 0.5)
        wall = height - rise
    else:
        wall = EAVE_WALL[kind]
    segs = [(_coords(g), 0, wall)]
    for i in range(EAVE_STEPS):
        ring = poly.buffer(-inset * (i + 0.5) / EAVE_STEPS, join_style="mitre")
        z0, z1 = wall + rise * i / EAVE_STEPS, wall + rise * (i + 1) / EAVE_STEPS
        segs += [(_coords(back(p)), z0, z1) for p in getattr(ring, "geoms", [ring]) if p.area > 4]
    return segs if len(segs) <= EAVE_SEGS else None


def _one_roof(g, kind: str, floors, height) -> list[tuple[list, float, float]] | None:
    """整塊外框套一個屋頂；外框不適合的回 None。"""
    m, back = _meters(g)
    poly = max(getattr(m, "geoms", [m]), key=lambda p: p.area)
    if poly.area <= 0 or not poly.is_valid:
        return None
    c, length, width, deg = frame(poly)
    if kind == "lighthouse":
        return _lighthouse(g, min(width, 9), height)
    if kind == "pagoda":
        n = min(max(int(floors or 5), 3), 9)
        return pagoda(g, float(height or n * 4), n)
    if kind == "stadium":  # 看台；太小的是附屬建物，太大的是整個園區
        return bowl(g) if 6000 < poly.area < 45000 and not floors else None
    if kind == "arena":  # 樓層已知的照樓層畫；沒有的用體育館常見的高度：牆 8 m、弧形屋頂
        if floors or height or not 300 < poly.area < 15000:
            return None
        return gym_roof(g, 8, 8 + min(max(width * 0.1, 2), 8), width * 0.3, 4)
    if kind == "temple" and MAX_AREA["temple"] < poly.area < 7000 and (floors or 1) <= 2:
        return _temple_court(back, poly, c, length, width, deg)
    if width < MIN_SIDE or poly.area > MAX_AREA.get(kind, 6000) or (kind != "dome" and poly.interiors):
        return None
    rectish = poly.area / (length * width) >= RECT_RATIO
    if not rectish and kind != "dome":
        return None  # ㄇ字、L 形：不知道哪裡是正殿，改用 _eaves
    rise = {"round": 0.25, "dome": 0.5, "pyramidal": 0.4, "church": 0.45}.get(kind, 0.3) * width
    rise = min(max(rise, 1.2), 20 if kind == "dome" else 7)
    if floors:
        wall = float(floors) * FLOOR_M
    elif height:
        rise = min(rise, height * 0.6)
        wall = height - rise
    else:
        wall = {"temple": 4.0, "church": 4.5, "gate": 5.0}.get(kind, FLOOR_M)

    lon, lat = g.centroid.x, g.centroid.y

    def rect(l, w):
        a = math.radians(deg)
        pts = [(c[0] + u * math.cos(a) - v * math.sin(a), c[1] + u * math.sin(a) + v * math.cos(a)) for u, v in _rect(l, w)]
        return _local(lon, lat, 0, pts)

    def outline(p):
        return [[list(q) for q in back(p).exterior.coords]]

    if kind == "dome":
        mid = poly.centroid
        import shapely.affinity
        segs = [(outline(poly), 0, wall)]
        for z0, z1, s in _profile(kind, 5):
            segs.append((outline(shapely.affinity.scale(poly, 1 - s, 1 - s, origin=mid)), wall + rise * z0, wall + rise * z1))
        return segs
    if kind in ("temple", "gate"):  # 牆身內縮、屋簷出挑、上面兩段坡、窄屋脊
        inset = min(1.5, width * 0.08)
        eave = min(0.6, rise * 0.25)
        body = [(rect(length - 2 * inset, width - 2 * inset), 0, wall)]
        slope = [(length, width, 0, eave), (length * 0.93, width * 0.66, eave, rise * 0.55), (length * 0.86, width * 0.3, rise * 0.55, rise * 0.9),
                 (length * 0.8, min(1.0, width * 0.12), rise * 0.9, rise * 1.05)]
        return body + [(rect(l, w), wall + a, wall + b) for l, w, a, b in slope]
    segs = [(outline(poly), 0, wall)]
    for z0, z1, s in _profile(kind, 4):
        if kind == "hipped":
            l, w = length - width * s, width * (1 - s)
        elif kind == "pyramidal":
            l, w = length * (1 - s), width * (1 - s)
        else:  # gabled、round、church：山牆在兩端，長度不變
            l, w = length, width * (1 - s)
        segs.append((rect(l, w), wall + rise * z0, wall + rise * z1))
    return segs


def _temple_court(back, poly, c, length: float, width: float, deg: float) -> list[tuple[list, float, float]] | None:
    """大型廟埕：四周廂房、中間正殿（位置取基地中央，示意）。外框不方正的看不出格局，回 None。"""
    import shapely
    import shapely.affinity

    if poly.area / (length * width) < RECT_RATIO or width < 25:
        return None
    wing = min(width * 0.18, 9)
    body = shapely.Polygon(poly.exterior).simplify(0.5)
    segs = []
    for a, b, z0, z1 in ((0, 1, 0, 4.5), (0.2, 0.8, 4.5, 5.8), (0.4, 0.6, 5.8, 7)):  # 廂房：往屋脊收兩段
        ring = body.buffer(-wing * a, join_style="mitre").difference(body.buffer(-wing * b, join_style="mitre"))
        if ring.geom_type == "Polygon" and not ring.is_empty:
            segs.append((_coords(back(ring)), z0, z1))
    l, w = (length - 2 * wing) * 0.62, (width - 2 * wing) * 0.7
    for fl, fw, z0, z1 in ((0.94, 0.9, 0, 6.5), (1, 1, 6.5, 7.2), (0.92, 0.62, 7.2, 9), (0.85, 0.28, 9, 10.8)):
        hall = shapely.affinity.rotate(shapely.box(c[0] - l * fl / 2, c[1] - w * fw / 2, c[0] + l * fl / 2, c[1] + w * fw / 2), deg, origin=c)
        segs.append((_coords(back(hall)), z0, z1))
    return segs


def _lighthouse(g, width: float, height) -> list[tuple[list, float, float]]:
    """燈塔：八角塔身往上收，外突的看臺與燈室。沒標高度時用 14 m。"""
    h, w = float(height or 14), max(width, 3.0)
    c = g.centroid
    tiers = [(0, 0.42, 1), (0.42, 0.8, 0.8), (0.8, 0.84, 1.05), (0.84, 0.95, 0.5), (0.95, 1, 0.25)]
    return [(_local(c.x, c.y, 0, _octagon(w * k)), h * a, h * b) for a, b, k in tiers]
