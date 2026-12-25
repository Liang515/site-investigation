"""校正「同一個門牌、座標卻相距很遠」的門牌點（addresses 表）。

政府門牌檔偶爾把同一門牌的某幾個樓層標到幾公里外；後面的步驟（查地址的位置、災害潛勢、對應建物、地圖方柱）
每個門牌只用一個點，取平均會落在兩地中間，災害潛勢就查錯地方。相距超過 FAR_M 的才處理：
- 有路名：選離同一條路鄰近門牌最近的那個座標，太遠的列改用它。抽查 454 個有鄰近門牌可對照的（2026-12-25）：
  平均座標只有 112 個在正確位置附近，取最多樓層的座標 286 個，取沒寫樓層那一列 291／410。
  另用門牌自己的實價樓層檢驗：148 個裡，選中的位置周邊較相符 103 個、落選的較相符 18 個。
- 鄰近門牌不夠判斷時，取最多樓層的座標，平手取沒寫樓層的那一列。
- 只有「6號」、沒有路名的：是好幾個聚落的同號門牌，分不出是哪個，座標清空（查詢時改顯示概略位置）。

可重複執行；門牌點重建（sitefloor.build）後要跑：uv run python -m sitefloor.door_coords
"""

import math
from collections import Counter, defaultdict
from statistics import median

import pandas as pd

from sitefloor.db import connect
from sitefloor.suggest import split_base

FAR_M = 200
NEAR_NUM = 20  # 鄰近門牌：同一條路（含巷弄）、號碼差在這個數以內
MIN_NEIGHBORS = 3
MAX_NEIGHBORS = 8
NEIGHBOR_M = 300  # 離鄰近門牌（中位數）超過這個距離：每個座標都不可信，不用鄰近門牌判斷

Point = tuple[float, float]

_SPREAD = """SELECT county, town, base FROM addresses WHERE lon IS NOT NULL AND town IS NOT NULL GROUP BY ALL
             HAVING greatest((max(lon) - min(lon)) * 101000, (max(lat) - min(lat)) * 110600) > ?"""


def dist_m(a: Point, b: Point) -> float:
    k = 111320 * math.cos(math.radians((a[1] + b[1]) / 2))
    return math.hypot((a[0] - b[0]) * k, (a[1] - b[1]) * 110600)


def choose(points: list[tuple[int | None, float, float]], neighbors: list[Point]) -> Point:
    """points：同一門牌各列的（樓層, 經度, 緯度）；neighbors：同一條路鄰近門牌的座標。回傳可信的那個座標。"""
    count = Counter((x, y) for _, x, y in points)
    if len(neighbors) >= MIN_NEIGHBORS:
        far = {p: median(dist_m(p, q) for q in neighbors) for p in count}
        best = min(far, key=lambda p: (far[p], p))
        if far[best] <= NEIGHBOR_M:
            return best
    ground = {(x, y) for f, x, y in points if f is None}
    return max(count, key=lambda p: (count[p], p in ground, p))


def _neighbors(con, keys: list[tuple]) -> dict[tuple, list[Point]]:
    """每個門牌的鄰近門牌座標（只用座標集中的門牌），號碼近的優先。"""
    want: dict[tuple, list[tuple]] = defaultdict(list)
    for county, town, base in keys:
        if p := split_base(base):
            want[county, town, p[0] + p[1]].append((p[2], base))
    roads = pd.DataFrame(list(want), columns=["county", "town", "road"])
    if roads.empty:
        return {}
    con.register("dc_roads", roads)
    try:
        rows = con.execute("""
            SELECT a.county, a.town, r.road, a.base, any_value(a.lon), any_value(a.lat)
            FROM addresses a JOIN dc_roads r ON r.county = a.county AND r.town = a.town AND starts_with(a.base, r.road)
            WHERE a.lon IS NOT NULL AND (a.county, a.town, a.base) NOT IN (SELECT (county, town, base) FROM dc_far)
            GROUP BY 1, 2, 3, 4 ORDER BY 1, 2, 3, 4""").fetchall()
    finally:
        con.unregister("dc_roads")
    on_road: dict[tuple, list[tuple]] = defaultdict(list)
    for county, town, road, base, lon, lat in rows:
        p = split_base(base)
        if p and p[0] + p[1] == road:
            on_road[county, town, road].append((p[2], lon, lat))
    out = {}
    for (county, town, road), doors in want.items():
        for num, base in doors:
            near = sorted((abs(n - num), x, y) for n, x, y in on_road[county, town, road] if abs(n - num) <= NEAR_NUM)
            out[county, town, base] = [(x, y) for _, x, y in near[:MAX_NEIGHBORS]]
    return out


def fix(con) -> tuple[int, int]:
    """回傳（改用可信座標的門牌數, 清空座標的門牌數）。"""
    con.execute(f"CREATE OR REPLACE TEMP TABLE dc_far AS {_SPREAD}", [FAR_M])
    groups: dict[tuple, list[tuple]] = defaultdict(list)
    for county, town, base, *rest in con.execute("""
            SELECT a.county, a.town, a.base, a.floor, a.lon, a.lat, a.bldg_uid, a.match, a.dist_m
            FROM addresses a JOIN dc_far USING (county, town, base) WHERE a.lon IS NOT NULL ORDER BY ALL""").fetchall():
        groups[county, town, base].append(tuple(rest))
    near = _neighbors(con, list(groups))
    cleared = 0
    con.execute("BEGIN")
    try:
        for key, rows in groups.items():
            where = "county = ? AND town = ? AND base = ?"
            if not split_base(key[2]):
                con.execute(f"UPDATE addresses SET lon = NULL, lat = NULL, bldg_uid = NULL, match = NULL, dist_m = NULL WHERE {where}",
                            key)
                cleared += 1
                continue
            good = choose([r[:3] for r in rows], near.get(key, []))
            src = next(r for r in rows if r[1:3] == good)
            for lon, lat in {r[1:3] for r in rows if dist_m(r[1:3], good) > FAR_M / 2}:
                con.execute(f"""UPDATE addresses SET lon = ?, lat = ?, bldg_uid = ?, match = ?, dist_m = ?
                                WHERE {where} AND lon = ? AND lat = ?""", [*src[1:], *key, lon, lat])
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    finally:
        con.execute("DROP TABLE IF EXISTS dc_far")
    return len(groups) - cleared, cleared


def main() -> None:
    con = connect(write=True)
    moved, cleared = fix(con)
    con.close()
    print(f"  座標相距超過 {FAR_M} 公尺的門牌：改用可信座標 {moved:,}、沒有路名而清空 {cleared:,}")


if __name__ == "__main__":
    main()
