# 建物查詢平台

輸入台灣地址或地標，查詢建物地上／地下樓層、構造、建物型態、年份與災害潛勢，並附上資料來源和信心等級。

公開網址：https://site-investigation.vercel.app

## 使用

```bash
uv run uvicorn app.server:app --port 8765   # 開 http://localhost:8765
```

- **單筆**：在搜尋框輸入地址；地圖會飛到該建物，並以 3D 顯示樓層。
- **成交紀錄**：門牌（或其主號）有實價登錄買賣紀錄時，結果下方依原始申報列出；在地圖上點建物時，合併列出棟內各門牌的紀錄。列出成交日期、樓層、坪數（建物總面積與主建物）、總價、每坪單價、車位與備註（最多 300 筆，租賃不列，不做估價）。有 3 筆以上一般買賣時，上方畫每坪單價走勢：每筆一個點、這棟逐年中位數，背景是同鄉鎮同型態的中位數（區域統計），並摘要 2013 年以來的漲幅與和同區行情的差距（排除特殊交易，以及含車位但車位價格申報 0 的交易：車位價格算在總價裡，每坪單價偏低；列表照列並加註。區域統計照算，見 `sitefloor/stats.py` 說明）。
- **區域統計**（`/stats`）：全國、縣市、鄉鎮的住宅每坪單價中位數走勢（年／季，可分大樓、華廈、公寓、透天、套房）與成交筆數、有實價紀錄門牌的屋齡／型態／構造／總樓層分布、門牌落在各災害潛勢範圍的比例，附上一層區域比較。每週更新時由 `python -m sitefloor.stats` 預先算好（排除特殊交易等規則見該檔說明）。
- **總樓地板面積與公設比**（`sitefloor/areas.py`）：
  - 總樓地板面積：臺北、新北、新竹市的使用執照有；臺南市的使照只有地號，依使照字號對應公寓大廈清冊，只有民國 100 年後、有管委會的社區有，地上層數不同或一個社區有多張使照的不採用；其他縣市沒有可用的資料。面積是整張使照合計（可能含好幾棟），含地下層與屋突。臺北的資料沒有總數，用各樓層加總，並分棟列出每一層的面積（只有臺北有逐層資料）。變更使用的使照改用同門牌原使照的面積；和「建築面積 × 層數」差太多的不採用。沒有使照的建物留白，不推估。
  - 公設比：1 −（主建物＋附屬建物＋陽台）÷（建物總面積 − 車位面積），取同門牌買賣（點建物時是棟內各門牌）的中位數。只算公寓、華廈、大樓、套房、辦公、廠辦，而且總樓層要和建物相同；有車位但沒申報車位面積的交易算不準，不採用。
- **選擇地址**：預設分頁，依序點選縣市 → 鄉鎮市區 → 路街 → 巷弄 → 門牌號，不用打字；路和門牌太多時可以篩選。綠點表示這個門牌自己有實價登錄。
- **輸入地址（模糊搜尋）**：邊打邊列出最接近的真實門牌，可用滑鼠或上下鍵＋Enter 選。錯字（市正路→市政路）、簡寫（台中西屯→臺中市西屯區）、區名錯字（板僑區→板橋區）、只打一半都可以；沒有這個號碼時列最接近的號碼。查不到時結果下方會出現「你是不是要找」。
- **地標**：約 35 個常用地標名稱（台北101、85大樓、各市政府、車站…）可以直接查，清單在 `sitefloor/landmarks.py`。公共建物很少買賣，常常查不到樓層。
- **建物／建案名稱**：輸入名稱（沒有門牌號碼）時，建議清單列出名稱相符的建物與建案，附縣市與代表門牌，同名的好幾棟都列出來讓你挑；名稱完全相符而且只有一個門牌時，直接按 Enter 也會查。名稱來源：OSM 有名稱的建物、實價登錄預售屋的建案名稱（101 年起）、人工別名 `curated/building_names.csv`（名稱,地址,建物；資料裡找不到的知名建案，例：台北之星＝Diamond Towers；「建物」選填，直接指定地圖上的一棟（`osm:…`、`tc:…`），給門牌對不到的建物用，地址可留空）。名稱可以帶數字（雙橡園2925），輸入有「數字＋號」才當門牌。名稱表在 `sitefloor/names.py`，osm 步驟最後重建。
- **整批**（正式站目前暫停，`app/server.py` 的 `BATCH_ENABLED`）：把 Excel/CSV 拖到「整批查詢」。程式會自動找含「地址」或「門牌」的欄位，回傳 `<檔名>_樓層.xlsx`，裡面有「結果」和「摘要」兩個工作表。

地圖立體的優先順序：
1. **OpenStreetMap 建物**（每棟分開；全臺 17 萬棟可畫）：高度用 OSM 標的公尺數，沒有就用 樓層×3.2m；樓層以棟內門牌的實價登錄優先，其次 OSM 標註。
2. **市府建物圖**：臺中市全市、臺北市民國 90 年後的建照。和 OSM 重疊（外框 30% 以上被蓋住）時：
   - 臺中建物圖（對實價 53%）不如 OSM（70%），畫 OSM。
   - 臺北建照套繪圖（96%）比 OSM（64%）準，只有 OSM 最高樓層和建照一致時才改畫 OSM（例：富邦 A25 塔樓 54 層一致，OSM 把同建照的美術館分開畫）；不一致時保留建照（例：遼寧街 177 號建照 20 層、OSM 誤標 19 層）。
3. **方柱**：以上都沒有、但門牌有實價樓層的，畫成 10 公尺見方的方柱。

信心等級（依序取第一個有資料的來源；準確率是 2026-11-04 的留一驗證，`scripts/validate_infer.py`）：

| 信心 | 樓層來源 | 完全相符 |
|---|---|---|
| **高** | 這個門牌自己的實價登錄 | — |
| **高** | 同一棟（建物圖）或同一點位的其他門牌有實價，而且樓層一致 | 94–98% |
| **高** | 同一棟（OpenStreetMap 外框）的其他門牌有實價，而且樓層一致 | 97% |
| **高** | 使用執照：臺北市使照、臺南市公寓大廈清冊 | 95–96% |
| **中** | 之號門牌沒有實價，用主號的實價 | — |
| **中** | 使用執照：新北市建築執照存查、新竹市使照 | 92% |
| **中** | 臺北市建照套繪圖，門牌點在外框內（同一建照的低矮附屬建物可能被高估，所以不給高） | 96% |
| **中** | 同一條路巷、同一側、前後 6 號內至少 2 個門牌有實價，彼此最多差一層 | 93% |
| **低** | 門牌落在 OpenStreetMap 建物內，取 OSM 標註的樓層（building:levels） | 72% |
| **低** | 同一棟的其他門牌有實價，但樓層不一致（取眾數） | 62% |
| **低** | 只有臺中建物圖，高樓常被低估 | 53% |
| **待確認** | 地址沒寫鄉鎮市區，而且多個區都有這個門牌 | |
| **無** | 門牌存在，但沒有實價也推估不出來；或查不到門牌 | |

上表的準確率以有實價的門牌當答案（多為公寓、大樓）。改用使用執照當答案、量自己沒有實價的門牌（[docs/permit-validation.md](docs/permit-validation.md)，`PYTHONPATH=. uv run python scripts/validate_permits.py`）：樣本幾乎都是 2001 年後的新建物，住宅用附近、同巷、同路推估時完全相符只有 31–51%（新建物常比周圍舊房子高），信心「中」73%、「低」50%。

- 工廠／倉庫用同一棟或同一條巷子推估時，信心各降一級：同一棟 高→中（82%），同一條巷子 中→低（工廠 80%、倉庫 58%）。「廠辦」是分層出售的工業大樓，準確率和一般建物相當，不降。
- 實價登錄和建物圖樓層不同時，採實價登錄，並在「說明」欄註明。
- 年份與構造：實價登錄 > 使用執照（竣工年；對實價差一年內 95–98%，構造相符 96–98%）> 建物圖。地下樓層：使照 > 臺中建物圖。
- 之號門牌沒有自己的使照時借主號的（信心「中」）。臺北的使照逐一列出門牌，沒列到的之號多半是別棟，所以只有和主號在同一個建物外框、或座標相同的才借（和實價相符 31／40，不同外框 7／97）；新北離主號超過 40 公尺、又不在同一個外框的不借（11／55）；全國建管系統的使照一律不借。樓層、年份、構造、用途、面積同一規則（`permit_split.mark_lend`）。
- 使照只收有門牌的：臺南市使照、新竹縣使照只有地號，對不到地址（臺南的只用來補清冊的總樓地板面積）。臺北使照只有民國 90 年後、新北 91 年後。

## 建庫

```bash
uv run python -m sitefloor.build taichung taipei   # 建物圖、門牌點位 → data/db/sitefloor.duckdb
uv run python -m sitefloor.build osm_addr road_towns  # 沒有門牌點位的縣市改用 OSM 地址；嘉義市用道路判斷行政區
uv run python -m sitefloor.door_coords             # 校正同一門牌、座標卻相距很遠的點
uv run python -m sitefloor.trades plvr             # 實價登錄 → trades
uv run python -m sitefloor.derive                  # 推估用的衍生表（同棟、同巷、附近實價）
uv run python -m sitefloor.permits                 # 使用執照（data/raw/permits/，來源見 sitefloor/permits.py）
uv run python -m sitefloor.osm                     # OpenStreetMap 建物（data/raw/osm/taiwan-latest.osm.pbf，Geofabrik 下載）
uv run python -m sitefloor.areas                   # 總樓地板面積、公設比
uv run python -m sitefloor.coverage                # 各縣市涵蓋率（網頁統計表）
uv run python -m sitefloor.tiers                   # 建物分級（地標／指標、公共與場館…）→ building_tiers
uv run python -m sitefloor.audit --scope tier1     # 正確性檢查 → data/reports/audit_queue.csv（流程見 docs/audit.md）
uv run python -m sitefloor.export                  # 部署用 Parquet（data/serve/，每檔 80 MB 左右）
uv run pytest -q
```

這幾步要依序跑；任何一步的資料更新後，它後面的步驟都要重跑。

建庫前要先停掉 server（DuckDB 一次只能有一個寫入者）。

## 全國進度（2026-12-26）

樓層主要來源是**實價登錄**（101S4–115S3 共 58 季＋本期，約 574 萬筆有門牌的交易／租賃）；建物圖只當備援。
臺中驗證（對實價登錄）：建物圖樓層完全相符 52%、差一層內 87%，21 層以上只有 24% 相符（門牌點常落在裙樓上）。

涵蓋率以門牌號（不含樓層）計：

| 縣市 | 門牌號 | 自己有實價 | 高＋中信心 | 含低信心 |
|---|---|---|---|---|
| 臺北市 | 26 萬 | 38.9% | 71.0% | 82.1% |
| 新北市 | 48 萬 | 35.2% | 62.2% | 74.3% |
| 臺中市 | 77 萬 | 20.7% | 40.6% | 99.1%（建物圖） |
| 其他 15 縣市（有門牌點位） | 392 萬 | 7–25% | 25–70% | 37–79% |
| 南投、宜蘭、嘉義市、連江 | 0.5 萬 | 1–17% | 4–35% | 6–51% |
| 全部 22 縣市 | 543 萬 | 21.1% | 45.7% | 67.7% |

南投、宜蘭、嘉義市、連江沒有公開的門牌點位，只有 OpenStreetMap 標註的少數門牌；其他門牌只能查實價有成交的（地圖只移到同區同名道路的概略位置）。

全國實價登錄：季檔放 `data/raw/plvr/seasons/<101S4…>.zip`、本期檔放 `data/raw/plvr/*.zip`，然後
`uv run python -m sitefloor.trades plvr && uv run python -m sitefloor.derive && uv run python -m sitefloor.coverage`。
臺中驗證：`PYTHONPATH=. uv run python scripts/validate.py 臺中市`；推估驗證：`PYTHONPATH=. uv run python scripts/validate_infer.py`。

臺北市實價週報：`uv run python -m sitefloor.trades taipei_weekly`（每次另存一份快照到 `data/raw/tp_weekly/`，累積後去重；要每週跑才會累積）。

立體外型：地標的手工模型在 `sitefloor/models.py`、`sitefloor/landmark_models.py`、`sitefloor/landmark_models_more.py`（位置對照國土測繪中心正射影像）；古厝、書院、館舍、車站等看得出屋頂、天井或圓頂的建物列在 `sitefloor/landmark_roofs.py`（只換外型，樓層照一般建物）；廟宇、教堂、城門、燈塔、寶塔、球場看台、體育館和 OSM 標了 `roof:shape` 的建物由 `sitefloor/roofs.py` 自動加屋頂（類型存在 `osm_buildings.roof`，建庫時判斷）。沒有公開尺寸的部分是對照實景照的估計或類型常見比例，不是量測值。

地標使用執照：`uv run python -m sitefloor.permit_api`（全國建管系統開放介接，臺中、桃園、基隆、宜蘭、南投、花蓮、新竹市、新竹縣；慢，約 1–2 小時，可中斷續跑），結果在 `curated/landmark_permits.csv`，不在每週更新裡。

一般門牌使用執照：`uv run python -m sitefloor.permit_api --doors 基隆市`（只查完全查不到樓層的門牌；加 `--weak` 連只靠不可靠推估的也查，就是信心低的附近實價和同路門牌；加 `--lane` 連靠同巷門牌推估的也查；同樣可中斷續跑，約每小時 5,500 個），結果在 `curated/door_permits.csv`。目前做了基隆（查 2.3 萬個、採用 2,886 個；`--weak` 再查約 1.07 萬個，多採用 2,462 個，其中 1,094 個樓層改變；`--lane` 再查約 1.55 萬個，多採用 3,644 個，其中 744 個樓層改變）、宜蘭與南投（查 2,782 個、採用 572 個；抽樣和實價相符 75／83）。2026-12-26 起不採用最高層面積不到最大層一半的使照（一張使照涵蓋整個社區，樓層寫最高的那棟），原本採用的因此移除 943 個，目前共 8,621 個門牌。其他縣市沒有樓層的門牌各有數萬到數十萬個，要連續查好幾天，不做。基隆抽樣有實價的門牌（2026-12-26）：使照和實價相符 164／186；附近實價不一致的 74 個，使照對 65 個、附近實價推估對 45 個。不採用：1 層的（可能是附屬建物）、同門牌有多種樓層的、有名稱的建物裡查到不同樓層的。八縣市的這些使照只給門牌完全相同的用，不借給之號（借用和實價相符只有 61%）。

門牌點位下載：`uv run python -m sitefloor.fetch_addr [縣市…]`（只取最新版本；每週更新偵測到新版時會自動下載重建）。

## 結構

```
sitefloor/address.py   地址正規化（全形、台/臺、段號、樓層、之號、舊縣市名）
sitefloor/build.py     各來源 → DuckDB（buildings, addresses）
sitefloor/door_coords.py  同一門牌座標相距 200 公尺以上時，選離鄰近門牌最近的那個
sitefloor/trades.py    實價資料 → trades 表（全國實價登錄季檔／本期、臺北市週報）
sitefloor/derive.py    推估用的衍生表：door_trade、trade_doors（同巷）、same_bldg（同棟）、trade_pts（附近實價）
sitefloor/permits.py   使用執照（臺北、新北、新竹市、臺南公寓大廈）→ permits
sitefloor/areas.py     總樓地板面積（使照）、公設比（實價）→ permit_area、door_ratio
sitefloor/osm.py       OpenStreetMap 建物 → osm_buildings、door_osm
sitefloor/gaps.py      樓層缺口盤點（依建物類型統計、輸出 data/reports/gaps.md 與 missing_landmarks.csv）
sitefloor/suggest.py   模糊搜尋（路名比對用 derive 產生的 roads 表）
sitefloor/coverage.py  各縣市涵蓋率 → coverage 表
sitefloor/landmarks.py 地標名稱 → 門牌
sitefloor/lookup.py    單筆/批次查詢：實價、同棟、同巷、建物圖、附近實價、同路依信心排序合併
sitefloor/mcp_server.py  MCP 查詢介面（本機 stdio）
app/server.py          FastAPI；app/static/index.html 地圖介面
docs/                  盤點報告
data/raw/              原始資料（不進版控）
```

## 給 AI 工具用的查詢介面（MCP）

讓 Claude 等 AI 工具直接查 COPE 資料（構造、用途、消防防護、曝險），不含價格。讀本機的 `data/serve`，不經過正式站，也不記使用次數：

```
claude mcp add building-cope -- uv run --directory <專案路徑> --group mcp python -m sitefloor.mcp_server
```

工具：`lookup_building`（一個地址）、`lookup_buildings`（最多 50 個）、`suggest_address`（地址不完整或只知道名稱）。套件在 `mcp` 群組，網站部署不會安裝。

## 人工校正與使用者回報

- `curated/floor_corrections.csv`（進版控）：已查證的樓層，查詢時優先序最高、地圖也套用。可用門牌（county, town, base）或 OSM 建物（osm_uid，適合百貨、球場等地標）指定；`source` 記依據（網址、使照字號、使用者回報）。改完跑 `uv run python -m sitefloor.curated`（每週更新偵測到檔案有改也會自動重跑）。
- 校正表的 `height_m`（選填，公尺）：地圖改用實際高度畫，用在一層很高的建物（例：大巨蛋 64 m、高雄巨蛋 42 m）。有人工校正的 OSM 建物一定會畫，不會被臺北建照外框蓋掉。
- 網頁結果卡片「樓層有誤？回報正確樓層」→ `POST /api/feedback`（每 IP 每小時 5 次）→ 在私人 repo 開一張 GitHub Issue（GitHub 會寄信通知），並推播到 ntfy 頻道。設定放在 Vercel 環境變數 `FEEDBACK_GITHUB_REPO`、`FEEDBACK_GITHUB_TOKEN`（只開該 repo 的 Issues 讀寫權限的 fine-grained token）、`NTFY_TOPIC`；本機用 `data/state/notify.json` 的 `github_repo`、`github_token`、`ntfy_topic`。
- 審核：在 Issue 查證後加標籤「採用」（要修正就留言，例：「改成 18 層」「地下 3 層」「地址：…」；只採用 repo 擁有者與協作者的留言，後面的蓋前面的），不採用直接關閉。接著在本機執行 `uv run python -m sitefloor.review`：寫進上面的 CSV（同一門牌會取代舊的）、重建資料並跑部署前檢查、留言並關閉 Issue，最後 `scripts/deploy.sh`。`--list` 列出待處理的回報，`--dry-run` 只預覽。
- 自動審核（`sitefloor.autoreview`，每 30 分鐘一次，不用 AI 或付費服務）：回報有樓層或年份數字時，用門牌座標查地政建物登記（`sitefloor.easymap`）比對。登記和回報一致 → 24 小時後自動採用；登記和網站一致、和回報不同 → 24 小時後關閉；其他 → 14 天後關閉。標籤「暫緩」可擋下，「採用」不等 24 小時。每天最多查 5 則、自動採用 2 則；連續失敗 3 次停用並推播（`--resume` 恢復）。其他類型留給人工。`--try 編號` 只試審不留言。
- 公開處理進度（`/reports`）：讀私人 repo 最近 100 張 Issue（快取 10 分鐘），只公開編號、日期、類型、狀態與地點（到路或巷）。校正表 `source` 有「回報 #編號」且已部署，或有「已上線」標籤（不是靠校正表解決的）→ 已上線；有「採用」標籤 → 已採用；不採用時關閉，可加標籤「查無依據」「重複回報」「無法重現」「資料來源限制」當成公開的原因；其他類型處理完直接關閉 → 已處理。
- 分級與正確性檢查：`sitefloor.tiers` 把建物分四級，`sitefloor.audit` 比對各來源找出疑似有錯的建物；每週更新自動跑（第 1 級每週、第 2 級每月、第 3／4 級依縣市輪流），查證流程見 `docs/audit.md`。
- 缺口盤點：`uv run python -m sitefloor.gaps` → `data/reports/gaps.md`（各類型樓層有無）、`missing_landmarks.csv`（有名稱、樓層未知的地標清單），每週更新也會跑。

## 建物風險資訊（第一期）

查詢結果卡片與整批查詢多了三組資訊（`sitefloor/risk.py` → `door_risk`、`risk_coverage` 表）：

- **建築結構**：構造、樓層、屋齡（沿用樓層查詢）。
- **使用性質**：門牌所有實價紀錄的「主要用途」「都市土地使用分區」眾數（`trades.usage`／`zoning`；「見其他登記事項」等沒有資訊的值不算）。
- **營業登記**（`sitefloor/business.py`）：財政部[全國營業(稅籍)登記資料集](https://data.gov.tw/dataset/9400)中營業中的商家，只收餐飲、住宿、加油站／瓦斯、KTV／遊藝場、零售、維修、倉儲、小型加工等「現場營業」類行業，每個門牌列類別、家數與樓層；餐飲、住宿、加油站／瓦斯、KTV／遊藝場、居住型照顧、冷凍倉儲標「用火／高風險」（參考分級，分類表在該檔開頭）。只用地址與行業代號，不存商號名稱。登記地址不一定是營業現場；醫院、學校、多數長照機構免辦營業登記，不在裡面。原始檔在 `data/raw/business/`，每月重抓一次。
- **災害潛勢**：門牌座標落在哪個範圍內。在範圍內＝深度／等級／名稱；不在範圍內＝「未在範圍內」；該縣市沒有圖資＝「此區無圖資」；門牌沒有座標＝空白。

| 項目 | 來源（政府資料開放授權第 1 版） | 放在 |
|---|---|---|
| 淹水潛勢（24 小時 500mm、650mm） | 水利署 [淹水潛勢圖](https://data.gov.tw/dataset/25766) 全國版（`定量降雨24小時500mm.zip` 等；副檔名寫 .7z 其實是 zip） | `data/raw/hazards/flood/` |
| 活動斷層、山崩與地滑地質敏感區 | 地調所 [地質敏感區範圍數值檔](https://data.gov.tw/dataset/27744)（清單 CSV＋各區 rar／zip，用 `bsdtar` 解壓） | `data/raw/hazards/geosens/<編號>/`、`list.csv` |
| 土石流潛勢溪流影響範圍 | 農業部 [115年度1753條](https://data.gov.tw/dataset/176526) | `data/raw/hazards/debris/` |
| 土壤液化潛勢 | 地調所 [土壤液化潛勢圖](https://data.gov.tw/dataset/28708) 全國版。資料集列的下載頁已失效，改從[土壤液化潛勢查詢系統](https://liquefaction.gsmma.gov.tw/)的 ArcGIS 查詢服務下載：`uv run python -m sitefloor.risk --download-liquefaction`。HIGH／MED／LOW＝高／中／低，NOT＝非液化區；澎湖、金門、連江沒有圖資 | `data/raw/hazards/liquefaction/cgs/` |

建庫：`uv run python -m sitefloor.risk`（約 20 秒；trades、addresses 之後，每週更新會自動跑）。災害圖資不常更新，目前不在每週自動下載，換新版時手動放到上面的資料夾再重跑。
水利署說明淹水潛勢圖僅供防救災參考，不適用於土地使用管制或土地利用之依據；網頁上有註明。

## 定期更新

`uv run python -m sitefloor.update` 先 `git pull --ff-only` 抓 GitHub 上的新程式（有新程式就 `uv sync` 後重新執行；本機有未 commit 的修改時跳過，通知裡會提醒；`--no-pull` 不抓），再檢查各資料來源有沒有新版，只下載有變的、只重跑受影響的步驟，再比對更新前後產出異動報告（`data/reports/<日期>.md`：第一次有樓層的門牌、樓層改變的門牌清單、使照與 OSM 的變更、涵蓋率變化），部署前檢查通過就自動部署（`sitefloor.autodeploy`），最後用 macOS 通知與手機推播告知結果；部署失敗時修好再手動 `scripts/deploy.sh`。

| 來源 | 偵測方式 | 有新版時 |
|---|---|---|
| 實價登錄本期、新季檔 | 下載站的修改時間；季檔試下一季 | 自動下載 → trades 之後全部重跑 |
| 臺北市實價週報、使用執照 | data.gov.tw 資料集更新時間 | 自動下載重跑 |
| OpenStreetMap | Geofabrik 的修改時間 | 自動下載 → osm 之後重跑 |
| 只有門牌點位的 15 個縣市（`fetch_addr.DATASETS`） | data.gov.tw 資料集更新時間 | 自動下載 → 重建該縣市門牌 → 之後全部重跑 |
| 營業登記（每天更新） | 每月一次 | 自動下載 → risk 之後重跑 |
| 人工校正樓層表、建物名稱別名 | 本機檔案修改時間 | curated、osm 之後重跑 |
| 臺中／臺北門牌與建物圖 | data.gov.tw 資料集更新時間 | 只在報告列出，要手動更新 |
| 災害潛勢（淹水、地質敏感區、土石流、土壤液化）、消防分隊、消防栓 | data.gov.tw 資料集更新時間 | 只在報告列出，手動下載到 `data/raw/hazards/` 後重跑 `sitefloor.risk` |

- `--check` 只檢查不下載；`--force` 全部重跑。版本紀錄在 `data/state/sources.json`。
- 排程（裝在存放最新資料的那台電腦，要先 `vercel login`）：`zsh scripts/install_schedule.sh`（移除：加 `remove`）。每週一 09:00 資料更新（紀錄 `data/logs/update.log`）；每 5 分鐘 `sitefloor.autodeploy` 檢查 GitHub 有沒有新程式，有就 pull；最新的 commit 滿 30 分鐘沒有新的 commit 才依改到的檔案重建資料（名稱別名、統計、人工校正等；其他建庫程式的改動等每週更新重建）、部署並推播（連續 push 合併成一次部署，省 Vercel 的 CPU 時間額度；急著上線可在那台電腦跑 `uv run python -m sitefloor.autodeploy --force`。紀錄 `data/logs/autodeploy.log`；上次部署的 commit 記在 `data/state/deployed.json`，同一個 commit 失敗只通知一次）。兩個排程共用一把鎖，不會同時寫資料庫。
- 手機推播（ntfy）：`--setup-notify` 建立隨機頻道（存在 `data/state/notify.json`，不進版控），手機 ntfy App 訂閱該頻道；`--test-notify` 測試。

**使用統計**（`sitefloor/usage.py`）：每天各功能的使用次數存在 Upstash（只有日期與次數，不含地址、IP）。每週一 09:00 由 Vercel Cron 呼叫 `/api/cron/weekly`，把上週摘要推播到 ntfy（部署環境變數 `NTFY_TOPIC`；設了 `NOTIFY_EMAIL` 時 ntfy 會另寄一封 Email；可另設 `CRON_SECRET` 驗證排程請求）。本機查看：`uv run python -m sitefloor.usage [天數]`，加 `--send` 立即推播。

## 授權

- 程式碼：MIT（見 `LICENSE`）。
- 資料：不在本 repo 內（`data/` 不進版控），各資料依其原授權使用：政府開放資料依「政府資料開放授權條款－第1版」，OpenStreetMap 依 ODbL。完整出處與顯名聲明見網頁的「資料來源與授權」（`app/static/about.html`）。
- ODbL 第 4.6 條：以 OSM 產生衍生資料庫（`osm_buildings`、`door_osm`、`same_osm`）的方法即本 repo 的 `sitefloor/osm.py`。

## 公開部署注意

- 每個 IP 每分鐘最多 120 次 API 請求、每小時 5 次整批查詢；整批檔案上限 4 MB、2,000 筆（`app/server.py` 的 `RATE_LIMITS` 等常數）。
- Vercel 上傳單一檔案上限 100 MB，所以不上傳 1.1 GB 的資料庫，改上傳 `sitefloor.export` 產生的 Parquet（約 340 MB，每檔 80 MB 左右）。部署環境（`VERCEL` 環境變數，或本機設 `SITEFLOOR_PARQUET=1` 測試）由 `db.connect()` 直接讀 Parquet，查詢速度與資料庫檔相近。
- 部署：平常由上面的排程自動部署，只要 push 程式即可；手動部署時更新資料後先跑 `sitefloor.export`，再在專案根目錄執行 `scripts/deploy.sh`（從本機上傳，資料不在 git 裡）：先跑測試與部署前檢查，沒過就不部署，部署後只保留最新 2 個部署版本——每個版本約 400–500 MB，舊版本不刪會一直占用 Vercel 的 Function Storage。
- GitHub 推送**不會**自動部署（`vercel.json` 的 `git.deploymentEnabled: false`）：GitHub 上沒有資料檔，從 git 建出來的版本會壞掉並蓋掉正式網站。
