"""定期更新：偵測各資料來源有沒有新版 → 只下載有變的 → 重跑受影響的步驟 → 產出異動報告 → 通知。

- 有新版就自動下載並重建：實價登錄（本期、新的季檔）、臺北市實價週報、OpenStreetMap、使用執照。
- 只有門牌點位的縣市（fetch_addr.DATASETS）：門牌有新版就自動下載 → 重建該縣市門牌 → 之後全部重跑。
- 只偵測、不自動重建（要手動處理，報告裡會列出）：臺中／臺北的門牌與建物圖（兩者一起比對，要手動建）、
  災害潛勢與消防資料（risk.py；更新後重跑 sitefloor.risk）。
- 異動報告：比對更新前後的實價樓層、使照、OSM 建物、涵蓋率 → data/reports/<日期>.md
- 每週都跑正確性檢查（audit.py：第 1 級、每月第一週加第 2 級、第 3／4 級依縣市輪流）→ data/reports/audit_queue.csv
- 更新成功（部署前檢查通過）就自動部署並推播結果（autodeploy.py）；部署失敗會推播，可修好後手動跑 `scripts/deploy.sh`。

用法：
  uv run python -m sitefloor.update            # 先 git pull 新程式，再檢查並更新
  uv run python -m sitefloor.update --no-pull  # 不抓新程式
  uv run python -m sitefloor.update --check    # 只檢查哪些來源有新版，不下載
  uv run python -m sitefloor.update --force    # 不管有沒有新版，全部重跑
  uv run python -m sitefloor.update --setup-notify   # 建立 ntfy 手機推播頻道（data/state/notify.json）
  uv run python -m sitefloor.update --test-notify    # 發一則測試推播
排程：每週一 09:00 由 launchd 執行（scripts/install_schedule.sh）。
"""

import datetime as dt
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import traceback
import urllib.request
from pathlib import Path

import certifi
import duckdb
import pandas as pd

from sitefloor.db import connect
from sitefloor.fetch_addr import DATASETS as ADDR_DATASETS
from sitefloor.fetch_addr import fetch as fetch_addr

ROOT = Path(__file__).resolve().parent.parent
STATE_FILE = ROOT / "data" / "state" / "sources.json"
PREV_DIR = ROOT / "data" / "state" / "prev"
REPORT_DIR = ROOT / "data" / "reports"
RAW = ROOT / "data" / "raw"
UA = {"User-Agent": "Mozilla/5.0 (site-investigation updater)"}
CTX = ssl.create_default_context(cafile=certifi.where())  # macOS 內建憑證缺 TWCA

PLVR_CURRENT = "https://plvr.land.moi.gov.tw/opendata/lvr_landAcsv.zip"
PLVR_SEASON = "https://plvr.land.moi.gov.tw/DownloadSeason?season={s}&type=zip&fileName=lvr_landcsv.zip"
OSM_PBF = "https://download.geofabrik.de/asia/taiwan-latest.osm.pbf"
# 使用執照：檔名 → (data.gov.tw 資料集編號, 下載網址)。
# 版本用 data.gov.tw 的詮釋資料更新時間（0.3 秒）；data.taipei／新北對 HEAD 要卡 60 秒
PERMITS = {
    "tp_use_115.xml": (
        128199,
        (
            "https://data.taipei/api/dataset/0816f991-e6c8-4da0-a789-d022fee1462b/resource/"
            "74a8b311-906e-44c4-91fb-7f413842d4e1/download"
        ),
    ),
    "tp_use_hist.xml": (
        128203,
        (
            "https://data.taipei/api/dataset/c876ff02-af2e-4eb8-bd33-d444f5052733/resource/"
            "0f3f9675-8356-4f1a-9908-1ce8892012fa/download"
        ),
    ),
    "ntpc_permit.csv": (123639, "https://data.ntpc.gov.tw/api/datasets/c1487d7b-fff1-43d3-a2ce-4716eab4d286/csv/file"),
    "hcc_use.csv": (
        163823,
        ("https://odws.hccg.gov.tw/001/Upload/25/opendataback/9059/948/15ac6848-42ca-47ee-a606-324affd3a6b6.csv"),
    ),
    "tn_apt.csv": (120168, "https://data.tainan.gov.tw/File/ResourceCsvDownload/c6c8ee63-c0dc-4721-a43a-043139e4fc0e"),
}
# 臺南市使用執照（121026）：一年一檔，依檔案順序存成 tn_use_1.csv…；開放新年度時把資源編號加在最後
TN_USE = (
    "015be505-f28e-4148-b733-63acef10ec96",  # 102 年
    "d1a6a7ec-9dc3-4138-a362-3ba5d1f86eb5",  # 105 年
    "0f636dfc-9755-4333-ad54-39e19a571a87",  # 103 年
    "3261bdbf-224f-43e8-9f1d-cc8801eb89d3",  # 108 年
    "64c58946-cd6c-4ce7-8240-13caeeede765",  # 107 年
    "8f54e219-a929-4736-afaa-58db1b18d7f1",  # 101 年
    "a6f81d79-0828-4890-8844-d3a776f3fce4",  # 100 年
    "64f13070-50b9-4316-bb64-f866df2e412f",  # 104 年
    "c5e4a1eb-2d1c-49b2-8fad-393c1852e4f3",  # 109 年
    "7aaed884-259c-46d2-bea4-a27bffa4504b",  # 106 年
    "cfeba698-1892-4edc-adaa-20cf1574deac",  # 112 年
    "eea96755-5c26-43fa-9f0a-b9c969181153",  # 110 年
    "db8f4c78-fea6-4ea5-91cc-ae27802bd1d7",  # 111 年
)
PERMITS |= {f"tn_use_{i}.csv": (121026, f"https://data.tainan.gov.tw/File/ResourceCsvDownload/{rid}")
            for i, rid in enumerate(TN_USE, 1)}
TP_WEEKLY_DS = 145630
FACTORY_DS = 6569  # 經濟部登記工廠名錄（risk 步驟自動下載更新）
# data.gov.tw 詮釋資料更新時間：門牌點位、建物圖。ADDR_DATASETS 的縣市有新版就自動重建，其餘只偵測
WATCH_ONLY = {
    "臺中市建物圖": 158889,
    "臺北市建照套繪圖": 151936,
    "臺中市門牌": 177460,
    "臺北市門牌": 155472,
    "新北市門牌": 168887,
    "桃園市門牌": 157689,
    "臺南市門牌": 120044,
    "高雄市門牌": 172400,
    "新竹市門牌": 157547,
    "新竹縣門牌": 172380,
    "苗栗縣門牌": 176511,
    "彰化縣門牌": 170727,
    "雲林縣門牌": 166201,
    "嘉義縣門牌": 172873,
    "屏東縣門牌": 170847,
    "花蓮縣門牌": 175221,
    "臺東縣門牌": 165619,
    "澎湖縣門牌": 170852,
    "金門縣門牌": 171571,
    # 災害潛勢與消防（risk.py）：下載方式各不相同，只偵測。按年度另開資料集的（土石流）偵測不到下一年度
    "淹水潛勢圖": 25766,
    "地質敏感區（斷層、山崩）": 27744,
    "土石流潛勢溪流（115 年度）": 176526,
    "土壤液化潛勢": 28708,
    "消防分隊點位": 5969,
    "台水消防栓": 44642,
    "北水消防栓": 128639,
}
# 步驟的執行順序；trades 之後要重算所有衍生表
PIPELINE = ["addr", "door_coords", "trades", "derive", "curated", "permits", "osm", "road_pts", "areas", "risk", "coverage", "gaps",
            "tiers", "stats", "export", "smoke"]  # areas 用到 trades、使照原始檔； osm 用到 permits；risk 用到 trades（主要用途）、osm（鄰棟距）；tiers 用到 osm、trades、permits；stats 用到 trades、risk
NEEDS = {
    # 門牌點位：實價補鄉鎮、同棟、附近、OSM 對門牌、災害潛勢都用到，trades 之後全部重跑
    "addr": {"addr", "door_coords", "trades", "derive", "curated", "osm", "permits", "areas", "risk", "coverage", "gaps", "tiers",
             "stats", "export", "smoke"},
    "trades": {"trades", "derive", "curated", "osm", "permits", "areas", "risk", "coverage", "gaps", "tiers", "stats",
               "export", "smoke"},
    "curated": {"curated", "osm", "risk", "coverage", "gaps", "tiers", "export", "smoke"},
    "osm": {"curated", "osm", "road_pts", "risk", "coverage", "gaps", "tiers", "export", "smoke"},
    "permits": {"permits", "osm", "areas", "risk", "coverage", "gaps", "tiers", "export", "smoke"},
    "risk": {"risk", "stats", "export", "smoke"},
}


# ── 網路 ──
def _open(url: str, method: str = "GET", timeout: int = 120):
    req = urllib.request.Request(url, headers=UA, method=method)
    return urllib.request.urlopen(req, timeout=timeout, context=CTX)


def head_token(url: str, tries: int = 2) -> str | None:
    """用 HEAD 的 ETag／Last-Modified／Content-Length 當版本記號；拿不到回 None（逾時重試一次）。"""
    for _ in range(tries):
        try:
            with _open(url, "HEAD", 30) as r:
                h = r.headers
                parts = [h.get("ETag"), h.get("Last-Modified"), h.get("Content-Length")]
                return "|".join(p for p in parts if p) or None
        except OSError:
            continue
    return None


def download(url: str, dest: Path):
    """下載到暫存檔再搬過去（避免下載中斷留下半個檔）。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    with _open(url, timeout=1800) as r, open(tmp, "wb") as f:
        while chunk := r.read(1 << 20):
            f.write(chunk)
    tmp.replace(dest)


def datagov_modified(ds_id: int) -> str | None:
    try:
        with _open(f"https://data.gov.tw/api/v2/rest/dataset/{ds_id}", timeout=30) as r:
            meta = json.load(r).get("result", {})
        return meta.get("metadataModifiedDate") or meta.get("modifiedDate") or meta.get("updatedDate")
    except (OSError, ValueError):
        return None


# ── 季別 ──
def _next_season(s: str) -> str:
    y, q = int(s[:-2]), int(s[-1])
    return f"{y + 1}S1" if q == 4 else f"{y}S{q + 1}"


def new_seasons() -> list[str]:
    """本機最新季之後，網站已提供的季（下載檔要大於 1 MB 才算有）。"""
    have = sorted((p.stem for p in (RAW / "plvr" / "seasons").glob("*S*.zip")), key=lambda s: (int(s[:-2]), s[-1]))
    out, s = [], _next_season(have[-1]) if have else "101S4"
    for _ in range(4):
        tok = head_token(PLVR_SEASON.format(s=s))
        size = int(re.search(r"(\d+)$", tok).group(1)) if tok and re.search(r"(\d+)$", tok) else 0
        if size < 1_000_000:
            break
        out.append(s)
        s = _next_season(s)
    return out


# ── 檢查與下載 ──
def check_sources(state: dict, force: bool) -> tuple[dict, set, list[str], list[str]]:
    """回傳（新狀態、要跑的步驟、異動說明、只偵測到但要手動處理的）。"""
    new, steps, notes, manual = dict(state), set(), [], []

    def changed(key: str, token: str | None) -> bool:
        return token is not None and (force or state.get(key) != token)

    tok = head_token(PLVR_CURRENT)
    if changed("plvr_current", tok):
        notes.append(f"實價登錄本期有新版（{tok.split('|')[1] if tok and '|' in tok else tok}）")
        steps.add("trades")
        new["plvr_current"] = ("fetch", tok)
    seasons = new_seasons()
    if seasons:
        notes.append(f"實價登錄新的季檔：{'、'.join(seasons)}")
        steps.add("trades")
        new["plvr_seasons"] = ("fetch", seasons)
    tok = datagov_modified(TP_WEEKLY_DS)
    if changed("tp_weekly", tok):
        notes.append(f"臺北市實價週報有新資料（{tok}）")
        steps.add("trades")
        new["tp_weekly"] = tok
    # 人工校正樓層表、建物名稱別名表（osm 步驟重建名稱表）
    files = [ROOT / "curated" / f for f in ("floor_corrections.csv", "building_names.csv")]
    tok = ";".join(f"{f.stat().st_mtime_ns}:{f.stat().st_size}" for f in files if f.exists()) or None
    if changed("curated", tok):
        notes.append("人工校正樓層表或建物名稱別名有更新")
        steps.add("curated")
        new["curated"] = tok
    tok = head_token(OSM_PBF)
    if changed("osm", tok):
        notes.append("OpenStreetMap 有新版")
        steps.add("osm")
        new["osm"] = ("fetch", tok)
    for name, (ds, _url) in PERMITS.items():
        tok = datagov_modified(ds)
        if changed(f"permit:{name}", tok):
            notes.append(f"使用執照有新版：{name}（{tok}）")
            steps.add("permits")
            new[f"permit:{name}"] = ("fetch", tok)
    for name, ds in WATCH_ONLY.items():
        tok = datagov_modified(ds)
        key = f"watch:{ds}"
        county = name.removesuffix("門牌")
        if tok and state.get(key) and state[key] != tok:
            if county in ADDR_DATASETS and ADDR_DATASETS[county] == ds:
                notes.append(f"{name}有新版（{tok}）")
                steps.add("addr")
                new[key] = ("fetch", tok)
                continue
            manual.append(f"{name}（data.gov.tw #{ds}）更新於 {tok}")
        if tok:
            new[key] = tok
    tok = datagov_modified(FACTORY_DS)
    if tok and (force or (state.get("factory") and state["factory"] != tok)):
        notes.append(f"登記工廠名錄有新版（{tok}）")
        steps.add("risk")
    if tok:
        new["factory"] = tok
    today = dt.date.today()
    # 營業登記每天更新、data.gov.tw 的更新時間卻不會變：改成每月重抓一次（business.download 依月份判斷）
    month = f"{today:%Y-%m}"
    if force or (state.get("business") and state["business"] != month):
        notes.append(f"營業登記每月更新（{month}）")
        steps.add("risk")
    new["business"] = month
    if today.month == 1 and state.get("annual_remind") != str(today.year):
        manual.append(f"年度資料集檢查（民國 {today.year - 1911} 年）：請確認臺北使用執照與土石流潛勢溪流是否已開新年度資料集")
        new["annual_remind"] = str(today.year)
    return new, steps, notes, manual


def addr_county(key: str) -> str:
    """watch:<資料集編號> → 縣市（只有門牌點位的縣市）。"""
    ds = int(key.split(":", 1)[1])
    return next(c for c, d in ADDR_DATASETS.items() if d == ds)


def addr_counties(new: dict) -> list[str]:
    """這次要重建門牌的縣市（有新版、標記為下載的門牌資料集）。"""
    return [addr_county(k) for k, v in new.items()
            if k.startswith("watch:") and isinstance(v, tuple) and v[0] == "fetch"]


def fetch_changed(new: dict) -> dict:
    """下載標記為 fetch 的來源，回傳只含版本記號的狀態。"""
    out = {}
    for key, val in new.items():
        if not (isinstance(val, tuple) and val[0] == "fetch"):
            out[key] = val
            continue
        tok = val[1]
        if key == "plvr_current":
            # 本期檔每 10 天換一批，只含最近一批：每批都另存一份不覆蓋，否則季檔還沒出的那幾個月會漏掉
            # （load_plvr 讀 plvr/ 底下所有 zip，和季檔重複的以編號去重）
            download(PLVR_CURRENT, RAW / "plvr" / f"current-{dt.date.today():%Y%m%d}.zip")
        elif key == "plvr_seasons":
            for s in tok:
                download(PLVR_SEASON.format(s=s), RAW / "plvr" / "seasons" / f"{s}.zip")
            continue  # 季檔不存版本記號：以本機已有的檔案為準
        elif key == "osm":
            download(OSM_PBF, RAW / "osm" / "taiwan-latest.osm.pbf")
        elif key.startswith("permit:"):
            name = key.split(":", 1)[1]
            download(PERMITS[name][1], RAW / "permits" / name)
        elif key.startswith("watch:"):
            fetch_addr(addr_county(key))
        out[key] = tok
    return out


# ── 快照與異動 ──
SNAP = {
    "addresses": "SELECT county, count(*) AS n FROM addresses GROUP BY 1",
    "door_trade": "SELECT county, town, base, floors, n FROM door_trade",
    "permits": "SELECT county, town, base, floors_above, source, permit_no FROM permits",
    "osm": "SELECT uid, name, levels, height FROM osm_buildings",
    "coverage": "SELECT county, doors, high_mid, any_floor FROM coverage",
}


def snapshot(con):
    PREV_DIR.mkdir(parents=True, exist_ok=True)
    for name, sql in SNAP.items():
        try:
            con.execute(f"COPY ({sql}) TO '{PREV_DIR / name}.parquet' (FORMAT parquet)")
        except duckdb.Error as e:  # 表還不存在（例：還沒跑過 osm／permits）
            print(f"  快照略過 {name}：{e}")


def diff_report(con) -> tuple[list[str], int]:
    """比對快照與現在，回傳（報告行、異動門牌數）。"""
    lines, changed = [], 0

    def prev(name):
        p = PREV_DIR / f"{name}.parquet"
        return f"read_parquet('{p}')" if p.exists() else None

    if p := prev("addresses"):
        rows = con.execute(f"""
            SELECT county, coalesce(o.n, 0), coalesce(n.n, 0)
            FROM (SELECT county, count(*) AS n FROM addresses GROUP BY 1) n FULL JOIN {p} o USING (county)
            WHERE coalesce(o.n, 0) <> coalesce(n.n, 0) ORDER BY 1""").fetchall()
        if rows:
            lines += ["## 門牌點位", *[f"- {c}：{a:,} → {b:,}（{b - a:+,}）" for c, a, b in rows], ""]

    if p := prev("door_trade"):
        new_doors = con.execute(
            f"SELECT count(*) FROM door_trade n ANTI JOIN {p} o USING (county, town, base)"
        ).fetchone()[0]
        moved = con.execute(f"""
            SELECT n.county || n.town || n.base, o.floors, n.floors, n.n
            FROM door_trade n JOIN {p} o USING (county, town, base)
            WHERE n.floors <> o.floors ORDER BY n.n DESC""").fetchall()
        changed += new_doors + len(moved)
        lines += ["## 實價登錄", f"- 第一次有實價樓層的門牌：{new_doors:,}", f"- 樓層改變的門牌：{len(moved):,}"]
        if moved:
            lines += ["", "| 門牌 | 原本 | 現在 | 實價筆數 |", "|---|---|---|---|"]
            lines += [f"| {a} | {o} | {n} | {k} |" for a, o, n, k in moved[:50]]
            if len(moved) > 50:
                lines.append(f"| …另 {len(moved) - 50:,} 筆 | | | |")
        lines.append("")
    if p := prev("permits"):
        added = con.execute(f"SELECT count(*) FROM permits n ANTI JOIN {p} o USING (county, town, base)").fetchone()[0]
        moved = con.execute(f"""
            SELECT n.county || n.town || n.base, o.floors_above, n.floors_above, n.permit_no
            FROM permits n JOIN {p} o USING (county, town, base) WHERE n.floors_above <> o.floors_above""").fetchall()
        changed += added + len(moved)
        lines += ["## 使用執照", f"- 新增門牌：{added:,}", f"- 樓層改變：{len(moved):,}"]
        lines += [f"  - {a}：{o} → {n}（{no}）" for a, o, n, no in moved[:20]]
        lines.append("")
    if p := prev("osm"):
        added = con.execute(f"SELECT count(*) FROM osm_buildings n ANTI JOIN {p} o USING (uid)").fetchone()[0]
        removed = con.execute(f"SELECT count(*) FROM {p} o ANTI JOIN osm_buildings n USING (uid)").fetchone()[0]
        moved = con.execute(f"""
            SELECT n.uid, coalesce(n.name, ''), o.levels, n.levels FROM osm_buildings n JOIN {p} o USING (uid)
            WHERE n.levels IS DISTINCT FROM o.levels""").fetchall()
        lines += ["## OpenStreetMap", f"- 新增建物：{added:,}、移除：{removed:,}", f"- 樓層標註改變：{len(moved):,}"]
        lines += [f"  - {u} {nm}：{o} → {n}" for u, nm, o, n in moved[:20]]
        lines.append("")
    if p := prev("coverage"):
        rows = con.execute(f"""
            SELECT n.county, o.high_mid, n.high_mid, o.any_floor, n.any_floor FROM coverage n JOIN {p} o USING (county)
            WHERE abs(n.high_mid - o.high_mid) >= 0.0005 OR abs(n.any_floor - o.any_floor) >= 0.0005
            ORDER BY n.doors DESC""").fetchall()
        lines += ["## 涵蓋率（高＋中／含低）"]
        lines += [
            f"- {c}：{a * 100:.1f}% → {b * 100:.1f}%／{x * 100:.1f}% → {y * 100:.1f}%" for c, a, b, x, y in rows
        ] or ["- 沒有變化"]
        lines.append("")
    return lines, changed


# ── 執行 ──
def run_audit(log: list[str]) -> str:
    """每週都跑正確性檢查（範圍依日期與縣市輪流，見 audit.py），回傳推播用的一行摘要。"""
    try:
        from sitefloor import popularity
        popularity.fetch_all()  # 查詢熱度給 audit 排序；沒設定 Upstash 時略過
    except (OSError, ValueError, KeyError) as e:
        log.append(f"查詢熱度下載失敗：{e}")
    try:
        run_step("audit", log)
        q = pd.read_csv(REPORT_DIR / "audit_queue.csv", usecols=["tier", "severity"])
    except (RuntimeError, OSError, ValueError) as e:  # 檢查失敗不影響資料更新本身
        return f"正確性檢查失敗：{e}"
    n = q.tier.value_counts()
    return (f"待查：第 1 級 {n.get(1, 0):,} 棟、第 2 級 {n.get(2, 0):,} 棟、輪流縣市 {n.get(3, 0) + n.get(4, 0):,} 棟"
            "（data/reports/audit_queue.csv）")


def run_step(step: str, log: list[str], counties: list[str] | None = None):
    if step == "addr" and not counties:  # sitefloor.build 不帶縣市會重建全部縣市
        return
    args = {"addr": ["sitefloor.build", *(counties or [])],
            "trades": ["sitefloor.trades", "plvr", "taipei_weekly"],
            "audit": ["sitefloor.audit", "--scope", "auto"]}.get(step, [f"sitefloor.{step}"])
    r = subprocess.run([sys.executable, "-m", *args], cwd=ROOT, capture_output=True, text=True, check=False)
    out = "\n".join(line for line in (r.stdout + r.stderr).splitlines() if "%▕" not in line and "Warning" not in line)
    log.append(f"### {step}\n```\n{out.strip()[-3000:]}\n```")
    if r.returncode != 0:
        raise RuntimeError(f"步驟 {step} 失敗（exit {r.returncode}）")


NOTIFY_FILE = (
    ROOT / "data" / "state" / "notify.json"
)  # {"ntfy_topic": "...", "ntfy_server": "https://ntfy.sh"}；不進版控


PULL_ENV = "SITEFLOOR_PULL_NOTE"  # 自動更新程式的結果，重新執行後附在通知裡


def self_update(argv: list[str]) -> None:
    """更新資料前先抓 GitHub 上的新程式（git pull --ff-only）；有新程式就 uv sync，再用新程式重新執行。
    程式有未 commit 的修改、或無法快轉時不動程式，只在通知裡提醒。"""

    def git(*a: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *a], cwd=ROOT, capture_output=True, text=True, check=False)

    if not (ROOT / ".git").exists() or not shutil.which("git"):
        return
    if git("status", "--porcelain", "--untracked-files=no").stdout.strip():
        note = "程式有未 commit 的修改，這次沒有自動更新程式"
    else:
        before = git("rev-parse", "HEAD").stdout.strip()
        r = git("pull", "--ff-only", "--quiet")
        after = git("rev-parse", "HEAD").stdout.strip()
        if r.returncode != 0:
            note = f"自動更新程式失敗：{(r.stderr or r.stdout).strip()[:200]}"
        elif after == before:
            return
        else:
            n = git("rev-list", "--count", f"{before}..{after}").stdout.strip()
            note = f"程式已自動更新（{n} 個 commit：{before[:7]} → {after[:7]}）"
            if uv := shutil.which("uv"):
                sync = subprocess.run([uv, "sync", "--quiet"], cwd=ROOT, capture_output=True, text=True, check=False)
                if sync.returncode != 0:
                    note += f"；uv sync 失敗：{sync.stderr.strip()[:200]}"
            print(note)
            os.environ[PULL_ENV] = note
            os.chdir(ROOT)  # 新程式從頭執行（記憶體裡的還是舊程式）
            os.execv(sys.executable, [sys.executable, "-m", "sitefloor.update", *argv, "--no-pull"])
    print(note)
    os.environ[PULL_ENV] = note


def notify(title: str, msg: str, priority: int = 3):
    """通知：macOS 通知（本機）＋ ntfy 手機推播（有設定 notify.json 時）。"""
    if note := os.environ.get(PULL_ENV):  # 這次有自動更新程式（或沒更新成功）也一併告知
        msg = f"{msg}\n{note}"
    if sys.platform == "darwin":
        # AppleScript 字串只認 \\ 與 \" 跳脫，不認 \\uXXXX，所以不能用 json.dumps
        def q(x: str) -> str:
            return '"' + x.replace("\\", "\\\\").replace('"', '\\"') + '"'

        first = msg.splitlines()[0] if msg else ""
        subprocess.run(["osascript", "-e", f"display notification {q(first)} with title {q(title)}"], check=False)
    if NOTIFY_FILE.exists():
        cfg = json.loads(NOTIFY_FILE.read_text())
        # JSON 發布：標題、內文可用中文（HTTP header 只能 latin-1）
        body = json.dumps(
            {"topic": cfg["ntfy_topic"], "title": title, "message": msg[:3800], "priority": priority},
            ensure_ascii=False,
        ).encode()
        req = urllib.request.Request(
            cfg.get("ntfy_server", "https://ntfy.sh"),
            data=body,
            method="POST",
            headers={**UA, "Content-Type": "application/json"},
        )
        try:
            urllib.request.urlopen(req, timeout=30, context=CTX).read()
        except OSError as e:
            print(f"  ntfy 推播失敗：{e}")


def setup_notify():
    """產生隨機（猜不到的）ntfy 頻道名稱，寫進 data/state/notify.json。"""
    import secrets

    if NOTIFY_FILE.exists():
        topic = json.loads(NOTIFY_FILE.read_text())["ntfy_topic"]
        print(f"已設定過：頻道 {topic}")
        return
    topic = f"siteinv-{secrets.token_urlsafe(12).replace('_', '').replace('-', '')}"
    NOTIFY_FILE.parent.mkdir(parents=True, exist_ok=True)
    NOTIFY_FILE.write_text(json.dumps({"ntfy_topic": topic, "ntfy_server": "https://ntfy.sh"}, indent=1))
    print(f"已建立推播頻道：{topic}\n手機裝 ntfy App → 訂閱（Subscribe）→ 頻道名稱填上面這串")


def main(argv: list[str]):
    if "--setup-notify" in argv:
        return setup_notify()
    if "--test-notify" in argv:
        return notify("建物查詢平台：測試", "收到這則就代表推播設定成功")
    force, check_only = "--force" in argv, "--check" in argv
    from sitefloor.autodeploy import pipeline_lock

    with pipeline_lock(wait=True):  # 自動部署正在重建或部署時等它做完；抓新程式也在鎖裡，不會兩邊同時 git pull
        if not check_only and "--no-pull" not in argv:
            self_update(argv)  # 有新程式時會重新執行，鎖隨舊行程釋放、新行程再拿一次
        run_update(force, check_only)


def run_order(sources: set[str], code: list[str]) -> list[str]:
    """這次要跑的步驟，照 PIPELINE 順序：資料有新版的（NEEDS）＋上次部署後改到的程式要重跑的（autodeploy.rebuild_steps）。
    更新完會把目前的程式記成已部署，程式的部分不在這裡補跑，之後就不會再跑。"""
    want = set(code).union(*(NEEDS[k] for k in sources))
    order = [s for s in PIPELINE if s in want]
    if "names" in want and "osm" not in want:  # 名稱表平常由 osm 步驟一起建
        order.insert(next((i for i, s in enumerate(order) if s in ("stats", "export")), len(order)), "names")
    return order


def run_update(force: bool, check_only: bool):
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    new, steps, notes, manual = check_sources(state, force)
    first_run = not state
    print(
        "\n".join(
            ["檢查結果："] + [f"- {n}" for n in notes or ["沒有新資料"]] + [f"- （要手動更新）{m}" for m in manual]
        )
    )
    if check_only:
        return
    today = dt.date.today().isoformat()
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    report = REPORT_DIR / f"{today}.md"
    if first_run and not force:
        # 第一次執行只記錄目前各來源的版本，不重建（資料剛建好）
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(
            json.dumps(
                {k: (v[1] if isinstance(v, tuple) else v) for k, v in new.items() if k != "plvr_seasons"},
                ensure_ascii=False,
                indent=1,
            )
        )
        print("第一次執行：已記錄各來源目前的版本，之後有新版才會更新")
        return
    if not steps:
        audit_line = run_audit([])
        notify("建物查詢平台", "本週沒有新資料" + (f"；{len(manual)} 項要手動更新" if manual else "")
               + f"\n{audit_line}")
        if manual:
            report.write_text(
                f"# {today} 資料更新\n\n沒有可自動更新的新資料。\n\n## 要手動更新\n"
                + "\n".join(f"- {m}" for m in manual)
                + "\n"
            )
            # 記下手動項目的新版本，下週不再重複提醒（和有自動更新時一樣）；標記要下載的來源不記
            STATE_FILE.write_text(json.dumps({k: v for k, v in new.items() if not isinstance(v, tuple)},
                                             ensure_ascii=False, indent=1))
        return
    from sitefloor import autodeploy

    run = run_order(steps, autodeploy.rebuild_steps(
        autodeploy.changed_files(autodeploy.load_state().get("commit"), autodeploy.head())))
    log: list[str] = []
    try:
        snapshot(connect())
        counties = addr_counties(new)
        saved = fetch_changed(new)
        for s in run:
            print(f"[{s}]")
            run_step(s, log, counties)
        lines, n_changed = diff_report(connect())
        audit_line = run_audit(log)
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(saved, ensure_ascii=False, indent=1))
        body = [
            f"# {today} 資料更新",
            "",
            "## 偵測到的新資料",
            *[f"- {n}" for n in notes],
            "",
            f"重跑步驟：{' → '.join(run)}",
            "",
            *lines,
        ]
        if manual:
            body += ["## 要手動更新（只偵測、未自動重建）", *[f"- {m}" for m in manual], ""]
        deployed, tail = autodeploy.deploy_and_record()
        body += [
            "## 部署",
            "已自動部署。" if deployed else "**部署失敗**，修好後執行 `scripts/deploy.sh`：",
            "```",
            tail,
            "```",
            "",
            "## 執行紀錄",
            *log,
        ]
        report.write_text("\n".join(body) + "\n")
        print(f"報告：{report}")
        cov = [x for x in lines if x.startswith("- ") and "→" in x and "%" in x][:3]
        summary = [f"{n_changed:,} 個門牌異動", *notes[:4], *cov]
        if manual:
            summary.append(f"另有 {len(manual)} 項要手動更新")
        summary.append(audit_line)
        summary.append(f"報告：data/reports/{today}.md")
        if deployed:
            notify("建物查詢平台：資料已更新並部署", "\n".join(summary))
        else:
            notify("建物查詢平台：資料已更新，但部署失敗", "\n".join([tail[-600:], *summary]), priority=4)
    except Exception as e:
        report.write_text(f"# {today} 資料更新失敗\n\n{e}\n\n```\n{traceback.format_exc()}\n```\n\n" + "\n".join(log))
        notify("建物查詢平台：更新失敗", f"{e}\n報告：data/reports/{today}.md", priority=4)
        raise


if __name__ == "__main__":
    main(sys.argv[1:])
