"""地政建物登記（內政部地籍圖資網路便民服務系統）：用門牌座標查那塊地上各建號的總樓層數與完成日期。

網站沒有正式 API：照網頁的步驟查（權杖 → 座標找地號 → 地號列建號 → 建號明細）。
只給回報審核少量使用（sitefloor.autoreview，每天最多幾筆），不做整批抓取；網站改版就會丟 EasymapError。
"""

import http.cookiejar
import json
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

import certifi

from sitefloor.address import cn2int

BASE = "https://easymap.moi.gov.tw/Z10Web/"
MAX_BUILDINGS = 20  # 建號超過這個數量不逐一查（不替對方網站增加負擔），交給人工
PAUSE_S = 1.0


class EasymapError(Exception):
    """連線失敗或回應格式和預期不同（不是「查無資料」）。"""


@dataclass(frozen=True)
class Building:
    """一個建號的登記內容；讀不到的欄位是 None。below：這個建號登記到的最深地下層（只寫「地下層」時是 None）。"""
    floors: int | None
    year: int | None
    below: int | None


def roc_year(digits: str) -> int | None:
    """民國年月日 0590311 → 1970；不合理回 None。"""
    if not re.fullmatch(r"\d{6,7}", digits):
        return None
    y, m, d = int(digits[:-4]), int(digits[-4:-2]), int(digits[-2:])
    return y + 1911 if y and 1 <= m <= 12 and 1 <= d <= 31 else None


def _text(html: str) -> str:
    html = re.sub(r"(?s)<(script|style)\b.*?</\1>", " ", html)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>|&nbsp;", " ", html)).strip()


def parse_building(html: str) -> Building:
    t = _text(html)
    f = re.search(r"樓層數\s*(\d*)", t)
    d = re.search(r"建物完成日期\s*(\d*)", t)
    if not f or not d:
        raise EasymapError("建號明細沒有樓層數或完成日期欄位，網站可能改版")
    floors = int(f.group(1) or 0)
    below = [cn2int(x) or 0 for x in re.findall(r"地下([一二三四五六七八九十\d]+)層", t)]
    deepest = None if "地下層" in t else max(below, default=0)
    return Building(floors if 1 <= floors <= 110 else None, roc_year(d.group(1)), deepest)


def parse_parcel(html: str) -> list[tuple[str, str, str]]:
    """地號明細 → 建號清單（地政事務所、段、建號）。"""
    if "地號" not in _text(html):
        raise EasymapError("地號明細格式和預期不同，網站可能改版")
    return sorted(set(re.findall(r"getBuildDetail\(\s*'(\w+)'\s*,\s*'(\w+)'\s*,\s*'(\w+)'", html)))


class Client:
    def __init__(self):
        jar = urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        tls = urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=certifi.where()))
        self._opener = urllib.request.build_opener(jar, tls)

    def _req(self, path: str, data: dict | None = None) -> str:
        body = None if data is None else urllib.parse.urlencode(data).encode()
        req = urllib.request.Request(BASE + path, data=body, headers={
            "User-Agent": "Mozilla/5.0 (compatible; site-investigation)", "Referer": BASE + "Normal",
            "X-Requested-With": "XMLHttpRequest"})
        try:
            with self._opener.open(req, timeout=40) as r:
                return r.read(5_000_000).decode("utf-8", "replace")
        except (OSError, urllib.error.URLError) as e:
            raise EasymapError(f"連線失敗：{e}") from e

    def _post(self, path: str, data: dict) -> str:
        html = self._req("layout/setToken.jsp", {})
        tag = re.search(r"<input[^>]*name=[\"']token[\"'][^>]*>", html)
        value = re.search(r"value=[\"']([^\"']+)", tag.group(0)) if tag else None
        if not value:
            raise EasymapError("拿不到查詢權杖，網站可能改版")
        return self._req(path, {**data, "struts.token.name": "token", "token": value.group(1)})

    def buildings(self, lon: float, lat: float, county: str, town: str) -> tuple[list[Building], str]:
        """座標所在地號的建物；第二個值是查不到時的原因。"""
        self._req("Normal")
        raw = self._post("Land_json_getMapImageLayersByCoord", {"wgs84x": f"{lon:.6f}", "wgs84y": f"{lat:.6f}"})
        try:
            land = json.loads(raw)
        except ValueError:
            raise EasymapError("座標查地號的回應不是 JSON，網站可能改版") from None
        if not isinstance(land, dict):
            raise EasymapError("座標查地號的回應格式和預期不同")
        if not land.get("landNo"):
            return [], "這個位置查不到地號"
        where = f"{land.get('cityName', '')}{land.get('townName', '')}".replace("台", "臺")
        if where != f"{county}{town}":
            return [], "地號所在的行政區和地址不同"
        keys = ("cityCode", "townCode", "office", "sectNo", "landNo")
        found = parse_parcel(self._post("LandDesc_ajax_detail", {k: land.get(k, "") for k in keys}))
        if not found:
            return [], "這塊地沒有登記建物"
        if len(found) > MAX_BUILDINGS:
            return [], f"這塊地有 {len(found)} 個建號，太多不逐一查"
        out = []
        for office, sect, no in found:
            time.sleep(PAUSE_S)
            out.append(parse_building(self._post("BuildDesc_ajax_detail",
                                                 {"office": office, "sectNo": sect, "buildNo": no})))
        return out, ""
