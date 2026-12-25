from app import server
from sitefloor.address import parse
from sitefloor.landmarks import LANDMARKS, name_of, resolve


def test_resolve_variants():
    for text in ["台北101", "臺北 101", "臺北１０１", "Taipei101"]:
        assert resolve(text) == ("臺北市信義區信義路五段7號", text)
    assert resolve("臺北市信義區信義路五段7號") is None


def test_landmark_addresses_parse():
    names = [n for _, ns in LANDMARKS for n in ns]
    assert len(names) == len(set(names)), "地標名稱重複"
    for addr, _ in LANDMARKS:
        a = parse(addr)
        assert a.county and a.town and a.base.endswith("號"), addr


def test_name_of():
    assert name_of("臺北市松山區敦化北路3號") == "台北田徑場"
    assert name_of("臺北市松山區敦化北路3之1號") is None
    assert name_of("") is None and name_of(None) is None


def test_lookup_card_falls_back_to_landmark_name(monkeypatch):
    """門牌沒連到有名稱的外框時，卡片用地標表的名稱；有其他來源的名稱時不蓋掉。"""
    hit = {"county": "臺北市", "town": "松山區", "normalized": "臺北市松山區敦化北路3號", "lon": 121.55, "lat": 25.05}
    monkeypatch.setattr(server, "_cur", lambda: None)
    monkeypatch.setattr(server, "_covered", set)
    monkeypatch.setattr(server, "_has_table", lambda t: False)
    monkeypatch.setattr(server, "_has_column", lambda t, c: False)
    monkeypatch.setattr(server, "_track", lambda *a: None)
    monkeypatch.setattr(server, "lookup", lambda *a, **k: dict(hit))
    monkeypatch.setattr(server, "_project_name", lambda *a: None)
    assert server.api_lookup("台北田徑場")["name"] == "台北田徑場"
    monkeypatch.setattr(server, "_project_name", lambda *a: "建案名")
    assert server.api_lookup("台北田徑場")["name"] == "建案名"
