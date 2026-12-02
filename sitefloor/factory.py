"""登記工廠（使用性質 O）：門牌上有哪些生產中的工廠、產業類別、製程火災危害參考分級。

來源：經濟部產業發展署 登記工廠名錄（data.gov.tw/dataset/6569，政府資料開放授權第 1 版），
索引檔 SDD6569.csv 列出最新的 ZIP（生產中工廠清冊）。只用工廠地址、產業類別、主要產品；
負責人姓名、統一編號等欄位不讀。

製程危害分級是依產業類別（行業統計分類中類）歸的參考等級，不是保險費率或消防法規的分類：
- 高：可燃原料或製程本身易燃（紡織、木竹、紙、石油煤製品、化學材料、其他化學、橡膠、塑膠、家具），
  以及主要產品有電池（282）的工廠。
- 中：有可燃粉塵、油脂、溶劑或電子化學品（食品、菸草、成衣、皮革、印刷、藥品、電子零組件、電力設備、其他製造）。
- 低：以金屬、礦物、機械加工為主（飲料、非金屬礦物、基本金屬、金屬製品、電腦電子光學、機械、汽車、運輸工具、修配）。
實際危害要看製程、原料與存量，需現場勘查。

輸出（risk.py 併進 door_risk）：county, town, base, factory_n（工廠數）, factory_ind（產業類別，依家數多到少，最多 3 個）,
factory_hazard（棟內最高等級）, factory_flags（特殊產品，例：電池製造）
"""

import csv
import io
import re
import zipfile
from pathlib import Path

import pandas as pd

from sitefloor.address import parse

RAW = Path("data/raw/factory")
INDEX_URL = "https://www.ida.gov.tw/opendata/02/SDD6569.csv"
ZIP = RAW / "factories.zip"
STATE = RAW / "source.txt"

LEVELS = ["低", "中", "高"]
HIGH = {"11", "14", "15", "17", "18", "19", "21", "22", "32"}
MID = {"08", "10", "12", "13", "16", "20", "26", "28", "33"}
FLAGS = {"282": "電池製造"}  # 主要產品代碼 → 特殊危害（等級直接算高）
IND_MAX = 3
_IND = re.compile(
    r"(\d{2})([^\d]+)"
)  # 類別名稱本身會有「、」（例：27電腦、電子產品及光學製品製造業）
_PROD = re.compile(r"(\d{3,4})")


def hazard(codes: list[str], products: list[str] = ()) -> str | None:
    """產業類別代碼（2 碼）、主要產品代碼 → 高／中／低（沒有代碼回 None）。"""
    if any(p in FLAGS for p in products):
        return "高"
    if not codes:
        return None
    return max(
        ("高" if c in HIGH else "中" if c in MID else "低" for c in codes),
        key=LEVELS.index,
    )


def download() -> Path:
    """依索引檔下載最新的工廠清冊 ZIP；連結與版本未變時略過下載，網路失敗時沿用舊檔。"""
    from sitefloor.update import _open, head_token
    from sitefloor.update import download as fetch

    try:
        with _open(INDEX_URL, timeout=60) as r:
            rows = list(csv.DictReader(io.StringIO(r.read().decode("utf-8-sig"))))
        url = rows[-1]["下載連結"].strip()
        tok = f"{url}|{head_token(url) or ''}"
        if ZIP.exists() and STATE.exists() and STATE.read_text().strip() == tok:
            print("  登記工廠：已是最新，略過下載")
            return ZIP
        fetch(url, ZIP)
        STATE.parent.mkdir(parents=True, exist_ok=True)
        STATE.write_text(tok)
    except (OSError, KeyError, IndexError, ValueError) as e:
        if not ZIP.exists():
            raise
        print(f"  登記工廠：下載失敗，沿用舊檔（{e}）")
    return ZIP


def read(path: Path = ZIP) -> pd.DataFrame:
    with zipfile.ZipFile(path) as z:
        name = next(n for n in z.namelist() if n.lower().endswith(".csv"))
        d = pd.read_csv(
            z.open(name),
            dtype=str,
            encoding="utf-8-sig",
            usecols=["工廠地址", "工廠登記狀態", "產業類別", "主要產品"],
        )
    return d[d["工廠登記狀態"].fillna("").str.startswith("生產中")]


def door_factory(d: pd.DataFrame) -> pd.DataFrame:
    """工廠清冊 → 每個門牌一列（地址解析不出門牌號的不收）。"""
    rows = []
    for addr, ind, prod in zip(
        d["工廠地址"], d["產業類別"].fillna(""), d["主要產品"].fillna("")
    ):
        a = parse(str(addr or ""))
        if not (a.county and a.town and a.base.endswith("號")) or a.base.endswith(
            "地號"
        ):  # 地號不是門牌
            continue
        inds = [(c, n.strip(" 、")) for c, n in _IND.findall(ind) if n.strip(" 、")]
        prods = _PROD.findall(prod)
        rows.append(
            {
                "county": a.county,
                "town": a.town,
                "base": a.base,
                "inds": inds,
                "hazard": hazard([c for c, _ in inds], prods),
                "flags": [FLAGS[p] for p in prods if p in FLAGS],
            }
        )
    cols = [
        "county",
        "town",
        "base",
        "factory_n",
        "factory_ind",
        "factory_hazard",
        "factory_flags",
    ]
    if not rows:
        return pd.DataFrame(columns=cols)
    out = []
    for (county, town, base), g in pd.DataFrame(rows).groupby(
        ["county", "town", "base"], sort=False
    ):
        names = pd.Series([n for inds in g["inds"] for _, n in inds], dtype=object)
        top = names.value_counts(sort=True).index[:IND_MAX] if len(names) else []
        lv = [h for h in g["hazard"] if h]
        flags = sorted({f for fs in g["flags"] for f in fs})
        out.append(
            (
                county,
                town,
                base,
                len(g),
                "、".join(top) or None,
                max(lv, key=LEVELS.index) if lv else None,
                "、".join(flags) or None,
            )
        )
    return pd.DataFrame(out, columns=cols).astype({"factory_n": "Int32"})


def load() -> pd.DataFrame:
    return door_factory(read(download()))
