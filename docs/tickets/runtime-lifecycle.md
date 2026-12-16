# XingyuBot 執行期初始化 任務拆解

規格書：`docs/spec/runtime-lifecycle-spec.md`

## 現況與前提

- 技術棧：Python 3.14、py-cord、FastAPI、SQLModel／SQLAlchemy（PostgreSQL，`scoped_session`）、twitchAPI、APScheduler、pydantic-ai、pydantic-settings；正式機以 systemd 跑 `xingyubot.service`（Discord bot＋web thread）與 `xingyubot-twitch.service`。沒有 GitHub Actions，測試與 ruff 在本機執行，repo 直接在 main 上提交。
- 既有相關機制：
  - 進入點：`main.py`、`twitch_main.py` 先呼叫 `bootstrap.setup_runtime()`（Sentry、logging，會呼叫 `get_settings()`），再在模組最上層 import starlib／starDiscord／starServer。`twitch_main.py` 已有 exit code 1 與 `os._exit` 的異常結束路徑。
  - 設定：`starlib/settings.py` 的 `AppSettings` 把 `DB_HOST`～`DB_NAME`、`BOT_CODE` 定為必填，`get_settings()` 缺值時拋錯；`main.py:13-15` 在 import 時讀 `BOT_CODE`。
  - 資料庫：`starlib/database/__init__.py:10` 在 import 時呼叫 `create_sqldb()`（`starlib/database/postgresql/client.py`），失敗吞例外回傳 None。`sqldb` 經由 `from starlib import sqldb`、`from starlib.database import sqldb`、`sclient.sqldb` 取用，252 個檔案、約 800 處；測試會 `monkeypatch.setattr(sqldb, ...)`（`tests/helpers/settings.py:21`）。
  - 外部 client：
    - `starlib/instance.py` 在 import 時建立，消費端用 `from starlib.instance import <name>` 或 `import *`，共 21 個檔案。兩種寫法都在 import 當下就把值綁進消費端。
    - 另有不少指令在執行時當場建立 provider，例如 `system_game.py` 的 `RiotAPI()`、`OsuAPI()`、`ApexAPI()`、`SteamAPI()`、`ZeroTierAPI()`，`netbird_setup.py` 的 `NetBirdAPI()`。
    - `TwitchAPI.__init__` 會向 Twitch 取 app token（`starlib/providers/social/platforms.py:39-62`）。
  - 憑證讀取：所有讀取都經過 `get_access_token`／`get_identifier_secret`／`get_oauth_client`（`client.py:2756-2781`），以 `.one()` 查詢，缺資料時拋 `NoResultFound`。
  - 其他模組層級 I/O：`starServer/bot_website.py:44-49`（五個憑證）、`starlib/starAgent_line.py:21-27`（建 agent，且模組層級有 `@line_agent.system_prompt`）、`starDiscord/cmds/bot_event.py:44`（戶籍）、`starDiscord/cmds/system_game.py:26`（`riot_api`）。
  - 錯誤處理：
    - `StarException`（`starlib/exceptions.py:14`）的 `message` 由 `starDiscord/cmds/error.py` 以 ephemeral 回覆執行者；沒有 `original_message` 時不送 owner 錯誤頻道。
    - 後台用 `DashboardError(status, code)`，由 `starServer/dashboard/errors.py:33` 的 `install_error_handlers` 轉成回應。
  - 測試：`tests/conftest.py` 與 `e2e/runner.py` 都靠「import 前先改 `DB_NAME`」轉向暫時資料庫（`tests/helpers/temp_db.py`）。
- 這次會動到的既有部位：`starlib/settings.py`、`starlib/database/__init__.py`、`starlib/database/postgresql/client.py`、`starlib/instance.py`、`starlib/starAgent_line.py`、`starlib/exceptions.py`、`starlib/providers/social/platforms.py`、新增 `starlib/runtime.py`；`starDiscord/bot.py`、`starDiscord/cmds/bot_event.py`、`starDiscord/cmds/system_game.py`、`starDiscord/cmds/task.py`、`starDiscord/ai_chat/tools/mcserver.py`、`starDiscord/ai_chat/tools/community.py`；`starServer/bot_website.py`、`starServer/dashboard/errors.py`、`starServer/dashboard/auth.py`、`starServer/twitch_chatbot.py`；`main.py`、`twitch_main.py`、`scripts/*.py`、`e2e/runner.py`、`tests/conftest.py`、`tests/helpers/temp_db.py`、`pyproject.toml`、`README.md`、`docs/deploy-twitch-split.md`。
- 已定案的技術前提（規格書）：
  - 漸進方式：保留現有全域名稱，改成初始化後才取得值；不做第一次取用時自動初始化。
  - 憑證與 guild 清單在啟動時載入一次。
  - 缺非必須憑證只關功能；指令照常註冊，執行時回覆只有執行者看得到的「此功能未設定」。
  - 啟動時只檢查憑證是否存在，不呼叫外部 API 驗證。
  - 這次只處理 import 時不做 I/O，不處理 import 時載入的第三方套件。
  - 依賴傳入的範圍：新增的程式，以及每張卡改寫到本體的函式，對 `sqldb`、`sclient`、`starlib.instance` client 的取用一律改走〈T-01 介面〉的依賴傳入管道；沒改到本體的函式維持全域取用。
  - 缺憑證時：按鈕和選單回覆「此功能未設定」，事件監聽和背景 thread 靜默略過，web 端點回 503。
  - 全域取用的自動化檢查做成 pytest 測試，在本機跟著現有測試執行，這次不建 CI。

## 實作順序總覽

| # | 卡號 | 進度 | 標題 | 依賴 | 並行組 | 備註 |
|---|---|---|---|---|---|---|
| 1 | T-01 | 完成（待人工驗：e2e、正式機） | [地基] import 不再連線；資料庫與必須憑證有問題時，進入點以 exit 1 結束並說明原因 | 無 | — | 骨架切片，T-02～T-05 依賴 |
| 2 | T-02 | 完成（待人工驗：e2e、正式機） | 自架者缺少某個外部服務憑證時，Discord bot 照常上線，只有需要它的指令回覆「此功能未設定」 | T-01 | — | T-03、T-04 依賴它的對照表與錯誤型別 |
| 3 | T-03 | 完成 | 缺憑證時，排程任務與 AI 對話工具自動停用，不產生錯誤報告 | T-02 | A | |
| 4 | T-04 | 完成 | 缺憑證時，web 對應的 webhook 與後台功能回 503，其他 web 功能照常 | T-02 | A | |
| 5 | T-05 | 完成 | 開發者新增程式時，import 做 I/O 或增加全域取用會被測試擋下 | T-03、T-04 | — | |

```mermaid
flowchart LR
    T01[T-01 地基：初始化與失敗即停] --> T02[T-02 缺憑證只關功能]
    T02 --> T03[T-03 排程與 AI 工具]
    T02 --> T04[T-04 web]
    T03 --> T05[T-05 自動化檢查]
    T04 --> T05
```

並行組 A：T-03 只改 `starDiscord/cmds/task.py`、`starDiscord/ai_chat/tools/`；T-04 只改 `starServer/`。兩張卡都不改 `starlib/runtime.py` 與 README，需要的憑證項目都在 T-02 建好。

## 任務卡

### T-01 [地基] import 不再連線；資料庫與必須憑證有問題時，進入點以 exit 1 結束並說明原因

**使用者價值**：
- 營運者：資料庫連不上、Discord bot token 缺少或無效、Twitch 應用程式設定缺少或被拒時，從 log 與 Sentry 直接看到原因，systemd 依設定重啟或停止；不再出現「None 沒有這個屬性」的錯誤。
- 開發者：import 任何模組都不再連資料庫或外部服務，測試不必靠 import 順序轉向資料庫。

T-02～T-05 都建立在這張卡的初始化入口上。

**範圍**
- 包含：
  - 新增初始化入口與元件代理。資料庫連線、schema 與 `create_all` 移到初始化時。
  - 規格背景表格的六處模組層級 I/O 全部移出 import：資料庫與 guild 清單在初始化時載入，其他在初始化後第一次取用時建立。六處是`starlib/database`、`starlib/instance.py`、`bot_website.py`、`starAgent_line.py`、`bot_event.py:44`、`system_game.py:26`。
  - `TwitchAPI` 建構時不再連網。
  - 設定的資料庫欄位與 `BOT_CODE` 改成到初始化時才驗證。
  - 各進入點明確初始化：Discord bot、Twitch bot、腳本、e2e、測試；web 共用 Discord bot 的初始化。
  - 必須元件檢查、資料庫重試、exit 1 加 Sentry。
  - 部署文件的 systemd 建議。
- 不包含：缺非必須憑證時只關功能（T-02）；import 不做 I/O 的全面自動檢查（T-05）。

**驗收條件**
- [x] 資料庫連不上時，分別啟動 Discord bot、Twitch bot、`scripts/migrate_identity.py`：都在 25 到 45 秒之間以 exit code 1 結束，log 與 Sentry 都寫明是資料庫連線失敗。
- [x] 環境與 env 檔都沒有資料庫設定時啟動 Discord bot：以 exit code 1 結束，log 寫明缺少哪些資料庫設定。
- [x] 測試資料庫刪掉 Discord bot token 後啟動 Discord bot：exit code 1，log 與 Sentry 寫明缺 Discord bot token。
- [x] 測試資料庫的 Discord bot token 改成無效值後啟動：exit code 1，log 與 Sentry 寫明 Discord 登入被拒。
- [x] 測試資料庫刪掉 Twitch bot 應用程式的 client secret 後啟動 Twitch bot：exit code 1，log 與 Sentry 寫明缺少的設定。
- [x] Twitch bot 應用程式的 client secret 改成無效值後啟動 Twitch bot：exit code 1，log 與 Sentry 寫明 Twitch 應用程式驗證被拒。
- [x] Twitch bot 使用者的 OAuth token 缺少時，Twitch bot 照現在的方式進入重新授權流程，不會 exit 1。
- [x] 在初始化前取用 `sqldb` 的任一屬性：拋出「尚未初始化」錯誤，訊息寫明是資料庫。
- [x] 環境沒有設定資料庫時，`import starlib`、`import starDiscord`、`import starServer.bot_website`、`import main`、`import twitch_main` 都成功，不產生連線。
- [ ] `tests/conftest.py` 不再需要在 import 之前轉向資料庫，整套測試照常通過，包括 `monkeypatch.setattr(sqldb, ...)` 的寫法。
- [ ] 資料庫正常時，執行 `scripts/migrate_identity.py`、`scripts/backfill_ticket_lobby.py` 與 `e2e/runner.py`，結果與修改前相同。
- [ ] 憑證齊全時，Discord bot、Twitch bot、web 的所有現有功能與修改前相同，包括「共用雲端資料夾」「Minecraft 伺服器」指令只出現在清單裡的伺服器、戶籍相關的成員加入處理。
- [x] `docs/deploy-twitch-split.md` 寫有兩個 unit 的 `After=postgresql.service`、`RestartSec=10`、`StartLimitIntervalSec=120`、`StartLimitBurst=5` 建議與效果。

**實作設計**
- 資料：無異動。
- 後端：
  - 設定：`AppSettings` 的 `DB_*`、`BOT_CODE` 改成選填。`get_settings()` 不再因缺這些值拋錯，由初始化入口檢查，缺少時走必須元件失敗的流程。`main.py` 讀 `BOT_CODE` 移進 `main()`。
  - 新增 `starlib/runtime.py`：初始化入口、代理工廠、各進入點要做的事（見下方〈介面〉）。
    - 初始化流程：連資料庫（建 schema 與 `create_all`），失敗時每隔數秒重試，累計約 30 秒仍失敗就拋出 → 執行呼叫端傳入的 `prepare_db`（測試與 e2e 用來 seed）→ 檢查該進入點的必須憑證。
    - 資料庫在初始化時建立；其他代理在初始化完成後第一次取用時才建立真正的物件，之後一直沿用同一個。這樣 `bot_website.py`、`starAgent_line.py` 這些在初始化之後才被 import 的模組，代理也能正常運作，`starlib` 不必反過來 import `starServer`／`starDiscord`。
    - 必須元件失敗的處理集中在初始化入口：寫 log、`capture_exception_safe` 加 `flush_safe`（`sentry_bootstrap`），以 exit code 1 結束。
  - 資料庫：`create_sqldb` 不再吞例外。`starlib/database/__init__.py` 的 `sqldb` 改成代理。`sclient.sqldb`（`starlib/pubsub/client.py:33`）指向同一個代理，不必改。
  - 外部 client：
    - `starlib/instance.py` 的 client 名稱（`mcss_api`、`mcsm_api`、`yt_rss`、`google_api`、`yt_push`、`tw_api`、`twitter_api`、`rss_hub`、`cwa_api`、`apexapi`、`cli_api`、`ncdr_rss`）改成代理，名稱與 `__all__` 不變。
    - `system_game.py:26` 的 `riot_api` 改成 `instance.py` 新增的 `riot_api` 代理。
    - 這張卡做完時，缺非必須憑證的 client 在第一次取用時拋 `NoResultFound`，不再在 import 時讓整個程式起不來；T-02 改成回覆「此功能未設定」。
  - guild 清單與戶籍：
    - `drive_share_guilds`、`mcserver_guilds` 在 import 時是空的 list 物件，初始化時就地填入。原因：`command.py:579`、`owner.py:143` 在 class 定義時把這兩個 list 交給 `guild_ids`，就地填入才能讓同一個物件生效；cog 由 `load_all_extensions` 在初始化後才載入。
    - `bot_event.py:44` 的 `guild_registration` 搬到 `starlib/instance.py`，import 時是空 dict，初始化時就地填入；`bot_event.py` 改從 `instance` 取用。三份資料都放在初始化前就會被 import 的 `starlib/instance.py`，由初始化入口填入。
  - `TwitchAPI`：建構時不取 token，改成第一次送出請求時才取。規則是初始化時建構的 client 一律不得在建構時連網。已知只有 `TwitchAPI` 違反，其他 provider 在實作時逐一確認。
  - `starAgent_line.py`：改成工廠函式，函式內建立 `GoogleProvider` 與 `Agent`，並掛上 system prompt；模組層級只留 `line_agent` 代理，第一次取用時呼叫工廠。
  - `bot_website.py`：`:44-49` 的五個值改成代理。
  - 進入點：
    - Discord bot：`main.py` 在 `main()` 開頭初始化，之後才 `run_website()` 與建立 `DiscordBot`。`DiscordBot.run`（`starDiscord/bot.py:69`）遇到 `LoginFailure` 時，改成寫 log、送 Sentry、exit 1；目前 `run_discord_bot` 只寫 log。`cleanup_on_exit` 改用「是否已初始化」判斷，不再用 `getattr(sclient, "sqldb", None)`。
    - web：在 `main.py` 裡共用同一次初始化，`WebsiteThread` 不自行初始化。
    - Twitch bot：`twitch_main.py` 在 `main()` 開頭初始化，模組層級的 import 不動。這張卡拿掉 import 時的 I/O 後，`starServer.twitch_bot` 不必等初始化就能 import。
      - `twitch_chatbot.run`（`:94` 起）以 Twitch app 憑證建立 `Twitch()`，失敗時改成寫明「Twitch 應用程式驗證被拒」再交給既有的異常結束路徑，不再只留下泛用的 `TwitchBotThread crashed`。
    - 腳本：`scripts/*.py` 在 `if __name__ == "__main__":` 區塊開頭初始化。
    - e2e：`e2e/runner.py` 建好暫時資料庫後，以 `TEST` 初始化，`database_url` 指向暫時資料庫，`prepare_db` 傳入既有的 seed。不再靠改 `DB_NAME` 的順序。
    - 測試：`tests/helpers/temp_db.py` 建好暫時資料庫後，以 `TEST` 初始化，`prepare_db` 傳入 `seed.prepare`。移除「import 前轉向」與 `_load_settings` 繞過 package import 的寫法，`assert_test_database` 保留。
- 介面（T-02～T-05 依賴）：
  - `runtime.init(entry, *, database_url=None, prepare_db=None)`：
    - `entry` 是進入點列舉：`DISCORD`（含 web）、`TWITCH`、`SCRIPT`、`TEST`（測試與 e2e）。
    - `database_url` 只給測試與 e2e 覆寫資料庫用。
    - `prepare_db(sqldb)` 在建表之後、檢查憑證之前執行，只給測試與 e2e 寫入假資料用。
    - 同一 process 只能初始化一次，重複呼叫拋錯。

    | entry | 必須元件 | 可取用的外部 client | 寫關閉清單 warning（T-02） |
    |---|---|---|---|
    | `DISCORD` | 資料庫、Discord bot token | 全部 | 是 |
    | `TWITCH` | 資料庫、Twitch app client id／secret | `tw_api` | 是，只列 `tw_api` |
    | `SCRIPT` | 資料庫 | 無，取用即拋「尚未初始化」 | 否 |
    | `TEST` | 資料庫 | 全部 | 否 |

    - client 在初始化後第一次取用時才建立。這張卡做完時，建立時缺憑證會拋 `NoResultFound`，與現況相同；T-02 改成「此功能未設定」。

  - `init()` 回傳 `Runtime` 物件：`db`（`SQLRepository`）、各外部 client（名稱與 `starlib.instance` 相同、型別為真正的 client，第一次取用時建立）、`is_configured()`（T-02）。全域代理與 `Runtime` 指向同一組物件。
  - 依賴傳入管道，每種情境只有一種寫法：

    | 情境 | 取得依賴的方式 |
    |---|---|
    | `starlib` 的函式與類別 | 函式參數或建構子參數，只傳需要的那個元件（例如 `db: SQLRepository`），不傳整個 `Runtime` |
    | Discord cog、view、排程 job | `self.bot.runtime`；`main.py` 在建立 `DiscordBot` 時傳入 |
    | FastAPI 端點 | `Depends(get_runtime)`，從 `app.state.runtime` 取得；`WebsiteThread` 啟動時設定 |
    | Twitch bot | `starServer/twitch_bot/state.py` 的 `runtime`，由 `twitch_main.main()` 設定 |
    | 進入點、腳本、測試 | `init()` 的回傳值 |

  - `runtime._reset()`：清掉初始化狀態，只給測試在同一個 pytest process 內以不同資料庫重新初始化用。由 ruff 的 `flake8-tidy-imports` banned-api 禁止 `tests/` 與 `e2e/` 以外取用（`pyproject.toml` 設定、`per-file-ignores` 放行這兩個目錄）。
  - 代理行為：
    - 初始化前，讀取、設定、刪除屬性都拋 `NotInitializedError(component)`。
    - 初始化後，讀取、設定、刪除屬性都轉給真正的物件，所以 `monkeypatch.setattr(sqldb, ...)` 改的是真正的 `SQLRepository`。
    - 型別上宣告為真正物件的型別，例如 `sqldb: SQLRepository`，維持 Pylance 補全。
    - 一個代理只對應一個真正的物件，第一次取用時建立後一直沿用，`scoped_session` 因此維持同一個。
    - 代理在初始化之後才被建立（例如模組在初始化後才被 import）也照同樣規則運作；T-05 的 import 測試只要求 import 時不建立真正的物件。
  - 代理的建立方式只有一種：`runtime` 的代理工廠。不寫 module-level `__getattr__`，因為 `from x import name` 會在 import 時就觸發它；這條由 T-05 的 import 測試把關。

**依賴**：無

**風險 / 實作注意**
- 資料庫重試的實際時間依連線 timeout 而定，實測確認落在 25 到 45 秒之間。
- 測試第一次取用 `tw_api` 時會建構 `TwitchAPI`；改成不連網後，建構時就不會打外部服務。其他 provider 若發現建構時連網，同樣改成第一次請求時才連。

**進度**：完成（待人工驗：e2e、正式機）

### T-02 自架者缺少某個外部服務憑證時，Discord bot 照常上線，只有需要它的指令回覆「此功能未設定」

**使用者價值**：
- 自架者或營運者缺少某個外部服務的憑證（例如沒有 Riot key）時，Discord bot 照常上線，其他功能不受影響。
- 執行需要該憑證的指令時，只有執行者看得到「此功能未設定」。
- 營運者從啟動 log 一眼看出哪些功能被關閉；README 的對照表告訴自架者每種憑證開啟哪些功能。

T-03、T-04 依賴這張卡的對照表、`is_configured` 與錯誤型別。

**範圍**
- 包含：
  - 憑證對照表：涵蓋所有非必須憑證，含 T-03、T-04 用到的 web、LINE、WebSub、DocAccount、Discord OAuth、Google seq 5。
  - 缺憑證判定與「未設定」錯誤型別；缺憑證的 client 標成未設定，不讓啟動失敗。
  - 指令執行時當場建立的 provider，缺憑證時同樣回覆未設定。
  - 按鈕、選單與事件監聽遇到缺憑證時的處理。
  - 啟動時的關閉清單 warning，內容包含排程與 AI 工具。
  - README 對照表。
- 不包含：排程任務與 AI 工具實際停用（T-03）；web 回 503（T-04）；Twitch bot 使用者 token（`get_bot_oauth_token`），它維持現行的重新授權流程。

**驗收條件**
- [x] 測試資料庫刪掉 Riot 憑證後啟動 Discord bot：bot 正常上線；執行 `/lol` 的 Riot 相關指令（包括使用模組層級 `riot_api` 的與當場建立 `RiotAPI()` 的），只有執行者看得到「此功能未設定」，不送 owner 錯誤頻道、不送 Sentry；Steam 相關指令照常運作。
- [x] 同一情境的啟動 log 有一行 warning，列出缺少的憑證，以及因此關閉的指令類別、排程與 AI 工具；不送 Sentry。
- [x] 分別刪掉 Osu、Steam、Apex、ZeroTier、NetBird 憑證，執行對應指令：都回覆「此功能未設定」。
- [x] 憑證資料列存在但必要欄位是空值：視同未設定，行為同上。
- [x] 缺 MCSManager 憑證時，按下 Minecraft 面板的按鈕：只有操作者看得到「此功能未設定」，不送 Sentry。
- [x] 缺某個憑證時，觸發會取用該 client 的事件監聽：靜默略過，不送 Sentry。
- [ ] 正式機憑證齊全時，啟動 log 沒有關閉清單。
- [x] README 有一張表，列出每種憑證對應的功能，以及各進入點的必須元件。

**實作設計**
- 後端：
  - `get_access_token`／`get_identifier_secret`／`get_oauth_client`（`client.py:2756-2781`）與 `get_websub_config`（`client.py:2797`）：查不到（`NoResultFound`），或對照表裡登記的必要欄位是空值時，拋 `FeatureNotConfiguredError(api_type, seq)`。外部服務憑證的讀取都經過這四個方法，所以指令當場建立的 provider 不必逐一修改就會拋出這個錯誤。必須元件的檢查在 T-01 的初始化入口先做，不受影響。
  - `get_bot_oauth_token`（`client.py:2788`，Twitch bot 使用者 token）不改，照舊拋 `NoResultFound`。它不屬於對照表的憑證，`twitch_chatbot.py:107-109` 的 except 也不動，缺少時照現在的方式進入重新授權流程。
  - 對照表登記 Google seq 4 的 WebSub 設定及其必要欄位。
  - 事件與 UI 的錯誤處理：
    - view 的 `on_error`（`starDiscord/uiElement/view.py:689`）遇到 `FeatureNotConfiguredError` 時，回覆操作者「此功能未設定」（ephemeral）。
    - `DiscordBot` 的事件錯誤處理（`on_error`）遇到 `FeatureNotConfiguredError` 時直接略過，不送 Sentry。
    - 背景 thread 在實作時盤點有沒有取用可選 client 的；有的話，同樣接住這個錯誤後略過。
  - 新增 `FeatureNotConfiguredError(StarException)`（`starlib/exceptions.py`）：`message` 是「此功能未設定」，不帶 `original_message`。`error.py` 既有的 `StarException` 分支會 ephemeral 回覆、不送 owner 頻道，不必新增分支。
  - 憑證對照表（`starlib/runtime.py`）：每一項是一組 `APIType`＋seq，寫明必要欄位與它開啟的功能說明（指令類別、排程、AI 工具、web 端點）。關閉清單 warning 與 README 都從這張表整理。
  - 初始化（各 entry 的憑證檢查階段，在 `prepare_db` 之後）：依對照表逐項檢查憑證，結果存成「已設定的憑證」集合，之後不再重查。`DISCORD`、`TWITCH` 把缺少的憑證與它的功能說明寫成一行 warning。排程與 AI 工具的說明是對照表裡的靜態資料，所以這行 warning 在初始化時就能寫完整，不必等 `on_ready`。
  - client 代理第一次取用時建構；建構時讀憑證拋出 `FeatureNotConfiguredError`，代理就把它往外拋，下次取用再試一次建構，不記住失敗。
  - `is_configured` 查初始化時存下的集合，不建構 client。
- 介面（T-03、T-04 依賴）：
  - `runtime.is_configured(api_type, seq=1) -> bool`：初始化後查詢某組憑證是否齊全。初始化前呼叫拋 `NotInitializedError`。
  - `FeatureNotConfiguredError(api_type, seq)`：缺憑證時由憑證讀取方法或未設定的代理拋出。
  - 判斷功能可用與否只用 `is_configured`；處理缺憑證只接 `FeatureNotConfiguredError`，不在各處 try/except `NoResultFound`。`NoResultFound` 的 except 寫法目前沒有自動檢查，靠 review 擋。

**依賴**：T-01（初始化入口、代理工廠）

**風險 / 實作注意**
- 指令在呼叫 provider 之前已經 `ctx.defer()` 的，`ctx.respond` 仍是正確的回覆方式；已經寫入 DB 等副作用的，確認錯誤不會留下半套資料。
- 四個讀取方法改拋 `FeatureNotConfiguredError` 後，原本對這四個方法 except `NoResultFound` 的呼叫端要改接新錯誤，逐一核對。`get_bot_oauth_token` 的呼叫端不在此列。

**進度**：完成

### T-03 缺憑證時，排程任務與 AI 對話工具自動停用，不產生錯誤報告

**使用者價值**：
- 營運者缺少某個憑證（例如 CWA）時，需要它的排程任務不執行，不會每 15 分鐘在 Sentry 留下一筆錯誤。
- AI 對話不會把用不了的工具或選項交給模型，模型也就不會嘗試呼叫後失敗。

**範圍**
- 包含：
  - `starDiscord/cmds/task.py` 的排程，依憑證決定要不要登記，含動態加入的 job。
  - Minecraft AI 工具依 MCSManager 憑證決定要不要提供。
  - 社群通知 AI 工具只提供憑證齊全的平台。
- 不包含：事件監聽與背景 thread（T-02）；web（T-04）。

**驗收條件**
- [x] 測試資料庫刪掉 CWA 憑證後啟動：地震、天氣、天氣警特報排程不執行，也不產生錯誤報告；其他排程照常。
- [x] 測試資料庫刪掉 MCSManager 憑證後啟動，在有開放 Minecraft 功能的伺服器跟 AI 對話：模型的工具清單裡沒有 Minecraft 工具，prompt 也不附 Minecraft 說明。
- [x] 測試資料庫刪掉 Twitch 相關憑證後跟 AI 對話：社群通知工具可選的平台裡沒有 Twitch，其他平台照常。
- [x] 憑證齊全時，排程與 AI 工具的行為與修改前相同。

**實作設計**
- 後端：
  - `task.py` 的 `on_ready`（`:123` 起）：每個 `add_job` 呼叫旁標明該 job 需要的憑證（`APIType`＋seq），`runtime.is_configured` 為 False 就不登記。`:585` 動態加入的 YouTube job 也走同一個判斷。不在 job 內部 try/except `FeatureNotConfiguredError`。關閉清單 warning 已由 T-02 在初始化時寫出，這裡不另寫 log。
  - `starDiscord/ai_chat/tools/mcserver.py:76` 的 `serves_mcserver(guild_id)`：改成同時要求 guild 在清單內，且 MCSManager 憑證齊全。`agent.py:178` 的 prompt 附加與三個工具的 `prepare` 都經由它，不必另改。
  - `starDiscord/ai_chat/tools/community.py`：工具的 `prepare` 依各平台需要的憑證（Twitch、YouTube／Google 等，對照 `starlib/notify_settings.py` 用到的 client），從工具參數的平台選項中移除未設定的平台；全部平台都未設定時不提供這個工具。

**依賴**：T-02（`is_configured`、對照表）

**風險 / 實作注意**
- `task.py` 用了 `from starlib.instance import *`，job 需要的 client 要從函式本體讀出來逐一核對。
- `debug_mode` 時排程本來就不登記，行為不變。

**進度**：完成

### T-04 缺憑證時，web 的 webhook 與後台 API 回 503、後台整頁入口導回前端頁面，其他 web 功能照常

**使用者價值**：營運者缺少 LINE、WebSub、Discord OAuth 或 DocAccount 憑證時，web 照常啟動，只有對應的端點回 503；不會因為一個憑證缺少就讓整個 web 起不來。後台使用者點按鈕跳轉到缺憑證的入口時，回到前端頁面看到說明，不是一段 JSON。

**範圍**
- 包含：
  - `bot_website.py` 各端點在缺憑證時回 503。
  - FastAPI 對 `FeatureNotConfiguredError` 的 503 回應。
  - 瀏覽器整頁跳轉的後台入口缺憑證時導回前端頁面，帶 `notice=feature_not_configured`。
- 不包含：前端的 notice 文案，在前端 repo 處理。

**驗收條件**
- [x] 測試資料庫刪掉 LINE 憑證後啟動：`/callback/linebot` 回 503，其他 web 功能照常。
- [x] 測試資料庫刪掉 Google seq 5 憑證後啟動：`/callback/linebot` 回 503。
- [x] 測試資料庫刪掉 WebSub 設定後啟動：`/youtube_push` 的 GET 驗證與 POST 都回 503，其他 web 功能照常。
- [x] 測試資料庫刪掉 DocAccount 後啟動：需要 DocAccount 的文件端點回 503。
- [ ] 測試資料庫刪掉後台用的 Discord OAuth 後啟動：`/to/dashboard-login` 與登入的 `/oauth/discord` 回 303 或 307 導向前端登入頁，帶 `notice=feature_not_configured` 與原本的 `next`；帶 `origin` 的 `/to/discordbot` 導向前端的伺服器清單，帶同一個 notice；其他登入方式照常。
- [ ] 測試資料庫刪掉後台用的 Twitch OAuth 後啟動：`/to/dashboard-twitch-login` 與登入的 `/oauth/twitch` 導向前端登入頁；`/to/dashboard-twitch-enable` 與啟用的 `/oauth/twitch` 導向該頻道頁；都帶 `notice=feature_not_configured`，不送 Sentry。
- [ ] 前端用 fetch 呼叫的 API 缺憑證時回 503 `{"error": "feature_not_configured"}`。
- [x] 上述所有因缺憑證回的 503，回應格式都相同，與後台既有的 503（如 `bot_unavailable`）一致，錯誤代碼都是 `feature_not_configured`。
- [x] 憑證齊全時，web 行為與修改前相同。

**實作設計**
- 後端：
  - `/callback/linebot`（`bot_website.py:263` 起）：在交給背景任務 `process_linebot_webhook` 之前，先以 `runtime.is_configured` 檢查 LINE 與 Google seq 5，任一未設定就直接回 503。背景任務的 `except Exception` 不必處理這個情況。
  - `/youtube_push`（`bot_website.py:168` 起）：GET 與 POST 開頭都以 `is_configured` 檢查 WebSub 設定，未設定就回 503。GET 原本不讀 `websub_config`，靠 exception handler 擋不到，所以兩個都在開頭檢查。
  - 其他在請求處理中同步取用憑證代理的端點（DocAccount 的文件端點、fetch 呼叫的後台 API）：交給 exception handler。
    - `starServer/dashboard/errors.py` 的 `install_error_handlers` 加上 `FeatureNotConfiguredError` 的 handler：不分路徑，一律用 `DashboardError` 的回應格式，status 503，錯誤代碼 `feature_not_configured`。`/docs` 等不在 `/dashboard` 底下的端點也要同一個格式，所以不依路徑區分。
    - `is_configured` 檢查失敗的端點也回同一個格式。
  - 瀏覽器整頁跳轉的後台入口：在路由內接住 `FeatureNotConfiguredError`，回 307 導回前端頁面並帶 `notice=feature_not_configured`，不送 Sentry。OAuth callback 由 handler 回傳回應，讓該次授權的 cookie 一併清掉。

    | 入口 | 導向 |
    |---|---|
    | `/to/dashboard-login`、`/to/dashboard-twitch-login` 及兩者的登入 callback | `/dashboard-login`，保留 `next` |
    | `/to/dashboard-twitch-enable`（啟用與修復）及其 callback | 該頻道頁 |
    | `/to/discordbot` 帶 `origin` | `/dashboard/guilds` |

  - 判斷規則只有兩種，依端點性質決定，不看情況混用：
    - 憑證在背景任務才用到，或端點本身不讀憑證：開頭用 `is_configured` 檢查。
    - 憑證在請求處理中同步讀取：交給 handler。

**依賴**：T-02（`is_configured`、`FeatureNotConfiguredError`、對照表已含 web 憑證）

**風險 / 實作注意**
- 確認 `bot_website.py` 的 app 有呼叫 `dashboard.install`（因此掛上 `install_error_handlers`）；若沒有，就在 `bot_website.py` 的 app 補同一個 handler，不另寫第二種。

**進度**：完成

### T-05 開發者新增程式時，import 做 I/O 或增加全域取用會被測試擋下

**使用者價值**：開發者或 agent 之後新增的程式，不會再把 I/O 放回 import 時，也不會增加 `sqldb` 等全域取用；兩條規則由測試強制，不靠記得。

**範圍**
- 包含：
  - import 不做 I/O 的測試。
  - 全域取用總次數的基準與測試。
  - 修掉測試揪出、但 T-01～T-04 沒處理到的模組層級連線或查詢。
- 不包含：把既有全域取用改成參數傳入（規格書非目標，逐步進行）。

**驗收條件**
- [x] 環境與 env 檔都沒有資料庫設定時，逐一 import `starlib`、`starDiscord`、`starServer` 底下的所有模組，以及 `main`、`twitch_main`：全部成功，沒有資料庫或網路連線，也沒有任何代理建立真正的物件。
- [x] 在任一模組加上模組層級的資料庫查詢：上述測試失敗。
- [x] 新增一處 `sqldb` 取用，讓總次數超過基準：測試失敗。
- [x] 把一段含 `sqldb` 取用的函式搬到另一個檔案（新檔多一行 import），總次數不變：測試通過。
- [x] 調高基準檔的數字，未提交時執行測試：測試失敗。
- [x] 實際總次數低於基準：測試失敗，提示把基準下修。

**實作設計**
- 後端（測試）：
  - import 測試：
    - 在子 process 執行，避免沿用 pytest 已 import 的模組。
    - 子 process 的設定：`APP_ENV` 指到一個不存在的環境，讓 `.env.<APP_ENV>` 不被讀到；清掉 `DB_*` 環境變數；Sentry DSN 設為空值。
    - 把 `socket` 的連線換成直接拋錯，再逐一 import。
    - 最後斷言 `runtime` 未初始化，且沒有任何代理建立真正的物件。
    - 只讀本機檔案（例如 `database/*.json`）不算違規。
  - 全域取用計數，以 AST 計算，規則如下：
    - 範圍：`starlib`、`starDiscord`、`starServer`、`main.py`、`twitch_main.py`、`scripts`、`e2e`；不含 `tests/`。
    - 計入：Load 情境的 `Name` 節點，名稱是 `sqldb`、`sclient`，或 `starlib.instance` 的 client 名稱；以及屬性名為 `sqldb` 的 `Attribute` 節點。
    - `sclient.sqldb` 算一次 `sqldb`，不另算 `sclient`。
    - import 敘述不計，所以搬檔多一行 import 不影響總數。
  - 基準：
    - 存成 repo 內的一個檔案，只記總次數。
    - 「調高基準」的判定：與 `git show HEAD:<基準檔>` 比較，工作目錄的值比它高就失敗。git 不可用時跳過這一項並提示。
- 介面：無。

**依賴**：T-03、T-04（import 測試要在所有模組層級 I/O 都拿掉後才會通過；基準要在 T-01～T-04 改完後才產生，否則每張卡都要重算）

**風險 / 實作注意**
- import 測試可能揪出規格背景表格以外的模組層級連線或查詢，在本卡修掉。
- 「調高基準」只在提交前擋得到；已經提交的調高，下一次測試就和 HEAD 一致而通過。實際的把關點是 agent 依 repo 慣例在提交前跑測試。
- 測試在本機跟著現有測試執行，沒有 CI；限制見規格書〈已知限制與風險〉。

**進度**：完成

## 開工前待決

無。三題待決與預設清單都已定案，寫進〈現況與前提〉與各卡。
