"""營業登記（使用性質 O）：門牌上有哪些「現場營業」的商家、做哪一行、在哪一層。

來源：財政部 全國營業(稅籍)登記資料集（data.gov.tw/dataset/9400，政府資料開放授權第 1 版），
https://eip.fia.gov.tw/data/BGMOPEN1.zip，只含營業中的商家，每天更新；本專案每月重抓一次（STATE 記下載月份）。
只用營業地址與行業代號（最多 4 個）；統一編號、營業人名稱（獨資常是人名）、資本額等欄位不讀、不存。

限制：
- 登記地址不一定是營業現場：投資、營造、顧問、網拍、直銷、攤販多半登記在住家或沒有店面，不收（見 CATEGORIES）。
- 已停業但沒辦註銷的商號仍可能留在名單裡；僅供參考，以現勘為準。
- 醫院、學校、宗教、多數社福與長照機構免辦營業登記，這份資料幾乎沒有。
- 製造業（小型加工）與經濟部登記工廠可能是同一家，也可能只是設在辦公室的公司。

分類（行業代號＝財政部稅務行業標準分類 6 碼，取最長相符的前綴；None＝明確排除）：
- 用火／高風險（FIRE）：餐飲、住宿、加油站／瓦斯、KTV／遊藝場、居住型照顧、冷凍倉儲。
  依用火、可燃物、人員密集或行動不便來歸，是參考分級，不是保險費率或消防法規的分類。
- 一般現場營業：飲料店、零售、倉儲、汽機車維修、洗衣、運動場館、醫療保健、小型加工／製造。

輸出（risk.py 併進 door_risk）：county, town, base, biz_n（現場營業類商家數）,
biz（JSON：[[類別, 家數, [樓層…]], …]，用火類在前、再依家數；樓層 -1＝地下一樓）。
查詢與點建物都用 summarize() 把一個或多個門牌的 biz 合併成 biz_n、biz_ind（顯示用文字）、biz_fire。
"""

from __future__ import annotations

import datetime as dt
import json
import zipfile
from pathlib import Path

RAW = Path("data/raw/business")
URL = "https://eip.fia.gov.tw/data/BGMOPEN1.zip"
ZIP = RAW / "BGMOPEN1.zip"
STATE = RAW / "source.txt"  # 下載的月份（YYYY-MM）

FIRE = "用火／高風險"
_F, _G = True, False
# 行業代號前綴 → (類別, 是否用火／高風險)；None＝排除（比上層前綴優先）
CATEGORIES: dict[str, tuple[str, bool] | None] = {
    "5611": ("餐飲", _F), "562": ("餐飲", _F), "5612": None,  # 餐食店、外燴團膳；餐食攤販不收
    "551": ("住宿", _F), "559": ("住宿", _F),
    "4821": ("加油站／瓦斯", _F), "4829": ("加油站／瓦斯", _F),
    "9322": ("KTV／遊藝場", _F), "9323": ("KTV／遊藝場", _F),
    "932411": ("KTV／遊藝場", _F), "932412": ("KTV／遊藝場", _F),
    "932499": ("KTV／遊藝場", _F), "932915": ("KTV／遊藝場", _F),
    "87": ("居住型照顧", _F),
    "5302": ("冷凍倉儲", _F),
    "5631": ("飲料店", _G), "5632": None,  # 調理飲料攤販不收
    "47": ("零售", _G),  # 店面零售；48 的攤販（486）、網購直銷（487）不收
    "5301": ("倉儲", _G),
    "951": ("汽機車維修", _G), "9591": ("汽機車維修", _G),
    "9610": ("洗衣", _G),
    "9312": ("運動場館", _G),
    "86": ("醫療保健", _G), "869918": None,  # 救護車運送沒有固定場所
    **{f"{i:02d}": ("小型加工／製造", _G) for i in range(8, 35)},
}
SHOW_MAX = 3  # 顯示幾個類別
FLOORS_MAX = 4  # 每個類別列幾個樓層
_PREFIX_LENS = sorted({len(k) for k in CATEGORIES}, reverse=True)


def category(code) -> tuple[str, bool] | None:
    """行業代號 → (類別, 是否用火／高風險)；不收的回 None。"""
    code = str(code or "").strip()
    for n in _PREFIX_LENS:
        if len(code) >= n and code[:n] in CATEGORIES:
            return CATEGORIES[code[:n]]
    return None


def download() -> Path:
    """每月重抓一次（STATE 記月份）；網路失敗時沿用舊檔。"""
    from sitefloor.update import download as fetch

    month = f"{dt.date.today():%Y-%m}"
    if ZIP.exists() and STATE.exists() and STATE.read_text().strip() == month:
        print("  營業登記：本月已下載，沿用")
        return ZIP
    try:
        fetch(URL, ZIP)
        STATE.parent.mkdir(parents=True, exist_ok=True)
        STATE.write_text(month)
    except OSError as e:
        if not ZIP.exists():
            raise
        print(f"  營業登記：下載失敗，沿用舊檔（{e}）")
    return ZIP


CODE_COLS = ["行業代號", "行業代號1", "行業代號2", "行業代號3"]


def read(path: Path = ZIP):
    import pandas as pd

    with zipfile.ZipFile(path) as z:
        name = next(n for n in z.namelist() if n.lower().endswith(".csv"))
        # 第 2 列是檔案日期（13-DEC-26,,,…），不是商家
        return pd.read_csv(z.open(name), dtype=str, encoding="utf-8-sig", skiprows=[1],
                           usecols=["營業地址", *CODE_COLS])


def door_business(d):
    """營業登記 → 每個門牌一列；只收有現場營業類行業、地址解析得出門牌的。"""
    import pandas as pd

    from sitefloor.address import parse

    cols = ["county", "town", "base", "biz_n", "biz"]
    groups: dict[tuple, dict[str, list]] = {}
    for addr, *codes in zip(d["營業地址"], *(d[c] for c in CODE_COLS)):
        cats = {c for c in map(category, codes) if c}  # 同一家同一類只算一次
        if not cats:
            continue  # 先篩行業再解析地址，省掉大半時間
        a = parse(str(addr or ""))
        if not (a.county and a.town and a.base.endswith("號")) or a.base.endswith("地號"):
            continue
        g = groups.setdefault((a.county, a.town, a.base), {"n": 0, "cats": {}})
        g["n"] += 1
        for name, fire in cats:
            c = g["cats"].setdefault(name, [fire, 0, set()])
            c[1] += 1
            if a.floor is not None:
                c[2].add(a.floor)
    rows = [(*k, g["n"], json.dumps(_ordered(g["cats"]), ensure_ascii=False)) for k, g in groups.items()]
    return pd.DataFrame(rows, columns=cols).astype({"biz_n": "Int32"})


def _ordered(cats: dict[str, list]) -> list:
    """{類別: [用火, 家數, 樓層]} → [[類別, 家數, 樓層…], …]，用火類在前、再依家數多到少、類別名。"""
    items = sorted(cats.items(), key=lambda kv: (not kv[1][0], -kv[1][1], kv[0]))
    return [[name, n, sorted(fl)] for name, (_fire, n, fl) in items]


FIRE_CATS = {v[0] for v in CATEGORIES.values() if v and v[1]}


def _floor(f: int) -> str:
    return f"B{-f}" if f < 0 else f"{f}F"


def _int(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):  # None、NaN、pd.NA
        return None


def summarize(bizs, ns=()) -> dict:
    """一個或多個門牌的 biz（JSON 字串）與 biz_n → biz_n、biz_ind（例：餐飲 3 家（1F、B1）、零售 2 家）、biz_fire。"""
    total: dict[str, list] = {}
    for b in bizs:
        if not isinstance(b, str) or not b:
            continue
        for name, n, floors in json.loads(b):
            c = total.setdefault(name, [name in FIRE_CATS, 0, set()])
            c[1] += int(n)
            c[2].update(floors)
    nums = [x for x in map(_int, ns) if x is not None]
    if not total:
        return {"biz_n": None, "biz_ind": None, "biz_fire": None}
    items = _ordered(total)
    parts = []
    for name, n, floors in items[:SHOW_MAX]:
        fl = "、".join(_floor(f) for f in floors[:FLOORS_MAX]) + ("等" if len(floors) > FLOORS_MAX else "")
        parts.append(f"{name} {n} 家" + (f"（{fl}）" if fl else ""))
    if len(items) > SHOW_MAX:
        parts.append(f"另有 {len(items) - SHOW_MAX} 類")
    fire = [name for name, *_ in items if name in FIRE_CATS]
    return {"biz_n": sum(nums) if nums else None, "biz_ind": "、".join(parts), "biz_fire": "、".join(fire) or None}


def load():
    return door_business(read(download()))


def empty():
    import pandas as pd

    return door_business(pd.DataFrame(columns=["營業地址", *CODE_COLS]))
