"""依法應設的消防設備（推定）：只用地上樓層數判斷，不知道實際有沒有裝、能不能用。

- 自動撒水：各類場所消防安全設備設置標準 第 17 條——11 層以上的樓層（樓地板面積 100 m² 以上）應設；
  高層建築物（16 層以上或高度 50 公尺以上，建築技術規則設計施工編第 227 條）全棟應設。
  10 層以下要看用途類別與樓地板面積，公開資料不夠判斷。設自動撒水就要有加壓送水裝置（消防幫浦等）。
- 緊急電源：高度超過 10 層樓的建築物應設緊急用昇降機（建築技術規則設計施工編第 106 條），
  緊急用昇降機與自動撒水都要接緊急電源（多為緊急發電機）。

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
