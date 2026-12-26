"""全國建管系統開放介接（各縣市 /opendata/docs/a1.html 有說明）：查地標門牌的使用執照，整理成 curated/landmark_permits.csv。

只查第 1、2 級有名稱的建物（每棟最多 3 個門牌），一個縣市一條連線、每次間隔 0.4 秒。原始回應存 data/raw/permits/landmark_api/
（可中斷再續跑），不存起造人等個人資料。同一門牌的新建、改建使照樓層都一樣才採用：
和實價登錄相符 117／121（2026-12-25）；有好幾種樓層的，取最新、面積最大或最高都只對 4–7 成，不採用。
地標多是院區、園區，執照可能是別棟的，所以只用來補沒有樓層的建物，並排除看起來是別棟的（usable）。

一般門牌（--doors 縣市）：只查沒有樓層的門牌，存 data/raw/permits/door_api/，整理成 curated/door_permits.csv。
抽樣有實價的門牌：基隆查到的 186 個有 164 個相符（2026-12-26），宜蘭、南投 83 個有 75 個相符（2026-12-25）。

用法：uv run python -m sitefloor.permit_api [--build-only]
      uv run python -m sitefloor.permit_api --doors 基隆市 [--weak] [--lane] [--build-only]
      --weak：連樓層只靠不可靠推估（WEAK）的門牌也查
      --lane：連樓層靠同巷鄰近門牌推估（LANE）的也查
"""

import csv
import json
import math
import re
import sys
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

RAW = Path("data/raw/permits/landmark_api")
OUT = Path("curated/landmark_permits.csv")
DOOR_RAW = Path("data/raw/permits/door_api")
DOOR_OUT = Path("curated/door_permits.csv")
# 不可靠的推估：基隆隨機抽查，附近實價（信心低）和使照相符 4／18、同路 0／2；其他推估 67／86，不值得查（2026-12-25）
WEAK = ("推估：附近", "推估：同路")
LANE = "推估：同巷"  # 同一次抽查和使照相符 31／47
# 一張使照常涵蓋整個社區，樓層寫最高的那棟：最高層不到最大層一半的，多數門牌沒有那麼高，一般門牌不採用。
# 基隆對實價：有一張 108 棟寫 4 層、第 4 層只占 3%，抽到的 38 個門牌實價都是 3 層（2026-12-26）
MIN_TOP_SHARE = 0.5
MAX_ERRORS = 25  # 連續失敗這麼多次就停（對方停機或擋連線），之後可接續
HOSTS = {
    "臺中市": "mcgbm.taichung.gov.tw", "桃園市": "building.tycg.gov.tw", "基隆市": "master.klcg.gov.tw",
    "宜蘭縣": "building.e-land.gov.tw", "南投縣": "build.nantou.gov.tw", "花蓮縣": "build.hl.gov.tw",
    "新竹市": "build.hccg.gov.tw", "新竹縣": "build.hsinchu.gov.tw",
}
NO_TOWN = {"新竹市"}  # 門牌的行政區只寫到市
KEEP = ("執照類別", "核發執照字號", "建造類別", "建築面積", "總樓地板面積", "建築物高度", "構造別", "地上層數", "地下層數",
        "棟數", "竣工日期", "發照日期", "建築物用途", "樓層概要", "門牌")
FIELDS = ("county", "town", "base", "floors_above", "floors_below", "structure", "year", "permit_no", "usage", "bldg_area")
_DOOR = re.compile(r"(.+?)(\d+(?:之\d+)?)號$")


def _num(s) -> float:
    m = re.search(r"\d+(?:\.\d+)?", str(s or "").replace(",", ""))
    return float(m[0]) if m else 0.0


def permit_year(x: dict) -> int | None:
    """竣工年，沒有就用發照年；竣工日期偶爾打錯（民國 1、2 年），不合理的不採用。"""
    from sitefloor.permits import _roc_year

    return _roc_year(x.get("竣工日期")) or _roc_year(x.get("發照日期"))


def query(county: str, town: str, base: str) -> list[dict]:
    m = _DOOR.match(base)
    if not m:
        return []
    p = {"d": "OPENDATA", "c": "BUILDLIC", "Start": "1", "執照類別": "使用執照",
         "門牌.行政區": county if county in NO_TOWN else town, "門牌.路街段巷弄": m[1], "門牌.號": m[2]}
    url = f"https://{HOSTS[county]}/opendata/OpenDataSearchUrl.do?{urllib.parse.urlencode(p)}"
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=40) as r:
        text = r.read().decode("utf-8", "replace")
    data = json.JSONDecoder().raw_decode(text.strip())[0].get("data") or []
    return [{k: x.get(k) for k in KEEP} for x in data]


def pick(base: str, permits: list[dict]) -> dict | None:
    """這個門牌的使照（查詢是部分比對，要再核對門牌）；新建、改建的樓層都一樣才回最新的一張。"""
    def door(g):
        return re.sub(r"\s", "", f"{g.get('路街段巷弄') or ''}{(g.get('號') or '').strip().rstrip('號')}號")

    hit = [x for x in permits if x.get("建造類別") in ("新建", "改建") and _num(x.get("地上層數")) >= 1
           and any(door(g) == base for g in x.get("門牌") or [])]
    if len({_num(x["地上層數"]) for x in hit}) != 1:
        return None
    return max(hit, key=lambda x: permit_year(x) or 0)


def top_share(x: dict) -> float | None:
    """最高層面積 ÷ 地上最大一層的面積（逐層面積常分棟列，同一層的加總）；沒有逐層面積回 None。"""
    area: dict[int, float] = defaultdict(float)
    for f in x.get("樓層概要") or []:
        if m := re.search(r"地上0*(\d+)層", f.get("樓層別") or ""):
            area[int(m[1])] += _num(f.get("樓層面積"))
    top = area.get(int(_num(x.get("地上層數"))))
    return top / max(area.values()) if top is not None and max(area.values()) > 0 else None


def usable(floors: int, bldg_area: float, name: str | None, levels, outline: float | None) -> bool:
    """使照是不是這棟的：1 層的多半是附屬建物；和 OSM 樓層差兩層以上分不出誰對；建築面積是外框範圍 3 倍以上是整個園區；
    派出所、消防分隊、車站超過 10 層的，是同址的大樓；加油站超過 3 層的也是。"""
    if floors <= 1 or (levels is not None and abs(levels - floors) >= 2):
        return False
    if outline and bldg_area >= 3 * outline:
        return False
    if floors > 3 and "加油站" in (name or ""):
        return False
    return not (floors > 10 and re.search(r"派出所|分隊|站$", name or ""))


def outlines() -> dict[tuple[str, str, str], tuple]:
    """門牌 → 所在 OSM 建物的（名稱, 樓層標註, 外框範圍 m², 是不是有名稱的地標, 建物編號）。"""
    from sitefloor.db import connect

    con = connect()
    rows = con.execute("""
        SELECT o.county, o.town, o.base, b.name, b.levels,
               (b.maxlon - b.minlon) * 111320 * cos(radians(b.minlat)) * (b.maxlat - b.minlat) * 110574,
               coalesce(t.tier <= 2 AND t.name IS NOT NULL, false) OR contains(coalesce(b.name, ''), '加油站'), b.uid
        FROM door_osm o JOIN osm_buildings b ON b.uid = o.osm_uid LEFT JOIN building_tiers t ON t.uid = b.uid""").fetchall()
    con.close()
    return {tuple(r[:3]): tuple(r[3:]) for r in rows}


def fetch(county: str, doors: list[tuple[str, str]], raw: Path = RAW) -> str:
    path = raw / f"{county}.jsonl"
    done = {tuple(json.loads(line)["key"]) for line in path.open()} if path.exists() else set()
    n = err = streak = 0
    with path.open("a") as f:
        for town, base in doors:
            if (town, base) in done:
                continue
            try:
                data = query(county, town, base)
            except (OSError, ValueError):
                err += 1
                streak += 1
                if streak > MAX_ERRORS:
                    break
                time.sleep(3)
                continue
            f.write(json.dumps({"key": [town, base], "data": data}, ensure_ascii=False) + "\n")
            f.flush()
            n += 1
            streak = 0
            time.sleep(0.4)
    left = len(set(doors) - done) - n
    return f"  {county}：新查 {n:,}、失敗 {err:,}、還沒查 {left:,}"


def needs_permit(floors, source, confidence, *, weak: bool, lane: bool = False) -> bool:
    """要不要查使照：完全沒有樓層的；weak 時加上只有不可靠推估的；lane 時加上靠同巷門牌推估的。"""
    if floors is None or math.isnan(floors):
        return True
    source = str(source)
    return (lane and source.startswith(LANE)) or (weak and confidence == "低" and source.startswith(WEAK))


def missing_doors(county: str, *, weak: bool = False, lane: bool = False) -> list[tuple[str, str]]:
    """查地址查不到樓層的門牌（要有路名；只寫「6號」的查不到）；weak、lane：見 needs_permit。"""
    from sitefloor.db import connect
    from sitefloor.lookup import lookup_many

    con = connect()
    rows = con.execute("""
        SELECT DISTINCT a.town, a.base FROM addresses a
        WHERE a.county = ? AND a.town IS NOT NULL AND regexp_matches(a.base, '[^0-9]\\d+(之\\d+)?號$')
          AND NOT contains(a.base, ';')  -- 「80;82號」對方系統查不了
          AND NOT EXISTS (SELECT 1 FROM door_trade t WHERE t.county = a.county AND t.town = a.town AND t.base = a.base)
        ORDER BY 1, 2""", [county]).fetchall()
    out = []
    for i in range(0, len(rows), 5000):
        part = rows[i:i + 5000]
        r = lookup_many(con, [f"{county}{t}{b}" for t, b in part])
        out += [d for d, *x in zip(part, r.floors_above, r.source, r.confidence, strict=True)
                if needs_permit(*x, weak=weak, lane=lane)]
    con.close()
    return out


def targets() -> dict[str, list[tuple[str, str]]]:
    from sitefloor.db import connect

    con = connect()
    rows = con.execute("""
        SELECT t.county, o.town, o.base FROM building_tiers t JOIN door_osm o ON o.osm_uid = t.uid
        WHERE t.tier <= 2 AND t.name IS NOT NULL AND (t.floors IS NULL OR coalesce(t.cat, '') NOT IN ('學校', '住宅'))
        QUALIFY row_number() OVER (PARTITION BY t.uid ORDER BY o.base) <= 3""").fetchall()
    con.close()
    return {c: sorted({(t, b) for k, t, b in rows if k == c}) for c in HOSTS}


def table_row(county: str, town: str, base: str, x: dict) -> tuple:
    from sitefloor.permits import usage_text, use_groups

    return (county, town, base, int(_num(x["地上層數"])), int(_num(x["地下層數"])), x["構造別"] or "", permit_year(x) or "",
            x["核發執照字號"], usage_text(use_groups(x["建築物用途"])) or "", _num(x["建築面積"]) or "")


def write_table(out: Path, rows: list[tuple]) -> int:
    with out.open("w", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(FIELDS)
        w.writerows(sorted(rows, key=lambda r: tuple(map(str, r))))
    return len(rows)


def build(raw: Path = RAW, out: Path = OUT, *, landmarks: bool = True) -> int:
    """原始回應 → 精簡表。地標另外排除看起來是別棟的（usable）；landmarks=False（一般門牌）時，
    只有剛好位在地標裡的門牌要排除，其他的抽樣驗證過，不用；1 層的可能是附屬建物，可核對的實價太少，也不採用；
    最高層面積太小的（MIN_TOP_SHARE）也不採用。"""
    rows, where = [], outlines()
    named: dict[str, set[int]] = defaultdict(set)  # 有名稱的建物 → 棟內門牌查到的樓層
    for path in sorted(raw.glob("*.jsonl")):
        for line in path.open():
            r = json.loads(line)
            x, key = pick(r["key"][1], r["data"]), (path.stem, *r["key"])
            *about, landmark, uid = where.get(key, (None, None, None, False, None))
            floors = int(_num(x["地上層數"])) if x else 0
            if not landmarks and x and (share := top_share(x)) is not None and share < MIN_TOP_SHARE:
                continue
            if floors > 1 and (not (landmarks or landmark) or usable(floors, _num(x["建築面積"]), *about)):
                rows.append((uid if about[0] else None, table_row(*key, x)))
                if about[0]:
                    named[uid].add(floors)
    if not landmarks:  # 有名稱的建物裡查到不同樓層：分不出哪張是這棟
        rows = [r for r in rows if len(named.get(r[0], ())) <= 1]
    return write_table(out, [r for _, r in rows])


def main() -> None:
    if "--doors" in sys.argv:
        county = next(iter(sys.argv[sys.argv.index("--doors") + 1:]), "")
        if county not in HOSTS:
            sys.exit(f"--doors 後面要寫縣市，可用：{'、'.join(HOSTS)}")
        if "--build-only" not in sys.argv:
            DOOR_RAW.mkdir(parents=True, exist_ok=True)
            doors = missing_doors(county, weak="--weak" in sys.argv, lane="--lane" in sys.argv)
            print(f"  {county}：要查的門牌 {len(doors):,}", flush=True)
            print(fetch(county, doors, DOOR_RAW), flush=True)
        print(f"  {DOOR_OUT}：{build(DOOR_RAW, DOOR_OUT, landmarks=False):,} 個門牌")
        return
    if "--build-only" not in sys.argv:
        RAW.mkdir(parents=True, exist_ok=True)
        doors = targets()
        with ThreadPoolExecutor(len(HOSTS)) as ex:
            for msg in ex.map(lambda c: fetch(c, doors[c]), HOSTS):
                print(msg, flush=True)
    print(f"  {OUT}：{build():,} 個門牌")


if __name__ == "__main__":
    main()
