# 測試策略

測試分兩層：

| 層 | 位置 | 跑法 | 負責 |
|---|---|---|---|
| 單元與整合 | `tests/` | `uv run pytest` | 組合多、算錯影響大的規則；併發、重試、去重；失敗回復與交易邊界；隱私與資料清除 |
| E2E | `e2e/` | `uv run python -m e2e` | 真的啟動 Web API、DiscordBot、Twitch bot 與前端，從使用者入口走完整條路徑 |

同一個行為只放在其中一層。E2E 走過的正常路徑，不在 `tests/` 再寫一份。

## 執行

```bash
uv run pytest                               # 日常：預設排除 integration，不連外部服務
uv run pytest tests/polls                    # 只跑一個功能
uv run pytest -m integration                 # 連真實外部服務（Rettiwt、yt-dlp、Twitch、Redis 等），需要對應憑證
uv run pytest -m ""                          # 全部，含 integration

uv run python -m e2e                         # 全部情境，含瀏覽器
uv run python -m e2e --no-browser            # 不啟動前端與 chromium，只跑不需要瀏覽器的情境
uv run python -m e2e --only ticket           # 只跑名稱含此字串的情境，可重複
uv run python -m e2e --headed                # 瀏覽器情境顯示視窗
```

前置條件：

- **PostgreSQL**：`tests/` 大部分測試用 `.env.development` 的本機 DB。`repo` fixture 把每個測試包在外層交易裡，結束時整個 rollback，不會留下資料。E2E 另建一個暫時資料庫，結束時刪除，不碰開發資料。
- **資料庫結構**：測試與 E2E 的資料庫（`APP_ENV` 不是 `production`）一律由 `create_all` 建表，不跑 migration。`tests/db_migration/` 保證 migration 與 model 一致：一庫 `upgrade` 到 head、另一庫 `create_all`，用 `tests/helpers/schema_signature.py` 比對零差異；改 model、CHECK 約束或 `server_default` 而沒寫 migration，這條測試會變紅。要驗證 migration 本身，用名稱含 `_test` 的暫時資料庫，不要對 `create_all` 建好的開發庫跑 `upgrade`（表已存在）。
- **Redis**：`tests/messaging/` 需要 `REDIS_URL`，沒設定或連不上時自動 skip。E2E 另用 `E2E_REDIS_URL`，見下節。
- **E2E 的 https 憑證**：`database/localhost+2.pem` 與 `localhost+2-key.pem`，用 mkcert 產生，不進版控。
- **E2E 的瀏覽器情境**：需要 `uv run playwright install chromium`，以及放在主 checkout 旁邊的 `domalyze_frontend`（已執行 `pnpm install`）；放在別處時用 `XINGYU_E2E_FRONTEND` 指定。該專案已有 `next dev` 在跑時 E2E 會拒絕啟動，請自行結束它。

## E2E

```mermaid
flowchart LR
    runner["e2e 執行器"] --> db[("暫時 PostgreSQL")]
    runner --> api["Web API<br/>uvicorn 執行緒"]
    runner --> bot["真的 DiscordBot"]
    runner --> twitch["twitch_main 子行程"]
    runner --> front["domalyze_frontend<br/>next dev"]
    bot <--> fd["假 Discord<br/>gateway 與 REST"]
    twitch <--> ft["假 Twitch<br/>Helix、IRC、EventSub"]
    bot -.-> gem["假 Gemini"]
    api --> db
    bot --> db
    twitch --> db
    twitch <--> redis[("專用 Redis")]
    bot <--> redis
    scn["情境"] --> api
    scn --> fd
    scn --> ft
    scn -.瀏覽器情境.-> front
```

產品程式都是真的，只有對外的邊界被換成只連 127.0.0.1 的假服務；假服務在 HTTP 層擋掉其他位址，不使用正式 token。情境從外面送指令、按鈕、聊天訊息與簽章 webhook，再讀資料庫、Discord 收到的 REST 呼叫與聊天室訊息來驗證。

### Redis

涉及 Redis 的情境（EventSub 到 Discord 通知）標記為 `requires_redis`，必須有專用的 Redis：

```bash
docker run -d --name xingyu-e2e-redis -p 127.0.0.1:6390:6379 redis:7
E2E_REDIS_URL=redis://127.0.0.1:6390/0 uv run python -m e2e
```

規則：

- 沒設 `E2E_REDIS_URL` 時，這些情境顯示「略過」，不算失敗，其餘情境照常執行。
- 只接受 `127.0.0.1`、非 6379 的埠，不可帶 URL 選項。啟動時會 `FLUSHDB` 該資料庫，所以不要指向任何有資料的 Redis。
- E2E 一律清空 `REDIS_URL`，不會連到 `.env` 裡設定的 Redis。

### 負責的行為

| 情境檔 | 驗證 |
|---|---|
| `permissions` | 每條後台路由的權限：以規格的權限表逐條比對，被擋下時資料庫沒有寫入；伺服器、頻道範圍隔離 |
| `login` | Discord、Twitch、析域登入的 cookie 與 session；各種拒絕原因 |
| `dashboard_writes` | 後台寫入：設定、動態語音、身分組、票單大廳、抽獎、警告。資料庫、Discord 訊息與拒絕原因 |
| `discord_commands` | `/server setting`、首次身分建立、投票與身分組與票單按鈕（含鎖定、重開、刪除）、處置指令、缺可選憑證、AI 提及 |
| `twitch_chat` | 自訂指令的權限與冷卻、聊天室新增指令、連結過濾與執法失敗記錄、標題與分類指令 |
| `eventsub` | 開台通知與去重、錯誤簽章、raid 聊天室回應（需要 Redis） |
| `api`、`dashboard` | 通知、投票、個人語音等 API 路徑，以及需要瀏覽器的頁面（缺憑證的導向、清單、表單） |

每個情境依 `dev-testing` 的做法確認過：改壞對應的一行產品程式，情境必須變紅。

### 新增情境與路由

- 情境用 `@scenario(kind)` 註冊在 `e2e/scenarios/` 的模組裡；需要 Redis 加 `requires_redis=True`；`kind="dashboard"` 的情境需要瀏覽器，`--no-browser` 時不選取。情境要自己清理建立的資料。
- **新增後台路由時，必須在 `e2e/routes.py` 登記權限**，權限矩陣才不會失敗：
  - 伺服器區塊、Twitch 頻道、個人區：把路徑加進該檔的權限對照表（來源是規格書的權限表），矩陣會比對路由實際掛的 dependency。
  - 只掛「登入就好」的路由：登記在 `SESSION_ONLY` 或 `HANDLER_CHECKED`，寫明為什麼不需要更多權限。
  - 什麼都沒掛的路由：登記在 `PUBLIC`，寫明為什麼可以公開。
  - 沒登記的路由一律讓矩陣失敗，訊息指出方法與路徑。

## 目錄

依功能分目錄，一個功能從 starlib、Discord 指令到後台 API 的測試放在一起：

```
tests/
├── conftest.py          全樹共用 fixture：repo、dashboard_env、discord_env、spy、site
├── helpers/             跨功能共用的 helper（身分、後台登入、伺服器權限、假伺服器、網站帳號）
├── core/                DB session、log、Sentry、權限等基礎設施
├── runtime/             各進入點的啟動、缺憑證時只關掉對應功能、import 不做 I/O
├── messaging/           跨 process 訊息匯流排（Redis）
├── identity/            auth server 身分、綁定、資料合併與遷移
├── providers/           外部 API 供應層
├── dashboard/           後台框架：登入、伺服器清單、權限區塊、設定、預覽、邀請
├── accounts/            網站登入、個人區、公開頁、統計
├── notifies/            通知設定
├── twitch/              Twitch bot 與通知
├── polls/  reaction_roles/  tickets/  giveaways/  dynamic_voice/  moderation/  music/
```

各目錄的檔名慣例：

- `test_lib.py`、`test_core.py` 等：starlib 或 Discord 端的邏輯
- `test_dashboard*.py`：後台 API
- `*_helpers.py`：同目錄多個檔案共用的假物件與 fixture

## 共用 fixture 與 helper

- 全樹共用的 fixture 放 `tests/conftest.py`，測試直接用參數名稱取得，不要 import。
- 只有單一功能用到的 fixture 放該目錄的 `*_helpers.py`，由測試檔 import，import 那行要加 `# noqa: F401  (fixture)`。
- 測試檔之間不互相 import；要共用就抽到 helper。
- `dashboard_env` 會替換後台模組的 DB 與設定，並清空 dashboard session 與網站統計表，因為本機 DB 可能有手動測試留下的資料。需要它的檔案在開頭宣告 `pytestmark = pytest.mark.usefixtures("dashboard_env")`。

## 該寫哪些測試

先看 E2E 有沒有涵蓋；有就不重寫。`tests/` 只留這幾類：

- 組合多、算錯影響大的規則：額度與時區日界線、moderation 過濾器與處罰階段、`parse_duration`、訊息長度限制、身分搬移的各分支。
- 併發、重試、重送與去重：E2E 難以穩定製造同時發生的事件。
- 牽涉 DB 與 Discord 兩邊狀態的流程，每條失敗路徑各一個測試：發訊息後寫 DB、DB 失敗要收回訊息；交易中斷要整筆回復。
- 跨伺服器與跨頻道隔離、隱私與資料清除、密鑰不外洩。
- 輸入格式的邊界用 `parametrize` 列表，只留 2 到 3 個代表值。

不測：顯示文字與預設值、欄位對照、同一規則的其他組合、純 mock 次數、私有實作細節。

後台 API 的權限由 E2E 的權限矩陣負責，不在各功能目錄重複寫 403 測試。
