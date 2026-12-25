"""全國建管系統開放介接（各縣市 /opendata/docs/a1.html 有說明）：查地標門牌的使用執照，整理成 curated/landmark_permits.csv。

只查第 1、2 級有名稱的建物（每棟最多 3 個門牌），一個縣市一條連線、每次間隔 0.4 秒。原始回應存 data/raw/permits/landmark_api/
（可中斷再續跑），不存起造人等個人資料。同一門牌的新建、改建使照樓層都一樣才採用：
和實價登錄相符 117／121（2026-12-25）；有好幾種樓層的，取最新、面積最大或最高都只對 4–7 成，不採用。
地標多是院區、園區，執照可能是別棟的，所以只用來補沒有樓層的建物，並排除看起來是別棟的（usable）。

用法：uv run python -m sitefloor.permit_api [--build-only]
"""

import csv
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

RAW = Path("data/raw/permits/landmark_api")
OUT = Path("curated/landmark_permits.csv")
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


def usable(floors: int, bldg_area: float, name: str | None, levels, outline: float | None) -> bool:
    """使照是不是這棟的：1 層的多半是附屬建物；和 OSM 樓層差兩層以上分不出誰對；建築面積是外框範圍 3 倍以上是整個園區；
    派出所、消防分隊、車站超過 10 層的，是同址的大樓。"""
    if floors <= 1 or (levels is not None and abs(levels - floors) >= 2):
        return False
    if outline and bldg_area >= 3 * outline:
        return False
    return not (floors > 10 and re.search(r"派出所|分隊|站$", name or ""))


def outlines() -> dict[tuple[str, str, str], tuple]:
    """門牌 → 所在 OSM 建物的（名稱, 樓層標註, 外框範圍 m²）。"""
    from sitefloor.db import connect

    con = connect()
    rows = con.execute("""
        SELECT o.county, o.town, o.base, b.name, b.levels,
               (b.maxlon - b.minlon) * 111320 * cos(radians(b.minlat)) * (b.maxlat - b.minlat) * 110574
        FROM door_osm o JOIN osm_buildings b ON b.uid = o.osm_uid""").fetchall()
    con.close()
    return {tuple(r[:3]): tuple(r[3:]) for r in rows}


def fetch(county: str, doors: list[tuple[str, str]]) -> str:
    path = RAW / f"{county}.jsonl"
    done = {tuple(json.loads(line)["key"]) for line in path.open()} if path.exists() else set()
    n = err = 0
    with path.open("a") as f:
        for town, base in doors:
            if (town, base) in done:
                continue
            try:
                data = query(county, town, base)
            except (OSError, ValueError):
                err += 1
                if err > 25:
                    break
                time.sleep(3)
                continue
            f.write(json.dumps({"key": [town, base], "data": data}, ensure_ascii=False) + "\n")
            f.flush()
            n += 1
            time.sleep(0.4)
    return f"  {county}：新查 {n:,}、失敗 {err}"


def targets() -> dict[str, list[tuple[str, str]]]:
    from sitefloor.db import connect

    con = connect()
    rows = con.execute("""
        SELECT t.county, o.town, o.base FROM building_tiers t JOIN door_osm o ON o.osm_uid = t.uid
        WHERE t.tier <= 2 AND t.name IS NOT NULL AND (t.floors IS NULL OR coalesce(t.cat, '') NOT IN ('學校', '住宅'))
        QUALIFY row_number() OVER (PARTITION BY t.uid ORDER BY o.base) <= 3""").fetchall()
    con.close()
    return {c: sorted({(t, b) for k, t, b in rows if k == c}) for c in HOSTS}


def build() -> int:
    from sitefloor.permits import usage_text, use_groups

    out, where = [], outlines()
    for path in sorted(RAW.glob("*.jsonl")):
        for line in path.open():
            r = json.loads(line)
            x = pick(r["key"][1], r["data"])
            if x and usable(int(_num(x["地上層數"])), _num(x["建築面積"]), *where.get((path.stem, *r["key"]), (None, None, None))):
                out.append((path.stem, *r["key"], int(_num(x["地上層數"])), int(_num(x["地下層數"])), x["構造別"] or "",
                            permit_year(x) or "", x["核發執照字號"],
                            usage_text(use_groups(x["建築物用途"])) or "", _num(x["建築面積"]) or ""))
    with OUT.open("w", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(FIELDS)
        w.writerows(sorted(out, key=lambda r: tuple(map(str, r))))
    return len(out)


def main() -> None:
    if "--build-only" not in sys.argv:
        RAW.mkdir(parents=True, exist_ok=True)
        doors = targets()
        with ThreadPoolExecutor(len(HOSTS)) as ex:
            for msg in ex.map(lambda c: fetch(c, doors[c]), HOSTS):
                print(msg, flush=True)
    print(f"  {OUT}：{build():,} 個門牌")


if __name__ == "__main__":
    main()
