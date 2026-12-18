"""回報自動審核：樓層、年份的回報和地政建物登記（sitefloor.easymap）比對，數字一致才採用。不用任何 AI 或付費服務。

由排程每 30 分鐘執行一次；沒有新回報時只讀一次 GitHub 就結束。結果留言在私人 repo 的 Issue 上：
- 建議採用：登記和回報一致 → 滿 24 小時寫進校正表、commit、push（之後由 sitefloor.autodeploy 部署）
- 建議不採用：登記和網站現有資料一致、和回報不同 → 滿 24 小時關閉
- 證據不足：查不到、登記不只一種、或有矛盾 → 滿 14 天關閉
標籤「暫緩」：先不要動；標籤「採用」：不等 24 小時。看不出樓層或年份數字的回報不處理，留給人工。

限制：每天最多查 DAILY_REVIEWS 則、自動採用一批（最多 DAILY_ADOPTS 則）；失敗後隔 RETRY_H 小時再試，
連續失敗 MAX_FAILS 次就停用並推播，修好後用 --resume 恢復。

用法：uv run python -m sitefloor.autoreview            執行一次
      uv run python -m sitefloor.autoreview --try 4    試審某一則，只顯示結果（不留言、不改檔）
      uv run python -m sitefloor.autoreview --resume   解除停用
"""

import datetime as dt
import json
import re
import sys
import time

from sitefloor import curated, easymap, feedback, review
from sitefloor.address import parse
from sitefloor.autodeploy import ROOT, git, pipeline_lock
from sitefloor.easymap import Building

STATE = ROOT / "data" / "state" / "autoreview.json"
HOLD_LABEL = "暫緩"
DAILY_REVIEWS, DAILY_ADOPTS = 5, 2
WAIT_H = {"adopt": 24, "reject": 24, "unsure": 14 * 24}
RETRY_H, MAX_FAILS = 6, 3
TITLES = {"adopt": "🟢 建議採用", "reject": "🔴 建議不採用", "unsure": "🟡 證據不足"}
ALREADY = "網站已經是這個數字"
_MARK = re.compile(r"<!-- " + feedback.AUTO_MARKER + r" (\{.*\}) -->")


# ── 判斷（純計算） ──
def claims(fb: dict) -> dict | None:
    """回報主張的數字：floors、year、below（沒提到的不列）。看不出來、前後不一、或還提到構造用途時回 None，留給人工。"""
    if fb["kind"] not in ("floors", "info") or fb["quick"]:
        return None
    t = fb["detail"]
    if re.search(r"構造|用途|鋼|磚|混凝土|RC|SRC", t, re.IGNORECASE):
        return None
    floors = {int(x) for x in re.findall(r"樓層數\D{0,3}0*(\d{1,3})(?!\d)", t)}
    floors |= {int(x) for x in re.findall(r"(?:地上|總樓層|總共|共)\D{0,3}(\d{1,3})\s*[層樓]", t)}
    if fb["floors_above"] is not None:
        floors.add(fb["floors_above"])
    years = {easymap.roc_year(x) for x in re.findall(r"(?:完成日期|竣工|完工)\D{0,5}(\d{6,7})(?!\d)", t)}
    years |= {int(x) + 1911 for x in re.findall(r"民國\s*(\d{2,3})\s*年", t)}
    years |= {int(x) for x in re.findall(r"(?<!\d)((?:19|20)\d{2})\s*年", t)}
    if len(floors) > 1 or len(years) > 1 or None in years or not (floors or years):
        return None
    out = {}
    if floors:
        out["floors"] = floors.pop()
    if years:
        out["year"] = years.pop()
    if fb["floors_below"] is not None:
        out["below"] = fb["floors_below"]
    return out


def judge(claim: dict, found: list[Building], why: str, site: dict) -> tuple[str, str, dict]:
    """（adopt／reject／unsure, 原因, 登記的數字）。site：網站現在的 floors、year、below。"""
    if not found:
        return "unsure", why or "查不到建物登記", {}
    kinds = {(b.floors, b.year) for b in found}
    if len(kinds) > 1:
        return "unsure", "同一塊地登記了不同樓層或年份的建物，無法確定是哪一棟", {}
    floors, year = kinds.pop()
    official = {"floors": floors, "year": year, "below": None if any(b.below is None for b in found) else max(b.below for b in found)}
    if floors is None or any(official[k] is None for k in claim):
        return "unsure", "登記資料沒有填樓層數或完成日期", official
    same = all(site.get(k) == official[k] for k in claim)  # 回報提到的每個數字，網站都和登記一致
    if any(claim[k] != official[k] for k in claim):
        if same and "below" not in claim:
            return "reject", "登記和網站現有資料一致，和回報不同", official
        return "unsure", "登記和回報不同", official
    if same:
        return "unsure", ALREADY, official
    if "floors" not in claim and site.get("floors") not in (None, floors):  # 校正表一定要寫樓層，不能順便蓋掉沒人說錯的
        return "unsure", "年份一致，但登記的樓層和網站不同", official
    return "adopt", "登記和回報一致", official


def make_row(fb: dict, number: int, claim: dict) -> dict:
    """校正表的一列：樓層一定有（登記值），年份、地下樓層只在回報有提到而且一致時才寫。"""
    a = parse(fb["address"])
    return {"county": a.county, "town": a.town, "base": a.base, "osm_uid": "",
            "floors_above": str(claim["floors"]), "floors_below": str(claim.get("below", "")),
            "year": str(claim.get("year", "")), "source": f"地政建物登記（地籍圖資網路便民服務系統）；回報 #{number}",
            "note": "使用者回報", "checked": time.strftime("%Y-%m-%d")}


# ── 查資料 ──
def review_one(issue: dict) -> dict | None:
    """審一則回報；不能自動審的回 None。"""
    fb = feedback.parse_issue(issue["body"] or "")
    claim = claims(fb) if fb else None
    if not claim:
        return None
    from sitefloor.db import connect
    from sitefloor.lookup import lookup

    con = connect()
    try:
        a = parse(fb["address"])
        pts = con.execute("SELECT DISTINCT lon, lat FROM addresses WHERE county = ? AND town = ? AND base = ? "
                          "AND lon IS NOT NULL", [a.county, a.town, a.base]).fetchall()
        now = lookup(con, fb["address"])
    finally:
        con.close()
    site = {"floors": now["floors_above"], "year": now["year"], "below": now["floors_below"]}
    if not pts:
        found, why = [], "門牌資料沒有這個地址的位置"
    elif max(p[0] for p in pts) - min(p[0] for p in pts) > 2e-4 or max(p[1] for p in pts) - min(p[1] for p in pts) > 2e-4:
        found, why = [], "這個門牌有好幾個相距較遠的位置"
    else:
        found, why = easymap.Client().buildings(*pts[0], a.county, a.town)
    verdict, reason, official = judge(claim, found, why, site)
    out = {"verdict": verdict, "reason": reason, "claim": claim, "official": official, "site": site, "units": len(found)}
    if verdict == "adopt":
        out["row"] = make_row(fb, issue["number"], {**claim, "floors": official["floors"]})
    return out


# ── 留言 ──
def _show(d: dict) -> str:
    parts = [f"地上 {d['floors']} 層" if d.get("floors") else "", f"地下 {d['below']} 層" if d.get("below") else "",
             f"{d['year']} 年" if d.get("year") else ""]
    return "、".join(p for p in parts if p) or "空白"


def comment(r: dict) -> str:
    nxt = {"adopt": "24 小時後自動寫進校正表並部署。想馬上採用加標籤「採用」，不要採用加標籤「暫緩」。",
           "reject": "24 小時後自動關閉。不同意就加標籤「暫緩」。",
           "unsure": "不會自動修改，14 天後自動關閉。要保留就加標籤「暫緩」。"}[r["verdict"]]
    units = f"（{r['units']} 個建號）" if r["units"] else ""
    data = json.dumps(r, ensure_ascii=False)
    return "\n".join([f"**{TITLES[r['verdict']]}**：{r['reason']}", "", f"- 用戶回報：{_show(r['claim'])}",
                      f"- 地政登記：{_show(r['official']) if r['official'] else '沒有可用的資料'}{units}",
                      f"- 網站現在：{_show(r['site'])}", "", nxt, "", f"<!-- {feedback.AUTO_MARKER} {data} -->"])


def read_result(issue: dict) -> tuple[dict, dt.datetime] | None:
    """從可信任的留言讀回審核結果與時間（取最後一則）。"""
    for c in sorted(issue.get("comments") or [], key=lambda c: c["createdAt"], reverse=True):
        m = _MARK.search(c.get("body") or "") if c.get("authorAssociation") in feedback.TRUSTED else None
        if m:
            return json.loads(m.group(1)), dt.datetime.fromisoformat(c["createdAt"])
    return None


# ── 狀態與執行 ──
def load_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def save_state(st: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(st, ensure_ascii=False, indent=1))


def plan(issues: list[dict], now: dt.datetime) -> dict[str, list]:
    """把開啟中的回報分類：new 要審、adopt 要採用（issue, row, 是否人工指定）、close 要關閉。"""
    out: dict[str, list] = {"new": [], "adopt": [], "close": []}
    for i in sorted(issues, key=lambda i: i["number"]):
        labels = {lb["name"] for lb in i["labels"]}
        if labels & {HOLD_LABEL, feedback.TEST_LABEL}:
            continue
        done = read_result(i)
        fb = feedback.parse_issue(i["body"] or "")
        fixed = bool(fb) and any(c.get("authorAssociation") in feedback.TRUSTED
                                 and feedback.AUTO_MARKER not in (c.get("body") or "")
                                 and feedback.corrections(c.get("body") or "") for c in i["comments"])
        if feedback.APPROVE_LABEL in labels:
            fb, _ = review.read(i)  # 套用留言修正
            if fixed:
                if fb and fb["floors_above"] is not None:
                    out["adopt"].append((i, review.to_row(fb, i["number"]), True))
            elif done and done[0]["verdict"] == "adopt":
                out["adopt"].append((i, done[0]["row"], True))
            elif fb and fb["kind"] == "floors" and not fb["quick"] and fb["floors_above"] is not None:
                out["adopt"].append((i, review.to_row(fb, i["number"]), True))
        elif fixed:
            continue  # 審核者留言改過數字：等加上「採用」再處理
        elif not done:
            out["new"].append(i)
        elif now - done[1] >= dt.timedelta(hours=WAIT_H[done[0]["verdict"]]):
            if done[0]["verdict"] == "adopt":
                out["adopt"].append((i, done[0]["row"], False))
            else:
                out["close"].append(i)
    return out


def up_to_date() -> bool:
    """程式沒有未 commit 的修改、而且和 GitHub 一致才能寫校正表；落後時等 autodeploy 更新（它會一併 uv sync）。"""
    if git("status", "--porcelain", "--untracked-files=no").stdout.strip() or git("fetch", "--quiet").returncode != 0:
        return False
    return git("rev-parse", "HEAD").stdout == git("rev-parse", "@{u}").stdout


def adopt(rp: str, items: list[tuple]) -> None:
    """寫校正表 → commit → push → 關閉 Issue。中途失敗就還原校正表，不留下半套。"""
    path = str(curated.CSV.relative_to(ROOT))
    try:
        review.merge([row for _, row, _ in items])
        curated.load()  # 格式檢查
    except Exception:
        git("checkout", "--", path)
        raise
    if git("diff", "--quiet", "--", path).returncode != 0:  # 上次已 push、只差關閉 Issue 時不會有差異
        r = git("commit", "--quiet", "-m", "更新人工校正樓層表", "--", path)
        if r.returncode != 0:
            git("checkout", "HEAD", "--", path)
            raise RuntimeError(f"commit 失敗：{r.stderr.strip()[:200]}")
        r = git("push", "--quiet")
        if r.returncode != 0:
            git("reset", "--keep", "HEAD~1")  # 只退掉剛才自己的 commit
            raise RuntimeError(f"push 失敗：{r.stderr.strip()[:200]}")
    for i, _, _ in items:
        n = str(i["number"])
        review.gh("issue", "edit", n, "-R", rp, "--add-label", feedback.APPROVE_LABEL)
        review.gh("issue", "close", n, "-R", rp, "--comment", "已寫進校正表，部署後生效。")


def run(rp: str, st: dict, now: dt.datetime, notify) -> None:
    today = now.astimezone().date().isoformat()
    if st.get("day") != today:
        st.update(day=today, reviews=0, adopted=0)
    todo = plan(review.issues(rp, None), now)

    for i in todo["close"]:
        n = str(i["number"])
        already = read_result(i)[0]["reason"] == ALREADY  # 回報是對的，只是別筆已經改好
        label, reason = (feedback.LIVE_LABEL, "completed") if already else ("查無依據", "not planned")
        review.gh("issue", "edit", n, "-R", rp, "--add-label", label)
        review.gh("issue", "close", n, "-R", rp, "--reason", reason)
        print(f"#{n} 關閉（{label}）")

    auto = [x for x in todo["adopt"] if not x[2]][:DAILY_ADOPTS] if not st["adopted"] else []
    items = [x for x in todo["adopt"] if x[2]] + auto
    if items and up_to_date():
        adopt(rp, items)
        st["adopted"] += len(auto)
        names = "、".join(f"#{i['number']}" for i, _, _ in items)
        print(f"採用 {names}")
        notify("建物查詢平台：回報已採用", f"{names} 已寫進校正表，約 30 分鐘後部署")

    for i in todo["new"]:
        fb = feedback.parse_issue(i["body"] or "")
        if not fb or not claims(fb):
            continue  # 留給人工
        if st["reviews"] >= DAILY_REVIEWS:
            print("今天的審核次數用完，其餘明天再審")
            break
        st["reviews"] += 1  # 先計數：失敗也算一次
        save_state(st)
        r = review_one(i)
        review.gh("issue", "comment", str(i["number"]), "-R", rp, "--body", comment(r))
        print(f"#{i['number']} {r['verdict']}：{r['reason']}")
        notify(f"建物查詢平台：回報 #{i['number']} {TITLES[r['verdict']]}",
               f"{r['reason']}\n回報：{_show(r['claim'])}\n登記：{_show(r['official'])}\n網站：{_show(r['site'])}")


def main(argv: list[str]) -> int:
    from sitefloor.update import notify

    if "--resume" in argv:
        save_state({**load_state(), "fails": 0, "retry_at": None})
        print("已解除停用")
        return 0
    if "--try" in argv:
        n = argv[argv.index("--try") + 1]
        issue = json.loads(review.gh("issue", "view", str(int(n)), "-R", review.repo(), "--json", "number,body"))
        r = review_one(issue)
        print(comment(r) if r else "看不出樓層或年份的數字，留給人工")
        return 0
    st, now = load_state(), dt.datetime.now(dt.UTC)
    if st.get("fails", 0) >= MAX_FAILS or (st.get("retry_at") and now < dt.datetime.fromisoformat(st["retry_at"])):
        return 0
    with pipeline_lock(wait=False) as got:
        if not got:  # 每週更新或部署正在寫資料庫，下次再跑
            return 0
        before = json.dumps(st)
        try:
            run(review.repo(), st, now, notify)
            if st.get("fails"):
                st.update(fails=0, retry_at=None)
        # 任何失敗都要計次、停用時通知；SystemExit：review.gh 失敗
        except (Exception, SystemExit) as e:  # noqa: BLE001
            st["fails"] = st.get("fails", 0) + 1
            st["retry_at"] = (now + dt.timedelta(hours=RETRY_H)).isoformat()
            print(f"失敗（連續 {st['fails']} 次）：{e}")
            if st["fails"] >= MAX_FAILS:
                notify("建物查詢平台：自動審核已停用", f"連續失敗 {MAX_FAILS} 次：{str(e)[:200]}\n"
                       "修好後執行 python -m sitefloor.autoreview --resume", priority=4)
            return 1
        finally:
            if json.dumps(st) != before:
                save_state(st)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
