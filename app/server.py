"""本機查詢介面。啟動：uv run uvicorn app.server:app --port 8765"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import io
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict, deque
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

import duckdb
from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse

if TYPE_CHECKING:
    import pandas as pd

from sitefloor import feedback, firecode, landmarks, stats, usage
from sitefloor import lookup as lookup_mod
from sitefloor.address import parse
from sitefloor.areas import PERMIT_COUNTIES, permit_total
from sitefloor.db import connect
from sitefloor.landmark_roofs import PITCHED, STANDING, city_roof
from sitefloor.lookup import (
    COLUMNS,
    RISK_HAZARDS,
    TP_PERMIT_SOURCE,
    building_attrs,
    building_risk,
    lookup,
    lookup_many,
    osm_btype,
    taller_permit,
    trade_records,
)
from sitefloor.models import MODEL_FLOORS, MODELS, REPLACED_PARTS
from sitefloor.names import NAME_RANK
from sitefloor.render import (
    FLOOR_M,
    _inter_area,
    extrude_height,
    inner_tower,
    part_extent,
    part_parents,
    podium_under_parts,
    podiums,
    resolve_overlaps,
    with_podium_floors,
)
from sitefloor.roofs import roof_segments
from sitefloor.suggest import Suggester, split_base

STATIC = Path(__file__).parent / "static"
MAX_BUILDINGS = 6000
PILLAR_M = 10  # 實價門牌方柱邊長（公尺）
OSM_TABLE = ("osm:", "cur:")  # 存在 osm_buildings 的建物：OSM 外框、人工補畫的外框（curated/buildings.geojson）
PILLAR_NEAR_M = 25  # 門牌點常落在建物外框外的騎樓、路邊：這個距離內已有樓層相同（±1）的建物就不畫方柱

_STARTED = time.monotonic()  # 這個執行個體載入程式的時間
app = FastAPI(title="建物查詢平台")

# ── 查詢次數限制（公開部署時避免被大量抓取）：每個 IP 在時間窗內的次數上限 ──
RATE_LIMITS = {  # 路徑前綴：(次數, 秒)；依序比對，越特定的放越前面
    "/api/batch": (5, 3600),
    "/api/feedback": (5, 3600),
    "/api/event": (20, 3600),
    "/api/cron/": (5, 3600),
    "/api/": (120, 60),
}
BATCH_ENABLED = False  # 整批查詢暫停（一次最多 2,000 筆，很耗 Vercel 的 CPU 用量）；改 True 並拿掉 index.html 分頁的 hidden 即恢復
BATCH_MAX_BYTES = 4 * 1024 * 1024  # Vercel 函式的請求上限是 4.5 MB
BATCH_MAX_ROWS = 2000
_hits: dict[tuple[str, str], deque] = defaultdict(deque)


def _client_ip(request: Request) -> str:
    # 部署在反向代理後面時，真實 IP 在 X-Vercel-Forwarded-For／Fly-Client-IP／X-Real-IP／X-Forwarded-For
    h = request.headers
    return (h.get("x-vercel-forwarded-for") or h.get("fly-client-ip") or h.get("x-real-ip")
            or h.get("x-forwarded-for", "").split(",")[0].strip()
            or (request.client.host if request.client else "?"))


_HITS_MAX_KEYS = 2000


@app.middleware("http")
async def rate_limit(request: Request, call_next):
    path = request.url.path
    rule = next(((p, lim) for p, lim in RATE_LIMITS.items() if path.startswith(p)), None)
    if rule:
        prefix, (n, window) = rule
        key = (_client_ip(request), prefix)
        now = time.monotonic()
        q = _hits[key]
        while q and now - q[0] > window:
            q.popleft()
        if len(q) >= n:
            wait = int(window - (now - q[0])) + 1
            return JSONResponse({"detail": f"查詢太頻繁，請 {wait} 秒後再試"}, status_code=429,
                                headers={"Retry-After": str(wait)})
        q.append(now)
        if len(_hits) > _HITS_MAX_KEYS:
            stale = [k for k, dq in _hits.items()
                     if not dq or now - dq[-1] > RATE_LIMITS.get(k[1], (0, 3600))[1]]
            for k in stale:
                del _hits[k]
    return await call_next(request)
con = connect()


# ── 量測：每個請求各段 SQL 的耗時放進 Server-Timing 標頭（瀏覽器開發者工具的 Timing 分頁看得到） ──
# 查詢用的 SQL 以 lookup.py 裡的常數名稱標示（_TRADE_SQL → trade、_SQL → addr），其他以呼叫它的函式名稱標示
_SQL_NAMES = {id(v): (k.removesuffix("_SQL").strip("_").lower() or "addr")
              for k, v in vars(lookup_mod).items() if k.endswith("_SQL") and isinstance(v, str)}
_timings: ContextVar[dict | None] = ContextVar("timings", default=None)


def _timed(name: str, ms: float) -> None:
    t = _timings.get()
    if t is not None:
        t[name] = t.get(name, 0.0) + ms


class _TimedCursor:
    """DuckDB cursor 加上計時；其他方法照原樣轉給 cursor。"""

    def __init__(self, cur: duckdb.DuckDBPyConnection):
        self._cur = cur

    def execute(self, sql, *args, **kwargs):
        t = time.perf_counter()
        try:
            return self._cur.execute(sql, *args, **kwargs)
        finally:
            name = _SQL_NAMES.get(id(sql)) or sys._getframe(1).f_code.co_name.strip("_")
            _timed(name, (time.perf_counter() - t) * 1000)

    def __getattr__(self, name):
        return getattr(self._cur, name)


@app.middleware("http")
async def server_timing(request: Request, call_next):
    if not request.url.path.startswith("/api/"):
        return await call_next(request)
    timings: dict[str, float] = {}
    _timings.set(timings)
    t, c = time.perf_counter(), time.process_time()
    resp = await call_next(request)
    timings["total"] = (time.perf_counter() - t) * 1000
    timings["cpu"] = (time.process_time() - c) * 1000  # 整個程序的 CPU 時間（同時有其他請求時會一起算進來）
    resp.headers["Server-Timing"] = ", ".join(f"{k};dur={v:.1f}" for k, v in timings.items())
    return resp


# ── CDN 快取：同一版部署裡結果固定的 GET 請求由 Vercel CDN 直接回應，不再執行程式（省 CPU 時間）──
# Vercel 每次部署會清掉 CDN 快取，資料更新後不會拿到舊結果。查地址、點建物要記使用次數，不快取。
CDN_CACHED = (
    "/", "/stats", "/about", "/reports", "/common.css", "/charts.js", "/theme.js",
    "/favicon.ico", "/logo.png", "/favicon.png", "/apple-touch-icon.png",
    "/api/buildings", "/api/hazards", "/api/pick", "/api/suggest", "/api/dashboard", "/api/stats",
)
CDN_MAX_AGE = 86400


@app.middleware("http")
async def cdn_cache(request: Request, call_next):
    resp = await call_next(request)
    if request.method == "GET" and resp.status_code == 200 and request.url.path in CDN_CACHED:
        resp.headers["Vercel-CDN-Cache-Control"] = f"max-age={CDN_MAX_AGE}"  # 只給 Vercel CDN，瀏覽器看不到
    return resp


# 安全標頭：完整 CSP（內嵌腳本以 SHA-256 雜湊放行、不開 script unsafe-inline；僅允許國土測繪圖磚）、防點擊劫持與 MIME 嗅探
_INLINE_SCRIPT_RE = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", re.DOTALL | re.IGNORECASE)


def _build_csp() -> str:
    hashes: list[str] = []
    seen: set[str] = set()
    for name in ("index.html", "stats.html", "about.html", "reports.html"):
        html = (STATIC / name).read_text(encoding="utf-8")
        for body in _INLINE_SCRIPT_RE.findall(html):
            digest = base64.b64encode(hashlib.sha256(body.encode("utf-8")).digest()).decode("ascii")
            token = f"'sha256-{digest}'"
            if token not in seen:
                seen.add(token)
                hashes.append(token)
    script_src = " ".join(["'self'", *hashes])
    return "; ".join([
        "default-src 'self'",
        f"script-src {script_src}",
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data: blob: https://wmts.nlsc.gov.tw",
        "connect-src 'self' https://wmts.nlsc.gov.tw data: blob:",
        "worker-src 'self' blob:",
        "child-src 'self' blob:",
        "font-src 'self' data:",
        "object-src 'none'",
        "base-uri 'self'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    ])


SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": _build_csp(),
    "Referrer-Policy": "strict-origin-when-cross-origin",
}


@app.middleware("http")
async def security_headers(request: Request, call_next):
    resp = await call_next(request)
    for k, v in SECURITY_HEADERS.items():
        resp.headers.setdefault(k, v)
    return resp


def _cur():
    # DuckDB 連線不可跨執行緒共用，每個請求開 cursor
    return _TimedCursor(con.cursor())


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


# 圖示（LOGO 縮圖，app/static/*.png）
# 分頁圖示：LOGO 縮圖（favicon.ico 含 16／32／48／64px、favicon.png 64px，都由 logo.png 轉出）
@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return FileResponse(STATIC / "favicon.ico", media_type="image/x-icon",
                        headers={"Cache-Control": "public, max-age=86400"})


@app.get("/{name}.png", include_in_schema=False)
def static_png(name: str):
    if name not in ("logo", "favicon", "apple-touch-icon"):
        raise HTTPException(404)
    return FileResponse(STATIC / f"{name}.png", media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})


# ── 樓層回報：使用者覺得樓層有誤時送出 → 私人 repo 開 GitHub Issue（會寄信）＋ ntfy 推播；審核見 sitefloor.review ──
def _feedback_config() -> dict:
    """部署環境用 Vercel 環境變數（不放在公開程式碼裡）；本機用 data/state/notify.json。"""
    f = Path(__file__).resolve().parent.parent / "data" / "state" / "notify.json"
    cfg = json.loads(f.read_text()) if f.exists() else {}
    env = {"ntfy_server": "NTFY_SERVER", "ntfy_topic": "NTFY_TOPIC",
           "github_repo": "FEEDBACK_GITHUB_REPO", "github_token": "FEEDBACK_GITHUB_TOKEN"}
    out = {k: os.environ.get(e) or cfg.get(k) for k, e in env.items()}
    out["ntfy_server"] = out["ntfy_server"] or "https://ntfy.sh"
    return out


def _github_headers(cfg: dict) -> dict:
    return {"Authorization": f"Bearer {cfg['github_token']}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "site-investigation"}


def _post_json(url: str, payload: dict, headers: dict | None = None) -> bytes:
    data = json.dumps(payload, ensure_ascii=False).encode()
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.read()


@app.post("/api/feedback")
async def api_feedback(request: Request):
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "格式錯誤") from None
    if not isinstance(body, dict):
        raise HTTPException(400, "格式錯誤")
    try:
        fb = feedback.validate(body)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    cfg = _feedback_config()
    if not (cfg["github_repo"] and cfg["github_token"]) and not cfg["ntfy_topic"]:
        raise HTTPException(503, "回報功能尚未設定")
    # 送 GitHub、ntfy 是阻塞的網路請求（最長各 15 秒），放到執行緒裡跑，不卡住其他請求
    sent, number = await asyncio.to_thread(_send_feedback, fb, cfg)
    if not sent:
        raise HTTPException(502, "暫時無法送出，請稍後再試")
    return {"ok": True, "number": number}


def _issue_number(raw: bytes | None) -> int | None:
    """建立 Issue 的回應裡的編號；讀不到不算失敗（Issue 已經建好，重送會重複）。"""
    try:
        return int(json.loads(raw)["number"])
    except (TypeError, ValueError, KeyError):
        return None


def _send_feedback(fb: dict, cfg: dict) -> tuple[int, int | None]:
    """回報送到 GitHub Issue、ntfy；回傳（成功送出的管道數, Issue 編號）。"""
    msg = feedback.summary(fb, contact=False)  # 聯絡方式只進私人 GitHub Issue，不進部署紀錄與 ntfy
    print("[feedback]", msg.replace("\n", " | "))  # 也留在部署紀錄
    sent, number = 0, None
    if cfg["github_repo"] and cfg["github_token"]:
        try:
            raw = _post_json(f"https://api.github.com/repos/{cfg['github_repo']}/issues", feedback.issue(fb),
                             _github_headers(cfg))
            sent += 1
            number = _issue_number(raw)
        except OSError as e:
            print("[feedback] GitHub Issue 建立失敗：", e)
    if cfg["ntfy_topic"]:
        try:
            _post_json(cfg["ntfy_server"], {"topic": cfg["ntfy_topic"],
                                            "title": f"建物查詢平台：{feedback.KINDS[fb['kind']]}",
                                            "message": msg, "tags": ["memo"]})
            sent += 1
        except OSError as e:
            print("[feedback] ntfy 推播失敗：", e)
    return sent, number


# ── 回報處理進度（/reports）：讀私人 repo 的 Issue，只回傳可公開的欄位（見 feedback.public_reports） ──
REPORTS_MAX_AGE = 600  # 秒；CDN 與執行個體都快取，不會每個訪客都去問 GitHub
_reports: dict = {"at": float("-inf"), "items": None}


def _fetch_issues(cfg: dict) -> list[dict]:
    """最近 100 張 Issue（開啟與已關閉）。"""
    url = f"https://api.github.com/repos/{cfg['github_repo']}/issues?state=all&sort=created&direction=desc&per_page=100"
    with urllib.request.urlopen(urllib.request.Request(url, headers=_github_headers(cfg)), timeout=10) as r:
        return json.loads(r.read())


def _public_place(text: str) -> str:
    """地址 → 可公開的地點，只到路或巷。路名要在門牌資料裡查得到才顯示：地址是使用者自己填的，不能照抄。"""
    a = parse(text)
    roads = {r for (r,) in _cur().execute("SELECT road FROM roads WHERE county = ? AND town = ?",
                                          [a.county, a.town]).fetchall()}
    if not roads:
        return ""
    parts = split_base(a.base)
    if not parts or parts[0] not in roads:
        return f"{a.county}{a.town}"
    lane = re.match(r"\d+巷", parts[1] or "")
    return f"{a.county}{a.town}{parts[0]}{lane.group(0) if lane else ''}"


@app.get("/api/reports")
def api_reports():
    cfg = _feedback_config()
    if not (cfg["github_repo"] and cfg["github_token"]):
        raise HTTPException(503, "回報進度尚未設定")
    if time.monotonic() - _reports["at"] > REPORTS_MAX_AGE:
        try:
            issues = _fetch_issues(cfg)
        except (OSError, ValueError) as e:
            print("[reports] 讀取 GitHub Issue 失敗：", e)
            if _reports["items"] is None:
                raise HTTPException(502, "暫時讀不到處理進度，請稍後再試") from None
        else:
            src = _cur().execute("SELECT source FROM corrections").fetchall() if _has_table("corrections") else []
            live = feedback.live_numbers([s for (s,) in src])
            _reports.update(at=time.monotonic(), items=feedback.public_reports(issues, live, _public_place))
    return JSONResponse(_reports["items"], headers={"Vercel-CDN-Cache-Control": f"max-age={REPORTS_MAX_AGE}"})


@app.get("/reports")
def reports():
    return FileResponse(STATIC / "reports.html")


def _track(bg: BackgroundTasks | None, fields: dict[str, int], uid: str | None = None) -> None:
    """合併使用次數與建物熱度為單次 Upstash pipeline；經 FastAPI 呼叫時交由 BackgroundTasks 避免執行緒被凍結。"""
    if bg is not None:
        bg.add_task(usage.record_sync, fields, uid)
    else:
        usage.record(fields, uid)


@app.post("/api/event", status_code=204)
async def api_event(request: Request, bg: BackgroundTasks = None):
    """只發生在瀏覽器的動作（例：定位）：只收 usage.EVENTS 裡的名稱，只加次數。"""
    name = (await request.body()).decode(errors="ignore").strip()
    if name not in usage.EVENTS:
        raise HTTPException(400, "未知的事件")
    _track(bg, {f"ev:{name}": 1})


@app.get("/api/cron/weekly")
def api_cron_weekly(request: Request):
    """每週一由 Vercel Cron 呼叫（vercel.json）：上週使用統計推播到 ntfy。一週只送一次。
    有設 CRON_SECRET 時 Vercel 會帶 Authorization: Bearer <secret>；沒設時只接受 Vercel Cron 的 User-Agent。"""
    secret = os.environ.get("CRON_SECRET")
    ok = (hmac.compare_digest(request.headers.get("authorization", "").encode(), f"Bearer {secret}".encode()) if secret
          else request.headers.get("user-agent", "").startswith("vercel-cron"))
    if not ok:
        raise HTTPException(401)
    cfg = _feedback_config()
    if not cfg["ntfy_topic"]:
        raise HTTPException(503, "沒有設定推播頻道")
    end = usage.today()
    if usage.already_sent(end):
        return {"sent": False, "reason": "本週已送過或沒有設定 Upstash"}
    text = usage.summary(end)
    msg = {"topic": cfg["ntfy_topic"], "title": "建物查詢平台：上週使用統計", "message": text, "tags": ["bar_chart"]}
    email = os.environ.get("NOTIFY_EMAIL")  # 另由 ntfy 代寄 Email（信箱只放在部署環境變數；ntfy 要帳號權杖才能寄）
    if email:
        msg["email"] = email
    if token := os.environ.get("NTFY_TOKEN"):
        headers = {"Authorization": f"Bearer {token}"}
    else:
        headers = None
    try:
        _post_json(cfg["ntfy_server"], msg, headers)
    except urllib.error.HTTPError as e:
        if "email" not in msg:
            raise
        print("[cron] ntfy 拒絕代寄 Email，改送一般推播：", e.read().decode(errors="ignore")[:200])
        del msg["email"]
        email = None
        _post_json(cfg["ntfy_server"], msg, headers)
    usage.mark_sent(end)  # 送出成功才記下，失敗時下次排程或手動重試還會再送
    return {"sent": True, "email": bool(email)}


@app.get("/about")
def about():
    return FileResponse(STATIC / "about.html")


@app.get("/charts.js", include_in_schema=False)
def charts_js():
    return FileResponse(STATIC / "charts.js", media_type="text/javascript",
                        headers={"Cache-Control": "public, max-age=3600"})


@app.get("/theme.js", include_in_schema=False)
def theme_js():
    return FileResponse(STATIC / "theme.js", media_type="text/javascript",
                        headers={"Cache-Control": "public, max-age=3600"})


@app.get("/common.css", include_in_schema=False)
def common_css():
    return FileResponse(STATIC / "common.css", media_type="text/css",
                        headers={"Cache-Control": "public, max-age=3600"})


# 前端函式庫（MapLibre）自己放：不依賴第三方 CDN 的可用性與完整性。路徑帶版本號，內容固定，
# 瀏覽器快取一年、Vercel CDN 也快取（每次部署每個區域只有第一次會執行到這裡）
VENDOR = STATIC / "vendor"
VENDOR_TYPES = {".mjs": "text/javascript", ".css": "text/css"}


@app.get("/vendor/{pkg}/{name}", include_in_schema=False)
def vendor(pkg: str, name: str):
    f = VENDOR / pkg / name
    if f.suffix not in VENDOR_TYPES or f.resolve().parent.parent != VENDOR.resolve() or not f.is_file():
        raise HTTPException(404)
    return FileResponse(f, media_type=VENDOR_TYPES[f.suffix],
                        headers={"Cache-Control": "public, max-age=31536000, immutable",
                                 "Vercel-CDN-Cache-Control": "max-age=31536000"})


@app.get("/stats")
def stats_page():
    return FileResponse(STATIC / "stats.html")


@lru_cache(maxsize=512)
def _dashboard(county: str, town: str) -> dict | None:
    cur = _cur()
    area = (county or stats.NATION, town if county else "")
    if not cur.execute("SELECT 1 FROM stats_risk WHERE county = ? AND town = ? LIMIT 1", list(area)).fetchone():
        return None
    parent = None if area[0] == stats.NATION else (area[0], "") if area[1] else (stats.NATION, "")
    keys = [area] + ([parent] if parent else [])
    where = " OR ".join("(county = ? AND town = ?)" for _ in keys)
    args = [x for k in keys for x in k]
    price = cur.execute(f"SELECT county, town, grp, per, t, n, p25, p50, p75 FROM stats_price WHERE {where} "
                        "ORDER BY t", args).fetchall()

    def series(key, full):
        out: dict = {}
        for c, tw, g, per, t, n, p25, p50, p75 in price:
            if (c, tw) == key:
                out.setdefault(g, {}).setdefault(per, []).append(
                    [t.isoformat(), n, p25, p50, p75] if full else [t.isoformat(), n, p50])
        return out

    bldg: dict = {}
    for dim, bucket, n in cur.execute("SELECT dim, bucket, n FROM stats_bldg WHERE county = ? AND town = ?",
                                      list(area)).fetchall():
        bldg.setdefault(dim, {})[bucket] = n
    risk_cur = cur.execute(f"SELECT * FROM stats_risk WHERE {where}", args)
    risk_cols = [c[0] for c in risk_cur.description]
    risk_map: dict[tuple[str, str], dict] = {}
    for row in risk_cur.fetchall():
        rec = dict(zip(risk_cols, row))
        risk_map[(rec.pop("county"), rec.pop("town"))] = rec
    cov = {(k, c) for k, c in cur.execute("SELECT kind, county FROM risk_coverage").fetchall()}
    county_doors = dict(cur.execute(
        "SELECT county, doors FROM stats_risk WHERE town = '' AND county <> ?", [stats.NATION]).fetchall())

    def risk(key):
        """各項門牌數，加上算比例的分母 base：有這種圖資的縣市的門牌數（沒有圖資＝不知道，不是 0）。"""
        rec = risk_map.get(key)
        if rec is None:
            return None
        d = {k: (None if v is None or (isinstance(v, float) and math.isnan(v)) else int(v)) for k, v in rec.items()}
        base = {}
        for col, kind in stats.RISK_KINDS.items():
            if key[0] == stats.NATION:
                base[col] = sum(n for c, n in county_doors.items() if (kind, c) in cov) or None
            else:
                base[col] = d["doors"] if (kind, key[0]) in cov else None
            if base[col] is None:
                d[col] = None
        d["base"] = base
        return d

    rank = {c: i for i, c in enumerate(COUNTY_ORDER)}
    towns = [t for (t,) in cur.execute("SELECT town FROM stats_risk WHERE county = ? AND town <> '' ORDER BY doors DESC",
                                       [area[0]]).fetchall()] if area[0] != stats.NATION else []
    return {
        "county": area[0], "town": area[1], "parent": list(parent) if parent else None,
        "counties": sorted(county_doors, key=lambda c: rank.get(c, 99)), "towns": towns,
        "latest_trade": _latest_trade(),  # 已快取；不必每個區域重掃一次成交表
        "groups": stats.GROUPS, "buckets": stats.BUCKETS, "fire_far_m": stats.FIRE_FAR_M,
        "price": series(area, True), "parent_price": series(parent, False) if parent else None,
        "bldg": {dim: [[b, bldg.get(dim, {}).get(b, 0)] for b in order] for dim, order in stats.BUCKETS.items()},
        "risk": risk(area), "parent_risk": risk(parent) if parent else None,
    }


@app.get("/api/dashboard")
def api_dashboard(county: str = "", town: str = ""):
    """統計頁：一個區域（全國／縣市／鄉鎮）的房價走勢、建物分布、災害潛勢比例，附上一層區域做比較。"""
    if not _has_table("stats_price"):
        raise HTTPException(503, "統計資料尚未建立")
    out = _dashboard(county, town)
    if out is None:
        raise HTTPException(404, "找不到這個區域")
    return JSONResponse(out, headers={"Cache-Control": "public, max-age=3600"})


def _project_name(cur, county: str | None, town: str | None, bases: list[str], *, alias_only: bool = False) -> str | None:
    """從 bldg_names 補查建物／建案名稱（人工別名 > 實價預售建案 > OSM 名稱；不含僅供搜尋的飯店點位）。"""
    clean = [b for b in bases if b]
    if not county or not clean or not _has_table("bldg_names"):
        return None
    extra = " AND source = 'alias'" if alias_only else " AND source <> 'hotel'"
    row = cur.execute(
        f"""SELECT name FROM bldg_names
           WHERE county = ? AND (? IS NULL OR town = ?) AND list_contains(?, base){extra}
           ORDER BY source = 'alias' DESC, source = 'presale' DESC, n DESC LIMIT 1""",
        [county, town, town, clean],
    ).fetchone()
    return row[0] if row else None


def _uid_names(cur, uids: list[str]) -> dict[str, str]:
    """別名表直接指定給某棟建物的名稱（bldg_name_uid）：門牌對不到的建物用，優先於其他來源。"""
    if not uids or not _has_table("bldg_name_uid"):
        return {}
    # 表只有幾十筆：整張讀出來再篩，比把地圖上上萬個編號傳進 SQL 便宜
    want = set(uids)
    return {u: n for u, n in cur.execute("SELECT uid, name FROM bldg_name_uid").fetchall() if u in want}


@lru_cache(maxsize=1)
def _covered() -> set[str]:
    return {c for (c,) in _cur().execute(
        "SELECT county FROM addresses UNION SELECT county FROM trades").fetchall()}


MAX_QUERY = 200  # 查詢文字的長度上限；完整地址遠短於此，太長的數字會讓地址解析出錯


@app.get("/api/lookup")
def api_lookup(q: str, via: str | None = None, bg: BackgroundTasks = None):
    if len(q) > MAX_QUERY:
        raise HTTPException(400, f"輸入太長（上限 {MAX_QUERY} 字），請只填地址或建物名稱")
    cur = _cur()
    r = lookup(cur, q, covered=_covered(), use_osm_meta=_has_table("osm_meta"),
               has_price=_has_column("trades", "total_price"))
    uid = r.get("osm_uid") or r.get("bldg_uid")
    _track(bg, usage.lookup_fields(r, via), uid)  # 單次 pipeline 記每天各項次數與建物熱度（不記地址）
    # 建物資料一起回傳，網頁不用等查詢結果回來再發第二個請求
    try:
        bldg = _building(uid, risk=False) if uid else None  # 卡片用不到整棟的風險資訊與成交紀錄
    except HTTPException:
        bldg = None
    r["building"] = bldg
    if uid:
        _fill_from_building(r, uid)
    r["approx"] = _road_point(r) if r.get("lon") is None else None
    if not r.get("name") and uid and (fixed := _uid_names(cur, [uid]).get(uid)):
        r["name"] = fixed
    if not r.get("name"):
        tw = r.get("town") or ""
        norm = (r.get("normalized") or "").removeprefix(r.get("county") or "").removeprefix(tw)
        bases = [x for x in (norm, r.get("trades_base")) if x]
        if bldg and bldg.get("addresses") and tw:
            bases += [a.removeprefix(tw) for a in bldg["addresses"] if a.startswith(tw)]
        r["name"] = _project_name(cur, r.get("county"), tw or None, list(dict.fromkeys(bases))) or (bldg.get("name") if bldg else None)
    if not r.get("name"):  # 門牌沒連到有名稱的外框：門牌就是地標表那一個時用地標名稱
        r["name"] = landmarks.name_of(r.get("normalized"))
    return r


def _fill_from_building(r: dict, uid: str) -> None:
    """門牌自己沒有實價／使照時，屋齡、使用分區、用途改用同一棟其他門牌的（和點地圖建物看到的一致），
    並標明「同棟」。只補空的欄位；借用附近別棟門牌或整棟只有這一個門牌時不補。
    OSM 外框只對到這個門牌時，改用門牌所在的市府外框（bldg_uid）的門牌。
    臺中建物圖的「圖資更新年」不是屋齡，同棟有建築完成年時改用同棟的。"""
    weak_year = r.get("year_kind") == "圖資更新年"
    # 樓層未知時分不出棟內哪張使照、哪些成交是這棟的，不補面積；透天、農舍沒有公設比，不為它多查
    need_ratio = r.get("public_ratio") is None and not re.search("透天|農舍", r.get("btype") or "")
    need_area = r.get("floors_above") is not None and (
        need_ratio or (r.get("total_area") is None and r.get("county") in PERMIT_COUNTIES))
    if not weak_year and not need_area and all(r.get(k) is not None for k in ("year", "zoning", "usage")):
        return
    doors, note = _building_doors(uid, r.get("lon"), r.get("lat"))
    alt = r.get("bldg_uid")
    if (note or len(doors) < 2) and alt and alt != uid:
        doors, note = _building_doors(alt, r.get("lon"), r.get("lat"))
    if note or len(doors) < 2:
        return
    need_year = r.get("year") is None or weak_year
    if need_year or need_area:
        a = building_attrs(_cur(), doors, floors=r.get("floors_above"))  # 只取總樓層和本門牌相同的實價
        if need_year and a.get("year") is not None:
            r["year"], r["year_kind"] = a["year"], f"{a.get('year_kind') or '年份'}（同棟）"
        if need_area:
            for k, *subs in (("total_area", "total_area_note", "floor_areas"), ("public_ratio", "public_ratio_n")):
                if r.get(k) is None and a.get(k) is not None:
                    r.update({c: a.get(c) for c in (k, *subs)})
    if r.get("zoning") is None or r.get("usage") is None:
        risk = building_risk(_cur(), doors, r.get("floors_above"), None if r.get("year_kind") == "圖資更新年" else r.get("year"))
        if r.get("zoning") is None and risk.get("zoning") is not None:
            r["zoning"] = risk["zoning"]
        if r.get("usage") is None and risk.get("usage") is not None:
            r["usage"], r["usage_floors"] = risk["usage"], risk.get("usage_floors")
            r["usage_source"] = f"同棟{risk.get('usage_source') or ''}"


def _road_point(r: dict) -> dict | None:
    """沒有門牌座標時的概略位置（road_pts 表，sitefloor/road_pts.py），給地圖移過去用：
    同區同名道路的點；路名對不到時退到鄉鎮（road 為 None），取該區所有路段點的中位數，
    比行政區幾何中心更靠近市區（山地鄉的幾何中心常落在山裡）。都找不到回 None。"""
    county, town = r.get("county"), r.get("town")
    if not county or not town or not _has_table("road_pts"):
        return None
    base = (r.get("normalized") or "").removeprefix(county).removeprefix(town)
    p = split_base(base)
    cur = _cur()
    row = cur.execute("SELECT lon, lat FROM road_pts WHERE county = ? AND town = ? AND road = ? LIMIT 1",
                      [county, town, p[0]]).fetchone() if p else None
    road = p[0] if row else None
    if not row:
        row = cur.execute("SELECT median(lon), median(lat) FROM road_pts WHERE county = ? AND town = ?",
                          [county, town]).fetchone()
        if not row or row[0] is None:
            return None
    return {"lon": round(float(row[0]), 6), "lat": round(float(row[1]), 6), "road": road}


@lru_cache(maxsize=1)
def _suggester() -> Suggester | None:
    return Suggester(_cur()) if _has_table("roads") else None


@app.get("/api/suggest")
def api_suggest(q: str, limit: int = 8):
    """模糊搜尋：錯字、沒寫縣市區、只打一半都列出最接近的真實門牌（見 sitefloor/suggest.py）。"""
    if len(q) > MAX_QUERY:
        return []
    sg = _suggester()
    return sg.suggest(_cur(), q, min(limit, 20)) if sg else []


@app.get("/api/version")
def api_version():
    """部署的資料版本（最新一筆成交日期）：部署前檢查用來比對，避免拿舊資料蓋掉正式站。
    另附這個執行個體啟動多久、累計用了多少 CPU 時間（含啟動），用來估算雲端的 CPU 用量。"""
    return {"latest_trade": _latest_trade(), "uptime_s": round(time.monotonic() - _STARTED, 1),
            "cpu_s": round(time.process_time(), 2)}


@lru_cache(maxsize=1)
def _latest_trade() -> str | None:
    d = _cur().execute("SELECT max(trade_date) FILTER (WHERE trade_date <= current_date) FROM trades").fetchone()[0]
    return d.isoformat() if d else None


@app.get("/api/stats")
def api_stats():
    # coverage 表由 `python -m sitefloor.coverage` 預先算好
    rows = _cur().execute(
        "SELECT county, doors, by_trade, high_mid, any_floor FROM coverage ORDER BY doors DESC").fetchall()
    return [{"county": c, "addresses": n, "by_trade": round(t, 3), "high_mid": round(h, 3), "any_floor": round(a, 3)}
            for c, n, t, h, a in rows]


@lru_cache(maxsize=16)
def _has_column(table: str, col: str) -> bool:
    return bool(_cur().execute("SELECT count(*) FROM information_schema.columns WHERE table_name = ? AND column_name = ?",
                               [table, col]).fetchone()[0])


@lru_cache(maxsize=32)  # 部署後資料表固定不變
def _has_table(name: str) -> bool:
    return bool(_cur().execute(
        "SELECT count(*) FROM information_schema.tables WHERE table_name = ?", [name]).fetchone()[0])


MAX_BLDG_SPAN = 0.25  # 建物圖層的畫面範圍上限（度）；前端 zoom 15.5 以上才請求，正常畫面遠小於此


def _city_geo() -> str:
    """市府建物圖的外框在哪張表：部署檔另存依位置排序的 bldg_geo（buildings 不含外框）；直接讀資料庫時就是 buildings。"""
    return "bldg_geo" if _has_table("bldg_geo") else "buildings"


def _parse_bbox(bbox: str, span: float) -> tuple[float, float, float, float] | None:
    """解析 minlon,minlat,maxlon,maxlat。格式錯誤回 400；範圍顛倒、非有限數或超過 span 度回 None（呼叫端回空集合）。"""
    try:
        x0, y0, x1, y1 = map(float, bbox.split(","))
    except ValueError:
        raise HTTPException(400, "bbox 格式錯誤") from None
    if not all(map(math.isfinite, (x0, y0, x1, y1))) or not (x0 < x1 and y0 < y1) \
            or x1 - x0 > span or y1 - y0 > span:
        return None
    return x0, y0, x1, y1


def _feature_json(i: int, geom_json: str, **props) -> str:
    """直接組 GeoJSON Feature 字串，省去 shapely.to_geojson → json.loads → json.dumps 的雙重編解碼。"""
    p = json.dumps(props, ensure_ascii=False, separators=(",", ":"))
    return f'{{"type":"Feature","id":{i},"properties":{p},"geometry":{geom_json}}}'


def _minus_parts(g, parts: list):
    """外框扣掉分棟。OSM 外框偶爾自己打結，直接相減會丟例外、整個畫面都載不出來，所以先修正幾何。"""
    import shapely

    fix = {"method": "structure", "keep_collapsed": False}  # 只留面，不留尖刺變成的線段
    return shapely.difference(shapely.make_valid(g, **fix), shapely.union_all(shapely.make_valid(parts, **fix)))


def _ring_json(ring: list) -> str:
    """模型外框（一圈，或有中庭時 [外圈, 中庭…]）→ Polygon 字串；座標取 7 位小數（約 1 公分），回傳量小很多。"""
    rings = ring if isinstance(ring[0][0], list) else [ring]
    return json.dumps({"type": "Polygon", "coordinates": [[[round(x, 7), round(y, 7)] for x, y in r] for r in rings]},
                      separators=(",", ":"))


def _fc_response(feats: list[str], truncated: bool) -> Response:
    body = f'{{"type":"FeatureCollection","features":[{",".join(feats)}],"truncated":{"true" if truncated else "false"}}}'
    return Response(content=body, media_type="application/json")


@lru_cache(maxsize=1)  # 部署後固定不變；全臺只有幾千棟
def _prebuilt_hover_names() -> dict[str, str]:
    return dict(_cur().execute("SELECT uid, name FROM hover_names").fetchall())


def _hover_names(cur, box: list[float], osm_uids: list[str]) -> dict[str, str]:
    """地圖 Hover 用的建案名稱，排序和 _project_name 一樣（人工別名 > 實價預售建案 > OSM 名稱；不含僅供搜尋的飯店點位）。
    建庫時已先算好（names.build 的 hover_names 表），回傳全部；舊資料沒有這張表時才現查：
    市府建物圖用畫面範圍內的門牌，沒標名稱的 OSM 建物用 door_osm。"""
    if _has_table("hover_names"):
        return dict(_prebuilt_hover_names())
    if not _has_table("bldg_names"):
        return {}
    out = dict(cur.execute(f"""
        SELECT a.bldg_uid, arg_max(n.name, {NAME_RANK}) FROM addresses a
        JOIN bldg_names n USING (county, town, base)
        WHERE n.source <> 'hotel' AND a.bldg_uid IS NOT NULL
          AND a.lon BETWEEN ? AND ? AND a.lat BETWEEN ? AND ?
        GROUP BY 1""", box).fetchall())
    if osm_uids and _has_table("door_osm"):
        out.update(cur.execute(f"""
            SELECT o.osm_uid, arg_max(n.name, {NAME_RANK}) FROM door_osm o
            JOIN bldg_names n USING (county, town, base)
            WHERE n.source <> 'hotel' AND list_contains(?, o.osm_uid) GROUP BY 1""", [osm_uids]).fetchall())
    return out


def _edge_rows(sql: str, geoms: list, box: list[float], wkb: int) -> list[tuple]:
    """畫面範圍外、但和「跨出邊界的外框」重疊的建物。重疊時畫哪個要兩邊都看到才判斷得對：
    範圍只碰到園區外框的邊、沒包含裡面的塔樓時，整個園區會被畫成塔樓的高度。只用來判斷，不畫出來。
    sql：SELECT … WHERE {where}；wkb：外框在第幾欄。"""
    import shapely

    x0, x1, y0, y1 = box
    out = [g for g in geoms if g is not None and not g.is_empty
           and (g.bounds[0] < x0 or g.bounds[1] < y0 or g.bounds[2] > x1 or g.bounds[3] > y1)]
    if not out:
        return []
    a0, b0, a1, b1 = shapely.total_bounds(out)
    rows = _cur().execute(sql.format(where="""maxlon >= ? AND minlon <= ? AND maxlat >= ? AND minlat <= ? AND wkb IS NOT NULL
        AND NOT (maxlon >= ? AND minlon <= ? AND maxlat >= ? AND minlat <= ?)"""), [a0, a1, b0, b1, *box]).fetchall()
    if not rows:
        return []
    hit = shapely.STRtree(out).query(shapely.from_wkb([r[wkb] for r in rows]), predicate="intersects")[0]
    return [rows[i] for i in sorted({int(i) for i in hit})]


@app.get("/api/buildings")
def api_buildings(bbox: str = Query(..., description="minlon,minlat,maxlon,maxlat")):
    """地圖立體建物，OSM 建物（每棟分開）、市府建物圖、實價門牌方柱三種。
    OSM 與建物圖重疊時畫哪個：見 sitefloor/render.py resolve_overlaps。
    高度：一律 樓層×3.2m（樓層：實價優先，其次 OSM building:levels／建物圖）；不知道樓層才用 OSM height。
    例外：OSM 分棟（building:part）各用自己的高度；有手工模型的地標（sitefloor/models.py）
    與人工校正有填 height_m 的（一層很高的場館）用真實高度；大外框只是裙樓的分裙樓與塔樓畫（render.podiums）。"""
    xy = _parse_bbox(bbox, MAX_BLDG_SPAN)
    if xy is None:
        return {"type": "FeatureCollection", "features": [], "too_large": True}
    import shapely

    x0, y0, x1, y1 = xy
    box = [x0, x1, y0, y1]
    # 超過上限時先保留大棟的，順序固定：同一棟不會因為縮放、重新載入就換成別的外框
    big_first = "(maxlon - minlon) * (maxlat - minlat) DESC, uid"
    osm: list[tuple] = []  # (uid, floors, height, name, geom)
    real_h: dict[str, float] = {}
    trusted: set[str] = set()
    osm_only: set[str] = set()
    confirmed: set[str] = set()
    levels: dict[str, float] = {}
    roofs: dict[str, str] = {}
    # 同建照的附屬小外框：套繪圖記的是整張建照的最高樓層，不是它自己的，當成樓層未知（畫成矮的一層）
    annex = "coalesce(annex, false)" if _has_column("buildings", "annex") else "false"
    city_sql = f"SELECT uid, CASE WHEN {annex} THEN NULL ELSE floors_above END, source, wkb FROM {_city_geo()} WHERE {{where}}"
    in_box = "maxlon >= ? AND minlon <= ? AND maxlat >= ? AND minlat <= ? AND wkb IS NOT NULL"
    rows = _cur().execute(city_sql.format(where=in_box) + f" ORDER BY {big_first} LIMIT {MAX_BUILDINGS + 1}", box).fetchall()
    truncated = len(rows) > MAX_BUILDINGS
    city_rows = [(u, f, src, shapely.from_wkb(w)) for u, f, src, w in rows[:MAX_BUILDINGS]]
    osm_geoms: list = []
    n_osm = 0  # osm 前 n_osm 棟在畫面範圍內；後面的只用來判斷重疊
    has_osm = _has_table("osm_buildings")
    if has_osm:
        osm_sql = """
            SELECT uid, coalesce(curated_floors, trade_floors, permit_floors, levels), height, name, wkb, curated_height,
                   curated_floors IS NOT NULL, coalesce(curated_floors, trade_floors, permit_floors) IS NULL,
                   trade_floors IS NOT NULL AND permit_floors IS NOT NULL AND trade_floors = permit_floors, levels, """ + (
            "roof" if _has_column("osm_buildings", "roof") else "NULL") + """
            FROM osm_buildings WHERE {where}"""
        rows = _cur().execute(osm_sql.format(where=in_box) + f"""
            ORDER BY coalesce(curated_floors, trade_floors, permit_floors, levels) IS NULL,  -- 先保留知道樓層的
                     {big_first}
            LIMIT {MAX_BUILDINGS}""", box).fetchall()
        n_osm = len(rows)
        osm_geoms = [shapely.from_wkb(r[4]) for r in rows]
    # 先補範圍外的市府外框，再補和它們重疊的 OSM 建物：範圍外的外框要不要畫，也得看它裡面有哪些塔樓
    seen = {r[0] for r in city_rows}
    edge = _edge_rows(city_sql, [g for *_, g in city_rows] + osm_geoms, box, 3)
    city_rows += [(u, f, src, shapely.from_wkb(w)) for u, f, src, w in edge]
    if has_osm:
        rows += _edge_rows(osm_sql, [g for *_, g in city_rows] + osm_geoms, box, 4)
        osm = [(u, f, h, name, shapely.from_wkb(w)) for u, f, h, name, w, *_ in rows]
        real_h = {r[0]: r[5] for r in rows if r[5] is not None}  # 人工校正的實際高度
        # 人工校正或有手工模型的 OSM 建物一定畫，不被臺北建照外框蓋掉
        trusted = {r[0] for r in rows if r[6] or r[0] in MODELS}
        osm_only = {r[0] for r in rows if r[7]}  # 樓層只有 OSM 標註
        confirmed = {r[0] for r in rows if r[8]}  # 棟內實價與使用執照樓層一致
        levels = {r[0]: r[9] for r in rows if r[9] is not None}
        roofs = {r[0]: r[10] for r in rows if r[10]}
    podium = podiums(osm, levels, trusted | set(real_h) | part_parents(_cur()))  # 大外框只是裙樓、樓層卻是塔樓的
    city, drop_osm = resolve_overlaps(with_podium_floors(osm, podium), city_rows, set(MODELS), trusted, TP_PERMIT_SOURCE, osm_only, confirmed, STANDING)
    city = [c for c in city if c[0] in seen]  # 範圍外的到這裡只剩判斷用途，不畫
    shaped = [(o[0], roofs.get(o[0]), o[4], real_h.get(o[0]) or o[2]) for i, o in enumerate(osm)
              if i in drop_osm and (o[0] in PITCHED or o[0] in roofs)]  # 被市府外框取代、但有屋頂外型的
    drop_osm = set(drop_osm) | set(range(n_osm, len(osm)))
    names = _hover_names(_cur(), box, [o[0] for i, o in enumerate(osm) if i not in drop_osm and not o[3]])
    fixed = _uid_names(_cur(), [o[0] for o in osm] + [r[0] for r in city_rows])  # 別名表直接指定的優先
    names.update(fixed)
    # OSM 蓋掉市府外框時，建案名稱常掛在被蓋掉那棟的門牌上（例：預售建案的代表門牌）→ 借重疊最多的那棟
    named_city = [(names[u], g) for u, _, _, g in city_rows if u in names and g is not None and g.area]
    ctree = shapely.STRtree([g for _, g in named_city]) if named_city else None
    for i, (u, f, h, name, g) in enumerate(osm):
        if name or u in names or ctree is None or i in drop_osm or not g.area:
            continue
        hit = [(_inter_area(g, named_city[int(j)][1]), int(j))
               for j in ctree.query(g, predicate="intersects")]
        best = max(hit, default=None)
        if best and best[0] >= 0.5 * min(g.area, named_city[best[1]][1].area):
            names[u] = named_city[best[1]][0]
    osm = [(u, f, h, fixed.get(u) or name or names.get(u), g) for u, f, h, name, g in osm]
    feats: list[str] = []
    # OSM 分棟（building:part）：分棟各用自己的高度畫，外框只畫扣掉分棟的部分；有手工模型的地標
    # 塔樓改畫模型、外框剩下的部分不畫
    parts: dict[str, list] = defaultdict(list)
    if osm and _has_table("osm_parts"):
        uids = [o[0] for i, o in enumerate(osm) if i not in drop_osm]
        for uid, pu, lv, mlv, ph, mh, w in _cur().execute(
                "SELECT uid, parent_uid, levels, min_level, height, min_height, wkb FROM osm_parts "
                "WHERE list_contains(?, parent_uid)", [uids]).fetchall():
            if uid not in REPLACED_PARTS:
                parts[pu].append((lv, mlv, ph, mh, shapely.from_wkb(w), uid))
    # 分棟的人工校正：分棟用自己的編號，點了顯示分棟自己的樓層
    part_fix = dict(_cur().execute(
        "SELECT osm_uid, floors_above FROM corrections WHERE list_contains(?, osm_uid)",
        [[p[5] for ps in parts.values() for p in ps]]).fetchall()) if parts else {}
    for i, (u, f, h, name, g) in enumerate(osm):
        if i in drop_osm:
            continue
        for lv, mlv, ph, mh, pg, pu in parts.get(u, []):
            lv = part_fix.get(pu, lv)
            base, top = part_extent(lv, mlv, None if pu in part_fix else ph, mh, f)
            feats.append(_feature_json(len(feats), shapely.to_geojson(pg), uid=pu, parent=u, floors=lv or f,
                                       h=top, base=base, name=name, src="osm_part"))
        if u in MODELS:
            mf = f if f is not None else MODEL_FLOORS.get(u)
            segs = MODELS[u](g)
            total = max((z1 for *_, z1 in segs), default=None) if mf is None else None  # 樓層未知：整棟依總高上同一色
            for ring, z0, z1 in segs:
                feats.append(_feature_json(len(feats), _ring_json(ring), uid=u, floors=mf,
                                           h=round(z1, 2), base=round(z0, 2), ht=total, name=name, src="model"))
            continue
        if parts.get(u):
            g = _minus_parts(g, [p[4] for p in parts[u]])
            if g.is_empty or g.area == 0:
                continue
            if low := podium_under_parts(h, parts[u]):
                feats.append(_feature_json(len(feats), shapely.to_geojson(g), uid=u, floors=f, h=low, name=name, src="osm"))
                continue
        elif i in podium:
            lv, has_tower = podium[i]
            low = extrude_height(lv, None)
            feats.append(_feature_json(len(feats), shapely.to_geojson(g), uid=u, floors=f, h=low, name=name, src="osm"))
            if not has_tower:
                feats.append(_feature_json(len(feats), shapely.to_geojson(inner_tower(g)), uid=u, floors=f,
                                           h=extrude_height(f, h), base=low, name=name, src="osm"))
            continue
        segs = None
        if u in PITCHED and u not in parts:
            segs = PITCHED[u](g)
        elif u in roofs and u not in parts:
            segs = roof_segments(g, roofs[u], None if u in real_h else f, real_h.get(u) or h)
        if segs:
            for ring, z0, z1 in segs:
                feats.append(_feature_json(len(feats), _ring_json(ring), uid=u, floors=f, h=round(z1, 2), base=round(z0, 2),
                                           ht=real_h.get(u) or h, name=name, src="roof"))
            continue
        feats.append(_feature_json(len(feats), shapely.to_geojson(g), uid=u, floors=f,
                                   h=real_h.get(u) or extrude_height(f, h), name=name, src="osm"))
    # 市府外框查不到名稱時，借重疊最多且有名稱的 OSM 建物（場館、校舍、機關常因 OSM 沒樓層而被市府外框蓋掉）
    named_osm = [(o[3], o[4]) for o in osm if o[3] and o[4] is not None and o[4].area]
    otree = shapely.STRtree([g for _, g in named_osm]) if named_osm else None
    for u, f, g in city:
        cname = names.get(u)
        if not cname and otree is not None and g.area:
            hit = [(_inter_area(g, named_osm[int(j)][1]), int(j))
                   for j in otree.query(g, predicate="intersects")]
            best = max(hit, default=None)
            if best and best[0] >= 0.3 * g.area and best[0] >= 0.5 * min(g.area, named_osm[best[1]][1].area):
                cname = named_osm[best[1]][0]
        if segs := city_roof(g, f, shaped):
            for ring, z0, z1 in segs:
                feats.append(_feature_json(len(feats), _ring_json(ring), uid=u, floors=f, h=round(z1, 2), base=round(z0, 2),
                                           ht=f * FLOOR_M if f else None, name=cname, src="roof"))
            continue
        feats.append(_feature_json(len(feats), shapely.to_geojson(g), uid=u, floors=f,
                                   h=f * FLOOR_M if f else None, name=cname, src="city"))
    # 沒有任何外框的門牌：有實價總樓層就畫成小方柱
    # 門牌所在的 OSM 建物已經有樓層（會畫出來）才不畫方柱；樓層未知的 OSM 外框裡仍畫方柱
    in_osm = """AND NOT EXISTS (SELECT 1 FROM door_osm o JOIN osm_buildings ob ON ob.uid = o.osm_uid
        WHERE o.county = a.county AND o.town = a.town AND o.base = a.base
          AND coalesce(ob.curated_floors, ob.trade_floors, ob.permit_floors, ob.levels) IS NOT NULL)"""
    if _has_table("pillars"):  # 建庫時已算好（osm.PILLARS_SQL）
        pts = _cur().execute(f"""SELECT addr, lon, lat, floors FROM pillars
            WHERE lon BETWEEN ? AND ? AND lat BETWEEN ? AND ? LIMIT {MAX_BUILDINGS}""", [x0, x1, y0, y1]).fetchall()
    else:
        pts = _cur().execute(f"""
            SELECT a.county || a.town || a.base, avg(a.lon), avg(a.lat), any_value(t.floors)
            FROM addresses a JOIN door_trade t USING (county, town, base)
            WHERE a.bldg_uid IS NULL AND a.lon BETWEEN ? AND ? AND a.lat BETWEEN ? AND ? {in_osm if has_osm else ""}
            GROUP BY a.county, a.town, a.base LIMIT {MAX_BUILDINGS}
        """, [x0, x1, y0, y1]).fetchall()
    half = PILLAR_M / 2 / 111320
    drawn = [(o[4], o[1]) for i, o in enumerate(osm) if i not in drop_osm and o[1] is not None] + \
            [(g, f) for _, f, g in city if f is not None]
    dtree = shapely.STRtree([g for g, _ in drawn]) if drawn else None
    near = PILLAR_NEAR_M / 111320
    for addr, lon, lat, f in pts:
        if dtree is not None and any(abs(drawn[int(j)][1] - f) <= 1
                                     for j in dtree.query(shapely.Point(lon, lat), predicate="dwithin", distance=near)):
            continue
        dx = half / math.cos(math.radians(lat))
        ring = [[lon - dx, lat - half], [lon + dx, lat - half], [lon + dx, lat + half], [lon - dx, lat + half],
                [lon - dx, lat - half]]
        geom = json.dumps({"type": "Polygon", "coordinates": [ring]}, separators=(",", ":"))
        feats.append(_feature_json(len(feats), geom, uid=None, floors=f,
                                   h=f * FLOOR_M, addr=addr, pillar=True, src="pillar"))
    return _fc_response(feats, truncated)


# ── 災害潛勢圖層（sitefloor/risk.py 的 hazard_zones）：地圖上可開關，依畫面範圍回傳 ──
HAZARD_KINDS = ("flood500", "liquefaction", "fault", "landslide", "debris", "fire_station")
MAX_ZONES = 4000
MAX_ZONE_SPAN = 0.25  # 畫面範圍上限（度）；太大時前端請使用者放大


@app.get("/api/hazards")
def api_hazards(kind: str = Query(...), bbox: str = Query(..., description="minlon,minlat,maxlon,maxlat")):
    if kind not in HAZARD_KINDS:
        raise HTTPException(400, "未知的圖層")
    xy = _parse_bbox(bbox, MAX_ZONE_SPAN)
    if xy is None:
        return {"type": "FeatureCollection", "features": [], "too_large": True}
    x0, y0, x1, y1 = xy
    if not _has_table("hazard_zones"):
        return {"type": "FeatureCollection", "features": []}
    import shapely

    rows = _cur().execute(f"""
        SELECT value, rank, wkb FROM hazard_zones
        WHERE kind = ? AND maxlon >= ? AND minlon <= ? AND maxlat >= ? AND minlat <= ?
        ORDER BY rank DESC LIMIT {MAX_ZONES + 1}""", [kind, x0, x1, y0, y1]).fetchall()
    feats = [_feature_json(i, shapely.to_geojson(shapely.from_wkb(w)), value=v, rank=r)
             for i, (v, r, w) in enumerate(rows[:MAX_ZONES])]
    return _fc_response(feats, len(rows) > MAX_ZONES)


NEAR_DOOR_M = 100  # 建物沒有門牌時，用這個距離內最近的門牌判斷建物風險資訊


def _door_uids(uid: str) -> list[str]:
    """門牌要用哪些外框的：本身沒有門牌的臺北建照外框，用同一張建照其他外框的門牌
    （同一張建照常拆成好幾個外框，門牌點只會落在其中一個）。"""
    cur = _cur()
    if cur.execute("SELECT count(*) FROM addresses WHERE bldg_uid = ?", [uid]).fetchone()[0]:
        return [uid]
    try:
        same = cur.execute("""SELECT uid FROM buildings WHERE permit_no IS NOT NULL AND permit_no =
                              (SELECT permit_no FROM buildings WHERE uid = ?)""", [uid]).fetchall()
    except duckdb.BinderException:  # 舊資料沒有 permit_no 欄位
        return [uid]
    return [u for (u,) in same] or [uid]


def _building_doors(uid: str, lon, lat, *, uids: list[str] | None = None) -> tuple[list[tuple], str | None]:
    """棟內門牌（含座標），供建物風險資訊用；沒有就找 NEAR_DOOR_M 內最近的門牌。回傳 (門牌, 說明)。"""
    cur = _cur()
    if uid.startswith(OSM_TABLE) and uids is None:
        sql = """SELECT o.county, o.town, o.base, avg(a.lon) AS lon FROM door_osm o
                 LEFT JOIN addresses a USING (county, town, base) WHERE o.osm_uid = ? GROUP BY ALL LIMIT 200"""
        arg = uid
    else:
        sql = """SELECT county, town, base, avg(lon) AS lon FROM addresses WHERE list_contains(?, bldg_uid)
                 GROUP BY ALL LIMIT 200"""
        arg = uids if uids is not None else _door_uids(uid)
    doors = cur.execute(sql, [arg]).fetchall()
    if doors or lon is None or lat is None:
        return doors, None
    d = NEAR_DOOR_M / 111_000
    near = cur.execute("""
        SELECT county, town, base, lon FROM addresses
        WHERE lon BETWEEN ? AND ? AND lat BETWEEN ? AND ? AND town IS NOT NULL
        ORDER BY (lon - ?) * (lon - ?) * 0.82 + (lat - ?) * (lat - ?) LIMIT 1""",
        [lon - d, lon + d, lat - d, lat + d, lon, lon, lat, lat]).fetchone()
    if not near:
        return [], None
    return [near], f"這棟建物沒有門牌，建物風險資訊依最近的門牌（{near[1]}{near[2]}）判斷"


_LOCATION_RISK = (*RISK_HAZARDS, "fire_station", "fire_station_m", "hydrant_m", "hydrants_100m")


def _tp_build_permit(cur, permit_no: str | None) -> dict | None:
    """用臺北建照套繪圖的建照號（permit_no）查對應的使用執照（tp_build_permits）。"""
    if not permit_no or not _has_table("tp_build_permits"):
        return None
    r = cur.execute(
        """SELECT floors_below, structure, year, usage, usage_floors, zoning, town, base, permit_no, floors_above
           FROM tp_build_permits WHERE build_permit_no = ? LIMIT 1""",
        [permit_no],
    ).fetchone()
    if not r:
        return None
    cols = ("floors_below", "structure", "year", "usage", "usage_floors", "zoning", "town", "base", "permit_no", "floors_above")
    return {k: (None if isinstance(v, float) and math.isnan(v) else v) for k, v in zip(cols, r)}


def _merge_attrs(out: dict, attrs: dict, *, keep_permit: bool = False) -> None:
    """棟內門牌的實價登錄／使照蓋過建物圖的構造、型態、年份、地下樓層（和查地址同優先序）；人工校正的不動。
    keep_permit：建照號已精確對到本棟使照時，不被同址其他較新使照的地下樓層／竣工年蓋掉。"""
    attrs = dict(attrs)
    if out.get("year") is not None and (out.get("source") == "人工校正" or out.get("year_kind") == "竣工年（人工校正）"
                                        or (keep_permit and attrs.get("year_kind") == "竣工年（使照）")):
        attrs.pop("year", None)
        attrs.pop("year_kind", None)
    if out.get("floors_below") is not None and (out.get("source") == "人工校正" or keep_permit):
        attrs.pop("floors_below", None)
    if keep_permit and out.get("total_area") is not None:
        for k in ("total_area", "total_area_note", "floor_areas"):
            attrs.pop(k, None)
    # 實價只有無資訊的「其他」時，不蓋掉 OSM 或建物圖已有的具體型態
    if attrs.get("btype") == "其他" and out.get("btype") and out.get("btype") != "其他":
        attrs.pop("btype", None)
        attrs.pop("btype_source", None)
    out.update(attrs)


def _with_risk(out: dict, *, uids: list[str] | None = None,
               permit_doors: list[tuple] | None = None, keep_permit: bool = False) -> dict:
    doors, note = _building_doors(out["uid"], out.get("lon"), out.get("lat"), uids=uids)
    # 建照套繪圖無門牌點位但使照有核准門牌時，不用跨街最近門牌、改用使照門牌查災害與消防（不拿該址的實價／他照蓋掉本棟）
    used_permit_door = False
    if (note or not doors) and permit_doors:
        doors, note = permit_doors, None
        used_permit_door = True
    if not note and not used_permit_door:  # 棟內門牌的構造、型態、年份、地下樓層（借用最近門牌時不套，那不是這棟的）
        min_year = out.get("year") if out.get("year_kind") in ("建照年", "竣工年（使照）", "竣工年（人工校正）") else None
        _merge_attrs(out, building_attrs(_cur(), doors, floors=out.get("floors_above"), min_year=min_year),
                     keep_permit=keep_permit)
    risk_data = building_risk(_cur(), doors, out.get("floors_above"), None if out.get("year_kind") == "圖資更新年" else out.get("year"))
    if note:
        # 借用附近別棟門牌時，只取位置性的災害與消防防護，不把別棟的用途、分區、鄰棟距、工廠錯套到本棟
        risk_data = {k: v for k, v in risk_data.items() if k in _LOCATION_RISK}
    elif keep_permit:
        for k in ("usage", "usage_floors", "usage_source", "zoning"):
            if out.get(k) is not None and (used_permit_door or risk_data.get(k) is None):
                risk_data.pop(k, None)
    out.update(risk_data)
    out.update(firecode.required(out.get("floors_above")))
    out["shed_flag"] = firecode.shed(out.get("structure"), out.get("floors_above"), out.get("btype"), out.get("usage"),
                                     out.get("factory_n"))
    towns = [d[1] for d in doors if d[1]]
    if not out.get("town") and towns:  # 價格圖比較同鄉鎮行情用
        counts: dict[str, int] = {}
        for t in towns:
            counts[t] = counts.get(t, 0) + 1
        top = max(counts.values())
        out["town"] = min(t for t, c in counts.items() if c == top)
    if note:
        out["risk_note"] = note
    elif not used_permit_door:  # 棟內門牌的成交紀錄（借用最近門牌或僅使照門牌時不列）
        out["trades"] = trade_records(_cur(), [(d[0], d[1] or "", d[2]) for d in doors],
                                      has_price=_has_column("trades", "total_price"))
    return out


_CONF_RANK = {"高": 0, "中": 1, "低": 2}


def _floors_from_doors(full_addrs: list[str]) -> dict | None:
    """建物本身沒有樓層時，改查它的門牌（和地址查詢同一套：使用執照、同棟、同巷推估…），
    取信心最高、其次最多門牌一致的結果。讓「點地圖建物」和「查該地址」看到的樓層一致。"""
    if not full_addrs:
        return None
    import pandas as pd

    res = lookup_many(_cur(), full_addrs, covered=_covered(), use_osm_meta=_has_table("osm_meta"))
    res = res[res.floors_above.notna() & res.confidence.isin(list(_CONF_RANK))]
    if res.empty:
        return None
    res = res.assign(rank=res.confidence.map(_CONF_RANK))
    best = res[res["rank"] == res["rank"].min()]
    floors = best.floors_above.mode().max()
    r = best[best.floors_above == floors].iloc[0]
    n = int((best.floors_above == floors).sum())
    return {"floors_above": int(floors), "floors_below": None if pd.isna(r.floors_below) else int(r.floors_below),
            "source": f"依門牌查詢：{r.source}", "confidence": r.confidence,
            "note": f"這棟建物本身沒有樓層資料，改用棟內門牌查詢（{n}/{len(full_addrs)} 個門牌）"}


def _osm_part(uid: str, risk: bool = True) -> dict:
    """OSM 分棟（building:part）：樓層用分棟自己的（人工校正優先），門牌與風險資訊用所在建物的。"""
    cur = _cur()
    r = cur.execute("SELECT parent_uid, levels FROM osm_parts WHERE uid = ?", [uid]).fetchone()
    if not r:
        raise HTTPException(404)
    parent, levels = r
    out = _osm_building(parent, risk)
    fix = cur.execute("SELECT floors_above, floors_below, year, source, note FROM corrections WHERE osm_uid = ?",
                      [uid]).fetchone()
    pname = out.get("name") or ""
    if fix:
        out.update(floors_above=fix[0], floors_below=fix[1] if fix[1] is not None else out.get("floors_below"),
                   year=fix[2] if fix[2] is not None else out.get("year"),
                   year_kind="竣工年（人工校正）" if fix[2] is not None else out.get("year_kind"),
                   source="人工校正", note="；".join(x for x in (fix[4], fix[3]) if x))
    else:
        out.update(floors_above=levels, source="OpenStreetMap 分棟",
                   note=f"{pname}的分棟（OSM building:part）；整棟資料請點主體")
    out.update(uid=uid, parent_uid=parent)
    return out


def _overlap_city(cur, uid: str) -> list[tuple[float, str, bool]]:
    """和 OSM 建物重疊、且重疊達較小一方一半以上的市府外框，重疊大的在前：(重疊面積, uid, 是否為同一棟)。
    同一棟＝重疊各佔雙方一半以上；只滿足「較小一方」時可能是一個大外框蓋住好幾棟。"""
    import shapely

    if not _has_table("buildings"):
        return []
    r = cur.execute("""SELECT wkb, minlon, maxlon, minlat, maxlat FROM osm_buildings
                       WHERE uid = ? AND wkb IS NOT NULL""", [uid]).fetchone()
    if not r:
        return []
    g = shapely.from_wkb(r[0])
    if not g.area:
        return []
    cands = []
    for cu, w in cur.execute(f"""SELECT uid, wkb FROM {_city_geo()} WHERE wkb IS NOT NULL
                               AND maxlon >= ? AND minlon <= ? AND maxlat >= ? AND minlat <= ?""", r[1:]).fetchall():
        cg = shapely.from_wkb(w)
        a = _inter_area(g, cg) if cg.area else 0
        if a and a >= 0.5 * min(g.area, cg.area):
            cands.append((a, cu, a >= 0.5 * max(g.area, cg.area)))
    return sorted(cands, reverse=True)


def _overlap_city_name(cur, uid: str, cands: list | None = None) -> str | None:
    """OSM 建物自己的門牌查不到名稱時，借重疊最多、且有名稱的市府外框（和地圖 Hover 同一規則）。
    建案名稱常掛在被 OSM 蓋掉的那棟的門牌上（例：預售建案的代表門牌）。"""
    cands = _overlap_city(cur, uid) if cands is None else cands
    fixed = _uid_names(cur, [cu for _, cu, _ in cands])
    for _, cu, _ in cands:
        if cu in fixed:
            return fixed[cu]
        doors = cur.execute("SELECT DISTINCT county, town, base FROM addresses WHERE list_contains(?, bldg_uid)",
                            [_door_uids(cu)]).fetchall()
        by_town: dict[tuple, list[str]] = defaultdict(list)
        for county, town, base in doors:
            by_town[(county, town)].append(base)
        for (county, town), bases in by_town.items():
            if name := _project_name(cur, county, town, bases):
                return name
    return None


def _overlap_osm_name(cur, uid: str) -> str | None:
    """市府建物外框查不到名稱時，借重疊最多且有名稱的 OSM 建物（和地圖 Hover 同一規則）。"""
    import shapely

    # 先用編號查範圍，再依範圍取外框：兩張表各用自己的排序，不必整張掃
    r = cur.execute("SELECT minlon, minlat, maxlon, maxlat FROM buildings WHERE uid = ?", [uid]).fetchone()
    r = r and cur.execute(f"""SELECT wkb, minlon, maxlon, minlat, maxlat FROM {_city_geo()} WHERE wkb IS NOT NULL
                              AND minlon = ? AND minlat = ? AND maxlon = ? AND maxlat = ? AND uid = ?""", [*r, uid]).fetchone()
    if not r:
        return None
    g = shapely.from_wkb(r[0])
    if not g.area:
        return None
    rows = cur.execute("""SELECT uid, name, wkb FROM osm_buildings
                          WHERE wkb IS NOT NULL
                            AND maxlon >= ? AND minlon <= ? AND maxlat >= ? AND minlat <= ?""", r[1:]).fetchall()
    fixed = _uid_names(cur, [u for u, _, _ in rows])
    best: tuple[float, str] | None = None
    for ou, oname, w in rows:
        label = fixed.get(ou) or oname
        if not label:
            continue
        og = shapely.from_wkb(w)
        a = _inter_area(g, og) if og.area else 0
        if a and a >= 0.3 * g.area and a >= 0.5 * min(g.area, og.area):
            if best is None or a > best[0]:
                best = (a, label)
    return best[1] if best else None


def _osm_building(uid: str, risk: bool = True) -> dict:
    cur = _cur()
    osm_tbl = "osm_meta" if _has_table("osm_meta") else "osm_buildings"
    r = cur.execute(f"""SELECT uid, name, building, levels, trade_floors, height,
                       (minlon + maxlon) / 2, (minlat + maxlat) / 2, curated_floors, permit_floors
                       FROM {osm_tbl} WHERE uid = ?""", [uid]).fetchone()
    if not r:
        if cur.execute("SELECT count(*) FROM osm_parts WHERE uid = ?", [uid]).fetchone()[0]:
            return _osm_part(uid, risk)
        raise HTTPException(404)
    u, name, osm_btype_raw, levels, tf, h, lon, lat, cf, pf = r
    door_rows = cur.execute(
        "SELECT county, town, base, count(*) OVER () FROM door_osm WHERE osm_uid = ? ORDER BY 2, 3 LIMIT 30",
        [uid]).fetchall()
    addrs = [t + b for _, t, b, _ in door_rows]
    n = int(door_rows[0][3]) if door_rows else 0
    county = door_rows[0][0] if door_rows else None
    if door_rows and county:
        bases = [b for _, _, b, _ in door_rows]
        if not name:
            name = _project_name(cur, county, door_rows[0][1], bases)
        elif (alias := _project_name(cur, county, door_rows[0][1], bases, alias_only=True)) and alias not in name:
            name = f"{alias}（{name}）"
    # OSM 外框只對到 0～1 個門牌、同一棟的市府外框門牌較多時（門牌點常落在兩個外框不重疊的那一塊），
    # 改用市府外框的門牌：同棟門牌、構造、屋齡、用途、分區才不會整片空白（和查地址看到的一致）
    city_uids = None
    cands = _overlap_city(cur, uid) if n <= 1 or not name else []
    if n <= 1:
        for _, cu, same in cands:
            if not same:
                continue
            uids = _door_uids(cu)
            rows = cur.execute("""SELECT county, town, base, count(*) OVER () FROM addresses
                                  WHERE list_contains(?, bldg_uid) GROUP BY ALL ORDER BY 2, 3 LIMIT 30""",
                               [uids]).fetchall()
            if rows and int(rows[0][3]) > n:
                door_rows, city_uids = rows, uids
                addrs = [t + b for _, t, b, _ in rows]
                n = int(rows[0][3])
                county = rows[0][0]
                if not name:
                    name = _project_name(cur, county, rows[0][1], [b for _, _, b, _ in rows])
                break
    if not name:
        name = _overlap_city_name(cur, uid, cands)
    if fixed := _uid_names(cur, [uid]).get(uid):  # 別名表直接指定這棟：優先，OSM 原名放括號
        name = fixed if not r[1] or fixed in r[1] else f"{fixed}（{r[1]}）"
    below = year = None
    if cf is not None:  # 人工校正的地下樓層、竣工年
        below, year = cur.execute(
            "SELECT max(floors_below), max(year) FROM corrections WHERE osm_uid = ?", [uid]).fetchone()
    src = ("人工校正" if cf is not None else "實價登錄（棟內門牌）" if tf is not None
           else "使用執照（棟內門牌）" if pf is not None
           else "地標資料" if levels is None and u in MODEL_FLOORS else "人工補畫外框" if u.startswith("cur:") else "OpenStreetMap")
    known_floors = next((x for x in (cf, tf, pf, levels, MODEL_FLOORS.get(u)) if x is not None), None)
    note = ([] if known_floors is not None
            else ["沒有公開的樓層資料（地圖依外型畫，分段高度為近似值）"] if u in MODELS
            else ["OSM 有這棟的外框，但沒有樓層資料（地圖畫成灰色）"])
    if name:
        note.append(name)
    if levels is not None and tf is not None and levels != tf:
        note.append(f"OSM 標 {levels} 層、實價登錄 {tf} 層，採實價登錄")
    if osm_btype_raw == "construction":
        note.append("OSM 標為施工中" + ("，樓層是規劃值" if src == "OpenStreetMap" and levels is not None else ""))
    if h is not None:
        note.append(f"OSM 標高 {h:g} m（地圖高度統一用 樓層×3.2m）")
    ob = osm_btype(osm_btype_raw)
    out = {"uid": u, "source": src, "floors_above": known_floors, "floors_below": below,
           "structure": None, "btype": ob, "btype_source": "OSM" if ob else None, "year": year,
           "year_kind": "竣工年（人工校正）" if year is not None else None, "lon": lon, "lat": lat, "addresses": addrs, "n_units": n,
           "note": "；".join(note), "osm": True, "county": county, "name": name}
    # 有手工模型的地標：外型與高度是照實物畫的，不拿附近門牌的推估樓層蓋上去（地圖 Hover 也是顯示樓層未知）
    if known_floors is None and u not in MODELS:
        full = [c + t + b for c, t, b, _ in door_rows]
        if d := _floors_from_doors(full):
            out.update({k: d[k] for k in ("floors_above", "floors_below", "source")})
            out["note"] = "；".join(x for x in [d["note"], name] if x)
    if city_uids is not None:
        out["note"] = "；".join(x for x in [out["note"], "門牌依重疊的市府建物外框"] if x)
    return _with_risk(out, uids=city_uids) if risk else out


@app.get("/api/building/{uid}")
def api_building(uid: str, bg: BackgroundTasks = None):
    _track(bg, {"building": 1}, uid)
    return _building(uid)


_BLDG_COLS = ("uid", "county", "source", "floors_above", "floors_below", "structure", "btype",
              "year", "year_kind", "lon", "lat")


def _building(uid: str, risk: bool = True) -> dict:
    """建物資料；risk＝一併算建物風險資訊與棟內成交紀錄（點地圖建物時要，查地址時卡片用門牌自己的）。"""
    if uid.startswith(OSM_TABLE):
        return _osm_building(uid, risk)
    cur = _cur()
    has_annex = _has_column("buildings", "annex")
    has_pno = _has_column("buildings", "permit_no")
    extra_cols = (", annex" if has_annex else "") + (", permit_no" if has_pno else "")
    row = cur.execute(f"""SELECT uid, county, source, floors_above, floors_below, structure, btype,
                          year, year_kind, lon, lat{extra_cols} FROM buildings WHERE uid = ?""", [uid]).fetchone()
    if row is None:
        raise HTTPException(404)
    idx = len(_BLDG_COLS)
    is_annex = bool(row[idx]) if has_annex else False
    if has_annex:
        idx += 1
    permit_no = row[idx] if has_pno else None
    uids = _door_uids(uid)
    door_rows = cur.execute("""
        SELECT county, town, base, count(*) OVER () FROM addresses
        WHERE list_contains(?, bldg_uid) GROUP BY county, town, base ORDER BY 2, 3 LIMIT 30
    """, [uids]).fetchall()
    addrs = [t + b for _, t, b, _ in door_rows]
    n = int(door_rows[0][3]) if door_rows else 0
    out = {k: (None if isinstance(v, float) and math.isnan(v) else v) for k, v in zip(_BLDG_COLS, row)}
    out["btype_source"] = "建物圖資" if out.get("btype") else None
    if out.get("year") is None:
        out["year_kind"] = None
    # 臺北建照套繪圖以建照號精確對應使用執照（補上地下樓層、竣工年、用途、逐層用途、使用分區與無門牌建物的使照門牌）
    bp = _tp_build_permit(cur, permit_no) if not is_annex else None
    permit_doors: list[tuple] | None = None
    if bp:
        if bp["floors_below"] is not None:
            out["floors_below"] = bp["floors_below"]
        if bp["structure"] and not out.get("structure"):
            out["structure"] = bp["structure"]
        if bp["year"] is not None and (out.get("year") is None or out.get("year_kind") == "建照年"):
            out["year"], out["year_kind"] = bp["year"], "竣工年（使照）"
        if bp["usage"]:
            out["usage"], out["usage_source"] = bp["usage"], "使用執照"
            out["usage_floors"] = None if taller_permit(bp["floors_above"], out.get("floors_above")) else bp["usage_floors"]
        if bp["zoning"]:
            out["zoning"] = bp["zoning"]
        out.update(permit_total(cur, out["county"], bp["permit_no"]))
        if not addrs and bp["town"] and bp["base"]:
            addrs = [bp["town"] + bp["base"]]
            n = 1
            out["town"] = bp["town"]
            permit_doors = [(out["county"], bp["town"], bp["base"], out.get("lon"))]
    name = _uid_names(cur, [uid]).get(uid) or (
        _project_name(cur, out.get("county"), door_rows[0][1], [b for _, _, b, _ in door_rows]) if door_rows else None)
    if not name and _has_table("osm_buildings"):
        name = _overlap_osm_name(cur, uid)
    out.update(addresses=addrs, n_units=n, name=name)
    if is_annex:
        out["note"] = (f"同一張建照拆出來的附屬小外框；套繪圖記的 {out['floors_above']} 層是整張建照的最高樓層，"
                       "不是這塊的樓層")
        out["floors_above"] = None
        if risk:
            out = _with_risk(out, uids=uids)
            for k in ("total_area", "total_area_note", "floor_areas"):  # 整張使照的合計，不是這塊小外框的
                out.pop(k, None)
        return out
    if out.get("floors_above") is None:
        full = [c + t + b for c, t, b, _ in door_rows]
        if d := _floors_from_doors(full):
            out.update({k: d[k] for k in ("floors_above", "floors_below", "source")})
            out["note"] = d["note"]
    return _with_risk(out, uids=uids, permit_doors=permit_doors, keep_permit=bool(bp)) if risk else out


# ── 用選的查地址：縣市 → 鄉鎮市區 → 路街 → 巷弄 → 門牌號 ──
# 門牌來源＝門牌點位 ∪ 實價登錄（沒有點位的縣市也能選）；has＝這個門牌自己有實價登錄


COUNTY_ORDER = ["基隆市", "臺北市", "新北市", "桃園市", "新竹市", "新竹縣", "苗栗縣", "臺中市", "彰化縣", "南投縣",
                "雲林縣", "嘉義市", "嘉義縣", "臺南市", "高雄市", "屏東縣", "宜蘭縣", "花蓮縣", "臺東縣", "澎湖縣",
                "金門縣", "連江縣"]


@lru_cache(maxsize=4)
def _counties() -> list[dict]:
    if _has_table("pick_towns"):
        rows = _cur().execute("SELECT county, count(*) FROM pick_towns GROUP BY 1").fetchall()
    else:
        rows = _cur().execute("""
            SELECT county, count(DISTINCT town) FROM (
                SELECT county, town FROM addresses UNION ALL SELECT county, town FROM door_trade)
            WHERE town IS NOT NULL GROUP BY 1""").fetchall()
    rank = {c: i for i, c in enumerate(COUNTY_ORDER)}
    return [{"name": c, "n": n} for c, n in sorted(rows, key=lambda r: rank.get(r[0], 99))]


@lru_cache(maxsize=32)
def _towns(county: str) -> list[dict]:
    if _has_table("pick_towns"):
        rows = _cur().execute(
            "SELECT town, n FROM pick_towns WHERE county = ? ORDER BY n DESC", [county]).fetchall()
    else:
        rows = _cur().execute("""
            SELECT town, count(DISTINCT base) FROM (
                SELECT town, base FROM addresses WHERE county = ? UNION ALL
                SELECT town, base FROM door_trade WHERE county = ?)
            WHERE town IS NOT NULL GROUP BY 1 ORDER BY 2 DESC""", [county, county]).fetchall()
    return [{"name": t, "n": n} for t, n in rows]


@lru_cache(maxsize=16)
def _doors(county: str, town: str) -> list[dict]:
    rows = _cur().execute("""
        SELECT d.base, t.base IS NOT NULL FROM (
            SELECT DISTINCT base FROM addresses WHERE county = ? AND town = ?
            UNION SELECT base FROM door_trade WHERE county = ? AND town = ?) d
        LEFT JOIN door_trade t ON t.county = ? AND t.town = ? AND t.base = d.base""",
        [county, town] * 3).fetchall()
    out = []
    for base, has in rows:
        p = split_base(base)
        if not p:  # 地號、中文數字等不規則門牌不列
            continue
        road, lane, num, sub, near = p
        label = ("臨" if near else "") + str(num) + (f"之{sub}" if sub else "")
        out.append({"road": road, "lane": lane, "num": label, "base": base, "has": has, "key": (num, sub, near)})
    out.sort(key=lambda d: d["key"])
    return out


def _lane_key(lane: str):
    return [int(x) for x in re.findall(r"\d+", lane)] or [-1]


@app.get("/api/pick")
def api_pick(county: str = "", town: str = "", road: str = "", lane: str | None = None):
    """依已選的層級回傳下一層選項。lane=""（空字串）代表沿路門牌（不在巷弄內）。"""
    if not county:
        return {"level": "county", "items": _counties()}
    if not town:
        return {"level": "town", "items": _towns(county)}
    doors = _doors(county, town)
    if not road:
        cnt: dict[str, list[int]] = {}
        for d in doors:
            c = cnt.setdefault(d["road"], [0, 0])
            c[0] += 1
            c[1] += d["has"]
        items = [{"name": r, "n": n, "has": h} for r, (n, h) in cnt.items()]
        return {"level": "road", "items": sorted(items, key=lambda x: -x["n"])}
    doors = [d for d in doors if d["road"] == road]
    if lane is None:
        lanes: dict[str, list[int]] = {}
        for d in doors:
            c = lanes.setdefault(d["lane"], [0, 0])
            c[0] += 1
            c[1] += d["has"]
        if len(lanes) > 1:
            items = [{"name": ln, "n": n, "has": h} for ln, (n, h) in lanes.items()]
            return {"level": "lane", "items": sorted(items, key=lambda x: _lane_key(x["name"]))}
        lane = next(iter(lanes), "")
    items = [{"name": d["num"], "base": d["base"], "has": d["has"]} for d in doors if d["lane"] == lane]
    return {"level": "door", "lane": lane, "items": items}


def _guess_col(df: pd.DataFrame) -> str:
    for c in df.columns:
        if "地址" in str(c) or "門牌" in str(c):
            return c
    # 否則取「最像地址」的欄：含「號」比例最高
    return max(df.columns, key=lambda c: df[c].astype(str).str.contains("號").mean())


@app.post("/api/batch")
async def api_batch(file: UploadFile, column: str | None = None):
    if not BATCH_ENABLED:
        raise HTTPException(503, "整批查詢暫停服務")
    raw = await file.read(BATCH_MAX_BYTES + 1)
    if len(raw) > BATCH_MAX_BYTES:
        raise HTTPException(413, f"檔案太大，上限 {BATCH_MAX_BYTES // 1024 // 1024} MB")
    # 讀檔、查詢、寫 Excel 都是阻塞的運算，放到執行緒裡跑，不卡住其他請求
    return await asyncio.to_thread(_batch, raw, file.filename or "input", column)


def _read_table(raw: bytes, name: str) -> pd.DataFrame:
    """讀上傳的 Excel／CSV；讀不了或沒有欄位回 400。"""
    import pandas as pd

    try:
        if name.lower().endswith((".xlsx", ".xls")):
            df = pd.read_excel(io.BytesIO(raw), dtype=str)
        else:
            try:
                df = pd.read_csv(io.BytesIO(raw), dtype=str, encoding="utf-8-sig")
            except UnicodeDecodeError:
                df = pd.read_csv(io.BytesIO(raw), dtype=str, encoding="cp950")
    except Exception as e:  # noqa: BLE001 — 壞檔的例外種類很多（zip、xlrd、CSV 解析、編碼）
        print("[batch] 讀檔失敗：", type(e).__name__, e)
        raise HTTPException(400, "無法讀取檔案，請確認是 Excel（.xlsx）或 CSV") from None
    if df.empty:  # 沒有欄位，或只有標題列
        raise HTTPException(400, "檔案裡沒有資料")
    return df


def _batch(raw: bytes, name: str, column: str | None) -> StreamingResponse:
    import pandas as pd

    df = _read_table(raw, name)
    if len(df) > BATCH_MAX_ROWS:
        raise HTTPException(413, f"一次最多 {BATCH_MAX_ROWS:,} 筆，這個檔案有 {len(df):,} 筆，請分批上傳")
    col = column or _guess_col(df)
    if col not in df.columns:
        raise HTTPException(400, f"找不到欄位：{col}")
    res = lookup_many(_cur(), df[col].fillna("").tolist())
    usage.record({"batch": 1, "batch_rows": len(df)})
    add = res[[k for k in COLUMNS if k != "input"]].rename(columns=COLUMNS)
    out = pd.concat([df.reset_index(drop=True), add], axis=1)
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as w:
        out.to_excel(w, index=False, sheet_name="結果")
        summary = res.confidence.value_counts().rename_axis("信心").reset_index(name="筆數")
        summary.to_excel(w, index=False, sheet_name="摘要")
    buf.seek(0)
    stem = Path(name).stem
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(stem + '_樓層.xlsx')}"},
    )
