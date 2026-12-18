import pandas as pd

from sitefloor.build import _standardize


def test_standardize_english_headers():
    """金門縣（2026-12）門牌檔改用英文欄名：要讀得到路名、號、座標，不能整縣變 0 筆。"""
    df = pd.DataFrame({"CountyCode": ["09020"], "TownCode": ["0902001"], "Village": ["北門里"], "Neighborhood": ["027"],
                       "Road": ["中環路"], "Area": [""], "Lane": ["212巷"], "Alley": ["1弄"], "HouseNumber": ["8號"],
                       "XCoordinate": ["181299.849"], "YCoordinate": ["2703671.262"]})
    r = _standardize(df).iloc[0]
    assert (r.street, r.巷, r.弄, r.號, r.x, r.y) == ("中環路", "212巷", "1弄", "8號", "181299.849", "2703671.262")
