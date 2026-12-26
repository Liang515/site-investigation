import datetime as dt
import json

import shapely

from sitefloor import audit
from sitefloor.render import resolve_overlaps

TODAY = dt.date(2026, 11, 6)


def codes(r, overlap=None):
    return [c for c, _ in audit.check(r, TODAY, overlap)]


def test_floors_conflict_and_ratio():
    r = {"uid": "osm:1", "tier": 1, "floors": 25, "f_osm": 25, "f_city": 17, "osm_height": 12}
    assert codes(r) == ["floors_conflict", "height_ratio"]
    # 顯示的樓層有實價支持，只有 OSM 不同：OSM 標錯
    assert codes({"uid": "osm:7", "tier": 1, "floors": 18, "f_trade": 18, "f_osm": 1}) == ["osm_mislabel"]
    # 顯示使照 1 層、OSM 7 層：要查
    assert codes({"uid": "osm:8", "tier": 1, "floors": 1, "f_permit": 1, "f_osm": 7}) == ["floors_conflict"]
    assert codes({"uid": "osm:2", "tier": 3, "floors": 7, "f_trade": 7, "f_osm": 8}) == []  # 差一層不算
    # 實價與 OSM 一致，只有使照不同（一張使照包好幾棟、或增建小使照）：網站沒錯
    assert codes({"uid": "osm:9", "tier": 1, "floors": 23, "f_trade": 23, "f_permit": 28, "f_osm": 23}) == ["permit_other"]
    assert codes({"uid": "osm:10", "tier": 1, "floors": 26, "f_trade": 26, "f_permit": 2, "f_osm": 25}) == ["permit_other"]
    # 沒有 OSM 可佐證：照樣要查
    assert codes({"uid": "osm:11", "tier": 1, "floors": 25, "f_trade": 25, "f_permit": 10}) == ["floors_conflict"]


def test_unknown_year_and_small_permit():
    assert codes({"uid": "osm:3", "tier": 1, "floors": None}) == ["floors_unknown"]
    assert codes({"uid": "osm:4", "tier": 3, "floors": None}) == []  # 第 3 級不管樓層未知
    # 改建建照被當成興建年
    assert codes({"uid": "tp:1", "tier": 1, "floors": 4, "city_year": 2005, "trade_year": 1980}) == ["year_suspect"]
    assert codes({"uid": "osm:5", "tier": 2, "floors": 12, "permit_small": True}) == ["permit_small"]


def test_curated_within_limit_suppresses_other_checks():
    r = {"uid": "osm:6", "tier": 1, "floors": None, "f_osm": 25, "f_city": 17, "c_checked": "2026-10-01"}
    assert codes(r) == []
    assert codes(r, overlap="tp:9") == ["overlap_drawn"]
    # 校正過期：要重新查證，其他來源的矛盾一起列出
    assert codes({**r, "c_checked": "2025-01-01"}) == ["stale_check", "floors_conflict", "floors_unknown"]


def test_county_batches_cover_all_once():
    sizes = {c: i * 1000 for i, c in enumerate(audit.COUNTIES)}
    b = audit.county_batches(sizes)
    assert sorted(c for x in b for c in x) == sorted(audit.COUNTIES) and len(b) == audit.COUNTY_BATCHES


def test_auto_scope_rotates(tmp_path, monkeypatch):
    import pandas as pd
    monkeypatch.setattr(audit, "ROTATION_FILE", tmp_path / "rot.json")
    tiers = pd.DataFrame({"uid": [f"u{i}" for i in range(22)], "tier": [4] * 22, "county": audit.COUNTIES})
    seen = set()
    for _ in range(audit.COUNTY_BATCHES):
        t, _, rot = audit.pick_targets(tiers, "auto", dt.date(2026, 11, 16), {})
        seen |= set(t.county)
        (tmp_path / "rot.json").write_text(json.dumps(rot))  # run() 跑完才寫
    assert seen == set(audit.COUNTIES)  # 一輪掃完全部縣市
    assert rot["next"] == audit.COUNTY_BATCHES


def _sq(x, y, w):
    d = w / 2 * 1e-5
    return shapely.box(x - d, y - d, x + d, y + d)


def test_resolve_overlaps_same_building_vs_tower():
    # 外框差不多大、OSM 樓層和建照差很多：同一棟，只畫建照
    city, drop = resolve_overlaps([("osm:a", 25, None, None, _sq(0, 0, 28))], [("tp:1", 17, "臺北市建照套繪圖", _sq(0, 0, 30))],
                                  set(), set(), "臺北市建照")
    assert [c[0] for c in city] == ["tp:1"] and drop == {0}
    # 裙樓上的塔樓：外框明顯較小，兩個都畫
    city, drop = resolve_overlaps([("osm:b", 20, None, None, _sq(0, 0, 10))], [("tp:2", 5, "臺北市建照套繪圖", _sq(0, 0, 40))],
                                  set(), set(), "臺北市建照")
    assert [c[0] for c in city] == ["tp:2"] and drop == set()
    # 建照只有 1 層、OSM 同位置 11 層：增建小建照，改畫 OSM
    # 和有立體模型的建物只重疊一小塊、樓層一樣：同一張建照的附屬範圍，不畫；樓層不同的照畫
    for f, n in ((30, 0), (9, 1)):
        city, _ = resolve_overlaps([("osm:m", 30, None, None, _sq(0, 0, 40))], [("tp:9", f, "臺北市建照套繪圖", _sq(36e-5, 0, 40))],
                                   {"osm:m"}, {"osm:m"}, "臺北市建照")
        assert len(city) == n
    city, drop = resolve_overlaps([("osm:c", 11, None, None, _sq(0, 0, 30))], [("tp:3", 1, "臺北市建照套繪圖", _sq(0, 0, 30))],
                                  set(), set(), "臺北市建照")
    assert city == [] and drop == set()


def test_resolve_overlaps_split_outline():
    # OSM 把建照外框切成兩塊、一塊和建照同樓層、另一塊只靠 OSM 標註而差一層：同一棟，只畫建照（不畫成一半高一半低）
    north, south = shapely.box(-1.5e-4, 0, 1.5e-4, 1.5e-4), shapely.box(-1.5e-4, -1.5e-4, 1.5e-4, 0)
    split = [("osm:n", 19, None, None, north), ("osm:s", 20, None, None, south)]
    city, drop = resolve_overlaps(split, [("tp:4", 20, "臺北市建照套繪圖", _sq(0, 0, 30))], set(), set(), "臺北市建照",
                                  {"osm:n"})
    assert [c[0] for c in city] == ["tp:4"] and drop == {0, 1}
    # 差一層的那塊有棟內門牌的實價或使照：是另一棟，照畫 OSM
    city, drop = resolve_overlaps(split, [("tp:4", 20, "臺北市建照套繪圖", _sq(0, 0, 30))], set(), set(), "臺北市建照")
    assert city == [] and drop == set()
    # 兩塊都和建照同樓層、或另一塊是樓層差很多的裙樓：照畫 OSM
    city, drop = resolve_overlaps([("osm:n", 20, None, None, north), ("osm:s", 20, None, None, south)],
                                  [("tp:5", 20, "臺北市建照套繪圖", _sq(0, 0, 30))], set(), set(), "臺北市建照")
    assert city == [] and drop == set()
    city, drop = resolve_overlaps([("osm:n", 4, None, None, north), ("osm:s", 20, None, None, south)],
                                  [("tp:6", 20, "臺北市建照套繪圖", _sq(0, 0, 30))], set(), set(), "臺北市建照")
    assert city == [] and drop == set()


def test_resolve_overlaps_invalid_geometry():
    # 自相交（8 字形）的外框不能讓整個範圍的地圖失敗
    bowtie = shapely.Polygon([(0, 0), (3e-4, 3e-4), (3e-4, 0), (0, 3e-4), (0, 0)])
    assert not bowtie.is_valid
    city, _ = resolve_overlaps([("osm:x", 5, None, None, _sq(1.5e-4, 1.5e-4, 30))],
                               [("tc:1", 3, "臺中市建物圖", bowtie)], set(), set(), "臺北市建照")
    assert isinstance(city, list)


def test_unknown_osm_covered_by_many_small_outlines():
    # 樓層未知的 OSM 大外框被四個建物圖小外框蓋滿：不畫 OSM
    smalls = [(f"tc:{k}", 5, "臺中市建物圖", _sq(x, y, 14)) for k, (x, y) in
              enumerate([(-7e-5, -7e-5), (7e-5, -7e-5), (-7e-5, 7e-5), (7e-5, 7e-5)])]
    city, drop = resolve_overlaps([("osm:big", None, None, None, _sq(0, 0, 30))], smalls, set(), set(), "臺北市建照")
    assert drop == {0} and len(city) == 4


def test_unknown_osm_inside_known_osm():
    # 樓層未知的 OSM 外框落在有樓層的 OSM 建物裡（重複外框、大樓裡的小構造）：不畫；
    # 反過來，樓層未知的大外框裡有一棟有樓層的小建物：照畫
    osm = [("osm:mall", 8, None, None, _sq(0, 0, 40)), ("osm:dome", None, None, None, _sq(0, 0, 10)),
           ("osm:site", None, None, None, _sq(1e-3, 0, 40)), ("osm:shop", 2, None, None, _sq(1e-3, 0, 10))]
    _, drop = resolve_overlaps(osm, [], set(), set(), "臺北市建照")
    assert drop == {1}


def test_nested_outline_not_drawn_twice():
    # 小外框幾乎整個落在已畫的大外框裡、又沒有高出 TOWER_MARGIN 層以上：同一棟畫了兩次（內外圈），不畫小的
    # OSM 大外框 4 層、裡面建物圖小外框 6 層 → 不畫建物圖
    city, drop = resolve_overlaps([("osm:big", 4, None, None, _sq(0, 0, 60))], [("tc:in", 6, "臺中市建物圖", _sq(0, 0, 8))],
                                  set(), set(), "臺北市建照")
    assert city == [] and drop == set()
    # 建物圖大外框裡的 OSM 小外框（同樓層）、建物圖自己重複的外框 → 都只畫大的
    city, drop = resolve_overlaps([("osm:in", 6, None, None, _sq(5e-4, 0, 8))],
                                  [("tp:big", 6, "臺北市建照套繪圖", _sq(5e-4, 0, 60)), ("tp:dup", 6, "臺北市建照套繪圖", _sq(5e-4, 0, 58))],
                                  set(), set(), "臺北市建照")
    assert [c[0] for c in city] == ["tp:big"] and drop == {0}
    # 裡面的小外框高出 TOWER_MARGIN 層以上（塔樓）、大外框樓層未知、或是人工校正的：照畫
    city, drop = resolve_overlaps([("osm:tower", 20, None, None, _sq(0, 0, 8)), ("osm:fix", 6, None, None, _sq(1e-3, 0, 8))],
                                  [("tc:podium", 4, "臺中市建物圖", _sq(0, 0, 60)), ("tc:site", None, "臺中市建物圖", _sq(1e-3, 0, 60))],
                                  set(), {"osm:fix"}, "臺北市建照")
    assert [c[0] for c in city] == ["tc:podium", "tc:site"] and drop == set()
    # 只有一部分重疊（< 80%）：兩個都畫
    city, drop = resolve_overlaps([("osm:half", 6, None, None, _sq(2.5e-4, 0, 20))], [("tc:b", 6, "臺中市建物圖", _sq(0, 0, 60))],
                                  set(), set(), "臺北市建照")
    assert len(city) == 1 and drop == set()


def test_resolve_overlaps_confirmed_osm_overrides_tp():
    # OSM 外框大半落在臺北建照裡，且實價與使照一致（confirmed）→ 優先改畫 OSM（避開建照套繪圖錯填鄰棟樓層）
    city, drop = resolve_overlaps([("osm:a", 23, None, None, _sq(0, 0, 28))],
                                  [("tp:1", 11, "臺北市建照套繪圖", _sq(0, 0, 30))],
                                  set(), set(), "臺北市建照", confirmed={"osm:a"})
    assert city == [] and drop == set()
    # OSM 大外框橫跨鄰棟、只有一小部分落在建照裡（< 50%）→ 不能因為 confirmed 就蓋掉建照
    city, drop = resolve_overlaps([("osm:big", 14, None, None, _sq(0, 0, 80))],
                                  [("tp:2", 6, "臺北市建照套繪圖", _sq(4e-4, 0, 50))],
                                  set(), set(), "臺北市建照", confirmed={"osm:big"})
    assert [c[0] for c in city] == ["tp:2"]
    # 框內仍有只靠 OSM 標註且差 1–2 層的分割塊（split）→ 仍保留建照，避免同一棟一半高一半低
    north, south = shapely.box(-1.5e-4, 0, 1.5e-4, 1.5e-4), shapely.box(-1.5e-4, -1.5e-4, 1.5e-4, 0)
    city, drop = resolve_overlaps([("osm:n", 19, None, None, north), ("osm:s", 20, None, None, south)],
                                  [("tp:3", 20, "臺北市建照套繪圖", _sq(0, 0, 30))],
                                  set(), set(), "臺北市建照", osm_only={"osm:n"}, confirmed={"osm:s"})
    assert [c[0] for c in city] == ["tp:3"] and drop == {0, 1}


def test_podium_outline_drawn_low_with_tower():
    from sitefloor.render import inner_tower, podiums, with_podium_floors
    big, tower = _sq(0, 0, 60), _sq(0, 0, 30)
    alone = [("osm:p", 32, None, None, big)]
    assert podiums(alone, {"osm:p": 3}, set()) == {0: (3, False)}
    assert podiums(alone, {"osm:p": 3}, {"osm:p"}) == {}  # 人工校正的照原樣
    assert podiums(alone, {"osm:p": 25}, set()) == {}  # OSM 標的就是高樓
    assert podiums([("osm:s", 32, None, None, _sq(0, 0, 30))], {"osm:s": 3}, set()) == {}  # 一般大小的外框：OSM 標錯
    # OSM 標的高度也只有裙樓高：外框就是裙樓，不加塔樓
    assert podiums([("osm:p", 32, 15, None, big)], {"osm:p": 3}, set()) == {0: (3, True)}
    assert podiums([("osm:p", 32, 110, None, big)], {"osm:p": 3}, set()) == {0: (3, False)}
    t = inner_tower(big)
    assert big.contains(t) and 0.37 < t.area / big.area < 0.43
    # 框裡有塔樓外框：裙樓用自己的樓層比，塔樓留著
    both = [*alone, ("osm:t", 32, None, None, tower)]
    pod = podiums(both, {"osm:p": 3, "osm:t": 32}, set())
    assert pod == {0: (3, True)}
    _, drop = resolve_overlaps(with_podium_floors(both, pod), [], set(), set(), "臺北市建照")
    assert drop == set()
    assert resolve_overlaps(both, [], set(), set(), "臺北市建照")[1] == {1}


def test_part_parents():
    import duckdb

    from sitefloor.render import part_parents

    con = duckdb.connect()
    assert part_parents(con) == set()  # 沒有分棟表
    con.execute("CREATE TABLE osm_parts AS SELECT 'osm:p1' AS uid, 'osm:a' AS parent_uid")
    assert part_parents(con) == {"osm:a"}


def test_offset_duplicates_drawn_once():
    """不同圖資畫的同一棟、位置偏移：樓層未知的不畫、差一層內只畫大的；差更多或只是相鄰的照畫。"""
    def draw(f_osm, f_city, shift):
        city, drop = resolve_overlaps([("osm:a", f_osm, None, None, _sq(0, 0, 40))], [("tc:1", f_city, "臺中市建物圖", _sq(shift * 1e-5, 0, 38))],
                                      set(), set(), "臺北市建照")
        return 1 - len(drop), len(city)

    assert draw(None, 4, 17) == (0, 1)
    assert draw(None, 4, 34) == (1, 1)
    two = [("osm:a", 5, None, None, _sq(0, 0, 40)), ("osm:b", 4, None, None, _sq(17e-5, 0, 38)), ("osm:c", 12, None, None, _sq(0, 17e-5, 38))]
    assert resolve_overlaps(two, [], set(), set(), "臺北市建照")[1] == {1}
    assert resolve_overlaps(two, [], set(), {"osm:b"}, "臺北市建照")[1] == set()


def test_podium_under_parts():
    from sitefloor.render import podium_under_parts

    assert podium_under_parts(24, [(38, None, 140, 24, None, "osm:p")]) == 24
    assert podium_under_parts(105, [(20, None, 105, None, None, "osm:p")]) is None
    assert podium_under_parts(None, [(38, None, 140, 24, None, "osm:p")]) is None


def test_model_floors_used_by_lookup_and_audit():
    """只補樓層、沒有立體模型的地標：查地址用補的樓層（周邊推估或查無都蓋掉，實際來源不蓋），稽核不再列查不到樓層。"""
    import datetime as dt

    import pandas as pd

    from sitefloor.audit import check
    from sitefloor.lookup import _landmark_floors

    uid = "osm:305544904"
    df = pd.DataFrame({"osm_uid": [uid, uid, uid, "osm:other"], "floors_above": [4, None, 12, None],
                       "source": ["推估：附近", None, "使用執照", None], "confidence": ["低", "無", "高", "無"], "note": [""] * 4})
    _landmark_floors(df)
    assert df.floors_above[:3].tolist() == [15, 15, 12] and pd.isna(df.floors_above[3])
    row = {"tier": 1, "floors": None}
    assert not check(row | {"uid": uid}, dt.date(2026, 12, 25), None)
    assert check(row | {"uid": "osm:other"}, dt.date(2026, 12, 25), None)[0][0] == "floors_unknown"


def test_廠房裡的煙囪不算重疊(monkeypatch):
    import duckdb

    con = duckdb.connect()
    con.execute("CREATE TABLE osm_buildings (uid VARCHAR, curated_floors INT, trade_floors INT, permit_floors INT, levels INT, height DOUBLE, name VARCHAR, wkb BLOB)")
    con.execute("CREATE TABLE buildings (uid VARCHAR, floors_above INT, source VARCHAR, wkb BLOB)")
    con.execute("CREATE TABLE osm_parts (uid VARCHAR, parent_uid VARCHAR)")
    for uid, floors, w in (("osm:plant", 4, 60), ("osm:stack", None, 6)):
        con.execute("INSERT INTO osm_buildings VALUES (?, NULL, NULL, NULL, ?, NULL, NULL, ?)", [uid, floors, shapely.to_wkb(_sq(0, 0, w))])
    monkeypatch.setattr(audit, "STANDING", {"osm:stack"})
    assert audit.overlaps(con, {"osm:plant", "osm:stack"}) == {}
