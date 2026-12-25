import xml.etree.ElementTree as ET

from sitefloor.permits import taipei_usage, usage_text, use_groups


def test_use_groups():
    assert usage_text(use_groups("1F店舖,停車空間,1F夾層店舖,2F~5F集合住宅")) == "店鋪診所、住宅"
    assert usage_text(use_groups("集合住宅.店鋪.一般事務所")) == "住宅、店鋪診所、辦公"
    assert use_groups("多戶住宅(H-2集合住宅)") == ["H2"]
    assert use_groups("第四十一組 一般旅館業 (B-4)") == ["B4"]
    # 一段有兩個代碼都要；「甲.乙組(G3)」的點不是分隔
    assert use_groups("一般零售業甲組(G3)及餐飲業)B3)170平方公尺") == ["G3", "B3"]
    assert use_groups("一般零售業甲.乙組(G3)64.6平方公尺") == ["G3"]
    # B1、B2 接樓層字樣時是地下樓層，不是類組
    assert use_groups("B1~B3:停車空間、B2F機房") == []
    assert use_groups("屋頂防水隔熱工程") == []


def test_taipei_usage_by_floor():
    floors = [
        "地下3樓,面積:4000㎡,高度:5.4M,用途:一般零售業乙組(B2)(第二十組),餐飲業(B3)(第二十二組),停車空間",
        "地下2樓,面積:4000㎡,高度:4M,用途:一般零售業乙組(B2)(第二十組),餐飲業(B3)(第二十二組)",
        "地下1樓,面積:3000㎡,高度:3.6M,用途:機電設備空間、機房",
        "地上1樓,面積:3000㎡,高度:6M,用途:門廳,金融保險業(G1)(第三十組)",
        "地上2樓,面積:1000㎡,高度:3.8M,用途:機房",  # 機電層：不切開前後相同的用途
        "地上3樓,面積:1400㎡,高度:3.8M,用途:金融保險業(G1)(第三十組)",
        "突出物1樓,面積:500㎡,高度:3.8M,用途:樓梯間",
    ]
    el = ET.fromstring("<Data><建築概要>" + "".join(f"<樓層>{f}</樓層>" for f in floors) + "</建築概要></Data>")
    usage, by_floor = taipei_usage(el)
    assert usage == "金融保險、零售商場、餐飲"  # 依樓地板面積：金融 4,400、零售與餐飲各 4,000 m²
    assert by_floor == "B3–B2 零售商場、餐飲；1–3F 金融保險"


def test_tainan_areas_joined_by_permit_number(tmp_path, monkeypatch):
    from sitefloor import permits

    cols = "執照號碼,地上層數,地下層數,總樓地板面積,建築面積_騎樓,建築面積_其他"
    use = [
        "(101)南工使字第00001號,5,1,600,,100",
        "(101)南工使字第00002號,5,0,500,,100",  # 清冊的樓層不同
        "(101)南工使字第00003號,5,0,500,,100",  # 清冊寫共 3 筆使照
        "(101)南工使字第00004號,5,0,50000,,100",  # 面積誤植
        "(101)南工使字第00005號,5,0,500,,100", "(101)南工使字第00005號,5,0,480,,100",  # 同字號不一致
    ]
    (tmp_path / "tn_use_1.csv").write_text("\ufeff\ufeff" + "\n".join([cols, *use]), encoding="utf-8")
    nos = ["(101)南工使字第00001號", "(101)南工使字第00002號", "(101)南工使字第00003號共3筆使照",
           "(101)南工使字第00004號", "(101)南工使字第00005號", "(090)南工使字第00001號"]
    rows = [f"東區測試路{i}號,{12 if i == 2 else 5},0,{no}" for i, no in enumerate(nos, 1)]
    (tmp_path / "tn_apt.csv").write_text("\n".join(["建築物地址,地上層數,地下層數,使用執照", *rows]), encoding="utf-8")
    monkeypatch.setattr(permits, "RAW", tmp_path)
    assert [r["total_area"] for r in permits.tainan_apartments()] == [600, None, None, None, None, None]
    (tmp_path / "tn_use_1.csv").unlink()  # 缺檔：照常讀清冊
    assert [r["total_area"] for r in permits.tainan_apartments()] == [None] * 6


def test_landmark_api_pick():
    from sitefloor.permit_api import pick

    def permit(floors, no, kind="新建", year="090", road="中正路", num="16號"):
        return {"地上層數": f"{floors}層", "核發執照字號": no, "建造類別": kind, "竣工日期": f"{year}年01月01日",
                "門牌": [{"路街段巷弄": road, "號": num}]}

    door = "中正路16號"
    assert pick(door, [permit(5, "a"), permit(5, "b", year="100"), permit(9, "c", num="160號")])["核發執照字號"] == "b"
    assert pick(door, [permit(5, "a"), permit(1, "b", kind="增建")])["地上層數"] == "5層"
    assert pick(door, [permit(5, "a"), permit(9, "b")]) is None  # 樓層不一致，分不出是哪一棟
    assert pick(door, []) is None


def test_landmark_api_usable():
    from sitefloor.permit_api import usable
    assert usable(12, 400, "某飯店", None, 900) and usable(5, 0, None, 4, None)
    assert not usable(1, 100, "某醫院", None, 7000)  # 院區裡的附屬建物
    assert not usable(22, 1300, "某車站", 1, 1700)  # 和 OSM 差太多
    assert not usable(10, 12000, "某大樓", None, 3800)  # 整個園區的執照
    assert not usable(17, 0, "某派出所", None, 900) and not usable(22, 1300, "捷運某站", None, 1700)


def test_landmark_api_year_ignores_typos():
    from sitefloor.permit_api import permit_year
    assert permit_year({"竣工日期": "001年10月22日", "發照日期": "090年12月26日"}) == 2001  # 竣工日期打錯，改用發照日期
    assert permit_year({"竣工日期": "100年10月26日", "發照日期": "101年01月04日"}) == 2011
    assert permit_year({"竣工日期": "", "發照日期": None}) is None
