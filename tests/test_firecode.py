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
