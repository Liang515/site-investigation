import pandas as pd

from sitefloor.factory import door_factory, hazard


def test_hazard_levels():
    assert hazard(["22"]) == "高"
    assert hazard(["25", "26"]) == "中"
    assert hazard(["25", "29"]) == "低"
    assert hazard(["28"], ["282"]) == "高"  # 電池
    assert hazard([]) is None


def test_door_factory_groups_by_door():
    d = pd.DataFrame(
        {
            "工廠地址": [
                "臺中市南區樹義里樹義路75號2樓",
                "臺中市南區樹義路75號",
                "桃園市中壢區永福里東園路６９之１號",
                "臺中市南區某某段123地號",
            ],
            "工廠登記狀態": ["生產中"] * 4,
            "產業類別": [
                "29機械設備製造業、27電腦、電子產品及光學製品製造業  ",
                "22塑膠製品製造業  ",
                "28電力設備及配備製造業  ",
                "25金屬製品製造業",
            ],
            "主要產品": ["293通用機械設備  ", "220塑膠製品  ", "282電池  ", ""],
        }
    )
    out = door_factory(d).set_index("base")
    assert len(out) == 2  # 地號解析不出門牌，不收
    a = out.loc["樹義路75號"]
    assert "電腦、電子產品及光學製品製造業" in a.factory_ind  # 名稱裡的「、」不切開
    assert (
        a.factory_n == 2
        and a.factory_hazard == "高"
        and "塑膠製品製造業" in a.factory_ind
    )
    b = out.loc["東園路69之1號"]
    assert (
        b.factory_hazard == "高"
        and b.factory_flags == "電池製造"
        and b.town == "中壢區"
    )
