"""依法應設的消防設備（推定）：只用地上樓層數判斷，不知道實際有沒有裝、能不能用。

- 自動撒水：各類場所消防安全設備設置標準 第 17 條——11 層以上的樓層（樓地板面積 100 m² 以上）應設；
  高層建築物（16 層以上或高度 50 公尺以上，建築技術規則設計施工編第 227 條）全棟應設。
  10 層以下要看用途類別與樓地板面積，公開資料不夠判斷。設自動撒水就要有加壓送水裝置（消防幫浦等）。
- 緊急電源：高度超過 10 層樓的建築物應設緊急用昇降機（建築技術規則設計施工編第 106 條），
  緊急用昇降機與自動撒水都要接緊急電源（多為緊急發電機）。

疑似鐵皮廠房（shed）：構造是鐵架／輕鋼架，或 3 層以下的鋼構且用途是工廠、倉庫（實價建物型態、主要用途、
使照用途，或門牌上有登記工廠）。這類建物常用 PU、保麗龍等可燃夾芯板當外牆或冷藏庫板，公開資料看不出來，要現勘。

依現行規定推定；老建物適用興建當時的法規，實際設置與堪用情形要看消防安全設備檢修申報或現場勘查。
"""

HIGH_RISE_FLOORS = 16  # 高層建築物
SPRINKLER_FLOORS = 11  # 11 層以上的樓層應設自動撒水

UNKNOWN = "視用途與樓地板面積而定"


def required(floors_above) -> dict:
    """地上樓層數 → {"code_sprinkler", "code_power"}（樓層不明時都是 None）。"""
    try:
        n = int(floors_above)
    except (TypeError, ValueError):
        n = 0
    if n < 1:
        return {"code_sprinkler": None, "code_power": None}
    if n >= HIGH_RISE_FLOORS:
        return {"code_sprinkler": "應設（高層建築物，全棟）", "code_power": "應設"}
    if n >= SPRINKLER_FLOORS:
        return {"code_sprinkler": "應設（11 樓以上樓層）", "code_power": "應設"}
    return {"code_sprinkler": UNKNOWN, "code_power": UNKNOWN}


SHED = "疑似鐵皮廠房／倉庫，需現勘是否使用 PU、保麗龍等可燃夾芯板"
_INDUSTRIAL = ("工廠", "倉庫", "工業")  # 廠辦＝分層出售的工業大樓，不算


def shed(structure, floors_above, btype=None, usage=None, factory_n=None) -> str | None:
    """構造、樓層、用途 → 疑似鐵皮廠房的提示（不像就回 None）。"""
    st = structure if isinstance(structure, str) else ""
    if st.startswith("鐵架"):
        return SHED
    try:
        n = int(floors_above)
    except (TypeError, ValueError):
        return None
    industrial = any(isinstance(x, str) and any(w in x for w in _INDUSTRIAL) for x in (btype, usage))
    try:
        industrial = industrial or int(factory_n) > 0
    except (TypeError, ValueError):
        pass
    return SHED if st.startswith("鋼骨／鋼構") and 1 <= n <= 3 and industrial else None
