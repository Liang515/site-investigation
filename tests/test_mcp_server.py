import pytest

from sitefloor import mcp_server


def test_shape_groups_and_drops_empty():
    r = {"input": "a", "normalized": "臺北市某路1號", "floors_above": 6, "floors_below": None, "usage": "住家用", "hydrant_m": 0,
         "source": "實價登錄", "note": "", "lon": 121.5, "lat": 25.0, "trades": [{"total_price": 1}]}
    out = mcp_server.shape(r)
    assert out["構造"] == {"地上樓層": 6} and out["用途"] == {"主要用途": "住家用"}
    assert out["消防防護"] == {"最近消防栓_m": 0}  # 0 是有效值
    assert out["資料依據"] == {"樓層來源": "實價登錄"} and "曝險" not in out and "提醒" not in out
    assert "total_price" not in str(out)


def test_shape_unknown_floor_and_rough_position():
    out = mcp_server.shape({"input": "a", "normalized": "南投縣某路1號", "approx": {"lon": 120.6, "lat": 23.9, "road": "某路"}})
    assert "提醒" in out and "不是門牌所在" in out["概略位置"]["說明"] and "座標" not in out


def test_batch_limit():
    with pytest.raises(ValueError, match="最多"):
        mcp_server.lookup_buildings(["x"] * (mcp_server.MAX_ADDRESSES + 1))
