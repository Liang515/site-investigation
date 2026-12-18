"""問題回報的格式：網站收到回報 → 開成私人 repo 的 GitHub Issue；審核指令（sitefloor.review）再讀回來。
類型（kind）：樓層錯誤可由審核指令自動寫進校正表；其他類型（地址、形狀、年份…）只列出，人工處理。

Issue 內文的使用者輸入全部放進程式碼區塊，避免 @提及、連結、Markdown 被解讀；
另附一段 JSON 讓審核指令讀，不靠解析顯示用的文字。
"""

import json
import re

MARKER = "sitefloor-feedback"
AUTO_MARKER = "sitefloor-autoreview"  # 自動審核留言（sitefloor.autoreview）的記號
APPROVE_LABEL = "採用"
KINDS = {  # 回報類型 → 顯示名稱；舊回報沒有類型，當作樓層
    "floors": "樓層錯誤",
    "address": "地址或位置錯誤",
    "shape": "建物形狀或立體圖錯誤",
    "info": "年份、構造或用途錯誤",
    "hazard": "災害潛勢或消防資訊錯誤",
    "site": "網站功能或建議",
    "other": "其他問題",
}
NO_PLACE = "未指定地點"


def clean(x, n: int) -> str:
    """去掉控制字元並截斷長度。"""
    return re.sub(r"[\x00-\x1f\x7f]", " ", str(x or "")).strip()[:n]


_BUILDING_UID = re.compile(r"osm:r?\d{1,12}|cur:[a-z0-9_]{1,40}|tp:\d{1,7}|tc:\d{1,8}")


def building_uid(x) -> str:
    """地圖上點的建物編號（OSM 或市府建物圖）；格式不對就當沒有。"""
    x = clean(x, 30)
    return x if _BUILDING_UID.fullmatch(x) else ""


def _int(x) -> int | None:
    x = str(x if x is not None else "").strip()
    if not x:
        return None
    try:
        return int(x)
    except ValueError:
        raise ValueError("樓層要填整數") from None


def validate(body: dict) -> dict:
    """檢查回報內容；不合格丟 ValueError（訊息給使用者看）。
    樓層錯誤：地址、地上樓層必填；其他類型：說明必填，地址（地點）與樓層可不填。
    一鍵標記（quick）：只要有地址或建物編號，其他都不用填。"""
    addr = clean(body.get("address"), 100)
    kind = body.get("kind") or "floors"
    if kind not in KINDS:
        raise ValueError("問題類型不正確")
    above, below = _int(body.get("floors_above")), _int(body.get("floors_below"))
    detail = clean(body.get("detail"), 500)
    building = building_uid(body.get("building"))
    quick = bool(body.get("quick"))
    if quick:  # 一鍵標記：只要知道是哪一筆
        if not (addr or building):
            raise ValueError("找不到要標記的地址或建物")
    elif kind == "floors" and not addr:
        raise ValueError("地址必填")
    elif kind == "floors" and above is None:
        raise ValueError("請填地上樓層")
    elif kind != "floors" and len(detail) < 2:
        raise ValueError("請簡單說明是什麼問題")
    if (above is not None and not 1 <= above <= 110) or (below is not None and not 0 <= below <= 20):
        raise ValueError("地上樓層 1–110、地下樓層 0–20")
    return {"kind": kind, "address": addr, "floors_above": above, "floors_below": below, "detail": detail,
            "basis": clean(body.get("basis"), 200), "contact": clean(body.get("contact"), 100),
            "shown": clean(body.get("shown"), 20), "building": building, "quick": quick}


def summary(fb: dict, contact: bool = True) -> str:
    """純文字摘要（GitHub Issue、推播、部署紀錄用）。

    contact=False：聯絡方式只標「有留」，不寫內容（推播經第三方 ntfy、部署紀錄都不該留使用者的 Email／電話）。
    """
    kind = KINDS[fb.get("kind") or "floors"] + ("（一鍵標記，未填細節）" if fb.get("quick") else "")
    lines = [f"類型：{kind}", f"地址：{fb['address'] or NO_PLACE}"]
    if fb["shown"]:
        lines.append(f"網站顯示：{fb['shown']} 層")
    if fb["floors_above"] is not None:
        below = f"、地下 {fb['floors_below']} 層" if fb["floors_below"] is not None else ""
        lines.append(f"回報：地上 {fb['floors_above']} 層{below}")
    if fb.get("detail"):
        lines.append(f"說明：{fb['detail']}")
    lines.append(f"依據：{fb['basis'] or '未填'}")
    if fb.get("building"):
        lines.append(f"建物：{fb['building']}（在地圖上點選的建物）")
    if fb["contact"]:
        lines.append(f"聯絡：{fb['contact']}" if contact else "聯絡：有留（見 GitHub Issue）")
    return "\n".join(lines)


def issue(fb: dict) -> dict:
    """GitHub Issue 的標題與內文。"""
    text = summary(fb).replace("`", "'")
    data = json.dumps(fb, ensure_ascii=False).replace("`", "'")
    body = "\n".join([
        "```text", text, "```", "",
        *([f"審核：查證無誤就加上標籤「{APPROVE_LABEL}」，不採用直接關閉。",
           "要修正就在下面留言再加標籤，例：「改成 18 層」「地下 3 層」「地址：臺北市信義區忠孝東路四段535號」。",
           "之後在本機執行 `uv run python -m sitefloor.review` 寫進校正表。"]
          if (fb.get("kind") or "floors") == "floors" and not fb.get("quick") else
          ["審核：不是可自動寫回的樓層回報，要人工查證處理；處理完直接關閉。"]), "",
        f"<!-- {MARKER} -->", "```json", data, "```",
    ])
    kind = fb.get("kind") or "floors"
    head = "標記有誤" if fb.get("quick") else KINDS[kind]
    return {"title": f"{head}：{fb['address'] or fb.get('building') or NO_PLACE}", "body": body}


def parse_issue(body: str) -> dict | None:
    """從 Issue 內文讀回回報；不是回報格式就回 None。"""
    if MARKER not in body:
        return None
    m = re.search(r"```json\s*(\{.*?\})\s*```", body.split(MARKER, 1)[1], re.DOTALL)
    if not m:
        return None
    try:
        return validate(json.loads(m.group(1)))
    except (ValueError, json.JSONDecodeError):
        return None


TRUSTED = {"OWNER", "MEMBER", "COLLABORATOR"}  # 只採用這些人的留言修正
_NUM = r"(\d{1,3})"


def corrections(text: str) -> dict:
    """從審核留言讀出修正：地上樓層、地下樓層、地址（沒寫到的不改）。
    「改成 18 層」「地上 18 層」「18F」→ 地上；「地下 3 層」「B3」→ 地下；「沒有地下室」→ 地下 0；「地址：…」→ 地址。"""
    out: dict = {}
    t = text.replace("　", " ")
    if m := re.search(r"地址\s*[:：]\s*([^\s，,。；;]+)", t):
        out["address"] = clean(m.group(1), 100)
        t = t.replace(m.group(0), " ")
    if m := re.search(r"(?:地下|B)\s*" + _NUM, t, re.IGNORECASE):
        out["floors_below"] = int(m.group(1))
        t = t.replace(m.group(0), " ")
    elif re.search(r"(?:沒有|無)地下", t):
        out["floors_below"] = 0
    if m := re.search(r"(?:地上|改成|改為|應為|是)?\s*" + _NUM + r"\s*(?:層|樓|F)", t, re.IGNORECASE):
        out["floors_above"] = int(m.group(1))
    return out


def apply_comments(fb: dict, comments: list[dict]) -> tuple[dict, list[str]]:
    """依時間順序套用可信任的留言修正（後面的蓋前面的）。回傳 (修正後的回報, 套用了哪些留言)。
    修正後不合理（例：地上 0 層）就丟 ValueError。"""
    fb, used = dict(fb), []
    for c in sorted(comments, key=lambda c: c.get("createdAt") or ""):
        if c.get("authorAssociation") not in TRUSTED or AUTO_MARKER in (c.get("body") or ""):
            continue  # 自動審核留言裡的數字是比對結果，不是修正
        fix = corrections(c.get("body") or "")
        if fix:
            fb.update(fix)
            used.append("、".join(f"{k}={v}" for k, v in fix.items()))
    return validate(fb), used


# ── 公開的處理進度（網頁 /reports）：只給編號、日期、類型、地點（到路或巷）與狀態，使用者填的文字一律不公開 ──
LIVE_LABEL = "已上線"  # 不是靠校正表解決的（例：改用使用執照、修程式），上線後人工加這個標籤
TEST_LABEL = "測試"  # 測試用的回報：加這個標籤就不出現在公開進度頁
REJECT_LABELS = ("查無依據", "重複回報", "無法重現", "資料來源限制")  # 加在不採用的 Issue 上，會當成原因公開
_LIVE_REF = re.compile(r"回報 #(\d+)")


def live_numbers(sources: list[str | None]) -> set[int]:
    """校正表 source 欄提到的回報編號：這一版資料已經套用的回報。"""
    return {int(n) for s in sources for n in _LIVE_REF.findall(s or "")}


def public_status(issue: dict, fb: dict, live: set[int]) -> tuple[str, str]:
    """GitHub Issue（REST 格式）→（狀態, 原因）。狀態：待查證、已採用、已上線、已處理、未採用。"""
    labels = {lb["name"] for lb in issue.get("labels") or []}
    if issue["number"] in live or LIVE_LABEL in labels:
        return "已上線", ""
    if issue["state"] == "open":
        return ("已採用" if APPROVE_LABEL in labels else "待查證"), ""
    reason = next((x for x in REJECT_LABELS if x in labels), "")
    if reason or issue.get("state_reason") in ("not_planned", "duplicate"):
        return "未採用", reason
    if APPROVE_LABEL in labels:
        return "已採用", ""
    # 沒有「採用」標籤就關閉：樓層回報＝不採用；其他類型由人工處理，處理完直接關閉
    return ("未採用" if fb["kind"] == "floors" and not fb["quick"] else "已處理"), ""


def public_reports(issues: list[dict], live: set[int], place) -> list[dict]:
    """公開清單，新的在前。place(地址) → 可公開的地點；不是回報格式的 Issue、標了「測試」的略過。"""
    out = []
    for i in sorted(issues, key=lambda i: -i["number"]):
        if TEST_LABEL in {lb["name"] for lb in i.get("labels") or []}:
            continue
        fb = None if "pull_request" in i else parse_issue(i.get("body") or "")
        if not fb:
            continue
        status, reason = public_status(i, fb, live)
        out.append({"number": i["number"], "created": i["created_at"], "kind": "標記有誤" if fb["quick"] else KINDS[fb["kind"]],
                    "place": place(fb["address"]) or NO_PLACE, "status": status, "reason": reason})
    return out
