"""一張使照蓋好幾棟時，分出門牌所在的外框是哪一棟、有幾層（osm.py 呼叫）。

使照的地上樓層只記整張執照最高的那棟，同照較矮的棟會被當成一樣高。臺北的使照有逐棟逐層面積
（permit_area.floor_areas），有兩個線索互相印證才把 OSM 外框對到其中一棟，否則維持原樣，由稽核列出來查：
1. 外框名稱寫了棟別（「B棟」），而且 OSM 樓層或外框面積和那一棟相近
2. OSM 標註的樓層剛好是其中一種棟高，或差一層而且面積相近
只有外框面積相近的不採用：和實價總樓層比，相符的不到一半（2026-12-25，7／17），只在稽核說明裡當線索。
"""

import math
import re

_SEG = re.compile(r"(?:(?P<name>.+?) )?(?P<lo>\d+)(?:–(?P<hi>\d+))?F (?:每層 )?(?P<area>[\d,]+) m²")
_SKIP = re.compile(r"屋突|夾層|騎樓|閣樓|突出物")
_NAME = re.compile(r"([A-Z]\d*|[甲乙丙丁戊己庚辛])\s*[棟館]")
NEAR = (0.8, 1.25)  # 外框面積 ÷ 棟面積在這個範圍內＝相近
BIG = 3.0  # 使照建築面積是外框的幾倍以上：外框只是其中一小塊

# 全國建管系統的使照只給門牌完全相同的用：借給之號（16之2號 → 16號）和實價相符只有 61%（基隆 113 個，2026-12-25）
API_SOURCE = "全國建管系統使用執照"

# 臺北的使照逐一列出門牌，沒列到的之號多半是別棟：和主號在同一個外框的才借（和實價相符 31／40，不同外框只有 7／97，2026-12-25）。
# 其他縣市的使照常只寫主號，不能這樣限制
SAME_OUTLINE_COUNTY = "臺北市"
# 新北：離主號太遠、又不在同一個外框的不借（真的會用到借來樓層的門牌，和實價相符 11／55，其餘 48／72；門檻 30–80 公尺結果差不多，2026-12-25）。
# 新竹市可比的只有 2 個、臺南遠的仍有 8／13 相符，不限制
FAR_COUNTY, FAR_M = "新北市", 40


def may_borrow(p: str, door: str) -> str:
    """SQL 條件：門牌 door 能不能用使照 p；門牌自己的使照一律可用。
    permits.lend：只借給這些之號，NULL＝不限；permits.no_lend：不借給這些之號（沒有座標、量不出距離的照借）。"""
    return (f"({p}.base = {door} OR ({p}.lend IS NULL OR list_contains({p}.lend, {door})) "
            f"AND NOT coalesce(list_contains({p}.no_lend, {door}), false))")


def mark_lend(con) -> tuple[int, int]:
    """填 permits.lend、no_lend（要先有 door_osm）；回傳（臺北可借用的、新北太遠不借的）之號門牌數。
    同一個外框：門牌點落在同一個建物圖或 OSM 外框內，或座標相同。"""
    con.execute("UPDATE permits SET lend = CASE WHEN source = ? OR county = ? THEN []::VARCHAR[] END, no_lend = NULL",
                [API_SOURCE, SAME_OUTLINE_COUNTY])
    con.execute("""
        WITH a AS (
            SELECT d.county, d.town, d.base, min(d.bldg_uid) FILTER (WHERE d.match = 'within') AS bldg,
                   avg(d.lon) AS lon, avg(d.lat) AS lat, min(o.osm_uid) AS osm
            FROM addresses d LEFT JOIN door_osm o USING (county, town, base)
            WHERE d.county IN ($tp, $far) GROUP BY ALL),
        pair AS (
            SELECT m.county, m.town, m.base, s.base AS sub,
                   coalesce(s.bldg = m.bldg, false) OR coalesce(s.osm = m.osm, false)
                   OR coalesce(abs(s.lon - m.lon) < 1e-5 AND abs(s.lat - m.lat) < 1e-5, false) AS same,
                   111320 * sqrt(power(s.lat - m.lat, 2) + power((s.lon - m.lon) * cos(radians(m.lat)), 2)) AS d
            FROM a s JOIN a m ON m.county = s.county AND m.town = s.town AND m.base = regexp_replace(s.base, '之\\d+號$', '號')
            WHERE m.base <> s.base),
        ok AS (
            SELECT county, town, base, list(sub ORDER BY sub) FILTER (WHERE same) AS yes,
                   list(sub ORDER BY sub) FILTER (WHERE NOT same AND d > $m) AS far
            FROM pair GROUP BY ALL)
        UPDATE permits p SET lend = CASE WHEN p.county = $tp THEN coalesce(ok.yes, []) END,
                             no_lend = CASE WHEN p.county = $far THEN ok.far END
        FROM ok
        WHERE p.county = ok.county AND p.town = ok.town AND p.base = ok.base AND p.source IS DISTINCT FROM $api""",
                {"tp": SAME_OUTLINE_COUNTY, "far": FAR_COUNTY, "m": FAR_M, "api": API_SOURCE})
    return con.execute("SELECT coalesce(sum(len(lend)), 0), coalesce(sum(len(no_lend)), 0) FROM permits").fetchall()[0]


def outvoted(trade, permit, levels) -> bool:
    """使照和 OSM 標註互相一致（差一層內）、實價卻和兩者都差 2 層以上：採使照。
    實價總樓層會錯在：連棟社區申報整個社區最高的樓層、門牌改建前的舊屋、之號退回主號的別棟。"""
    if any(x is None or math.isnan(x) for x in (trade, permit, levels)):
        return False
    return abs(permit - levels) <= 1 and abs(trade - permit) >= 2 and abs(trade - levels) >= 2


MINOR_FLOORS = 2
MINOR_GAP = 4


CAMPUS_SHARE = 8  # 校園：使照建築面積是外框的幾倍以上，使照講的是整個校園（或別棟校舍）
_SMALL_NAME = re.compile(r"(警衛|守衛|傳達|收發|警衛亭)室?$|\d號出口$")


def campus(name, building, area, bldg_area) -> bool:
    """學校的使照套到校園裡的小外框，或任何使照套到警衛室、車站出口：不採用使照樓層。
    住宅不適用：社區一張使照好幾棟通常一樣高，和實價八成相符；學校只有四分之一和 OSM 相符（2026-12-25）。"""
    if isinstance(name, str) and _SMALL_NAME.search(name):
        return True
    return building == "school" and bool(area and bldg_area) and bldg_area >= CAMPUS_SHARE * area


def minor(permit, levels, building=None) -> bool:
    """使照只有 1–2 層、OSM 標註卻高 4 層以上：使照多半是大樓後來的小增建，不能當整棟的樓層
    （有實價可對照的 9 棟裡 8 棟是 OSM 對，2026-12-25）。校舍的 1 層使照多半是風雨走廊、球場頂蓋，差 2 層就算。"""
    if any(x is None or math.isnan(x) for x in (permit, levels)):
        return False
    if building == "school" and permit == 1 and levels >= 3:
        return True
    return permit <= MINOR_FLOORS and levels - permit >= MINOR_GAP


def borrowed(permit, levels, *, own: bool) -> bool:
    """之號門牌沒有自己的使照、借主號的，樓層又和所在 OSM 建物差兩層以上：多半是同一地址的別棟，改用 OSM
    （有實價可對照的 17 棟裡 OSM 對 11 棟、借來的使照對 2 棟，2026-12-25）。own：同棟有門牌自己的使照。"""
    if own or any(x is None or math.isnan(x) for x in (permit, levels)):
        return False
    return abs(permit - levels) >= 2


def heights(floor_areas) -> dict[str, tuple[int, float]]:
    """逐層面積文字 → {棟別: (地上樓層, 最大一層的面積)}；「共用」不算一棟。"""
    out: dict[str, tuple[int, float]] = {}
    if not isinstance(floor_areas, str):
        return out
    for seg in floor_areas.split("；"):
        m = _SEG.match(seg)
        if not m or _SKIP.search(seg) or (m["name"] or "") == "共用":
            continue
        top, area = out.get(m["name"] or "", (0, 0.0))
        out[m["name"] or ""] = (max(top, int(m["hi"] or m["lo"])), max(area, float(m["area"].replace(",", ""))))
    return out


def match(blds: dict[str, tuple[int, float]], name, levels, area: float) -> int | None:
    """外框對到的棟有幾層；各棟一樣高或分不出來時回 None。"""
    tops = {t for t, _ in blds.values()}
    if len(tops) < 2:
        return None
    levels = None if levels is None or math.isnan(levels) else int(levels)
    if isinstance(name, str) and (m := _NAME.search(name)):
        hit = blds.get(f"{m[1]}棟") or blds.get(m[1])
        if hit and (_near(area, hit[1]) if levels is None else abs(hit[0] - levels) <= 1):
            return hit[0]
    if levels in tops:
        return levels
    if levels is not None:  # OSM 差一層、面積也相近的那棟
        near = {t for t, a in blds.values() if abs(t - levels) <= 1 and _near(area, a)}
        if len(near) == 1:
            return near.pop()
    return None


def _near(area: float, bld: float) -> bool:
    return bool(bld) and NEAR[0] <= area / bld <= NEAR[1]


def guess(blds: dict[str, tuple[int, float]], area: float) -> list[int]:
    """面積相近的棟有幾層（只當稽核的線索）。"""
    return sorted({t for t, a in blds.values() if _near(area, a)}, reverse=True)


def _rows(con) -> list[tuple]:
    return con.execute("""
        SELECT p.county, p.town, p.base, p.permit_no, p.floors_above, p.bldg_area, a.floor_areas, o.osm_uid
        FROM permits p JOIN door_osm o USING (county, town, base)
        LEFT JOIN permit_area a ON a.county = p.county AND a.permit_no = p.permit_no
        WHERE NOT p.small AND p.floors_above >= 3""").fetchall()


def _ready(con) -> bool:
    have = {t for (t,) in con.execute("SELECT table_name FROM information_schema.tables").fetchall()}
    return {"permits", "permit_area", "door_osm"} <= have


def apply(con, info: dict[str, tuple]) -> int:
    """把分得出來的門牌改成所在那棟的樓層，並拿掉整張執照的逐層用途。info：{osm_uid: (名稱, OSM 樓層, 外框 m²)}。
    permit_area 由後面的 areas 步驟產生，第一次建庫還沒有時略過（下次更新才套用）。"""
    if not _ready(con):
        return 0
    fix = []
    for county, town, base, _, floors, _, fa, uid in _rows(con):
        if uid not in info:
            continue
        f = match(heights(fa), *info[uid])
        if f is not None and f < floors:
            fix.append((f, county, town, base))
    if fix:
        con.executemany("UPDATE permits SET floors_above = ?, usage_floors = NULL WHERE county = ? AND town = ? AND base = ?",
                        fix)
    return len(fix)


def ambiguous(con, info: dict[str, tuple]) -> dict[str, str]:
    """分不出是哪一棟的外框 {osm_uid: 說明}：各棟高度不同，或使照建築面積遠大於外框。"""
    if not _ready(con):
        return {}
    out: dict[str, str] = {}
    for _, _, _, no, floors, bldg_area, fa, uid in _rows(con):
        if uid not in info:
            continue
        name, levels, area = info[uid]
        blds = heights(fa)
        if match(blds, name, levels, area) is not None:
            continue
        tops = sorted({t for t, _ in blds.values()}, reverse=True)
        if len(tops) >= 2:
            near = guess(blds, area)
            if near == [floors]:  # 面積相近的棟就是採用的樓層
                continue
            hint = "、".join(map(str, near))
            out[uid] = (f"使照 {no} 各棟 {'／'.join(map(str, tops))} 層，採 {floors} 層"
                        + (f"；面積相近的棟是 {hint} 層" if hint else ""))
        elif len(tops) == 0 and bldg_area and area and bldg_area >= BIG * area:
            out[uid] = f"使照 {no} 建築面積是外框的 {bldg_area / area:.0f} 倍，採 {floors} 層"
        elif len(blds) == 1 and bldg_area and area and bldg_area >= BIG * area:
            out[uid] = f"使照 {no} 只有一棟，建築面積是外框的 {bldg_area / area:.0f} 倍，採 {floors} 層"
    return out
