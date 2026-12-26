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


def test_door_table_roundtrip(tmp_path, monkeypatch):
    import json

    from sitefloor import permit_api
    from sitefloor.permit_api import build
    from sitefloor.permits import API_SOURCE, national_api
    x = {"地上層數": "4層", "地下層數": "1層", "核發執照字號": "(80)基使字第1號", "建造類別": "新建", "竣工日期": "080年01月01日",
         "發照日期": "", "構造別": "鋼筋混凝土造", "建築物用途": "住宅", "建築面積": "80㎡",
         "門牌": [{"路街段巷弄": "中正路", "號": "16號"}]}
    raw, out = tmp_path / "raw", tmp_path / "door.csv"
    raw.mkdir()
    lines = [{"key": ["中正區", "中正路16號"], "data": [x]}, {"key": ["中正區", "中正路18號"], "data": []},
             {"key": ["中正區", "中正路20號"], "data": [x | {"地上層數": "1層", "門牌": [{"路街段巷弄": "中正路", "號": "20號"}]}]}]
    (raw / "基隆市.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in lines))
    door = ("基隆市", "中正區", "中正路16號")
    # 地標的門牌也要通過地標的篩選（建築面積是外框好幾倍＝整個園區的使照）；一般建物不用
    monkeypatch.setattr(permit_api, "outlines", lambda: {door: ("某園區", None, 20.0, True, "osm:1")})
    assert build(raw, out, landmarks=False) == 0
    monkeypatch.setattr(permit_api, "outlines", lambda: {door: ("某公寓", None, 20.0, False, "osm:1")})
    assert build(raw, out, landmarks=False) == 1
    # 有名稱的建物裡查到不同樓層：分不出哪張是這棟，都不採用
    more = {"key": ["中正區", "中正路22號"], "data": [x | {"地上層數": "7層", "門牌": [{"路街段巷弄": "中正路", "號": "22號"}]}]}
    (raw / "基隆市.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in [*lines, more]))
    for name, n in (("某市場", 0), (None, 2)):
        about = (name, None, 900.0, False, "osm:1")
        monkeypatch.setattr(permit_api, "outlines", lambda a=about: {door: a, ("基隆市", "中正區", "中正路22號"): a})
        assert build(raw, tmp_path / "two.csv", landmarks=False) == n
    [r] = national_api(str(out))
    assert (r["county"], r["town"], r["base"], r["floors_above"], r["year"], r["source"]) == (
        "基隆市", "中正區", "中正路16號", 4, 1991, API_SOURCE)
    assert national_api(str(tmp_path / "none.csv")) == []


def test_doors_needs_a_known_county(monkeypatch):
    import sys

    import pytest

    from sitefloor import permit_api
    for args in (["--doors"], ["--doors", "--build-only"], ["--doors", "火星市"]):
        monkeypatch.setattr(sys, "argv", ["permit_api", *args])
        with pytest.raises(SystemExit, match="基隆市"):
            permit_api.main()


def test_api_permits_do_not_apply_to_sub_numbers():
    """全國建管的使照只給門牌完全相同的用：借給之號（16之2號 → 16號）和實價相符只有六成。"""
    import duckdb

    from sitefloor.lookup import _PERMIT_SQL
    from sitefloor.permits import API_SOURCE
    con = duckdb.connect()
    con.execute("CREATE TABLE q AS SELECT * FROM (VALUES (1, '某市', '某區', '甲路16之2號', '甲路16號'), "
                "(2, '某市', '某區', '甲路16號', '甲路16號'), (3, '某市', '某區', '乙路8之1號', '乙路8號')) "
                "t(idx, county, town, base, base_main)")
    con.execute("CREATE TABLE permits AS SELECT *, 0 AS floors_below, '' AS structure, 1991 AS year, 'x' AS permit_no, false AS small, "
                f"CASE WHEN source = '{API_SOURCE}' THEN []::VARCHAR[] END AS lend, NULL::VARCHAR[] AS no_lend "
                f"FROM (VALUES ('某市', '某區', '甲路16號', 5, '{API_SOURCE}'), ('某市', '某區', '乙路8號', 4, '新北市建築執照存查')) "
                "t(county, town, base, floors_above, source)")
    got = {r[0]: r[1] for r in con.execute(_PERMIT_SQL).fetchall()}
    assert got == {2: 5, 3: 4}


def test_usable_rejects_tall_gas_station():
    from sitefloor.permit_api import usable
    assert not usable(5, 260.0, "某某加油站", None, 1450.0)
    assert usable(2, 63.0, "某某加油站", None, 1080.0)


def test_weak_adds_only_unreliable_estimates():
    from sitefloor.permit_api import needs_permit
    near, lane = "推估：附近 100 公尺實價", "推估：同巷鄰近門牌"
    assert needs_permit(None, None, "無", weak=False) and needs_permit(float("nan"), None, "無", weak=True)
    assert not needs_permit(4, near, "低", weak=False)
    assert needs_permit(4, near, "低", weak=True) and needs_permit(4, "推估：同路門牌", "低", weak=True)
    assert not needs_permit(4, near, "中", weak=True) and not needs_permit(4, lane, "低", weak=True)


def test_lane_adds_same_lane_estimates():
    from sitefloor.permit_api import needs_permit
    near, lane = "推估：附近 100 公尺實價", "推估：同巷鄰近門牌"
    assert needs_permit(4, lane, "中", weak=False, lane=True) and not needs_permit(4, lane, "中", weak=True)
    assert not needs_permit(4, near, "低", weak=False, lane=True)
    assert not needs_permit(4, "推估：同點位門牌", "高", weak=True, lane=True)


def test_doors_skip_permits_whose_top_floor_is_small(tmp_path, monkeypatch):
    """一張使照涵蓋很多棟、只有少數棟到最高層：一般門牌不採用；地標照舊。"""
    import json

    from sitefloor import permit_api
    monkeypatch.setattr(permit_api, "outlines", dict)

    def rows(top, prefix="", *, landmarks=False):
        floors = [{"樓層別": f"{prefix}地上00{i}層", "樓層面積": f"{a}㎡"} for i, a in ((1, 4000), (2, 4200), (3, 4200), (4, top))]
        x = {"建造類別": "新建", "核發執照字號": "甲", "構造別": "", "地上層數": "4層", "地下層數": "", "建築面積": "", "發照日期": "",
             "竣工日期": "", "建築物用途": "", "門牌": [{"路街段巷弄": "中正路", "號": "16號"}], "樓層概要": floors}
        (tmp_path / "基隆市.jsonl").write_text(json.dumps({"key": ["中正區", "中正路16號"], "data": [x]}, ensure_ascii=False))
        return permit_api.build(tmp_path, tmp_path / "o.csv", landmarks=landmarks)

    assert rows(126) == 0 and rows(126, "A棟") == 0
    assert rows(3000) == 1 and rows(3000, "A棟") == 1
    assert rows(126, landmarks=True) == 1
    assert permit_api.top_share({"地上層數": "4層", "樓層概要": None}) is None
