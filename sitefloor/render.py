"""地圖立體繪製用的小工具（不碰資料庫、不用建庫套件，部署環境也能用）。"""

from collections import defaultdict

FLOOR_M = 3.2  # 立體高度：每層公尺數
TOWER_MARGIN = 2  # OSM 建物比臺北建照外框高出這麼多層以上，視為裙樓上的塔樓
TOWER_MAX_SHARE = 0.5  # 塔樓外框要小於建照外框的這個比例；差不多大的是同一棟、只是樓層不同
MINOR_PERMIT_FLOORS = 2  # 建照外框只有 1–2 層、OSM 同位置高很多：多半是舊大樓後來的增建小建照
CITY_COVERED_MAX = 0.3  # 市府外框被 OSM 建物蓋住超過此比例就改畫 OSM
PODIUM_FLOORS = (2, 7)  # OSM 標註在這個範圍、實價或使照卻高很多的大外框：OSM 畫的是裙樓
PODIUM_GAP = 8  # 門牌的樓層比 OSM 標註高出這麼多層以上才算
PODIUM_AREA = 2000  # 外框要大於這個面積（m²）：高樓的標準層很少這麼大
PODIUM_AREA_INNER = 800  # 框裡另外有塔樓外框時，佐證較強，門檻放低
PODIUM_STOREY = 7  # 裙樓每層最多幾公尺（用來判斷 OSM 標的高度是裙樓還是塔樓的）
PODIUM_TOWER_SHARE = 0.4  # 沒有塔樓外框可用時，塔樓占裙樓面積的比例（近似）
PODIUM_TOWER_MAX = 2500  # 塔樓外框的面積上限（m²）
MODEL_OVERLAP = 0.05  # 建照外框和立體模型的外框重疊超過這個比例才算同一張建照
SAME_IOU = 1 / 3  # 兩個外框的重疊占聯集這個比例以上：不同圖資畫的同一棟，位置有偏移（相鄰的兩棟不會疊這麼多）
NESTED_SHARE = 0.8  # 小外框有這麼多落在已畫的大外框裡（又不是塔樓）：同一棟畫了兩次，不畫小的


def extrude_height(floors, height):
    """立體高度（公尺）。知道樓層就一律用 樓層×3.2m，讓不同來源的建物可以直接比高低
    （混用 OSM 實測高度會讓 31 層的 C棟 134 m、旁邊 30 層的臺北建照外框 96 m，看起來差很多）。
    OSM 標的 height 只用在不知道樓層的建物。"""
    if floors:
        return floors * FLOOR_M
    return height


def part_extent(levels, min_level, height, min_height, parent_floors=None):
    """OSM 分棟的 (底部, 頂部) 高度（公尺），規則和整棟一樣：知道樓層就用 樓層×3.2m。
    building:levels 是從地面算起的樓層數，building:min_level 是底下空著的樓層數（例：空橋）。"""
    top = extrude_height(levels, height) or extrude_height(parent_floors, None)
    if min_level:
        base = min_level * FLOOR_M
    else:
        base = min_height or 0
    return base, top


def podium_under_parts(height, parts) -> float | None:
    """外框標的高度剛好是某個分棟的底部：外框剩下的部分是裙樓，畫到這個高度就好（整棟樓層數是塔樓的）。
    parts：[(樓層, 底下空的樓層, 高度, 底部高度, …)]。"""
    return height if height and any(p[3] and abs(p[3] - height) <= 1 for p in parts) else None


def _inter_area(a, b) -> float:
    """兩個外框重疊面積；來源資料有自相交等無效外框時，先修正再算（否則整個範圍的地圖都畫不出來）。"""
    import shapely

    try:
        return shapely.intersection(a, b).area
    except shapely.errors.GEOSException:
        return shapely.intersection(shapely.make_valid(a), shapely.make_valid(b)).area


def podiums(osm: list[tuple], levels: dict[str, float], skip: set[str]) -> dict[int, tuple[int, bool]]:
    """OSM 只畫了裙樓、門牌樓層卻是塔樓的大外框 {索引: (裙樓樓層, 框裡有沒有塔樓外框)}（地圖與 audit.py 共用）。
    osm 同 resolve_overlaps；levels：OSM 標註的樓層；skip：人工校正、有立體模型或分棟的 uid（照原樣畫）。
    整塊拉到塔樓高度會變成比實際大好幾倍的量體，所以裙樓照 OSM 樓層畫：框裡有塔樓外框就由它畫塔樓，
    沒有的話用 inner_tower 內縮（位置與大小是近似）。OSM 標的高度也只有裙樓高時，外框就是裙樓本身，不加塔樓。"""
    import shapely

    cand = [i for i, (u, f, _, _, g) in enumerate(osm)
            if u not in skip and f is not None and (lv := levels.get(u)) is not None
            and PODIUM_FLOORS[0] <= lv <= PODIUM_FLOORS[1] and f - lv >= PODIUM_GAP
            and g is not None and _area_m2(g) >= PODIUM_AREA_INNER]
    if not cand:
        return {}
    tree = shapely.STRtree([o[4] for o in osm])
    out: dict[int, tuple[int, bool]] = {}
    for i in cand:
        u, _, h, _, g = osm[i]
        lv = int(levels[u])
        inner = bool(h and h <= lv * PODIUM_STOREY) or any(
            j != i and osm[j][1] is not None and osm[j][1] > lv + TOWER_MARGIN and osm[j][4].area
            and osm[j][4].area < TOWER_MAX_SHARE * g.area
            and _inter_area(osm[j][4], g) >= NESTED_SHARE * osm[j][4].area
            for j in map(int, tree.query(g, predicate="intersects")))
        if inner or _area_m2(g) >= PODIUM_AREA:
            out[i] = (lv, inner)
    return out


def part_parents(con) -> set[str]:
    """有 OSM 分棟（building:part）的建物：分棟各自有高度，不套裙樓規則。"""
    if not con.execute("SELECT count(*) FROM information_schema.tables WHERE table_name = 'osm_parts'").fetchone()[0]:
        return set()
    return {u for (u,) in con.execute("SELECT DISTINCT parent_uid FROM osm_parts").fetchall()}


def with_podium_floors(osm: list[tuple], podium: dict[int, tuple[int, bool]]) -> list[tuple]:
    """框裡另外有塔樓外框的裙樓改用裙樓樓層去比重疊，塔樓才不會被當成同一棟拿掉。"""
    return [(o[0], podium[i][0], *o[2:]) if i in podium and podium[i][1] else o for i, o in enumerate(osm)]


def _area_m2(g) -> float:
    import math

    return g.area * 111_320 * math.cos(math.radians(g.centroid.y)) * 110_574


def inner_tower(g):
    """外框往內收到 PODIUM_TOWER_SHARE 面積的塔樓外框（保留 L、U 形）。"""
    import math

    import shapely

    c = g.centroid
    k = [111_320 * math.cos(math.radians(c.y)), 110_574]
    m = shapely.transform(g, lambda a: (a - [c.x, c.y]) * k)
    goal = min(PODIUM_TOWER_SHARE * m.area, PODIUM_TOWER_MAX)
    lo, hi = 0.0, math.sqrt(m.area)
    for _ in range(20):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if m.buffer(-mid, join_style="mitre").area > goal else (lo, mid)
    return shapely.transform(m.buffer(-lo, join_style="mitre"), lambda a: a / k + [c.x, c.y])


def resolve_overlaps(osm: list[tuple], city_rows: list[tuple], modeled: set[str], trusted: set[str],
                     tp_source: str, osm_only: set[str] = frozenset(),
                     confirmed: set[str] = frozenset(), standing: set[str] = frozenset()) -> tuple[list[tuple], set[int]]:
    """OSM 建物與市府外框重疊時決定畫哪個（地圖與 audit.py 共用）。
    osm：[(uid, floors, height, name, geom)]；city_rows：[(uid, floors, source, geom)]；
    modeled：有立體模型的 OSM uid；trusted：人工校正或有模型、一定要畫的 OSM uid；tp_source：臺北建照套繪圖的來源字首；
    osm_only：樓層只有 OSM 標註（棟內門牌沒有實價、使照）的 OSM uid；
    confirmed：棟內實價與使用執照樓層一致的 OSM uid（兩項獨立官方來源相符時優先於可能誤植樓層的建照外框）。
    standing：立在別棟外框裡的獨立構造（煙囪等）：一定照畫，也不參與「哪個外框才對」的判斷。
    回傳 (要畫的市府外框 [(uid, floors, geom)], 不畫的 OSM 索引)。
    - 臺中建物圖（對實價 53%）不如 OSM（70%）→ 畫 OSM。
    - 臺北建照套繪圖（96%）比 OSM（64%）準 → 只有 OSM 最高樓層和建照一致（或框內有 confirmed 建物）、
      且框內沒有只靠 OSM 標註而差一兩層的外框時才改畫 OSM；不一致時保留建照外框，
      並拿掉大半落在框內的 OSM 建物（比建照高很多、外框又明顯較小的是裙樓上的塔樓，照畫）。"""
    import shapely

    city: list[tuple] = []
    drop_osm: set[int] = set()
    # 只有「知道樓層」的 OSM 建物能取代市府外框；樓層未知的（灰色）不能蓋掉有樓層的臺中／臺北外框。
    # 有立體模型的也算知道樓層
    known = [i for i, o in enumerate(osm) if (o[1] is not None or o[0] in modeled) and o[0] not in standing]
    tree = shapely.STRtree([osm[i][4] for i in known]) if known else None
    for u, f, src, g in city_rows:
        if g is None or g.is_empty:
            continue
        if tree is not None and g.area:
            hit = [known[int(j)] for j in tree.query(g, predicate="intersects")]
            inter = {k: _inter_area(g, osm[k][4]) for k in hit}
            # 和有立體模型的建物部分重疊、樓層又一樣：同一張建照的附屬範圍（入口大廳、連通道），模型已經畫了主體
            if f is not None and any(osm[k][0] in modeled and osm[k][1] == f and a / g.area >= MODEL_OVERLAP
                                     for k, a in inter.items()):
                continue
            if sum(inter.values()) / g.area >= CITY_COVERED_MAX:
                top = max((osm[k][1] for k in inter if osm[k][1] is not None), default=None)
                # OSM 把同一棟切成好幾塊、其中有塊只靠 OSM 標註而差一兩層：當成同一棟，不畫成一半高一半低。
                # 有棟內門牌實價或使照的塊是另一棟（例：一張建照包好幾棟的社區），照畫
                split = f is not None and any(
                    osm[k][0] in osm_only and osm[k][1] is not None and 0 < abs(osm[k][1] - f) <= TOWER_MARGIN
                    and osm[k][4].area and a / osm[k][4].area >= 0.5 for k, a in inter.items())
                # 框內大半落在建照裡的 OSM 建物，若實價與使用執照樓層一致，優先改畫 OSM（避開建照套繪圖錯填鄰棟樓層）
                has_confirmed = not split and any(
                    osm[k][0] in confirmed and osm[k][4].area and a / osm[k][4].area >= 0.5
                    for k, a in inter.items())
                if not str(src).startswith(tp_source) or (top == f and not split) \
                        or has_confirmed or any(osm[k][0] in trusted for k in inter):
                    continue  # 改畫 OSM
                if f is not None and f <= MINOR_PERMIT_FLOORS and top is not None and top > f + TOWER_MARGIN:
                    continue  # 增建小建照，改畫 OSM
                # 保留臺北建照外框；大半在框內的 OSM 建物不畫，避免兩個立體疊在一起。
                # 但比建照高出 TOWER_MARGIN 層以上、外框又明顯較小的照畫：那是裙樓上的塔樓；
                # 差一兩層、或外框差不多大的當成同一棟
                drop_osm |= {k for k, a in inter.items() if osm[k][4].area and a / osm[k][4].area >= 0.5
                             and not (osm[k][1] is not None and f is not None and osm[k][1] > f + TOWER_MARGIN
                                      and osm[k][4].area < TOWER_MAX_SHARE * g.area)}
        city.append((u, f, g))
    # 樓層未知的 OSM 建物若大半被要畫的市府外框蓋住，不畫（市府外框有樓層）。
    # 用所有重疊外框的面積合計：一個 OSM 大外框常蓋住好幾個建物圖小外框
    unknown = [i for i, o in enumerate(osm) if o[1] is None and o[0] not in modeled and o[0] not in standing]
    # 也不畫大半落在有樓層 OSM 建物裡的（OSM 重複畫的外框、大樓裡另外畫的小構造）
    shown = [k for k in known if k not in drop_osm]
    if unknown and shown:
        otree = shapely.STRtree([osm[k][4] for k in shown])
        for i in unknown:
            g = osm[i][4]
            if g.area and any(_inter_area(g, osm[shown[int(j)]][4]) / g.area >= 0.5
                              for j in otree.query(g, predicate="intersects")):
                drop_osm.add(i)
    if unknown and city:
        ctree = shapely.STRtree([c[2] for c in city])
        for i in unknown:
            g = osm[i][4]
            if g.area and sum(_inter_area(g, city[int(j)][2])
                              for j in ctree.query(g, predicate="intersects")) / g.area >= 0.5:
                drop_osm.add(i)
    city = _drop_nested(osm, city, drop_osm, modeled | trusted, standing)
    return city, drop_osm


def _same_iou(a, b) -> bool:
    inter = _inter_area(a, b)
    return inter > 0 and inter / (a.area + b.area - inter) >= SAME_IOU


def _drop_nested(osm: list[tuple], city: list[tuple], drop_osm: set[int], keep: set[str],
                 standing: set[str] = frozenset()) -> list[tuple]:
    """同一棟畫了兩次（地圖上一大一小的內外圈）：小外框有 NESTED_SHARE 以上落在要畫的大外框裡就不畫，
    會直接加進 drop_osm、回傳拿掉後的市府外框。例外照畫：比大外框高出 TOWER_MARGIN 層以上的（裙樓上的塔樓）、
    大外框樓層未知而小的知道（樓層資訊只在小的上）、人工校正或有手工模型的（keep）。
    位置偏移、只疊到一部分的同一棟（SAME_IOU）：樓層未知的不畫；樓層差一層內的只畫大的；差更多的分不出哪個對，照畫。"""
    import shapely

    drawn = [("osm", i, o[0], o[1], o[4]) for i, o in enumerate(osm) if i not in drop_osm and o[0] not in standing] + \
            [("city", i, c[0], c[1], c[2]) for i, c in enumerate(city)]
    drawn = [d for d in drawn if d[4] is not None and not d[4].is_empty and d[4].area]
    if len(drawn) < 2:
        return city
    geoms = [d[4] for d in drawn]
    area = [g.area for g in geoms]
    # 一次批次找出所有相交的「小 → 大」配對，比逐棟查快很多
    # 外接矩形的重疊面積一定不小於外框的重疊面積：矩形重疊就不到門檻的（多半是共用牆面的鄰棟）先排除，省下大半交集運算
    bx = shapely.bounds(geoms)
    bigger: dict[int, list[int]] = defaultdict(list)
    for a, b in shapely.STRtree(geoms).query(geoms, predicate="intersects").T.tolist():
        if a == b or (area[b], -b) <= (area[a], -a):
            continue
        w = min(bx[a][2], bx[b][2]) - max(bx[a][0], bx[b][0])
        h = min(bx[a][3], bx[b][3]) - max(bx[a][1], bx[b][1])
        if w > 0 and h > 0 and w * h >= area[a] / 2:  # SAME_IOU 成立時，重疊至少是小外框的一半
            bigger[a].append(b)
    gone: set[int] = set()  # 樓層未知、和知道樓層的外框是同一棟
    for a, bs in bigger.items():
        for b in bs:
            if (drawn[a][3] is None) != (drawn[b][3] is None) and _same_iou(geoms[a], geoms[b]):
                gone.add(a if drawn[a][3] is None else b)
    gone = {k for k in gone if drawn[k][2] not in keep}
    kept: set[int] = set()
    gone_city: set[int] = set()
    for k in sorted(range(len(drawn)), key=lambda k: (-area[k], k)):  # 大的先決定
        kind, i, uid, f, g = drawn[k]
        nested = k in gone or uid not in keep and any(
            j in kept and not (f is not None and (drawn[j][3] is None or f > drawn[j][3] + TOWER_MARGIN))
            and (_inter_area(g, geoms[j]) / area[k] >= NESTED_SHARE
                 or (f is not None and drawn[j][3] is not None and abs(f - drawn[j][3]) <= 1 and _same_iou(g, geoms[j])))
            for j in bigger.get(k, ()))
        if not nested:
            kept.add(k)
        elif kind == "osm":
            drop_osm.add(i)
        else:
            gone_city.add(i)
    return [c for i, c in enumerate(city) if i not in gone_city]
