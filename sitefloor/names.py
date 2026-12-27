"""建物／建案名稱 → 代表門牌（名稱搜尋用）：bldg_names(key, name, county, town, base, source, n)。

來源（同名時人工別名優先）：
- alias：人工別名 curated/building_names.csv（名稱,地址,建物）——資料裡找不到的知名建案（例：台北之星＝Diamond Towers）
- presale：實價登錄預售屋的建案名稱（季檔，101 年起），代表門牌＝該建案最常出現的門牌
- osm：OpenStreetMap 有名稱的建物，代表門牌＝棟內實價紀錄最多的門牌（沒有門牌的建物不收）
- hotel：OpenStreetMap 旅館點位與無門牌落點飯店（osm_hotels），僅供名稱搜尋，不覆蓋原大樓名稱
key 是 landmarks.key()（去空白、全形轉半形、台→臺、英文小寫），查詢時用同一套正規化比對。

別名表的「建物」欄（選填）直接指定地圖上的一棟建物（osm:… 或 tc:…／tp:…），寫進 bldg_name_uid(uid, name)：
給門牌對不到的建物（OSM 外框沒有門牌點落在裡面）用，Hover 與建物卡片都以它優先。「地址」可留空（就不進名稱搜尋）。
地圖 Hover 的名稱另外先算好，存進 hover_names(uid, name)：每次載入地圖才從門牌找名稱，要掃過整張門牌表。
臺北建照外框的 tp: 編號是資料列順序，資料更新後會變；建表時列出對不到建物的編號，優先填 OSM 編號。

建表：osm.py 最後呼叫 build()（要 door_osm、door_trade）；單獨重建：uv run python -m sitefloor.names
"""

from __future__ import annotations

import csv
import re
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING

import duckdb

if TYPE_CHECKING:
    import pandas as pd

from sitefloor import landmarks
from sitefloor.address import parse

ROOT = Path(__file__).resolve().parent.parent
CURATED = ROOT / "curated" / "building_names.csv"
PLVR_DIR = ROOT / "data" / "raw" / "plvr"
SOURCE_LABEL = {"alias": "建案別名", "presale": "預售建案", "osm": "建物名稱", "hotel": "旅館／飯店"}
SUGGEST_MAX = 6
ODD_BASE = re.compile(r"地號$|[、，,與]")  # 地號、多個地段號、描述文字（「…與…轉角」）都不是門牌
MULTI_NO = re.compile(r"(\d+)(?:[、，,及]\d+)+號")
DOOR_NO = re.compile(r"\d\s*[號号](?:\s*$|之\d|[一二三四五六七八九十\d]+\s*[樓楼F])")


def maybe_name(text: str) -> bool:
    """輸入可能是建物／建案名稱：沒有門牌號碼（結尾或接「之N／樓」的「數字＋號」）。
    建案名稱常帶數字或「1號院」等字樣（雙橡園2925、摩天31、市政1號院），不能一有數字＋號就當門牌。"""
    return bool(text) and not DOOR_NO.search(text)


def _presale() -> pd.DataFrame:
    """預售屋季檔的（建案名稱, 縣市, 鄉鎮, 門牌）：只收有門牌號的紀錄。"""
    import pandas as pd

    from sitefloor.trades import PLVR_COUNTY

    parts = []
    for z in sorted((PLVR_DIR / "seasons").glob("*.zip")) + sorted(PLVR_DIR.glob("*.zip")):
        try:
            zf = zipfile.ZipFile(z)
        except zipfile.BadZipFile:
            continue
        with zf:
            for name in zf.namelist():
                m = re.fullmatch(r"([a-z])_lvr_land_b\.csv", Path(name).name)
                if not m or m.group(1) not in PLVR_COUNTY:
                    continue
                with zf.open(name) as f:
                    df = pd.read_csv(f, dtype=str, encoding="utf-8-sig", skiprows=[1], on_bad_lines="skip",
                                     quoting=csv.QUOTE_NONE,  # 少數檔案有落單的引號，會讓後面整份讀不到
                                     usecols=lambda c: c in ("建案名稱", "鄉鎮市區", "土地位置建物門牌"))
                if "建案名稱" in df:
                    parts.append(df.assign(county=PLVR_COUNTY[m.group(1)]))
    if not parts:
        return pd.DataFrame(columns=["name", "county", "town", "base"])
    df = pd.concat(parts, ignore_index=True).dropna(subset=["建案名稱", "土地位置建物門牌"])
    df = df[df["土地位置建物門牌"].str.contains("號") & ~df["建案名稱"].str.contains("?", regex=False)]
    rows = []
    for name, county, town, raw in df[["建案名稱", "county", "鄉鎮市區", "土地位置建物門牌"]].itertuples(index=False):
        raw = MULTI_NO.sub(r"\1號", raw)  # 「寧夏路144、146、148號」取第一個號碼
        a = parse(raw, county=county, town=town or "")
        if a.town and a.base.endswith("號") and not ODD_BASE.search(a.base):
            rows.append((name.strip(), county, a.town, a.base))
    return pd.DataFrame(rows, columns=["name", "county", "town", "base"])


def _curated_rows() -> list[dict]:
    if not CURATED.exists():
        return []
    with CURATED.open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _aliases() -> pd.DataFrame:
    import pandas as pd

    rows = []
    for r in _curated_rows():
        if not (r.get("地址") or "").strip():
            continue
        a = parse(r["地址"])
        if a.county and a.town and a.base.endswith("號"):
            rows.append((r["名稱"].strip(), a.county, a.town, a.base))
    return pd.DataFrame(rows, columns=["name", "county", "town", "base"])


def _uid_aliases() -> pd.DataFrame:
    """別名表「建物」欄有填的：(uid, name)；同一棟填了好幾次取第一筆。"""
    import pandas as pd

    rows = [((r.get("建物") or "").strip(), r["名稱"].strip()) for r in _curated_rows()]
    df = pd.DataFrame([x for x in rows if x[0]], columns=["uid", "name"])
    return df.drop_duplicates("uid")


def _hotels(con: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    """OSM 旅館（osm_hotels）→ (name, county, town, base, n)：優先取所在建物的代表門牌，沒有就解析 OSM 地址標籤。"""
    import pandas as pd

    cols = ["name", "county", "town", "base", "n"]
    has = con.execute("SELECT count(*) FROM information_schema.tables WHERE table_name = 'osm_hotels'").fetchall()[0][0]
    if not has:
        return pd.DataFrame(columns=cols)
    cur = con.cursor()
    try:
        rows_db = cur.execute("""
            WITH best_door AS (
                SELECT o.osm_uid, o.county, o.town, o.base, coalesce(t.n, 0) AS n
                FROM door_osm o LEFT JOIN door_trade t USING (county, town, base)
                QUALIFY row_number() OVER (PARTITION BY o.osm_uid ORDER BY coalesce(t.n, 0) DESC, o.base) = 1
            )
            SELECT h.name, d.county, d.town, d.base, d.n, h.raw_addr
            FROM osm_hotels h LEFT JOIN best_door d USING (osm_uid)""").fetchall()
    finally:
        cur.close()
    out = []
    for name, county, town, base, n, raw_addr in rows_db:
        nm = (name or "").strip()
        if not nm:
            continue
        if county and town and base:
            out.append((nm, county, town, base, int(n or 0)))
            continue
        if raw_addr:
            raw = MULTI_NO.sub(r"\1號", str(raw_addr))
            a = parse(raw)
            if a.county and a.town and a.base.endswith("號") and not ODD_BASE.search(a.base):
                out.append((nm, a.county, a.town, a.base, 0))
    if not out:
        return pd.DataFrame(columns=cols)
    return pd.DataFrame(out, columns=cols).drop_duplicates(["name", "county", "town", "base"])


BUILD_SQL = """
CREATE OR REPLACE TABLE bldg_names AS
WITH osm AS (
    SELECT b.name, o.county, o.town, o.base, coalesce(t.n, 0) AS n FROM osm_buildings b
    JOIN door_osm o ON o.osm_uid = b.uid
    LEFT JOIN door_trade t USING (county, town, base)
    WHERE coalesce(b.name, '') <> ''
    QUALIFY row_number() OVER (PARTITION BY b.uid ORDER BY coalesce(t.n, 0) DESC, o.base) = 1
),
pre AS (
    SELECT * FROM (SELECT name, county, town, base, count(*) AS n FROM presale GROUP BY name, county, town, base)
    QUALIFY row_number() OVER (PARTITION BY name, county ORDER BY n DESC, base) = 1
),
alias AS (SELECT name, county, town, base, 0 AS n FROM aliases),
hotel AS (SELECT name, county, town, base, n FROM hotels),
allsrc AS (
    SELECT *, 'alias' AS source FROM alias
    UNION ALL SELECT *, 'presale' FROM pre
    UNION ALL SELECT *, 'osm' FROM osm
    UNION ALL SELECT *, 'hotel' FROM hotel
)
SELECT name_key(name) AS key, name, county, town, base, source, n FROM allsrc
QUALIFY row_number() OVER (PARTITION BY name_key(name), county, town, base
                           ORDER BY source = 'alias' DESC, source = 'presale' DESC, source = 'osm' DESC) = 1
"""


# 同一棟有好幾個名稱時挑哪個（bldg_names 別名 n）：人工別名 > 預售建案 > OSM 名稱，同來源取實價筆數多的，再同分取門牌資料筆數多的（同門牌每戶一筆，等於戶數多的優先）
NAME_RANK = "(n.source = 'alias')::INT * 1000000000 + (n.source = 'presale')::INT * 100000000 + n.n"

# 建物 → 地圖 Hover 用的名稱：市府建物圖用門牌的 bldg_uid，沒標名稱的 OSM 建物用 door_osm；僅供搜尋的飯店點位不算
HOVER_SQL = """
CREATE OR REPLACE TABLE hover_names AS
WITH doors AS ({doors})
SELECT d.uid::VARCHAR AS uid, n.name FROM doors d JOIN bldg_names n USING (county, town, base)
WHERE n.source <> 'hotel' GROUP BY d.uid, n.name
QUALIFY row_number() OVER (PARTITION BY d.uid ORDER BY max({rank}) DESC, count(*) DESC, n.name) = 1
ORDER BY uid
"""
OSM_DOORS = """SELECT o.osm_uid AS uid, o.county, o.town, o.base FROM door_osm o
    JOIN osm_buildings b ON b.uid = o.osm_uid WHERE coalesce(b.name, '') = ''"""
CITY_DOORS = "SELECT bldg_uid, county, town, base FROM addresses WHERE bldg_uid IS NOT NULL"


def build_hover(con: duckdb.DuckDBPyConnection) -> None:
    has = con.execute("SELECT count(*) FROM information_schema.tables WHERE table_name = 'addresses'").fetchall()[0][0]
    doors = " UNION ALL ".join([OSM_DOORS, CITY_DOORS] if has else [OSM_DOORS])
    con.execute(HOVER_SQL.format(doors=doors, rank=NAME_RANK))


def build(con: duckdb.DuckDBPyConnection) -> int:
    presale, aliases, uid_aliases, hotels = _presale(), _aliases(), _uid_aliases(), _hotels(con)
    cur = con.cursor()  # 獨立的游標：呼叫端連線上有沒讀完的結果時，DuckDB 2.0 會拒絕 register
    cur.register("presale", presale)
    cur.register("aliases", aliases)
    cur.register("uid_aliases", uid_aliases)
    cur.register("hotels", hotels)
    cur.create_function("name_key", landmarks.key, ["VARCHAR"], "VARCHAR", side_effects=False)
    try:
        cur.execute(BUILD_SQL)
        cur.execute("CREATE OR REPLACE TABLE bldg_name_uid AS SELECT uid::VARCHAR AS uid, name::VARCHAR AS name "
                    "FROM uid_aliases ORDER BY uid")
        have = {t for (t,) in cur.execute("SELECT table_name FROM information_schema.tables").fetchall()}
        build_hover(cur)
        known = [f"SELECT uid FROM {t}" for t in ("osm_buildings", "osm_parts", "buildings") if t in have]
        if known:
            missing = [u for (u,) in cur.execute(
                f"SELECT uid FROM bldg_name_uid WHERE uid NOT IN ({' UNION ALL '.join(known)})").fetchall()]
            if missing:
                print(f"  注意：別名表的建物編號對不到建物（資料更新後編號變了？）：{'、'.join(missing)}")
        return cur.execute("SELECT count(*) FROM bldg_names").fetchall()[0][0]
    finally:
        cur.close()


def search(con, text: str, limit: int = SUGGEST_MAX) -> list[dict]:
    """名稱包含輸入文字的建物／建案（完全相符、開頭相符、實價筆數多的優先）。沒有名稱表時回空。"""
    k = landmarks.key(text)
    if len(k) < 2:
        return []
    try:
        rows = con.execute("""
            SELECT name, county, town, base, source FROM bldg_names WHERE contains(key, $k)
            QUALIFY row_number() OVER (PARTITION BY key, county, town
                                       ORDER BY source = 'alias' DESC, n DESC, base) = 1
            ORDER BY key = $k DESC, source = 'alias' DESC, starts_with(key, $k) DESC, n DESC, length(key)
            LIMIT $lim""", {"k": k, "lim": limit}).fetchall()
    except duckdb.CatalogException:
        return []
    return [{"name": n, "addr": f"{c}{t}{b}", "town": t, "base": b, "source": s} for n, c, t, b, s in rows]


def resolve(con, text: str) -> tuple[str, str] | None:
    """名稱完全相符時回傳 (名稱, 地址)：人工別名優先；其餘只有一個門牌才算（同名的好幾棟就不猜）。"""
    k = landmarks.key(text)
    if len(k) < 2:
        return None
    try:
        rows = con.execute("SELECT name, county || town || base, source FROM bldg_names WHERE key = ?", [k]).fetchall()
    except duckdb.CatalogException:
        return None
    alias = [r for r in rows if r[2] == "alias"]
    if alias:
        return alias[0][0], alias[0][1]
    addrs = {r[1] for r in rows}
    return (rows[0][0], rows[0][1]) if len(addrs) == 1 else None


if __name__ == "__main__":
    from sitefloor.db import connect

    print(f"  bldg_names {build(connect(write=True)):,}")
