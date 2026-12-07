"""地圖立體繪製用的小工具（不碰資料庫、不用建庫套件，部署環境也能用）。"""

from collections import defaultdict

FLOOR_M = 3.2  # 立體高度：每層公尺數
TOWER_MARGIN = 2  # OSM 建物比臺北建照外框高出這麼多層以上，視為裙樓上的塔樓
TOWER_MAX_SHARE = 0.5  # 塔樓外框要小於建照外框的這個比例；差不多大的是同一棟、只是樓層不同
MINOR_PERMIT_FLOORS = 2  # 建照外框只有 1–2 層、OSM 同位置高很多：多半是舊大樓後來的增建小建照
CITY_COVERED_MAX = 0.3  # 市府外框被 OSM 建物蓋住超過此比例就改畫 OSM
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


def _inter_area(a, b) -> float:
    """兩個外框重疊面積；來源資料有自相交等無效外框時，先修正再算（否則整個範圍的地圖都畫不出來）。"""
    import shapely

    try:
        return shapely.intersection(a, b).area
    except shapely.errors.GEOSException:
        return shapely.intersection(shapely.make_valid(a), shapely.make_valid(b)).area


def resolve_overlaps(osm: list[tuple], city_rows: list[tuple], modeled: set[str], trusted: set[str],
                     tp_source: str, osm_only: set[str] = frozenset(),
                     confirmed: set[str] = frozenset()) -> tuple[list[tuple], set[int]]:
    """OSM 建物與市府外框重疊時決定畫哪個（地圖與 audit.py 共用）。
    osm：[(uid, floors, height, name, geom)]；city_rows：[(uid, floors, source, geom)]；
    modeled：有立體模型的 OSM uid；trusted：人工校正或有模型、一定要畫的 OSM uid；tp_source：臺北建照套繪圖的來源字首；
    osm_only：樓層只有 OSM 標註（棟內門牌沒有實價、使照）的 OSM uid；
    confirmed：棟內實價與使用執照樓層一致的 OSM uid（兩項獨立官方來源相符時優先於可能誤植樓層的建照外框）。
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
    known = [i for i, o in enumerate(osm) if o[1] is not None or o[0] in modeled]
    tree = shapely.STRtree([osm[i][4] for i in known]) if known else None
    for u, f, src, g in city_rows:
        if g is None or g.is_empty:
            continue
        if tree is not None and g.area:
            hit = [known[int(j)] for j in tree.query(g, predicate="intersects")]
            inter = {k: _inter_area(g, osm[k][4]) for k in hit}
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
    unknown = [i for i, o in enumerate(osm) if o[1] is None and o[0] not in modeled]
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
    city = _drop_nested(osm, city, drop_osm, modeled | trusted)
    return city, drop_osm


def _drop_nested(osm: list[tuple], city: list[tuple], drop_osm: set[int], keep: set[str]) -> list[tuple]:
    """同一棟畫了兩次（地圖上一大一小的內外圈）：小外框有 NESTED_SHARE 以上落在要畫的大外框裡就不畫，
    會直接加進 drop_osm、回傳拿掉後的市府外框。例外照畫：比大外框高出 TOWER_MARGIN 層以上的（裙樓上的塔樓）、
    大外框樓層未知而小的知道（樓層資訊只在小的上）、人工校正或有手工模型的（keep）。"""
    import shapely

    drawn = [("osm", i, o[0], o[1], o[4]) for i, o in enumerate(osm) if i not in drop_osm] + \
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
        if w > 0 and h > 0 and w * h >= NESTED_SHARE * area[a]:
            bigger[a].append(b)
    kept: set[int] = set()
    gone_city: set[int] = set()
    for k in sorted(range(len(drawn)), key=lambda k: (-area[k], k)):  # 大的先決定
        kind, i, uid, f, g = drawn[k]
        nested = uid not in keep and any(
            j in kept and not (f is not None and (drawn[j][3] is None or f > drawn[j][3] + TOWER_MARGIN))
            and _inter_area(g, geoms[j]) / area[k] >= NESTED_SHARE
            for j in bigger.get(k, ()))
        if not nested:
            kept.add(k)
        elif kind == "osm":
            drop_osm.add(i)
        else:
            gone_city.add(i)
    return [c for i, c in enumerate(city) if i not in gone_city]
