"""使用執照開放資料 → DuckDB permits 表（一列＝一個門牌號在一張使照上）。

來源（data/raw/permits/，見 README）：
- 臺北市歷年使用執照摘要（data.gov.tw 128203，XML，民國 90 年起）：一張執照列出所有門牌；只取新建、改建
- 新北市建築執照存查（123639，CSV，民國 91 年起）：house_address
- 新竹市使用執照清冊（163823，CSV，101 年起）：門牌地址
- 臺南市公寓大廈管理委員會清冊（120168，CSV）：建築物地址、地上層數（附使照字號）
- 臺南市政府使用執照資料（121026，CSV，100 年起）：只有地號、沒有門牌，只用來依使照字號補清冊的總樓地板面積
- 全國建管系統開放介接（見 permit_api.py）：curated/landmark_permits.csv 八個縣市的地標門牌、
  curated/door_permits.csv 基隆、宜蘭、南投查不到樓層的一般門牌
新竹縣使照開放資料只有地號、沒有門牌，對不到地址，不收。

欄位：county, town, base, floors_above, floors_below, structure, year（竣工年；沒有就用使照發照年）, permit_no, source,
usage（核准用途，依建築技術規則使用類組歸類，臺北依樓地板面積由大到小）、usage_floors（臺北：各樓層用途摘要）、zoning（使用分區）、
bldg_area（建築面積 m²；臺北、新北）、small（osm.py 填：建築面積不到門牌所在 OSM 建物外框的 1/4、樓層又對不上，
這張使照講的是後來增建的附屬小建物，不套用）
同一門牌有多張使照時取最新一張。用途是領使照時核准的；後來變更使用（變使）不在這份資料裡。

用法：uv run python -m sitefloor.permits   （要先停掉 server）
"""

import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pandas as pd

from sitefloor.address import parse
from sitefloor.db import connect
from sitefloor.permit_split import API_SOURCE
from sitefloor.trades import norm_structure

RAW = Path("data/raw/permits")


def _roc_year(s) -> int | None:
    """民國日期（1091204、109/12/04、(094)…）→ 西元年。"""
    m = re.search(r"(\d{2,3})", str(s or ""))
    if not m:
        return None
    y = int(m[1])
    return y + 1911 if 30 <= y <= 130 else None


def _int(s) -> int | None:
    try:
        v = int(float(str(s).strip()))
    except ValueError:
        return None
    return v if v >= 0 else None


# 建築技術規則使用類組 → 顯示名稱
USE_GROUP = {
    "A1": "集會表演", "A2": "運輸場站", "B1": "娛樂場所", "B2": "零售商場", "B3": "餐飲", "B4": "旅館",
    "C1": "工廠（特殊）", "C2": "工廠倉庫", "D1": "健身休閒", "D2": "文教展覽", "D3": "補習班", "D4": "學校",
    "D5": "學校", "E": "宗教殯葬", "F1": "醫療照護", "F2": "社會福利", "F3": "托兒", "F4": "戒護",
    "G1": "金融保險", "G2": "辦公", "G3": "店鋪診所", "H1": "宿舍安養", "H2": "住宅", "I": "危險物品",
}
# 沒寫類組代碼時用關鍵字歸類（依序比對，先比對到的為準）；停車、梯間、機房等附屬空間不列
USE_WORDS = [
    ("住宅", "H2"), ("宿舍", "H1"), ("安養", "H1"), ("事務所", "G2"), ("辦公", "G2"), ("金融", "G1"),
    ("銀行", "G1"), ("餐", "B3"), ("旅館", "B4"), ("零售", "B2"), ("商場", "B2"), ("百貨", "B2"), ("市場", "B2"),
    ("店舖", "G3"), ("店鋪", "G3"), ("診所", "G3"), ("健身", "D1"), ("醫", "F1"), ("托嬰", "F3"), ("幼兒", "F3"),
    ("補習", "D3"), ("學校", "D4"), ("教室", "D4"), ("工廠", "C2"), ("廠房", "C2"), ("倉", "C2"),
    ("宗教", "E"), ("寺", "E"), ("廟", "E"), ("社會福利", "F2"), ("長照", "F2"), ("娛樂", "B1"),
    ("展覽", "D2"), ("圖書", "D2"), ("集會", "A1"), ("劇場", "A1"), ("車站", "A2"),
]
# 「B1~B3停車空間」「B2F」「B1:」的 B1、B2 是地下樓層，不是類組
_CODE = re.compile(r"(?<![A-Za-z])([ABCDFGH])\s*[-－]?\s*([1-5])(?![0-9FfLl樓層~～至:：])|[(（]\s*([EI])\s*[)）]")
_SPLIT = re.compile(r"[,，、;；/]")
_SPLIT_DOT = re.compile(r"[.。]")  # 新北常用「集合住宅.店鋪」分隔；但「一般零售業甲.乙組(G3)」的點不是分隔


def use_groups(text) -> list[str]:
    """用途文字 → 使用類組代碼（依出現順序、不重複）。例：「1F店舖,停車空間,2F~5F集合住宅」→ ["G3", "H2"]。
    一段裡有類組代碼就全取代碼（例：「(G3)及餐飲業)B3)」→ G3、B3），沒有代碼才用關鍵字。"""
    out: list[str] = []
    for part in _SPLIT.split(str(text or "")):
        codes = [a + b if a else c for a, b, c in _CODE.findall(part)]
        if not codes:
            codes = [next((c for w, c in USE_WORDS if w in x), None) for x in _SPLIT_DOT.split(part)]
        out += [c for c in codes if c in USE_GROUP and c not in out]
    return list(dict.fromkeys(out))


def usage_text(codes: list[str]) -> str | None:
    names = list(dict.fromkeys(USE_GROUP[c] for c in codes))  # D4、D5 都是學校
    return "、".join(names) or None


_TP_FLOOR = re.compile(r"(?:^|-)(地下|地上)(\d+)樓")


def taipei_usage(el) -> tuple[str | None, str | None]:
    """臺北使照「建築概要」逐層用途 → (整棟用途：依樓地板面積由大到小, 各樓層摘要：同用途的連續樓層合併)。
    例：「辦公、金融保險、餐飲」「B2–B1 餐飲；1F 金融保險、餐飲；3–20F 辦公、金融保險」"""
    floors: dict[int, list[str]] = {}  # 地下 N 樓 → -N
    area: dict[str, float] = {}
    for f in el.iterfind(".//建築概要/樓層"):
        t = f.text or ""
        m = _TP_FLOOR.search(t.split(",", 1)[0])
        if not m or "用途:" not in t:  # 突出物、騎樓等不列
            continue
        codes = use_groups(t.split("用途:", 1)[1])
        if not codes:
            continue
        n = int(m[2]) * (-1 if m[1] == "地下" else 1)
        floors[n] = list(dict.fromkeys(floors.get(n, []) + codes))
        a = re.search(r"面積:([\d.]+)", t)
        for c in codes:
            area[c] = area.get(c, 0) + (float(a[1]) if a else 0) / len(codes)
    if not floors:
        return None, None
    order = sorted(area, key=lambda c: -area[c])

    def label(n: int) -> str:
        return f"B{-n}" if n < 0 else f"{n}F"

    groups: list[list] = []  # [起, 迄, 用途]
    for n in sorted(floors):
        names = usage_text(sorted(floors[n], key=order.index))
        if groups and groups[-1][2] == names:  # 中間沒列用途的樓層（避難層、機電層）不切開
            groups[-1][1] = n
        else:
            groups.append([n, n, names])
    parts = []
    for a, b, names in groups:
        if a == b:
            rng = label(a)
        elif a > 0:
            rng = f"{a}–{b}F"
        else:
            rng = f"{label(a)}–{label(b)}"
        parts.append(f"{rng} {names}")
    return usage_text(order), "；".join(parts)


def _area(s) -> float | None:
    m = re.search(r"[\d.]+", str(s or "").replace(",", ""))
    try:
        v = float(m[0]) if m else None
    except ValueError:
        return None
    return v if v and v > 0 else None


def _row(county, addr, above, below, struct, year, no, source, usage=None, usage_floors=None,
         zoning=None, bldg_area=None, total_area=None, bldg_n=None, floor_areas=None) -> dict | None:
    a = parse(str(addr or ""), county=county)
    if not a.base.endswith("號") or a.county != county:
        return None
    return {
        "county": county,
        "town": a.town,
        "base": a.base,
        "floors_above": _int(above),
        "floors_below": _int(below),
        "structure": norm_structure(struct),
        "year": year,
        "permit_no": no,
        "source": source,
        "usage": usage,
        "usage_floors": usage_floors,
        "zoning": (str(zoning).strip(" ,，") or None) if isinstance(zoning, str) else None,
        "bldg_area": _area(bldg_area),
        "total_area": _area(total_area),  # 總樓地板面積 m²、棟數：只給 areas.py 用，不進 permits 表
        "bldg_n": _int(bldg_n) or None,
        "floor_areas": floor_areas,  # 各樓層面積（臺北）：同上，只給 areas.py 用
    }


def taipei_total_area(el) -> float | None:
    """臺北使照沒有總樓地板面積欄：「建築概要」各樓層（含地下層、夾層、突出物）面積加總。"""
    areas = [re.search(r"面積:([\d.,]+)", f.text or "") for f in el.iterfind(".//建築概要/樓層")]
    return sum(_area(m[1]) or 0 for m in areas if m) or None


_FLOOR_AREA = re.compile(r"^(?:(.*)-)?([^-]+?),面積:([\d.,]+)")
_LEVEL = re.compile(r"(地下|地上|突出物)(\d+)樓$")
_SHARED = {"****", "99"}  # 幾棟共用的樓層（多半是地下室）
M2_PER_PING = 400 / 121


def taipei_floor_areas(el) -> str | None:
    """臺北使照「建築概要」各樓層的樓地板面積：同一棟面積相同的連續樓層合併，只有一棟時不寫棟別。
    例：「共用 B6–B1 每層 3,493 m²（1,057 坪）；A棟 1F 707 m²（214 坪）」"""
    blds: dict[str, dict[tuple[str, int], float]] = {}  # 棟別 → {(種類, 樓層): 面積}
    for f in el.iterfind(".//建築概要/樓層"):
        m = _FLOOR_AREA.match(f.text or "")
        v = _area(m[3]) if m else None
        if not v:
            continue
        lv = _LEVEL.search(m[2])
        if lv:
            key = (lv[1], int(lv[2]) * (-1 if lv[1] == "地下" else 1))
        else:
            key = ("騎樓" if m[2].startswith("騎樓") else m[2], 0)
        b = (m[1] or "").strip()
        floors = blds.setdefault("共用" if b in _SHARED else b, {})
        floors[key] = floors.get(key, 0) + v  # 同一層分兩列（騎樓、不同用途）時加總

    def label(kind: str, n: int) -> str:
        return {"地下": f"B{-n}", "地上": f"{n}F", "突出物": f"屋突{n}F"}.get(kind, kind)

    order = {"地下": 0, "騎樓": 1, "地上": 2}  # 夾層、閣樓等排在地上樓層後面，突出物最後
    parts = []
    for b, floors in blds.items():
        groups: list[list] = []  # [種類, 起, 迄, 面積]
        for (kind, n), v in sorted(floors.items(), key=lambda x: (4 if x[0][0] == "突出物" else order.get(x[0][0], 3), x[0])):
            g = groups[-1] if groups else None
            if g and kind in ("地下", "地上", "突出物") and g[0] == kind and g[2] + 1 == n and round(g[3]) == round(v):
                g[2] = n
            else:
                groups.append([kind, n, n, v])
        name = "" if len(blds) == 1 or not b else f"{b}棟 " if re.fullmatch(r"[A-Z]\d*|\d+|[甲乙丙丁戊己庚辛]", b) else f"{b} "
        for kind, lo, hi, v in groups:
            rng = label(kind, lo)
            if hi != lo:
                rng = f"{lo}–{hi}F" if kind == "地上" else f"屋突{lo}–{hi}F" if kind == "突出物" else f"{rng}–{label(kind, hi)}"
            parts.append(f"{name}{rng} {'每層 ' if hi != lo else ''}{v:,.0f} m²（{v / M2_PER_PING:,.0f} 坪）")
    return "；".join(parts) or None


_BUILD_PERMIT = re.compile(r"0*(\d+)建字第(\d+)號")


def _build_permit_no(s) -> str | None:
    """原核發執照「092建字第0333號」→ 建照號「92.0333」（與 buildings.permit_no 同格式）。"""
    m = _BUILD_PERMIT.search(str(s or ""))
    return f"{int(m[1])}.{m[2].zfill(4)}" if m else None


def taipei_build_permits() -> pd.DataFrame:
    """臺北市使用執照依原核發建照號（build_permit_no）整理一表：給無門牌或同址多照的建照套繪圖（tp:*）補齊
    地下樓層、竣工年、構造、用途、逐層用途、使用分區與使照代表門牌。"""
    rows = []
    for p in sorted(RAW.glob("tp_use_*.xml")):
        for _, el in ET.iterparse(p):
            if el.tag != "Data":
                continue
            bpno = _build_permit_no(el.findtext("原核發執照"))
            if bpno:
                kind = el.findtext("建造類別") or ""
                no = el.findtext("執照號碼")
                year = _roc_year(el.findtext("竣工日期")) or _roc_year(el.findtext("發照日期"))
                above, below = _int(el.findtext(".//地上層數")), _int(el.findtext(".//地下層數"))
                struct = norm_structure(el.findtext("構造種類"))
                usage, usage_floors = taipei_usage(el)
                zoning = el.findtext("使用分區")
                zoning = (str(zoning).strip(" ,，") or None) if isinstance(zoning, str) else None
                town = base = None
                for a in el.iterfind(".//地址"):
                    parsed = parse(str(a.text or ""), county="臺北市")
                    if parsed.base.endswith("號") and parsed.county == "臺北市" and parsed.town:
                        town, base = parsed.town, parsed.base
                        break
                rows.append({
                    "build_permit_no": bpno, "permit_no": no,
                    "is_main": kind in ("新建", "改建"),
                    "floors_above": above, "floors_below": below,
                    "structure": struct, "year": year,
                    "usage": usage, "usage_floors": usage_floors, "zoning": zoning,
                    "town": town, "base": base,
                })
            el.clear()
    cols = ["build_permit_no", "permit_no", "floors_above", "floors_below", "structure", "year",
            "usage", "usage_floors", "zoning", "town", "base"]
    if not rows:
        return pd.DataFrame(columns=cols)
    df = pd.DataFrame(rows)
    # 同一張建照若有多張使照（分期領照或後續增建）：優先新建／改建、其次樓層高、其次年份與字號最新
    df = (df.sort_values(["is_main", "floors_above", "year", "permit_no"], na_position="first")
          .drop_duplicates(["build_permit_no"], keep="last")[cols])
    return df.astype({"floors_above": "Int16", "floors_below": "Int16", "year": "Int16"})


def taipei() -> list[dict]:
    out = []
    for p in sorted(RAW.glob("tp_use_*.xml")):
        for _, el in ET.iterparse(p):
            if el.tag != "Data":
                continue
            if el.findtext("建造類別") in ("新建", "改建"):
                no = el.findtext("執照號碼")
                year = _roc_year(el.findtext("竣工日期")) or _roc_year(el.findtext("發照日期"))
                above, below = el.findtext(".//地上層數"), el.findtext(".//地下層數")
                struct = el.findtext("構造種類")
                usage, usage_floors = taipei_usage(el)
                zoning, area = el.findtext("使用分區"), el.findtext(".//建築面積")
                total, n = taipei_total_area(el), el.findtext(".//棟數")
                floor_areas = taipei_floor_areas(el)
                for a in el.iterfind(".//地址"):
                    r = _row("臺北市", a.text, above, below, struct, year, no, "臺北市使用執照", usage, usage_floors,
                             zoning, area, total, n, floor_areas)
                    if r:
                        out.append(r)
            el.clear()
    return out


def new_taipei() -> list[dict]:
    d = pd.read_csv(RAW / "ntpc_permit.csv", dtype=str)
    out = []
    for r in d.itertuples():
        year = _roc_year(r.completion_date) or _roc_year(r.date_licensing)
        x = _row(
            "新北市",
            r.house_address,
            r.number_of_stories,
            r.ground_floor,
            None,
            year,
            r.license_number,
            "新北市建築執照存查",
            usage_text(use_groups(r.use_of_buildings)),
            zoning=r.land_use_zoning,
            bldg_area=r.building_area,
            total_area=r.total_floor_area,
        )
        if x:
            out.append(x)
    return out


def hsinchu_city() -> list[dict]:
    d = pd.read_csv(RAW / "hcc_use.csv", dtype=str)
    d = d[~d["執照字號"].fillna("").str.contains("雜")]  # 雜項執照（電梯、圍牆等）
    out = []
    for r in d.itertuples():
        x = _row(
            "新竹市",
            r.門牌地址,
            r.地上層數,
            r.地下層數,
            r.構造種類,
            _roc_year(r.核准日期),
            r.執照字號,
            "新竹市使用執照",
            usage_text(use_groups(r.建築物用途)),
            zoning=r.土地使用分區,
            total_area=r.總樓地板面積,
            bldg_n=r.棟數,
        )
        if x:
            out.append(x)
    return out


_TN_NO = re.compile(r"\((\d+)\)南工使字第(\d+(?:-\d+)?)號")


def tainan_areas(d: pd.DataFrame) -> dict[str, tuple[int | None, float]]:
    """臺南使照：字號 → (地上層數, 總樓地板面積)。同字號內容不一致、和「建築面積 × 總層數」差太多的不採用。"""
    from sitefloor.areas import SANE

    got: dict[str, set] = {}
    for r in d.to_dict("records"):
        no = str(r["執照號碼"]).strip()
        if _TN_NO.fullmatch(no):
            foot = (_area(r["建築面積_騎樓"]) or 0) + (_area(r["建築面積_其他"]) or 0)
            got.setdefault(no, set()).add((_int(r["地上層數"]), _int(r["地下層數"]) or 0, _area(r["總樓地板面積"]), foot))
    out = {}
    for no, vals in got.items():
        if len(vals) > 1:
            continue
        above, below, area, foot = next(iter(vals))
        levels = (above or 0) + below
        if area and not (foot and levels and not SANE[0] <= area / (foot * levels) <= SANE[1]):
            out[no] = (above, area)
    return out


def tainan_apartments() -> list[dict]:
    """清冊沒有面積：依使照字號向臺南使照取，地上層數要相同。寫「共N筆使照」的社區只對得到其中一張，不取。"""
    d = pd.read_csv(RAW / "tn_apt.csv", dtype=str)
    use = [pd.read_csv(p, dtype=str, encoding="utf-8-sig").rename(columns=lambda c: c.strip("\ufeff"))
           for p in sorted(RAW.glob("tn_use_*.csv"))]
    areas = tainan_areas(pd.concat(use)) if use else {}
    out = []
    for r in d.itertuples():
        above, area = areas.get(str(r.使用執照).strip(), (None, None))
        x = _row(
            "臺南市",
            r.建築物地址,
            r.地上層數,
            r.地下層數,
            None,
            _roc_year(r.使用執照),
            r.使用執照,
            "臺南市公寓大廈清冊",
            total_area=area if above is not None and above == _int(r.地上層數) else None,
        )
        if x:
            out.append(x)
    return out


def national_api(path: str) -> list[dict]:
    if not Path(path).exists():
        return []
    d = pd.read_csv(path, dtype=str)
    out = [_row(r.county, f"{r.county}{r.town}{r.base}", r.floors_above, r.floors_below, r.structure, _int(r.year), r.permit_no,
                API_SOURCE, r.usage if isinstance(r.usage, str) else None, bldg_area=r.bldg_area)
           for r in d.itertuples()]
    return [x for x in out if x]


SOURCES = {"臺北": taipei, "新北": new_taipei, "新竹市": hsinchu_city, "臺南公寓大廈": tainan_apartments,
           "全國建管（地標）": lambda: national_api("curated/landmark_permits.csv"),
           "全國建管（一般門牌）": lambda: national_api("curated/door_permits.csv")}


def fill_town(con, df: pd.DataFrame) -> pd.DataFrame:
    """地址沒寫區（新竹市常見）：同縣市只有一個區有這個門牌號時補上，其餘留空字串。"""
    df = df.assign(town=df.town.fillna(""))
    miss = df[df.town == ""][["county", "base"]].drop_duplicates()
    con.register("miss", miss)
    fill = con.execute("""
        SELECT m.county, m.base, any_value(d.town) AS town2 FROM miss m
        JOIN (SELECT DISTINCT county, town, base FROM addresses UNION SELECT county, town, base FROM door_trade) d
          USING (county, base)
        GROUP BY 1, 2 HAVING count(DISTINCT d.town) = 1""").df()
    con.unregister("miss")
    print(f"  沒寫區的門牌 {len(miss):,}，補上區 {len(fill):,}")
    df = df.merge(fill, on=["county", "base"], how="left")
    df["town"] = df.town.where(df.town != "", df.town2).fillna("")
    return df.drop(columns="town2")


def main():
    rows = []
    for name, f in SOURCES.items():
        got = f()
        print(f"  {name}：{len(got):,} 門牌列")
        rows += got
    df = pd.DataFrame(rows).drop(columns=["total_area", "bldg_n", "floor_areas"])  # 面積另存 permit_area（areas.py）
    df = df[df.floors_above.fillna(0) > 0]
    con = connect(write=True)
    df = fill_town(con, df)
    df = df[df.town != ""]
    # 同一門牌多張使照：縣市自己的資料優先於全國建管介接，再取最新；同年取樓層高的（不加這個條件，每次重建挑到的可能不同張）
    df["local"] = df.source != API_SOURCE
    df = df.sort_values(["local", "year", "floors_above", "permit_no"], na_position="first").drop(columns="local").drop_duplicates(["county", "town", "base"], keep="last")
    df = df.astype({"floors_above": "Int16", "floors_below": "Int16", "year": "Int16"})
    df["small"] = False
    con.execute("CREATE OR REPLACE TABLE permits AS SELECT *, NULL::VARCHAR[] AS lend, NULL::VARCHAR[] AS no_lend FROM df")  # small、lend、no_lend 由 osm.py 填
    bp = taipei_build_permits()
    con.execute("CREATE OR REPLACE TABLE tp_build_permits AS SELECT * FROM bp")
    print(f"  臺北建照對使照 {len(bp):,} 張（有地下樓層 {bp.floors_below.notna().sum():,}、有用途 {bp.usage.notna().sum():,}、有使用分區 {bp.zoning.notna().sum():,}）")
    print(
        con.sql(
            "SELECT source, count(*) AS 門牌號, count(structure) AS 有構造, count(year) AS 有年份, "
            "count(usage) AS 有用途, count(usage_floors) AS 有逐層用途 "
            "FROM permits GROUP BY 1 ORDER BY 2 DESC"
        )
    )


if __name__ == "__main__":
    main()
