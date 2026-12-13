import json

import pandas as pd

from sitefloor import business
from sitefloor.business import category, door_business, summarize


def test_category_longest_prefix_and_exclusions():
    assert category("561115") == ("餐飲", True)  # 餐廳
    assert category("561200") is None  # 餐食攤販
    assert category("563115") == ("飲料店", False)  # 手搖飲
    assert category("482912") == ("加油站／瓦斯", True)  # 桶裝瓦斯
    assert category("482111") == ("加油站／瓦斯", True)  # 汽油零售
    assert category("932211") == ("KTV／遊藝場", True)  # KTV
    assert category("932414") is None  # 夾娃娃機
    assert category("530200") == ("冷凍倉儲", True)
    assert category("530100") == ("倉儲", False)
    assert category("473211") == ("零售", False)
    assert category("487199") is None  # 網購
    assert category("486111") is None  # 零售攤販
    assert category("869918") is None  # 救護車
    assert category("221100") == ("小型加工／製造", False)
    assert category("640000") is None and category(None) is None and category("") is None


def _df(rows):
    return pd.DataFrame(rows, columns=["營業地址", *business.CODE_COLS])


def test_door_business_counts_each_business_once_per_category():
    d = _df([
        ("臺北市大安區信義路三段１號１樓", "561113", "562011", None, None),  # 麵店＋外燴：餐飲算 1 家
        ("臺北市大安區信義路三段１號Ｂ１", "932211", "473211", None, None),  # KTV＋零售
        ("臺北市大安區信義路三段１號", "561115", None, None, None),  # 沒寫樓層
        ("臺北市大安區信義路三段１號１０樓", "640000", "700000", None, None),  # 投資、顧問：不收
        ("臺北市大安區信義路三段", "561115", None, None, None),  # 沒有門牌號
        ("南投縣中寮鄉鄉林巷４３―１號", "482912", None, None, None),  # 橫線＝之號
    ])
    b = door_business(d).set_index("base")
    assert b.loc["信義路三段1號", "biz_n"] == 3
    assert json.loads(b.loc["信義路三段1號", "biz"]) == [
        ["餐飲", 2, [1]], ["KTV／遊藝場", 1, [-1]], ["零售", 1, [-1]]]
    assert json.loads(b.loc["鄉林巷43之1號", "biz"]) == [["加油站／瓦斯", 1, []]]
    assert len(b) == 2


def test_summarize_merges_doors():
    a = json.dumps([["零售", 2, [1]], ["餐飲", 1, [1]]], ensure_ascii=False)
    b = json.dumps([["餐飲", 2, [-1, 2, 3, 4, 5]], ["洗衣", 1, []], ["倉儲", 1, []]], ensure_ascii=False)
    s = summarize([a, b, None], [3, 4, pd.NA])
    assert s["biz_n"] == 7
    assert s["biz_ind"] == "餐飲 3 家（B1、1F、2F、3F等）、零售 2 家（1F）、倉儲 1 家、另有 1 類"
    assert s["biz_fire"] == "餐飲"
    assert summarize([None, float("nan")]) == {"biz_n": None, "biz_ind": None, "biz_fire": None}
