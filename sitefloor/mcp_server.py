"""MCP 查詢介面（本機 stdio）：讓 Claude 等 AI 工具直接查 COPE 資料。讀本機的 data/serve，不經過正式站、不記使用次數。

安裝到 Claude Code：
  claude mcp add building-cope -- uv run --directory <專案路徑> --group mcp python -m sitefloor.mcp_server
"""

import contextlib
import os
import sys

MAX_ADDRESSES = 50

# 回傳欄位依 COPE 分組；沒有資料的欄位不列
GROUPS: dict[str, dict[str, str]] = {
    "構造": {"floors_above": "地上樓層", "floors_below": "地下樓層", "structure": "構造", "btype": "建物型態", "year": "年份",
             "year_kind": "年份依據", "total_area": "總樓地板面積_m2", "total_area_note": "面積說明"},
    "用途": {"usage": "主要用途", "usage_source": "用途來源", "zoning": "使用分區", "biz_ind": "營業登記",
             "biz_fire": "用火或高風險營業", "factory_ind": "工廠登記", "factory_hazard": "工廠危險性"},
    "消防防護": {"fire_station": "最近消防分隊", "fire_station_m": "消防分隊距離_m", "hydrant_m": "最近消防栓_m",
                 "hydrants_100m": "100公尺內消防栓數", "code_sprinkler": "自動撒水設備（法規推估）",
                 "code_power": "緊急電源（法規推估）"},
    "曝險": {"neighbor_m": "最近鄰棟_m", "neighbors_10m": "10公尺內鄰棟數", "flood500": "淹水潛勢_24小時500mm",
             "flood650": "淹水潛勢_24小時650mm", "liquefaction": "土壤液化", "fault": "活動斷層", "landslide": "山崩地滑",
             "debris": "土石流"},
    "資料依據": {"source": "樓層來源", "level": "比對層級", "confidence": "信心", "note": "說明"},
}


def shape(r: dict) -> dict:
    """查詢結果 → 依 COPE 分組的中文欄位。"""
    out: dict = {"輸入": r.get("input"), "地址": r.get("normalized")}
    if r.get("name"):
        out["建物名稱"] = r["name"]
    for group, cols in GROUPS.items():
        if got := {label: r[k] for k, label in cols.items() if r.get(k) not in (None, "")}:
            out[group] = got
    if r.get("lon") is not None:
        out["座標"] = {"經度": round(r["lon"], 6), "緯度": round(r["lat"], 6)}
    elif a := r.get("approx"):
        out["概略位置"] = {"經度": a["lon"], "緯度": a["lat"], "說明": "同名道路或鄉鎮的位置，不是門牌所在"}
    if r.get("floors_above") is None:
        out["提醒"] = "查無樓層；可先用 suggest_address 確認地址寫法"
    return out


def query(address: str) -> dict:
    from fastapi import BackgroundTasks

    from app import server

    with contextlib.redirect_stdout(sys.stderr):  # stdout 是 MCP 通訊用的，程式裡的 print 不能混進去
        return shape(server.api_lookup(address, bg=BackgroundTasks()))  # 不執行 bg＝不記使用次數


def lookup_building(address: str) -> dict:
    """查一個臺灣地址或地標名稱的建物 COPE 資料：構造與樓層、用途、消防防護、曝險（鄰棟、淹水、液化、斷層等）。
    地址要含縣市、鄉鎮市區與門牌號。回傳附資料來源與信心；信心低或標「推估」的不能當成確認值。"""
    return query(address)


def lookup_buildings(addresses: list[str]) -> list[dict]:
    """一次查多個地址（最多 50 個），每筆格式和 lookup_building 相同。"""
    if len(addresses) > MAX_ADDRESSES:
        raise ValueError(f"一次最多 {MAX_ADDRESSES} 個地址，請分批")
    return [query(a) for a in addresses]


def suggest_address(text: str) -> list[dict]:
    """地址打錯字、不完整，或只知道建物名稱時，列出最接近的真實門牌。"""
    from app import server

    with contextlib.redirect_stdout(sys.stderr):
        return [{"名稱或地址": s["text"], "查詢用地址": s.get("addr") or s["text"]} for s in server.api_suggest(text)]


TOOLS = (lookup_building, lookup_buildings, suggest_address)


def main() -> None:
    from mcp.server import MCPServer
    from mcp.types import ToolAnnotations

    os.environ.setdefault("SITEFLOOR_PARQUET", "1")  # 讀部署用 Parquet：重建資料庫時也能查，不會互相鎖住
    app = MCPServer("building-cope", instructions="臺灣建物 COPE 查詢（構造、用途、消防防護、曝險），資料來自政府開放資料與 OpenStreetMap。")
    for f in TOOLS:
        app.tool(annotations=ToolAnnotations(read_only_hint=True))(f)
    app.run()


if __name__ == "__main__":
    main()
