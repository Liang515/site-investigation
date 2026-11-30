import math

from sitefloor.firecode import UNKNOWN, required


def test_required_by_floors():
    assert required(None) == {"code_sprinkler": None, "code_power": None}
    assert required(math.nan)["code_sprinkler"] is None
    assert required(5) == {"code_sprinkler": UNKNOWN, "code_power": UNKNOWN}
    assert required(10)["code_sprinkler"] == UNKNOWN
    assert required(11) == {
        "code_sprinkler": "應設（11 樓以上樓層）",
        "code_power": "應設",
    }
    assert required(16)["code_sprinkler"] == "應設（高層建築物，全棟）"
    assert required(101.0)["code_power"] == "應設"


def test_shed_flag():
    from sitefloor.firecode import SHED, shed

    assert shed("鐵架／輕鋼架", None) == SHED
    assert shed("鋼骨／鋼構", 1, "工廠") == SHED
    assert shed("鋼骨／鋼構", 2, None, "工業用") == SHED
    assert shed("鋼骨／鋼構", 2, "其他", None, 3) == SHED  # 門牌上有登記工廠
    assert shed("鋼骨／鋼構", 2, "廠辦") is None
    assert shed("鋼骨／鋼構", 8, "工廠") is None
    assert shed("RC 鋼筋混凝土", 1, "工廠") is None
    assert shed(None, None) is None
