# XingyuBot 公開化：寫死的 ID 搬進設定、導入 migration 任務拆解

規格書：無獨立規格書。方向與決定來自維護者的拍板，整理在「已定案」。

驗收條件前面的標記表示值得寫哪一層的自動測試，依 `docs/testing-strategy.md` 的分工，E2E 與影響大的行為優先：

| 標記 | 意思 |
|---|---|
| 【E2E】 | `e2e/scenarios/` 的情境，真的 DiscordBot、真的暫時資料庫、假 Discord |
| 【整合】 | `tests/` 內連暫時資料庫的測試，或啟動子 process 的測試（`tests/runtime/harness.py`） |
| 【單元】 | 純邏輯，不連資料庫 |
| 【人工】 | 只能在正式機或真 Discord 驗，不寫自動測試 |

每條自動測試依 `dev-testing` 的做法確認過：改壞對應的一行產品程式，測試必須變紅。

## 現況與前提

- 技術棧：Python 3.14、py-cord 2.8.1（`uv.lock`）、FastAPI、SQLModel／SQLAlchemy 2、psycopg 3、PostgreSQL、pydantic-settings、APScheduler；正式機以 systemd 跑兩個 process（`main.py` 含 Discord bot 與 Web API、`twitch_main.py`），見 `docs/deploy-twitch-split.md`。
- 既有相關機制：
  - 設定：`starlib/settings.py` 的 `AppSettings`（環境變數），`get_settings()` 有 `lru_cache`（`settings.py:127`）；`starlib/instance.py:82-93` 把值暴露成模組變數。`HAPPYCAMP_GUILD`、`DEBUG_GUILDS` 與 8 個回報頻道（`settings.py:27-37`）已是環境變數，不必再搬。
  - 每個伺服器一列設定：`GuildSetting`（`models.py:1054`，表 `guilds.server_setting`）、`GuildInternalConfig`（`models.py:1068`，表 `guilds.guild_internal_configs`），主鍵是 `guild_id`。
  - 在 import 時註冊、設定在資料庫的指令：`starlib/instance.py:68-76` 宣告空 list，`runtime.init()` 在 `runtime.py:223` 呼叫 `load_database_lists` 就地填入；`command.py:579` 的 `guild_ids=drive_share_guilds` 持有同一個 list 物件。
  - 啟動時讀進記憶體、整份替換的快取：`starlib/ai_chat/access.py:25-34`。
  - schema：`models.py` 定義，`create_sqldb()`（`client.py:3681`）啟動時 `CREATE SCHEMA IF NOT EXISTS` 加 `SQLModel.metadata.create_all`。沒有 migration 工具，改既有表靠手動 ALTER（散在其他 8 份任務卡，共 37 處）。
  - 另有 5 張純 SQLAlchemy 的表（`schemas.py:36` 的 `AlchemyBasicSchema`，`models.py:939,962,972,1023,1034`）不在 `SQLModel.metadata`，`create_all` 不會建，正式機是手動建的（`tests/helpers/seed.py:76-77`）。其中 `users`、`posts`（`models.py:1023,1034`）在追蹤中的 Python 程式只有定義，沒有任何使用；正式機是否有這兩張表與資料，只能在差異比對時確認，baseline 一律保留它們。兩個 metadata 合計有資料表的 schema 是 11 個。
  - 測試資料庫：每次 pytest 建 `<原 DB 名>_test_<隨機碼>`（`tests/helpers/temp_db.py`），建表走 `create_sqldb` 或 `create_all`（`tests/runtime/harness.py:119-123`）；`temp_db._redirect()` 先讀 `get_settings()` 的原庫名再改 `os.environ["DB_NAME"]`，不清快取。E2E 用 `FakeDiscord`（`e2e/fake_discord.py`），以 `Entry.TEST` 初始化，且 `fake_discord.py:184-185` 關閉 `auto_sync_commands` 並把 `bot.owner_id` 設成測試擁有者。
  - 兩個 process 共用同一個資料庫，都在啟動時 `create_all`（`main.py:70`、`twitch_main.py:118`）。
  - 正式機部署：兩個 unit 的 `ExecStartPre` 做 `git pull`（`scripts/run_update.sh` 對目前分支 fetch 加 fast-forward），再由 `run_main.sh`、`run_twitch.sh` 跑 `uv sync`、設 `APP_ENV=production`；環境檔 `/etc/xingyubot/env` 由 systemd 載入（`docs/deploy-twitch-split.md`）。也就是**任何一次重啟，包括 `Restart=on-failure` 的自行重啟，都會載到追蹤分支上最新的程式**。
- 這次會動到的既有部位：`starlib/settings.py`、`starlib/instance.py`、`starlib/runtime.py`、`starlib/database/postgresql/models.py`、`starlib/database/postgresql/client.py`（`create_sqldb`）、`starDiscord/bot.py`、`starDiscord/cmds/{bot_event,command,task,twitch_notify,help,debug,owner}.py`、`starServer/dashboard/config.py`、`scripts/`、`tests/`、`e2e/`、`docs/`、`.env.example`。
- 已定案（維護者決定）：
  - 不拆 repo；程式裡寫死的 ID 搬到設定；社群專屬功能沒設定就關閉。
  - 設定跟著伺服器走的放資料庫，跟著 bot 走的放環境變數。這次不做後台編輯畫面。
  - migration 工具用 Alembic，由 B-01 的實作者加進套件。
  - `create_all` 在正式環境停用，測試與全新開發環境保留，另加「model 與 migration 一致」的檢查。
  - 5 張 `Base` 表不併入 `SQLModel`，兩個 metadata 都交給 Alembic。
  - 刪表或刪欄預設中止，要用明確旗標才放行；migration 包裝入口只有一個位置。
  - 每日人數紀錄與 `!azusa`（代稱「彩蛋」）屬 bot 層級，放環境變數，預設關。彩蛋保留；死碼刪除。
  - 關鍵字防制的警告文字與禁言原因放進設定列，必填；資料庫既有欄位名與顯示文字（違規計數、政黨名稱）保留，改名只限功能名與函式名；違規計數維持跨伺服器合計。
  - `/info vpn` 的私人網路內容搬到資料庫的伺服器設定，只在有設定列的伺服器顯示；私訊與沒有設定列的伺服器拿不到內容；純安裝教學不含私人資訊，留在程式裡。
  - 主伺服器專屬的戶籍、政黨、VIP、RPG、TRPG 不改名、不搬，沿用 `HAPPYCAMP_GUILD`，設定為空即關閉。
  - `domalyze.net` 網域預設值不動；git 歷史不重寫；repo 內的真實 ID 改成假值。
  - 順序：migration 工具與擁有者設定並行；接著加設定表、搬社群功能；最後清掉 repo 內的真實 ID。
- 代稱：「主伺服器」是 `HAPPYCAMP_GUILD` 的第一個值（`starServer/dashboard/config.py:29` 的 `main_guild_id`）；「擁有者」是 bot 擁有者的 Discord 帳號。真實值只存在 repo 外、維護者持有的檔案，任務卡、commit、測資、log 都不寫。

### 這次動到的設定去向

| 設定 | 現況位置 | 去向 | 載體 |
|---|---|---|---|
| 擁有者 | `bot.py:54` | bot | 環境變數 `OWNER_IDS`（Discord 進入點必填，不可為空） |
| 署名 | `bot.py:378`、`help.py:15` | bot | 環境變數 `MAINTAINER_NAME`（可省，省略就不顯示署名） |
| Twitch 悄悄話轉發頻道 | `twitch_notify.py:26,92,159` | bot | 環境變數 `TWITCH_WHISPER_CHANNEL_ID`（可省，省略就不轉發） |
| 每日人數紀錄 | `task.py:384-393`，現況被 bot 帳號條件擋住（`:370`） | bot | 環境變數 `USER_COUNT_RECORDING`，預設 `false` |
| 彩蛋 | `bot_event.py:366-377` | bot | 環境變數 `EASTER_EGG_BOT_ID` 與 `EASTER_EGG_FOOTER`，兩個都設才啟用 |
| 關鍵字防制 | `bot_event.py:295-340` | 伺服器 | 表 `guilds.keyword_guard`、`guilds.keyword_guard_role` |
| 暱稱身分組 | `bot_event.py:674-686` | 伺服器 | 表 `guilds.nickname_role` |
| 分隔線身分組 | `command.py:127,149,154,173,178` | 伺服器 | 表 `guilds.role_divider` |
| 懲戒集中營 | `command.py:358-380` | 伺服器 | 表 `guilds.jail_config` |
| `/role count default` 名單 | `command.py:79-84` | 伺服器 | 表 `guilds.role_count_default_user` |
| 生日訊息 | `task.py:370-382,721-724` | 伺服器 | 表 `guilds.birthday_message` |
| `/info vpn` 的私人網路內容 | `help.py:13` | 伺服器 | 表 `guilds.info_vpn` |
| help、feedback 指令連結 | `bot.py:376` | 不設定 | 執行時取已註冊指令 |

### 哪些行為仍限主伺服器、哪些改成任何有設定列的伺服器都能用

| 行為 | 現況限制 | 改後 | 理由 |
|---|---|---|---|
| 關鍵字防制 | 只有主伺服器（`bot_event.py:296`） | 任何有 `keyword_guard` 列的伺服器 | 設定已整列跟著伺服器走，沒有主伺服器專屬的資料 |
| 暱稱身分組 | `HAPPYCAMP_GUILD` 內的伺服器（`bot_event.py:676`） | 任何有 `nickname_role` 列的伺服器 | 同上 |
| `/role add` 的分隔線 | 主伺服器（`command.py:127`） | 任何有 `role_divider` 列的伺服器 | 同上；`/role` 群組本身仍只在主伺服器註冊（下一列），所以實際可用範圍不變 |
| `/role` 群組註冊（count、add、save、rsmove 等） | `guild_ids=happycamp_guild`（`command.py:57`） | 不變，仍限主伺服器 | 群組含 `save`、`rsmove` 這類擁有者對主伺服器的管理指令，不屬於單一設定列 |
| `/role save`、`/role rsmove` | 主伺服器、擁有者（`command.py:144-185`） | 不變；分隔線改讀主伺服器的 `role_divider` 列，沒有列時回「找不到」錯誤 | 同上 |
| `/role count default` | 主伺服器的 6 人名單 | 讀 `ctx.guild` 的 `role_count_default_user` 列，沒有列時 `default` 只查自己 | 群組只在主伺服器註冊，所以可用範圍不變，只是名單來源改成資料庫 |
| 懲戒集中營 | 主伺服器（`command.py:358`） | 任何有 `jail_config` 列的伺服器 | 設定整列跟著伺服器 |
| 生日訊息 | 單一頻道，只在特定 bot 帳號排程 | 每個 `birthday_message` 列各排一個任務 | 設定整列跟著伺服器 |
| `/info vpn` | 所有伺服器與私訊都看得到內容 | 只有有 `info_vpn` 列的伺服器看得到；私訊與其他伺服器回「沒有這項說明」 | 內容是私人網路資訊，只給主伺服器 |
| 戶籍、政黨、VIP、RPG、TRPG、`system_user` 的主伺服器資料、成員加入的戶籍註冊、邀請清理、審核紀錄禁言解除 | 主伺服器 | 不變 | 已定案，沿用 `HAPPYCAMP_GUILD` |

### 維護者部署後要設什麼，行為才不會改變

真實值放在 repo 外的檔案，維護者本人持有；repo 只放 `scripts/guild_features.example.toml` 的假值。對應關係：

- 環境變數：`OWNER_IDS`＝現在寫死的擁有者；`MAINTAINER_NAME`＝現在頁尾與說明的署名；`TWITCH_WHISPER_CHANNEL_ID`＝現在寫死的悄悄話頻道；`USER_COUNT_RECORDING=true`；`EASTER_EGG_BOT_ID` 與 `EASTER_EGG_FOOTER`＝現在寫死的彩蛋 bot 帳號與頁尾。
- 資料庫（由 A-02 的腳本寫入主伺服器那一列）：關鍵字防制的 3 個豁免身分組、1 個嚴格身分組、兩段規則、警告文字與禁言原因；暱稱身分組與比對字串；分隔線身分組；懲戒集中營的 1 個身分組與 2 個頻道；`/role count default` 的 6 個使用者；生日訊息的頻道、10 月 16 日 8 點、現有文案；`/info vpn` 的內容。
- `/info vpn` 的密碼由維護者先更換，寫入資料庫的是新密碼（見「部署與回退」）。

## 實作順序總覽

| # | 卡號 | 進度 | 標題 | 依賴 | 並行組 | 備註 |
|---|---|---|---|---|---|---|
| 1 | B-01 | 實作完成 | [共用] 維護者能用 migration 追蹤 schema 變更，正式機以 baseline 標成起點不重建表 | 無 | A | 地基卡 |
| 2 | A-01 | 實作完成 | 擁有者、署名、悄悄話頻道、人數紀錄與彩蛋改由環境變數提供；主伺服器設定為空也不出錯 | 無 | A | 含自己用到的 E2E 能力 |
| 3 | B-02 | 實作完成 | 部署與測試只認 migration：程式啟動只檢查版本，測試保證 model 與 migration 一致 | B-01 | B | |
| 4 | E-01 | 實作完成 | [共用] E2E 能支援指令註冊紀錄、使用者右鍵指令、私訊指令、語音狀態、成員更新與固定資料 | A-01 | B | A-03、A-04 依賴 |
| 5 | A-02 | 實作完成 | [共用] 伺服器功能設定表、載入模組與寫入腳本 | B-02、A-01 | — | A-03～A-07 依賴 |
| 6 | A-03 | 實作完成 | 任何有設定的伺服器能用關鍵字防制與暱稱身分組 | A-02、E-01 | C | |
| 7 | A-04 | 實作完成 | 任何有設定的伺服器能用分隔線、`/role count default` 名單與懲戒集中營 | A-02、E-01 | C | |
| 8 | A-05 | 實作完成 | 生日訊息、人數紀錄、悄悄話轉發與彩蛋沒設定就關閉 | A-02、A-03 | — | 與 A-03 都改 `bot_event.py` |
| 9 | A-07 | 實作完成 | 只有主伺服器能在 `/info vpn` 看到私人網路內容 | A-02、E-01 | C | 沒有其他卡依賴它；與 A-01 同改 `help.py` 的不同位置 |
| 10 | A-06 | 實作完成 | repo 內不含真實 ID，死碼移除 | A-03、A-04、A-05 | — | 不依賴 A-07 |

```mermaid
flowchart LR
    B01[B-01 Alembic 與 baseline] --> B02[B-02 部署與測試]
    A01[A-01 環境變數] --> E01[E-01 E2E 能力]
    A01 --> A02
    B02 --> A02[A-02 設定表與載入]
    A02 --> A03[A-03 關鍵字防制 暱稱]
    A02 --> A04[A-04 分隔線 名單 懲戒]
    A02 --> A07[A-07 info vpn]
    E01 --> A07
    E01 --> A03
    E01 --> A04
    A03 --> A05[A-05 生日 人數 悄悄話 彩蛋]
    A03 --> A06[A-06 清除真實 ID]
    A04 --> A06
    A05 --> A06
```

並行組：

- A：B-01 與 A-01。B-01 動 `pyproject.toml`、`migrations/`、`scripts/db_migrate.py`、`tests/helpers/schema_signature.py`；A-01 動 `settings.py`、`runtime.py`、`bot.py`、`help.py`、`e2e/runner.py`、`e2e/fake_discord.py:185`，不重疊。A-01 只做自己驗收所需的 E2E 能力（擁有者、成員加入、審核紀錄、以空的 `HAPPYCAMP_GUILD` 與 `DEBUG_MODE` 關閉啟動），留在這張卡裡，所以不必等 E-01。
- B：B-02 與 E-01。B-02 動 `runtime.py`、`client.py`、`tests/helpers/`、`tests/runtime/`、`docs/`；E-01 只動 `e2e/fake_discord.py`、`e2e/fakes.py`、`e2e/scenarios/__init__.py` 與新檔 `e2e/scenarios/fake_discord.py`，不重疊。E-01 排在 A-01 之後，因為兩張卡都改 `fake_discord.py`、`fakes.py` 與 `runner.py`。
- C：A-03、A-04、A-07。A-03 動 `bot_event.py` 與 `e2e/scenarios/keyword_guard.py`（新檔）；A-04 動 `command.py` 與 `e2e/scenarios/role_tools.py`（新檔）；A-07 動 `help.py` 與 `e2e/scenarios/info_vpn.py`（新檔）。E2E 共用檔（含情境載入）只由 E-01 改，這三張卡各開一個新情境檔，不改共用檔。

與 `test-slimming`：該分支已合併進本分支（`5f06c719`），B-02 要動的 `tests/helpers/temp_db.py`、`tests/runtime/harness.py`、`tests/helpers/seed.py`、`docs/testing-strategy.md` 是它整理過的檔案。若該分支之後還有提交，B-02 開工前先確認。

## 任務卡

### B-01 [共用] 維護者能用 migration 追蹤 schema 變更，正式機以 baseline 標成起點不重建表

**進度**：實作完成（2026-12-17）
- commit：8e963f06..b367e92f 與本卡回寫 commit
- 未驗：【人工】手冊四步需維護者在正式機演練

**使用者價值**：A-02 以後所有 schema 變更可追蹤、可重跑；正式機已有資料，標成起點就不動既有表。B-02、A-02 與之後的任務卡依賴這張卡定下的唯一做法。

**範圍**
- 包含：加入 Alembic 套件、設定、涵蓋兩個 metadata 與所有 schema 的 baseline、包裝入口、schema 比對工具、`stamp` 的操作文件、正式機與 model 的差異比對手冊。
- 不包含：部署流程與啟動版本檢查、測試改造（B-02）；把那 37 處歷史 ALTER 補成 migration（baseline 取代它們）；把 5 張純 SQLAlchemy 的表併入 `SQLModel`。

**驗收條件**
- [x] 【整合】比對測試：甲庫跑 `upgrade` 到 head，乙庫跑 `SQLModel.metadata.create_all` 加 `Base.metadata.create_all`，兩庫用 `schema_signature` 比對，零差異。B-01 完成時 head 就是 baseline；之後每個 migration 都沿用同一條測試（B-02 把它接進一致性檢查），不需要扣表或保留舊 model 快照。
- [x] 【整合】`schema_signature` 本身有測試：在乙庫改一個 CHECK 約束、一個 `server_default`、一個索引，各自讓比對失敗。這是因為 Alembic 的 autogenerate 依官方文件不偵測 CHECK 的增減，預設也不比對 `server_default`，不能拿它的結果當一致性證明。
- [x] 【整合】「未追蹤的正式型資料庫」：甲庫 `upgrade` 到 baseline、寫入各表有內容的列、刪掉版本表，模擬正式機；執行 `stamp-baseline` 後再 `upgrade` 到 head：只執行 baseline 之後的 migration，每張既有表的列數與內容不變。
- [x] 【整合】對暫時 model 新增一個欄位後 `revision`，只產生該 `ADD COLUMN`；暫時 model 不留在 repo。
- [x] 【整合】開發庫已經由 `create_all` 建好新表（沒有版本表）時，`revision` 仍產生完整的 `CREATE TABLE`，而且它沒有連到開發庫：它自己建立名稱含 `_test` 的暫時資料庫、升到 head 後比對 model，結束刪除。
- [x] 【整合】`revision` 偵測到會刪表或刪欄時中止並指出哪個物件；加 `--allow-drop` 才產生檔案。
- [x] 【整合】`stamp-baseline` 對沒有任何本專案資料表的空資料庫拒絕執行並指向 `upgrade`；對已有資料表的資料庫才標記。
- [x] 【整合】`env.py` 優先使用呼叫端傳入的 connection；沒有傳入時才讀 `get_settings()`；不論來源，對名稱不含 `_test` 的庫執行寫入類指令時，沒有確認旗標就拒絕。以測試呼叫 Alembic API 直接驗證，不經包裝入口。
- [ ] 【人工】手冊寫明四步：備份、取 schema-only dump、與 model 比對差異、`stamp-baseline`；並標出只能在正式機做的步驟。

**實作設計**
- 新增套件：`alembic`（由實作者加進 `pyproject.toml` 並更新 `uv.lock`；選與鎖定的 `sqlalchemy` 相容的版本）。
- 位置：repo 根目錄新增 `alembic.ini` 與 `migrations/`（`env.py`、`versions/`）。
- 介面（B-02、A-02 引用）：
  - 唯一的包裝入口 `scripts/db_migrate.py`，子指令：`current`、`upgrade [REV]`（預設 `head`）、`stamp-baseline`、`revision -m <訊息> [--allow-drop]`。文件只教這個入口，不教直接下 `alembic`。
  - 寫入類子指令（`upgrade`、`stamp-baseline`）執行前印出連線的主機與庫名；對名稱不含 `_test` 的庫，要加 `--yes-this-database` 旗標才繼續。
  - `migrations/__init__.py` 提供 `BASELINE_REVISION: str`、`head_revision() -> str`、`known_revisions() -> frozenset[str]`，B-02 的啟動檢查使用。
  - `stamp-baseline` 只會標到 `BASELINE_REVISION`，沒有參數；不提供「標到任意 revision」的子指令。它先檢查資料庫已有本專案的資料表，空資料庫一律拒絕：標成 baseline 再 `upgrade` 只會建出 baseline 之後的表，其餘全缺，卻能通過 B-02 的版本檢查。
  - `revision` 不連開發庫也不讀 `get_settings()` 的 `DB_NAME`：它用連線設定的主機與帳號建立名稱含 `_test` 的暫時資料庫、升到 head、以 model 比對產生檔案，結束刪除。開發庫是 `create_all` 建的、沒有版本表（B-02），而且新表早已存在，直接比對會得到空的 migration。因為只動暫時資料庫，不需要確認旗標。
  - `tests/helpers/schema_signature.py`：`schema_signature(engine) -> dict`，從 `pg_catalog` 取出每張表（排除版本表）的欄位型別與可空、預設值、索引、主鍵、外鍵、唯一與 CHECK 約束定義。B-02 的一致性測試與這張卡的比對測試共用。
- 連線來源：`env.py` 先看呼叫端傳入的 connection（`config.attributes["connection"]`），沒有時才讀 `get_settings()` 的 `DB_*`；測試一律傳入，並先過 `tests/helpers/temp_db.py` 的 `assert_test_database`。原因：`get_settings()` 有快取，而 `temp_db._redirect()` 在改 `DB_NAME` 前就已讀過，同一個 pytest process 內從設定讀會連到開發資料庫。`alembic.ini` 不存密碼。
- `target_metadata = [SQLModel.metadata, Base.metadata]`，`include_schemas=True`。`Base` 來自 `starlib/database/postgresql/schemas.py:6`。版本表放哪個 schema 由實作者驗證後決定（待確認：多 schema 下的預設行為），記在這張卡的風險欄。
- baseline migration：內容由「空庫建出完整 schema」產生，並以比對測試把關；不取正式機 dump。
- 刪除保護：`env.py` 的 `process_revision_directives` 偵測 `DropTableOp`、`DropColumnOp`，沒有 `--allow-drop` 就中止。帶旗標產生的 migration 仍要人工審過。
- 只留一種寫法：之後改 schema 只能「改 model → `revision` → 審 → commit」；改 CHECK 約束或 `server_default` 時 `revision` 看不出差異，要手寫 migration，由比對測試抓出漏寫（B-02 把它接進測試）。

**依賴**：無。

**風險 / 實作注意**
- 最大風險是 baseline 與正式機實際 schema 不一致：手動 ALTER 可能漏跑、5 張 `Base` 表是手動建的、可能有 model 已刪但資料庫還留著的欄位。差異比對手冊要處理這三類，並要求先在還原的備份副本上演練。
- Alembic 對 11 個 schema 與兩個 metadata 的 `revision` 行為先在本機驗證，再寫 baseline。
- `revision` 建立暫時資料庫需要連線帳號有建立資料庫的權限，文件寫明；沒有權限時指令失敗並說明，不退回去連開發庫。
- `--yes-this-database` 是第二個可能被誤用的開關，用來換取「刪除只能明確放行」與「不會對錯的庫寫入」；文件要寫明用法與風險。
- 本機與正式機的資料庫同名、是不同的 instance，所以庫名無法區分環境，靠印出主機加人工確認。
- 版本表放預設的 `public.alembic_version`：include_schemas 下 Alembic 不會把它當成待刪的表，`schema_signature` 與 autogenerate 都排除它。
- baseline 的 `revision` 是 `0001_baseline`（固定名稱），由 `db_migrate.py revision` 對空的暫時資料庫產生後，手動加上 `CREATE SCHEMA IF NOT EXISTS`（12 個 schema，autogenerate 不產生）並把 downgrade 改為拒絕。需要把 `starlib.database.postgresql.rpg` 一併匯入（`migrations/models.py`），否則 `stardb_rpg` 的表會漏掉；新增定義資料表的模組時加在該檔。
- `stamp-baseline` 另外拒絕已有版本紀錄的庫，避免把已升版的庫退回 baseline。
- 暫時資料庫名稱為 `<DB_NAME>_revision_test_<隨機碼>`，建立在 `DB_*` 指向的主機。


### A-01 擁有者、署名、悄悄話頻道、人數紀錄與彩蛋改由環境變數提供；主伺服器設定為空也不出錯

**進度**：實作完成（2026-12-18）
- commit：c1ff30bc、e8ad343d、bc08533d、0fc6f9e4、eaf2645b
- 未驗：【人工】正式機補環境檔後驗收

**使用者價值**：公開部署者用自己的帳號當擁有者，不會看到不屬於自己的署名與指令連結；維護者的 bot 在環境檔補設後行為不變。

**範圍**
- 包含：`OWNER_IDS`、`MAINTAINER_NAME`、`TWITCH_WHISPER_CHANNEL_ID`、`USER_COUNT_RECORDING`、`EASTER_EGG_BOT_ID`、`EASTER_EGG_FOOTER` 六個設定欄位；`bot.py:376` 的 `</help:ID>` 與 `</feedback:ID>` 兩個連結改取執行時的指令；`help.py:15` 的署名；所有 `happycamp_guild[0]` 改成 `main_guild_id()`，連帶 `tests/ai_chat/test_pipeline_regressions.py:243` 改成替換 `main_guild_id`；這張卡驗收需要的 E2E 能力。
- 不包含：悄悄話、人數紀錄、彩蛋的功能判斷改寫（A-05 讀這張卡加的欄位）；資料庫設定表（A-02）；`bot_event.py:296`、`command.py:127,148,172` 的主伺服器判斷改成讀設定列（A-03、A-04，A-01 只先換成 `main_guild_id()`，行為不變）。

**驗收條件**
- [x] 【整合】`runtime.init(Entry.DISCORD)` 在沒設 `OWNER_IDS`、或設成 `[]` 時以 `StartupError` 結束並指出缺哪個鍵；`Entry.TWITCH`、`Entry.SCRIPT` 不受影響。以子 process 測試。
- [x] 【E2E】`OWNER_IDS` 設兩個 ID：兩個帳號都能執行 `@commands.is_owner()` 的指令，第三個帳號被拒；後台的擁有者判斷（`starServer/dashboard/auth.py:216`）與投票的擁有者判斷同樣生效。這是權限判斷，三個呼叫面各一條斷言。
- [x] 【單元】只設 `EASTER_EGG_BOT_ID` 沒設 `EASTER_EGG_FOOTER`（或反過來）時，設定載入失敗並指出缺哪個。
- [x] 【整合】`MAINTAINER_NAME` 有設時，`about_embed` 的頁尾與 `help` 的 `/drive` 說明顯示它；沒設時，頁尾不顯示署名，`/drive` 說明保留「請使用 /drive」、只省略「或洽…」。
- [x] 【整合】`about_embed` 的 help 與 feedback 連結都來自 bot 已註冊的指令；找不到時各自退回純文字 `/help`、`/feedback`。
- [x] 【E2E】`HAPPYCAMP_GUILD` 為空清單時 bot 啟動，收到一般伺服器訊息、處理成員加入與審核紀錄事件、叫用 `/findmember`，都沒有 `IndexError`；事件監聽器整段略過，指令回「未設定主伺服器」。
- [x] 【整合】掃描測試：`starDiscord/` 與 `starServer/` 的原始碼沒有 `happycamp_guild[0]`。
- [x] 【整合】`tests/ai_chat/test_pipeline_regressions.py` 內「禁言不等 AI 回覆」的斷言在 A-01 完成時仍通過（它原本替換 `bot_event.happycamp_guild` 啟用防制，`bot_event.py:296` 換成 `main_guild_id()` 後會失效，所以在這張卡一併改成替換 `main_guild_id`）。
- [ ] 【人工】維護者在正式機環境檔補完六個鍵後重啟，署名、help 與 feedback 連結、擁有者指令與現況一致。

**實作設計**
- 資料：無。
- 後端：
  - `starlib/settings.py` 的 `AppSettings` 加 `OWNER_IDS: list[int] = Field(default_factory=list)`、`MAINTAINER_NAME: str | None`、`TWITCH_WHISPER_CHANNEL_ID: int | None`、`USER_COUNT_RECORDING: bool = False`、`EASTER_EGG_BOT_ID: int | None`、`EASTER_EGG_FOOTER: str | None`。`OWNER_IDS` 不能在載入設定時就必填，否則 Twitch process、腳本與測試都會失敗；必填只對 Discord 進入點。彩蛋兩個鍵的「同有或同無」寫成 `model_validator`，沿用 `settings.py` 內 `API_WEBSITE` 的驗證寫法。`.env.example` 補鍵與假值。
  - `runtime.py:273-274` 的必填檢查：`Entry.DISCORD` 加上 `OWNER_IDS`，並把檢查條件從 `in (None, "")` 擴成同時擋空 list。原因：py-cord 在 `owner_ids` 為空時會改用 Discord 應用程式的擁有者或團隊成員（`discord/bot.py:1604-1614`），不會報錯，會悄悄換成另一組擁有者。
  - `bot.py:54` 的 `owner_id=` 改 `owner_ids=`；`mention_owner`（`bot.py:111`，也用在 `help.py:215` 的 Twitch 說明）改成所有擁有者的提及以空格連接。擁有者判斷只剩 `bot.is_owner` 一種寫法，三個呼叫面由上面的 E2E 守住。
  - `bot.py:376` 的兩個指令連結改用 `self.get_application_command("help")`、`("feedback")` 取得的指令的 `mention`，找不到時用純文字；`bot.py:378` 與 `help.py:15` 的署名改讀 `MAINTAINER_NAME`（`help.py:15` 沒設時只省略「或洽…」）。
  - 主伺服器取值：把 `starServer/dashboard/config.py:29` 的 `main_guild_id()` 移到 `starlib/instance.py`，dashboard 改呼叫它，不複製一份。回傳 `None` 表示沒有主伺服器。把全部 `happycamp_guild[0]`（`bot_event.py:159,296,652,654,706`、`command.py:127,148,172,670,731`、`owner.py:425`）換成 `main_guild_id()`：事件監聽器取到 `None` 就整段 return；指令取到 `None` 就回「未設定主伺服器」，包含 `owner.py:425` 的 `/findmember`（它註冊在 debug 伺服器，主伺服器為空時仍叫得到）。A-03、A-04 之後再把 `bot_event.py:296`、`command.py:127,148,172` 換成讀設定列。
  - 掃描測試：掃 `starDiscord/` 與 `starServer/` 的原始碼，出現 `happycamp_guild[0]` 就失敗（repo 沒有現成 lint 規則時的守門做法，實作者若能用 ruff 規則取代就取代）。
- 前端：無。
- 測試設定與 E2E 能力：
  - 子 process 的必填值在 `tests/runtime/harness.py` 的 `_SETTINGS`，加 `OWNER_IDS`；E2E 在 `e2e/runner.py` 加 `OWNER_IDS`（兩個測試擁有者）。`tests/helpers/settings.py` 是設定寫入服務的測試 helper，不是環境設定，不用改。
  - 刪掉 `e2e/fake_discord.py:185` 的 `bot.owner_id = BOT_OWNER`：`is_owner` 先看 `owner_id`（`discord/bot.py:1604`），留著它會讓測試在 `OWNER_IDS` 完全沒接上時仍然綠燈。
  - 擁有者要能在伺服器發訊息與執行指令：`BOT_OWNER` 現在不在任何假伺服器內，`_author` 找不到成員會 `StopIteration`（`fake_discord.py:623`）。`e2e/fakes.py` 的 `default_guilds()` 把兩個測試擁有者加為主伺服器成員，常數 `OWNER_MEMBER_1`、`OWNER_MEMBER_2`；加入成員會影響現有依人數或名單斷言的情境，開工時先跑一次全部 E2E 當回歸。其他卡需要的成員與身分組在 E-01。
  - `e2e/runner.py` 固定 `DEBUG_GUILDS=[]`：E2E 的 bot 代號是 `4`，`DEBUG_GUILDS` 有值時 py-cord 會把全域指令改註冊到 debug 伺服器（`discord/bot.py:145-146`，`bot.py:65-66` 對代號不是 `1` 的 bot 設定 `debug_guilds`），`registered_commands(None)` 的結果會隨本機設定改變。需要 `DEBUG_GUILDS` 的情境（`/findmember` 註冊在 debug 伺服器）用 `@scenario(kind, env={...})` 自己指定。
  - `FakeDiscord` 加 `member_join(guild_id, user_id)` 與 `audit_log_entry(guild_id, action, ...)`，分別派送成員加入與審核紀錄事件；成員加入監聽器在 `debug_mode` 為真時直接 return（`bot_event.py:499,571,607` 附近），這些情境要把 `DEBUG_MODE` 關掉。
  - `e2e/runner.py` 支援以空的 `HAPPYCAMP_GUILD` 與 `DEBUG_MODE=false` 啟動 bot：設定在 import 時讀取（`get_settings()` 快取、`instance.py` 的模組變數），同 process 無法在情境之間切換，所以這類情境以獨立的子 process 啟動一組 bot（`e2e/services.py` 現有結構待確認，實作者決定細節，但對情境檔只暴露 `@scenario(kind, env={...})` 這一種宣告方式）。

**依賴**：無。

**風險 / 實作注意**
- 禁言測試所在的 `tests/ai_chat/test_pipeline_regressions.py` 需要 gitignore 的 `starlib/ai_chat/persona.md`，沒有時整檔 10 條失敗，與這張卡無關；從 `persona.example.md` 複製後 11 條全過。
- 主伺服器取不到時，`Cog_Extension.respond_main_guild` 統一回覆「未設定主伺服器」（沒設定）或「找不到主伺服器」（bot 不在其中）。
- 正式機環境檔漏設 `OWNER_IDS` 會讓 bot 起不來，這是設計。部署步驟見「部署與回退」。
- 彩蛋文案內的 help 連結（`bot_event.py:373`）也要換成純文字，與 A-05 的改動同一處，由 A-05 做；這張卡只加設定欄位。
- `mention_owner` 改成多人後，`help.py:215` 的 Twitch 說明文字與 DM、回報流程要各實測一次。

### B-02 部署與測試只認 migration：程式啟動只檢查版本，測試保證 model 與 migration 一致

**使用者價值**：正式機每次部署知道資料庫是否在最新版本；沒寫 migration 就改 model 的 PR 會在測試紅燈。

**範圍**
- 包含：以環境決定「建表或檢查版本」、啟動時版本檢查、一致性測試、部署手冊與測試手冊更新、既有任務卡內「手動 ALTER」的說明改成指向 migration。
- 不包含：把 5 張純 SQLAlchemy 的表併入 `SQLModel`；把歷史 ALTER 補成 migration。

**驗收條件**
- [x] 【整合】`APP_ENV=production` 時 `create_sqldb` 不執行 `create_all`、啟動檢查版本；其他值（包含 `development`、`Entry.TEST` 的 `acceptance-none`）時執行 `create_all`、不檢查版本。`Entry.DISCORD`、`TWITCH`、`SCRIPT` 都依這一個判斷，沒有第二條規則。
- [x] 【整合】`APP_ENV=production`，資料庫版本是已知但落後 head 的 revision 時，`runtime.init` 以 `StartupError` 結束，訊息說明要先跑 `upgrade`，不嘗試自行升版；Twitch 與 Discord 兩個進入點行為相同。
- [x] 【整合】`APP_ENV=production`，資料庫版本等於 head：通過；資料庫版本是程式不認得的 revision（較新的程式升過版後回退）：記 warning 後放行，不拋例外；資料庫沒有版本表時分兩種 `StartupError`：沒有任何本專案資料表（空資料庫）的訊息指向 `upgrade`；已有資料表的（既有的正式機）指向 `stamp-baseline`。
- [x] 【整合】一致性測試：一庫跑 `upgrade` 到 head，另一庫跑兩個 `create_all`，用 `schema_signature`（B-01）比對，零差異。改 model 但沒寫 migration、只改 CHECK 約束、只改 `server_default`，三種情況都讓它變紅。
- [x] 【整合】`stamp-baseline` 加 `upgrade` 後的有資料資料庫以 `APP_ENV=production` 啟動，版本檢查通過，既有資料不變。
- [ ] 【人工】手冊寫明升版在重啟之前完成，兩個 systemd unit 重啟時不升版，沒有競爭。

**實作設計**
- 後端：`runtime._connect_database`（`runtime.py:309`）連上後依一個判斷 `production = get_settings().APP_ENV == "production"`（`run_main.sh`、`run_twitch.sh` 設定的值）：是則檢查版本；`create_sqldb`（`client.py:3681`）同一個判斷決定是否 `create_all`。版本比對用 B-01 的 `known_revisions()` 與 `head_revision()`。`tests/runtime/harness.py:119-123` 與 `tests/helpers/seed.py:77` 保持現狀（非 production 一直走 `create_all`）。
- 非正式環境不跑 migration：開發資料庫由 `create_all` 建，之後 migration 不能直接套上去（表已存在）；要驗證 migration，用暫時資料庫或重建開發庫。文件寫明。A-02 的腳本在非 production 不檢查版本，表由 `create_all` 建。
- 文件：更新 `docs/testing-strategy.md`、`docs/deploy-twitch-split.md`，並在 8 份既有任務卡記載「手動 ALTER」的地方加一行「改由 migration 管理，見 `public-ready-config.md` B-01」，不改其歷史內容。
- 前端：無。

**依賴**：B-01。

**進度**：實作完成（2026-12-18）
- commit：`e4e34c0c`（啟動版本檢查與 create_sqldb 分流）、`6ae9072f`（手冊）、`17b620a8`（任務卡加註）
- 未驗：手冊寫明升版在重啟之前（人工）；完整 CI 待合併回 main 前

**風險 / 實作注意**
- 「手動 ALTER」加註的任務卡實為 9 份（卡上寫 8 份，多了 `website-login-personal-area.md`），全部加註。
- 版本檢查寫錯會讓正式機啟動失敗；兩個 service 啟動順序見 `docs/deploy-twitch-split.md`。
- 與 test-slimming 整理過的測試基建檔重疊，開工前確認該分支是否仍有未合併提交。
- 全新環境（production）不再靠啟動建表，要靠 `upgrade` 從空庫建；B-01 的比對測試保證它能建出完整 schema。空資料庫不可 `stamp-baseline`（B-01 拒絕執行），錯誤訊息要把它導向 `upgrade`。

### E-01 [共用] E2E 能支援指令註冊紀錄、使用者右鍵指令、私訊指令、語音狀態、成員更新與固定資料

**進度**：實作完成（2026-12-18）
- commit：`badb346e`、`7f343b13`。
- 驗證：E-01 八條情境通過，無瀏覽器 E2E 通過 38 條，略過 3 條。
- 續做：有隔離 Redis 後，設定 `E2E_REDIS_URL` 並重跑無瀏覽器 E2E。
- 未驗：`eventsub_stream_online`、`eventsub_invalid_signature`、`eventsub_raid_chat` 需要隔離 Redis。

**使用者價值**：A-03、A-04、A-07 的驗收主要是 E2E，都要用到假 Discord 目前沒有的能力。集中在這一張卡，這幾張卡才不會同時改 `fake_discord.py`、`fakes.py` 而互相衝突。

**範圍**
- 包含：下面「介面」的能力與固定資料、它們各自的最小自測（放在新檔 `e2e/scenarios/fake_discord.py`）、情境檔自動載入（`e2e/scenarios/__init__.py` 的 `load_all()`）。
- 不包含：A-01 已加的成員加入、審核紀錄、擁有者成員、空 `HAPPYCAMP_GUILD`；A-02 的設定列寫入輔助（`e2e/guild_features.py`，A-02 才有資料表）；任何功能行為。

**驗收條件**
- [x] 【E2E】新增的情境檔不必在任何地方登記就會被執行：`e2e/scenarios/__init__.py` 的 `load_all()` 自動載入該目錄下所有模組（現況逐一列出模組名稱，新檔沒列就不會跑，E2E 仍是綠燈）。
- [x] 【E2E】`sync_commands()` 之後，`registered_commands(None)` 與 `registered_commands(guild_id)` 分別列出全域與該伺服器註冊的指令名稱；測試用一個已知的 `guild_ids` 指令與一個全域指令驗證。因為 `e2e/runner.py` 固定 `DEBUG_GUILDS=[]`（A-01），結果不受本機設定影響。
- [x] 【E2E】`invoke_user_command` 送出的互動是使用者右鍵指令（type 2），bot 回覆被記下來，可由 `Reply` 讀取。
- [x] 【E2E】`MemberSpec.voice_channel_id` 設值的成員，在 bot 內的 `member.voice.channel` 是該頻道；bot 對該成員 `move_to` 時，`FakeDiscord.requests` 內有一筆移動紀錄。
- [x] 【E2E】`update_member` 改暱稱後，bot 的 `on_member_update` 收到 `before.nick` 與 `after.nick` 不同的事件。
- [x] 【E2E】`update_member(roles=…)` 之後，該成員下一則訊息事件帶的身分組仍是更新後的內容，`FakeDiscord.restart()` 之後也一樣（結果保留在假資料，不只是送出一次事件）。
- [x] 【E2E】`invoke_command` 以私訊形式叫用（沒有 `guild_id`、沒有 `member`），bot 的處理函式拿到 `ctx.guild_id is None`。
- [ ] 【E2E】固定資料齊備：下面「介面」列出的成員、身分組、頻道與語音狀態常數可直接使用；加入後原有的全部 E2E 情境仍通過（回歸檢查，因為新成員會影響依人數或名單的斷言）。

**實作設計**
- 介面（`e2e/fake_discord.py`、`e2e/fakes.py`）：
  - `FakeDiscord.sync_commands() -> None`：在 bot 的事件迴圈上呼叫 `bot.sync_commands()`；`auto_sync_commands` 維持關閉（`fake_discord.py:184`），不自動同步。假 REST 新增 `PUT` 與 `GET` 的 `/applications/{id}/commands` 與 `/applications/{id}/guilds/{gid}/commands`，回傳加上假 ID 的指令列表。
  - `FakeDiscord.registered_commands(guild_id: int | None) -> frozenset[str]`：`None` 是全域，其他是該伺服器；回傳最近一次同步的結果。
  - `FakeDiscord.invoke_user_command(name: str, *, guild_id: int, channel_id: int, invoker_id: int, target_id: int) -> Reply`：類似既有的 `_command`（固定送 `type: 1`），這個送 `type: 2` 與 `target_id`。
  - `MemberSpec.voice_channel_id: int | None = None`：建立伺服器時寫進 `voice_states`（現況固定空）；成員移動的假 REST 呼叫使用既有的 `RestCall` 記錄（`FakeDiscord.requests`）。
  - `FakeDiscord.update_member(guild_id: int, user_id: int, *, nick: str | None = ..., roles: list[int] | None = None) -> None`：派送 `GUILD_MEMBER_UPDATE`，等監聽器跑完才返回，做法同 `track_message`。結果要寫回假資料：後續訊息事件帶的成員身分組來自 `_member_payload`，不是 bot 的快取，只送事件而不更新假資料，下一則訊息會把身分組蓋回去；`restart()` 之後也要保留。
  - 私訊指令：把既有叫用指令的方法（`_command`）公開成 `FakeDiscord.invoke_command(..., guild_id: int | None)`，`guild_id=None` 時送出沒有 `guild_id` 與 `member` 的互動（現況 `_interaction` 固定帶 `guild_id` 與 `member`，`fake_discord.py:662`）。A-07 的私訊情境用它。
  - 固定資料（`e2e/fakes.py` 的 `default_guilds()`，常數名稱由實作者定，下面是需要的內容；擁有者成員由 A-01 提供）：
    - 一位非 bot 成員同時在兩個伺服器（A-03 驗違規計數合計與兩個伺服器各用各的設定）。
    - 主伺服器內的身分組：關鍵字防制的豁免與嚴格身分組、暱稱身分組、分隔線身分組、懲戒身分組（A-03、A-04）。
    - 主伺服器內的頻道：多個文字頻道（含紀錄頻道）與兩個語音頻道，以及一位在語音中的成員（A-04）。
- 情境檔：這張卡新增 `e2e/scenarios/fake_discord.py` 放上述能力的自測；A-03、A-04、A-05、A-07 各開自己的新情境檔，因為有自動載入，不必再改共用檔。
- 前端：無。

**依賴**：A-01（兩張卡都改 `fake_discord.py` 與 `runner.py`，排在 A-01 之後以避免衝突）。

**風險 / 實作注意**
- `sync_commands()` 對 py-cord 內部的呼叫順序要實測；若 `GET` 之外還有其他必要路徑，假 REST 對未支援的路徑回 404（`fake_discord.py` 現況），照需要補。
- 依 `docs/testing-strategy.md` 的規則，E2E 假服務只連 127.0.0.1，這張卡不能破壞這個保證。
- 成員移動紀錄沿用 `FakeDiscord.requests`，既有情境與 E-01 鎖定驗收皆從此讀取 `RestCall`。
- A-03 可用跨伺服器成員 `FRIEND`、`ROLE_KEYWORD_EXEMPT`、`ROLE_KEYWORD_STRICT`、`ROLE_NICKNAME` 與主伺服器管理紀錄頻道 `OTHER_CHANNEL_MOD_LOG`。
- A-04 可用 `ROLE_DIVIDER`、`ROLE_JAIL`、`OTHER_CHANNEL_MOD_LOG`、`OTHER_VOICE_LOBBY` 與 `OTHER_VOICE_JAIL`；`FRIEND` 初始位於 `OTHER_VOICE_LOBBY`。

### A-02 [共用] 伺服器功能設定表、載入模組與寫入腳本

**使用者價值**：A-03～A-07 依賴它提供「某伺服器有沒有開這個功能、設了哪些 ID」；維護者能用腳本把設定寫進資料庫，且寫錯缺 ID 的設定寫不進去。

**範圍**
- 包含：8 張設定表與它們作為 baseline 之後第一個 migration；載入模組 `starlib/guild_features.py`；`jail_guilds` 就地填入清單；寫入腳本與假值範例；E2E 的設定列輔助；啟動時的功能啟用清單 log。
- 不包含：各功能的行為改寫（A-03～A-05、A-07）；後台編輯畫面（已定案不做）；執行期熱重載，改設定後要重啟。

**驗收條件**
- [x] 【整合】`upgrade` 後建出下面 8 張表；對既有各表建立前後的資料做雜湊比對，內容完全相同（migration 不動既有資料）。
- [x] 【整合】每個功能表缺任一必要欄位的 insert 都被資料庫拒絕（`NOT NULL`、`CHECK`），包含：規則、警告文字、禁言原因、VPN 內容為空字串，生日月日時分超出範圍，`keyword_guard_role.mode` 不是 `exempt` 或 `strict`，`keyword_guard_role` 沒有對應的 `keyword_guard` 列。
- [x] 【整合】`guild_features.load(db)` 讀回後，各查詢函式對有設定的伺服器回傳完整物件，對沒有設定的伺服器回傳 `None`（或空 tuple）；關鍵字防制規則以 `re.IGNORECASE` 預先編譯，暱稱規則不加旗標。
- [x] 【整合】某列規則不是合法的正規表示式時，`load` 拋出的 `StartupError` 指出是哪個伺服器的哪張表，bot 不啟動；不靜默略過。
- [x] 【整合】`load` 可重複呼叫：改設定列後再 `load`，查詢結果與 `instance.jail_guilds` 隨之更新，而且 `jail_guilds` 仍是同一個 list 物件。
- [x] 【整合】`runtime.init` 對 `Entry.DISCORD` 與 `Entry.TEST` 載入，對 `Entry.TWITCH` 不載入。
- [x] 【整合】子 process 啟動，沒有設定列與有設定列兩種情況，啟動 log 的功能清單各自正確（含環境變數的人數紀錄、悄悄話、彩蛋），log 內沒有任何 ID。
- [x] 【整合】寫入腳本對同一份設定跑兩次，資料庫內容相同（可重跑）；檔案缺必要欄位、檔案在 repo 內、`APP_ENV=production` 且資料庫版本不等於 head（落後、程式不認得的較新 revision、沒有版本表都算），三種情況都在寫入前中止，資料庫沒有任何寫入。
- [x] 【整合】腳本 `--dry-run` 印出各表會寫入的列數後結束，資料庫沒有任何寫入；不帶 `--dry-run` 時，輸入錯的庫名不寫入，輸入正確庫名才寫入。
- [x] 【整合】只寫部分功能的檔案不會動到其他功能的既有列。
- [x] 【整合】`scripts/guild_features.example.toml` 能被腳本的解析函式讀進來。

**實作設計**
- 資料：以下 8 張表都是 `GuildsSchema`（schema `guilds`）的 SQLModel，沿用 `GuildSetting` 的 `BigInteger` 與 `guild_id` 主鍵寫法（`models.py:1054-1074`）。「一個功能一組表，列存在才代表啟用」，欄位全為 `NOT NULL` 且沒有預設值，所以「開了功能卻缺 ID 或缺文字」寫不進資料庫。

  | 表 | 欄位 | 約束 |
  |---|---|---|
  | `keyword_guard` | `guild_id` 主鍵、`pattern` text、`strict_pattern` text、`warning_text` text、`timeout_reason` text | 四個文字欄位都 `<> ''` |
  | `keyword_guard_role` | `guild_id`、`role_id`、`mode` text | 主鍵 `(guild_id, role_id)`；`guild_id` 外鍵到 `keyword_guard` `ON DELETE CASCADE`；`mode IN ('exempt','strict')` |
  | `nickname_role` | `guild_id` 主鍵、`role_id`、`pattern` text | `pattern <> ''` |
  | `role_divider` | `guild_id` 主鍵、`role_id` | — |
  | `jail_config` | `guild_id` 主鍵、`role_id`、`log_channel_id`、`jail_channel_id` | — |
  | `role_count_default_user` | `guild_id`、`user_id` | 主鍵 `(guild_id, user_id)` |
  | `birthday_message` | `guild_id` 主鍵、`channel_id`、`month` smallint、`day` smallint、`hour` smallint、`minute` smallint、`message` text | `month` 1～12、`day` 1～31、`hour` 0～23、`minute` 0～59、`message <> ''` |
  | `info_vpn` | `guild_id` 主鍵、`content` text | `content <> ''` |

  - 時間欄位用 smallint 而不用 timestamp：生日是每年重複的月日，沒有年份。
  - 這是 baseline 之後的第一個 migration：由 `scripts/db_migrate.py revision` 產生、人工審過（只能有 `CREATE TABLE`，包含每張表的 CHECK 與外鍵）。B-02 讓 production 不再靠 `create_all` 建表，所以這個 migration 不會與啟動建表撞名。
  - 不放進既有的 `GuildSetting`：那張表的欄位為可空，「開了缺 ID」會寫得出來；`GuildSetting` 與 `GuildInternalConfig` 的既有欄位不動。
- 後端：
  - `starlib/guild_features.py`：凍結 dataclass `KeywordGuard`、`NicknameRole`、`JailConfig`、`Birthday` 等，加上 `load(db)` 與查詢函式 `keyword_guard(guild_id)`、`nickname_role(guild_id)`、`role_divider(guild_id)`、`jail(guild_id)`、`role_count_default(guild_id)`、`birthdays()`、`info_vpn(guild_id)`、`describe()`。模組內以一份不可變快照存放，整份替換，沿用 `starlib/ai_chat/access.py:25-34` 的做法；查詢不連資料庫，因為關鍵字防制每則訊息都會呼叫。
  - 載入時機：`starlib/runtime.py:223` 附近對 `Entry.DISCORD` 與 `Entry.TEST` 呼叫 `guild_features.load(db)`，`Entry.TWITCH` 不載入。pytest 與 E2E 都以 `Entry.TEST` 初始化（`tests/helpers/temp_db.py:70`），只載入 `DISCORD` 的話測試永遠讀到空設定。
  - `starlib/instance.py` 新增 `jail_guilds: list[int] = []`，由 `guild_features.load` 就地填入（做法同 `instance.py:74-76`）；放在 `load` 而不是 `load_database_lists`，後者對所有進入點執行（`runtime.py:223`），而且兩份資料只應有一個來源。
  - `describe()` 回傳啟動時寫進 log 的功能清單：各功能啟用的伺服器數，以及環境變數功能（人數紀錄、悄悄話轉發、彩蛋）是否啟用；不寫 ID。
  - 指令註冊時機（懲戒集中營等在 import 時註冊的指令）：
    - 設定在資料庫，所以指令的 `guild_ids` 持有 `jail_guilds` 這個空 list，在 `runtime.init()` 就地填入。`runtime.init()` 先於 cog 載入與 gateway 連線（`main.py:70` 之後才建 bot），py-cord 在 on_connect 同步指令時讀到的是填好的內容。
    - 空 list 不會變成全域註冊：py-cord 2.8.1 只把 `guild_ids is None` 的指令視為全域（`discord/bot.py:495`、`:766`），空 list 在 `bot.py:513`、`:777-784` 的伺服器註冊迴圈裡沒有任何伺服器，所以不會註冊到任何地方。`SlashCommand`、`SlashCommandGroup`、`UserCommand` 都原樣保存傳入的 list（`discord/commands/core.py:219,1267`，裝飾器參數 `:2163`）；debug 伺服器的預設值只套用在 `None`（`bot.py:145-146`）。
    - 只讀 `guild_ids` 的值，不複製它：必須用同一個 list 物件（`guild_ids=jail_guilds`），不可以寫 `jail_guilds + debug_guilds` 這種在 import 時複製的寫法（`owner.py:147` 的 `happycamp_guild + debug_guilds` 是複製，只適用環境變數這種 import 前就已知的值）。
    - 設定列的增減要重啟才會改變註冊（這次沒有熱重載）。已註冊在 Discord 端的指令，在設定列被刪除後可能暫時殘留；殘留指令被叫用時的處理見 A-04。
  - 寫入腳本 `scripts/seed_guild_features.py`（沿用 `scripts/migrate_identity.py` 的 `--dry-run` 習慣與 `Entry.SCRIPT` 初始化）：
    - 用法：`python scripts/seed_guild_features.py --config <repo 外的 TOML 路徑> [--dry-run]`。TOML 每個伺服器一個 `[[guild]]`，功能區段名稱固定為 `keyword_guard`、`nickname_role`、`role_divider`、`jail_config`、`role_count_default`、`birthday_message`、`info_vpn`。
    - 從 repo 外的檔案讀值；路徑解析後落在 repo 工作目錄內就拒絕，避免真實值被 commit。
    - 以 pydantic 模型解析 TOML，缺欄位、型別錯、規則不是合法的正規表示式、生日日期不存在（如 2 月 31 日）都在寫入前中止。
    - 寫入前印出目標 `host:port/dbname` 與各表會寫入的列數（不印內容），要求輸入庫名才繼續；沒有 TTY 時拒絕，不提供略過確認的旗標。測試直接呼叫內部函式並傳入確認回呼。
    - 同一個交易內，對檔案內每個有出現的功能：先刪除該伺服器該功能的列再插入；檔案內沒出現的功能與其他伺服器完全不動。要移除某功能的設定列，用手動 SQL，腳本不提供刪除。
    - `APP_ENV=production` 時資料庫版本必須剛好等於 head，否則中止；比 B-02 的啟動檢查嚴格，因為較新的未知 revision 可能少了這個腳本要寫的表，啟動只記 warning 放行，但寫入不行；非 production 的表由 `create_all` 建好。
  - 假值範例 `scripts/guild_features.example.toml`：用 `e2e/runner.py:42` 風格的假 ID（`9100000000001001` 開頭的 16 位數）與假規則、假文字。
  - E2E 設定列輔助 `e2e/guild_features.py`：`set_features(db, guild_id, **rows)` 寫入設定列並呼叫 `guild_features.load(db)`；要改變指令註冊時，情境接著呼叫 `FakeDiscord.restart()` 與 `sync_commands()`（E-01）。`FakeDiscord.restart()` 只重建 bot、不重跑 `runtime.init()`（`runtime.init` 在同一 process 只能呼叫一次），所以載入要由這個輔助做。
- 前端：無。

**依賴**：B-02（要有 migration 唯一做法與版本檢查）、A-01（共用 `runtime.py` 的必填檢查與 `instance.py`，避免同時改）。

**進度**：實作完成（2026-12-18）
- commit：`e995ff86`（設定表、migration、載入模組、啟動 log）、`5be55d4b`（寫入腳本、範例、E2E 輔助、啟動 log 與查詢內容測試）
- 查詢回傳：`KeywordGuard` 帶豁免與嚴格身分組兩組 ID 集合，`role_divider` 回身分組 ID，`role_count_default` 回使用者 ID tuple，`info_vpn` 回內容字串，`Birthday` 帶頻道、月日時分與文案。
- B-01 的 stamp-baseline 驗收測試改成先 `upgrade` 到 baseline：它原本假設 head 就是 baseline，A-02 是 baseline 之後第一個 migration。
- 未驗：無，A-02 範圍內的條件都有自動化測試。

**風險 / 實作注意**
- 現有規則內含 `(\S*|\s*)*` 這種巢狀量詞，在很長的訊息上可能造成正規表示式回溯爆炸。這次不改規則，行為要與現況一致；A-03 用一則長訊息驗證沒有明顯卡頓。規則本身的風險列為後續事項，不在這批卡片。
- 設定表建好但腳本還沒跑時，所有社群功能靜默關閉；啟動 log 的功能清單與部署步驟的驗證就是為了抓這個。
- 腳本寫入的是正式機資料庫，必須由人在正式機執行；調查階段與測試都只對暫時資料庫寫入。
- `info_vpn` 的內容是私人網路資訊：腳本不印內容，啟動 log 的 `describe()` 不印內容，測試與假值範例使用假文字。

### A-03 任何有設定的伺服器能用關鍵字防制與暱稱身分組

**使用者價值**：伺服器管理員（現階段是維護者）在資料庫設定後，該伺服器的成員說了禁語會被禁言並看到該伺服器自己設定的警告，暱稱符合規則會自動得到身分組；沒設定的伺服器完全不受影響。

**範圍**
- 包含：`_meatball_guard`（`bot_event.py:295-340`，函式與功能名改成 `keyword_guard`）與暱稱身分組（`bot_event.py:674-686`）改讀 `guild_features`；`bot_event.py:296`、`:676` 的主伺服器判斷移除；警告文字與禁言原因改讀設定列；`tests/ai_chat/test_pipeline_regressions.py:243` 的啟用方式（A-01 已先改成替換 `main_guild_id`，這張卡再改成寫入設定列）。
- 不包含：禁言秒數（60 秒，維持常數）；資料庫既有欄位名（`user_discord.meatball_times`，`models.py:176`）與 `system_user.py:93-94` 的顯示文字、`database/command_option.json`、`README.md` 的既有說明，改名只限功能名與函式名；`HAPPYCAMP_GUILD` 專屬的其他事件（成員加入、審核紀錄，A-01 已處理空值）。
- 違規計數維持寫在使用者身上、不分伺服器：多個伺服器啟用後，同一人的次數是各伺服器合計。

**驗收條件**
- [ ] 【E2E】有 `keyword_guard` 列的伺服器，一般成員發出符合 `pattern` 的訊息：該成員被禁言 60 秒（原因是設定列的 `timeout_reason`）、頻道收到「提及該成員加上設定列的 `warning_text`」的警告、資料庫的違規計數加一。
- [ ] 【E2E】`exempt` 身分組成員發同一則訊息：沒有禁言、沒有計數變化。
- [ ] 【E2E】`strict` 身分組成員發只符合 `strict_pattern` 的訊息：被處罰；一般成員發同一則訊息：不被處罰。
- [ ] 【E2E】擁有者與 bot 發同一則訊息：不被處罰。
- [ ] 【E2E】沒有 `keyword_guard` 列的伺服器內任何訊息：不處罰、沒有資料庫寫入。
- [ ] 【E2E】兩個伺服器各有不同設定（不同規則、不同警告文字）時，各自套用自己的設定，不互相影響；同一成員在兩個伺服器各觸發一次，違規計數合計為二。
- [ ] 【E2E】有 `nickname_role` 列的伺服器，成員暱稱改成符合規則：得到該身分組；改回不符合：身分組被移除；沒有設定列的伺服器暱稱符合規則：沒有任何身分組變化。
- [ ] 【整合】`tests/ai_chat/test_pipeline_regressions.py` 內「禁言不等 AI 回覆」的斷言保留，啟用方式改成寫入設定列並 `load`，不再替換 `main_guild_id`。
- [ ] 【單元】優先順序：同時有豁免與嚴格身分組時，豁免優先；關鍵字防制規則不分大小寫；暱稱規則沿用現況的區分大小寫與 `search`（`bot_event.py:677-680` 不帶 `IGNORECASE`）。

**實作設計**
- 後端：`bot_event.py` 的兩個監聽器開頭改成 `guild_features.keyword_guard(message.guild.id)`、`guild_features.nickname_role(after.guild.id)`，`None` 就 return；規則使用 `load` 時預先編譯的物件，不在每則訊息重編；`message.author.get_role(...)` 的判斷改成與設定列內的身分組集合比對。現況邏輯（`bot_event.py:298-314`）：擁有者豁免；豁免身分組→不處罰；嚴格身分組→用較寬的規則；其他→用基本規則；成立就禁言並記數。警告訊息由「成員提及」加上設定列的 `warning_text` 組成，禁言原因與警告卡片的原因都用 `timeout_reason`（現況兩處是同一句，`bot_event.py:317,323`）。
- 順手修：`bot_event.py:331` 附近的 `log.exception()` 沒有訊息參數，實際發生例外時本身會再拋 `TypeError`，改成帶訊息。
- 情境檔：新增 `e2e/scenarios/keyword_guard.py`（不改共用 E2E 檔）；用 E-01 的 `update_member` 與 A-02 的 `set_features`。
- 前端：無。

**依賴**：A-02、E-01。

**進度**：實作完成（2026-12-18）
- 關鍵字防制改為 `bot_event.py` 的 `_keyword_guard`，判斷收進 `KeywordGuard.violated_by(content, has_role)`：豁免身分組優先，其次嚴格身分組用較寬規則，其餘用基本規則；禁言原因（同時作為 Discord audit-log reason 與警告卡片原因）與警告文字都讀設定列，禁言秒數維持 60 秒常數。
- 暱稱身分組改讀 `guild_features.nickname_role`，沒有設定列就返回；移除兩處主伺服器判斷，例外的 `log.exception` 補上訊息。
- 驗收：A-03 的 E2E、單元與 AI 整合測試通過；audit-log reason 由 AI 整合測試驗 `timeout_for` 的 `reason` 參數。
- 未驗：無。

**風險 / 實作注意**
- 關鍵字防制是對成員處罰，漏掉豁免或誤判會直接影響人，所以驗收條件用 E2E 與單元兩層。
- 規則的回溯風險見 A-02 風險欄；用一則長訊息驗證沒有明顯卡頓（不是效能基準，只防明顯回歸）。
- 函式改名時，同步改呼叫處（`bot_event.py:277`）。

### A-04 任何有設定的伺服器能用分隔線、`/role count default` 名單與懲戒集中營

**使用者價值**：這三項在資料庫設定後可用；沒有設定的伺服器沒有懲戒集中營指令，也不會被加分隔線。

**範圍**
- 包含：`/role add`、`/role save`、`/role rsmove`（`command.py:127-185`）的分隔線身分組；`/role count default`（`command.py:79-84`）的名單；懲戒集中營（`command.py:358-380`）。A-01 先換成 `main_guild_id()` 的 `command.py:127,148,172`，這張卡改成讀設定列。
- 不包含：`/role` 群組、`/registration`、`/party` 的註冊範圍（仍是 `happycamp_guild`，不變）；戶籍相關指令的主伺服器空值處理（A-01 已做）。

**驗收條件**
- [x] 【E2E】沒有 `jail_config` 列時，`sync_commands()` 之後 `registered_commands` 在全域與任何伺服器都沒有懲戒集中營；用 `set_features` 加一列、重啟並再同步後，它只註冊在那個伺服器。
- [x] 【E2E】有 `jail_config` 列的伺服器，對成員執行：成員得到設定的身分組、設定的紀錄頻道收到警告、成員被移到設定的頻道、結束時身分組被移除；成員不在語音時不報錯。
- [x] 【整合】沒有設定列的伺服器的互動（模擬 Discord 端指令殘留）直接進處理函式：沒有加身分組、沒有發訊息、沒有移動成員。以直接呼叫處理函式驗證；經 py-cord 派送時，找不到相符指令會送出 `unknown_application_command` 就返回（`discord/bot.py:862-886`），處理函式根本不會被呼叫，所以這個保護只在函式內部檢查被呼叫時才有意義，不另外監聽那個事件、也沒有「未啟用」的回覆。
- [x] 【E2E】`HAPPYCAMP_GUILD` 為空時，`/role` 群組不註冊（全域與任何伺服器都沒有）。
- [x] 【E2E】`/role add` 在有 `role_divider` 列的伺服器：被加身分組的成員同時得到分隔線身分組；沒有設定列：不加分隔線，也不報錯。
- [x] 【E2E】`/role save` 與 `/role rsmove` 在主伺服器沒有 `role_divider` 列時回「找不到分隔線身分組」，不儲存也不刪除任何身分組；非擁有者被拒。
- [x] 【整合】`/role count default`：有名單列時回傳名單內使用者的計數；沒有名單列時只查自己，不報錯。
- [ ] 【人工】維護者在正式機寫入設定後，三項指令與現況行為一致。

**實作設計**
- 後端：
  - 懲戒集中營：`@commands.user_command(name="懲戒集中營", guild_ids=jail_guilds)`（同一個 list 物件，見 A-02 指令註冊時機）；處理函式先 `cfg = guild_features.jail(ctx.guild.id)`，`None` 就直接返回、不做任何事；其餘用 `cfg` 的身分組與兩個頻道取代 `command.py:363,370,372` 的常數。持續 20 秒、每 0.5 秒檢查一次維持常數。
  - 分隔線：`command.py:127-128` 改成 `guild_features.role_divider(ctx.guild.id)`；`:149-185` 兩個指令取主伺服器（`main_guild_id()`）的列，取不到就回現有的錯誤訊息。
  - 名單：`command.py:79-84` 改讀 `guild_features.role_count_default(ctx.guild.id)`；空時退回 `[ctx.author.id]`。
- 情境檔：新增 `e2e/scenarios/role_tools.py`；用 E-01 的 `sync_commands`、`registered_commands`、`invoke_user_command`、`MemberSpec.voice_channel_id` 與 A-02 的 `set_features`。改壞 `jail_guilds` 的就地填入（改成複製）時，第一條 E2E 必須變紅。
- 前端：無。

**依賴**：A-02、E-01。

**進度**：實作完成，人工驗收待維護者（2026-12-18）
- 改動集中在 `starDiscord/cmds/command.py`；設定一律讀 `guild_features`，沒有新增寫死的 ID。驗收測試在 `e2e/scenarios/role_tools_a04.py` 與 `tests/guild_features/test_role_tools_a04.py`。
- 懲戒集中營註冊用 `instance.jail_guilds`，與 A-02 的 `load` 就地填入的是同一個 list；處理函式第一步取 `guild_features.jail`，沒有設定列就返回。
- 分隔線：`/role add` 讀發生指令的伺服器的分隔線；`/role save`、`/role rsmove` 讀主伺服器的列，設定列不存在或身分組已不在伺服器內，都回「錯誤：找不到分隔線身分組」，兩個指令共用同一段文案與判斷。
- `/role count default` 讀該伺服器的名單，空時退回呼叫者本人。
- 未驗：【人工】正式機寫入設定後的現況比對。

**風險 / 實作注意**
- 懲戒集中營會移動語音成員，錯誤設定會影響人，所以指令註冊與處理函式的內部檢查各有測試。
- 沒有熱重載：改設定列要重啟。正式機預設開啟自動同步，Discord 端殘留的指令在下次同步時會被清掉。
- `role` 群組空值時不註冊，是依 py-cord 2.8.1 原始碼的結論；測試是它的實測依據，升級 py-cord 時這條測試會抓到行為改變。

### A-05 生日訊息、人數紀錄、悄悄話轉發與彩蛋沒設定就關閉

**使用者價值**：公開部署者的 bot 不會在不認識的頻道發訊息或轉發悄悄話；維護者設定後與現況一致。

**範圍**
- 包含：`task.py:370-393` 的排程條件改成各自獨立的判斷；生日訊息每個設定列排一個任務；悄悄話轉發（`twitch_notify.py:91-94,159`）；彩蛋（`bot_event.py:366-377`）。
- 不包含：刪除死碼（A-06）；啟動 log 的功能清單（A-02 的 `describe()` 已涵蓋這幾項）。

**驗收條件**
- [ ] 【E2E】`FakeDiscord.restart(register_jobs=True)` 重新啟動並註冊排程：沒有 `birthday_message` 列時排程中沒有生日任務；有兩列時有兩個任務，各用自己的頻道、月日時分。
- [ ] 【整合】觸發某列的生日任務：訊息發到那一列的頻道，內容是那一列的文案；頻道不存在時記 warning，不拋例外中斷排程。
- [ ] 【E2E】`USER_COUNT_RECORDING=false`（預設）時沒有每日人數紀錄任務；設 `true` 時有；與 bot 帳號 ID 無關。
- [ ] 【E2E】沒設 `TWITCH_WHISPER_CHANNEL_ID` 時收到 Twitch 悄悄話事件：不發任何 Discord 訊息；設了：發到該頻道。
- [ ] 【E2E】沒設彩蛋兩個鍵時，頻道內 `!azusa` 沒有回應；設了：回應使用設定的 bot 帳號並使用設定的頁尾，內容不含寫死的指令連結；設定的帳號不在 bot 快取內時記 warning，不拋例外。
- [ ] 【人工】維護者在正式機設定後，生日、人數紀錄、悄悄話與彩蛋與現況一致。

**實作設計**
- 後端：
  - `task.py:370` 的 `bot.user.id == <特定帳號>` 整段拿掉：人數紀錄（`:384-393`）改成 `if get_settings().USER_COUNT_RECORDING`；生日改成對 `guild_features.birthdays()` 的每一列 `add_job(self.birthday_task, "cron", id=f"birthday_{guild_id}", args=[guild_id], month=…, day=…, hour=…, minute=…, misfire_grace_time=60)`。`birthday_task(guild_id)` 從設定列取頻道與文案；頻道不存在時 `log.warning` 後 return（取代現況的 `assert`）。
  - `twitch_notify.py:26` 的 `DEFAULT_TWITCH_CHANNEL` 移除；`_default_channel` 讀 `TWITCH_WHISPER_CHANNEL_ID`，`None` 就回 `None`，`on_whisper` 已有 `channel is None` 就 return。
  - `bot_event.py:366-377`：條件改成 `EASTER_EGG_BOT_ID` 有設，`self.bot.get_user` 用設定值，頁尾用 `EASTER_EGG_FOOTER`，說明文字內的指令連結改成純文字；`assert bot_user`（`:370`）改成 `log.warning` 後 return，比照生日任務。
- 情境檔：新增 `e2e/scenarios/scheduled_features.py`；悄悄話情境需要 Redis（`requires_redis=True`，見 `docs/testing-strategy.md`）。
- 前端：無。

**依賴**：A-02（生日設定列）、A-03（同改 `bot_event.py`）。

**進度**：實作完成（2026-12-18），一項驗收測試待修
- 程式：`task.py` 每個生日設定列排一個 `birthday_{guild_id}` 任務、人數紀錄只看 `USER_COUNT_RECORDING`；`birthday_task(guild_id)` 讀設定列，頻道或設定列不存在時 `log.warning` 後 return；`twitch_notify.py` 移除 `DEFAULT_TWITCH_CHANNEL`，悄悄話只發到 `TWITCH_WHISPER_CHANNEL_ID`；`bot_event.py` 彩蛋要兩個鍵都有才回應，帳號不在快取時記 warning，說明文字的指令連結改成純文字。
- 驗收：`a05/` 11 個情境中 10 個通過。`two_birthday_rows_register_two_jobs_with_own_schedule` 以排程器 `get_jobs()` 的順序（依下次執行時間）比對預期順序，結果隨日期變動，12 月到隔年 3 月初會失敗，需改成與順序無關的比對。
- 悄悄話整條接線（假 IRC、twitch_main、Redis、Discord）的情境 `e2e/scenarios/scheduled_features_whisper_redis.py`（`requires_redis`）已補上，沒有 `E2E_REDIS_URL` 時略過，尚未實際執行。
- 未驗：【人工】維護者在正式機設定後，生日、人數紀錄、悄悄話與彩蛋與現況一致。

**風險 / 實作注意**
- 現況的 bot 帳號條件也同時避免了「測試用 bot 共用資料庫時重複發生日訊息」。改成設定列之後，這個保護來自「本機開發資料庫與正式機是不同的 instance，沒有設定列」；若有人把測試 bot 指到正式資料庫，會發出重複的生日訊息。部署手冊註明。
- 生日任務在啟動時註冊，所以新增設定列要重啟才會排程。

### A-07 只有主伺服器能在 `/info vpn` 看到私人網路內容

**使用者價值**：`/info vpn` 目前把私人網路的房間名稱、密碼與網路識別碼寫在程式裡，公開 repo 之後任何人都看得到。搬到資料庫、只給有設定列的伺服器看之後，私人資訊不在 repo，也不會被私訊或其他伺服器取得。

**範圍**
- 包含：`help.py:13` 的 `vpn` 說明中含房間名稱、密碼、網路識別碼的內容（第 3 行起的整段）搬到 `guilds.info_vpn`；`/info vpn` 的取用邏輯；`help.py:14` 的 `vpn01` 純安裝教學不含私人資訊，留在程式裡。
- 不包含：資料表與載入（A-02）；更換密碼（維護者在 repo 外自行處理，見「部署與回退」）；`help.py:15` 的署名（A-01）。

**驗收條件**
- [ ] 【E2E】有 `info_vpn` 列的伺服器：`/info vpn` 回覆標題與設定列的內容。
- [ ] 【E2E】沒有 `info_vpn` 列的伺服器：`/info vpn` 回覆「沒有這項說明」，回覆內容不含設定列的任何內容。
- [ ] 【E2E】私訊：`/info vpn` 回覆「沒有這項說明」，不含任何內容。
- [ ] 【E2E】`/info vpn01`（安裝教學）在上述三種情境都照常回覆。
- [ ] 【單元】`info_data["vpn"]`（`help.py:13`）只剩標題與固定說明行，沒有任何房間名稱、密碼或網路識別碼；程式與測試的字串裡都沒有私人內容，測試用假文字。
- [ ] 【人工】維護者換好密碼並寫入新內容後，在主伺服器 `/info vpn` 顯示新內容。

**實作設計**
- 後端：`/info` 指令（`help.py:31` 附近 `info_data[arg].split("\n", 1)`）在選項是 `vpn` 時，標題與「Radmin VPN」說明行仍來自 `info_data`，其餘內容以 `guild_features.info_vpn(ctx.guild_id)` 接在後面；`ctx.guild_id` 為 `None`（私訊）或查無設定列時，改回「沒有這項說明」。只對 `vpn` 這一個選項特例處理，其他選項不變。
- 情境檔：新增 `e2e/scenarios/info_vpn.py`，用 A-02 的 `set_features` 與 E-01 提供的私訊指令能力（`invoke_command(guild_id=None)`）。
- 前端：無。

**依賴**：A-02、E-01（私訊指令能力）。

**進度**：實作完成（2026-12-18）
- commit：`3df5423a`（`help.py`：靜態說明只留標題與 Radmin VPN 行，`/info vpn` 改讀 `guild_features.info_vpn`，私訊與無設定列回「沒有這項說明」）
- 驗收：【E2E】`info_vpn_a07/` 4 個情境、【單元】`test_info_vpn_a07.py` 通過；`/info` 的其他選項與 `vpn01` 未動。
- 回覆與 log 都沒有帶出設定列內容：取用處只讀快照、不寫 log、不包 try，沒有把內容放進例外訊息的路徑；「沒有這項說明」用 ephemeral 回覆。
- repo 已無私人網路原文（房間名稱、密碼、識別碼，含 zerotier 識別碼與其後三行說明）；真實內容由維護者換密碼後，用 `scripts/seed_guild_features.py` 的 `[guild.info_vpn]` 寫入資料庫。
- 未驗：【人工】維護者換好密碼並寫入新內容後，在主伺服器 `/info vpn` 顯示新內容。

**風險 / 實作注意**
- git 歷史不重寫（已定案），所以舊內容仍在歷史裡；維護者必須在寫入前換掉密碼，換密碼後舊內容就失效。這張卡的程式內容、commit、log 與測試都不得出現房間名稱、密碼或識別碼。
- `/info` 的選項清單仍會列出 `vpn`，沒有設定列的伺服器選了會得到「沒有這項說明」，不隱藏選項。
- 與 A-01 同改 `help.py`（不同位置：A-01 改 `:15`，這張卡改 `:13` 與 `/info` 取用處）；兩張卡不並行以避免衝突時，由後完成的合併。

### A-06 repo 內不含真實 ID，死碼移除

**使用者價值**：repo 公開時，目前的檔案內容不含任何真實 Discord ID 與使用者名稱（`/info vpn` 的私人網路內容由 A-07 處理）。

**範圍**
- 包含：`.env.example:26-35` 的 10 個頻道與伺服器 ID、`docs/tickets/twitch-bot-process-split.md:10,240,277`、`tests/dashboard/test_channel_forward.py:158`、`scripts/scratch/sql_scratch.py:38` 的真實 ID 換成明顯的假值；`bot_event.py:60-70`（`check_event_stage`、`get_playing_ow2`）、`task.py:725-732`（`new_years_eve_task`）與註解中帶 ID 的區塊（`bot_event.py:382-392,550-565,693`、`debug.py:187,286-287`）刪除；`debug.py:148-159` 的測試指令與 `MySelectMenusView`（`debug.py:129`，只有 `debug.py:155` 使用）整段刪除；`command.py:48` 的 TRPG 選項名稱內的維護者名字；測試與測試 helper 內以維護者帳號名稱當假資料的檔案（用 `grep` 該帳號名稱取得清單，目前約 12 個檔案，例如 `tests/accounts/test_account_follow.py`、`tests/helpers/accounts.py`），改成中性的假名稱。
- 不包含：`LICENSE.md` 的著作權人名稱（授權聲明）；git 歷史（已定案不重寫）；`.env.development`（不在版控）；`domalyze.net` 預設網域；`help.py` 的私人網路內容（A-07）。

**驗收條件**
- [ ] 【整合】新增一個測試，掃描 `git ls-files` 內的檔案（排除 `uv.lock`），出現 17～20 位連續數字就失敗；允許清單只有兩個明確的數值（以數值比對，不綁定檔案，因為這份任務卡本身也會寫到其中一個）：bigint 上限（`9223372036854775807`，`scripts/migrate_identity.py:80` 用到）與 `starServer/dashboard/samples.py:24` 的示意成員 ID。其餘一律不允許。
- [ ] 【整合】測試與 E2E 裡的假 ID 統一為 16 位的 `91…` 系列假值（`e2e/runner.py:42` 已是這個格式）；`test_snowflake_ids_above_2_53_survive` 仍然使用大於 2^53（`9007199254740992`，16 位）的假值並通過。
- [ ] 【整合】全部測試與 E2E 通過。
- [ ] 【人工】維護者用自己持有的真實 ID 清單與自己的帳號名稱在整個 repo 搜尋（`LICENSE.md` 除外），零命中；名稱不能寫進測試，所以這條不寫自動測試。

**實作設計**
- 後端：直接替換與刪除；`command.py:48` 的選項名稱去掉維護者名字，改成中性的名稱（`劇情開始：米爾`），這是使用者看得到的字串變化，列在預設清單。
- 掃描測試：只掃 `git ls-files` 列出的檔案，避免掃到 `.venv` 與 `.env.development`。把 `tests/` 內約 30 個檔案的 17～20 位假 ID 改成 16 位假值：全部統一，允許清單才只需要兩個明確值；改時逐一確認該測試沒有依賴 ID 的位數或特定大小。
- 前端：無。

**依賴**：A-03、A-04、A-05（它們已改完同一批檔案，避免重複改）。

**進度**：實作完成（2026-12-18），一項驗收測試待修
- 程式：`bot_event.py`、`task.py`、`debug.py` 的死碼與帶 ID 的註解區塊已刪（含 `MySelectMenus` 系列與 `/test` 指令）；TRPG 選項改為「劇情開始：米爾」；`.env.example`、`twitch-bot-process-split.md`、`sql_scratch.py` 與 tests、E2E 的真實或長位數 ID 全換成 16 位 `91…` 假值；測試與 helper 內的維護者帳號名稱換成中性假名，repo 內除 `LICENSE.md` 外零命中。
- 驗收：`tests/repo_hygiene` 7 個中 6 個通過。`test_tracked_files_contain_no_17_to_20_digit_numbers_except_allowlist` 失敗，原因是驗收測試檔自己的第 62 行參數用了 18 位數字，被自己的掃描命中，需把該範例改成組字串或不連續寫出，其餘檔案零命中。
- 全套 `tests` 1273 通過、1 失敗：`test_auth.py::TestSession::test_sliding_renewal` 在全套順序下失敗（discord http 狀態污染），單檔與 `tests/dashboard` 單獨跑都通過，A-06 之前的 commit 同樣失敗，與這張卡無關。非瀏覽器 E2E 69 通過、4 略過。

**風險 / 實作注意**
- 這張卡要改的測試檔數量多，每一個都要確認不依賴假 ID 的位數；實作者先列出所有 17～20 位數字所在檔案，再動手。
- `tests/` 其他 17～20 位數字是否都是假值，調查階段沒有逐一比對；實作者開工時逐一確認，非假值者一併換掉。

## 部署與回退

前提：兩個 unit 的 `ExecStartPre` 會 `git pull`，所以**任何一次重啟（包括 `Restart=on-failure` 的自行重啟）都會載到追蹤分支上最新的程式**。因此新版程式進入追蹤分支的那一步（合併）就是部署的觸發點，所有前置作業都要在合併之前完成。

```mermaid
flowchart TD
    S1["1 [首次，已有資料的正式機] 備份、取 schema-only dump、與 model 比對差異"] --> S2["2 以服務使用者另 clone 一份，檢出待發版 commit，uv sync"]
    S2 --> S3["3 [首次，已有資料] stamp-baseline"]
    S3 --> S4["4 upgrade：建新表（只新增，舊程式照常運作）"]
    S4 --> S5["5 維護者先換 VPN 密碼，更新 repo 外的設定檔"]
    S5 --> S6["6 seed 腳本先 --dry-run，再寫入"]
    S6 --> S7["7 環境檔補新鍵，同步寫進 shark-ansible"]
    S7 --> S8["8 合併進追蹤分支，重啟兩個 service"]
    S8 --> S9["9 檢查啟動 log 的功能清單，移除暫存目錄"]
```

空的正式資料庫（公開部署者第一次部署）不做步驟 1 與 3：`stamp-baseline` 對空資料庫拒絕執行，直接 `upgrade` 建出全部表。

### 在正式機跑 `scripts/` 指令的方式

人工 shell 不能用 `set -a; . /etc/xingyubot/env` 載入環境檔：bash 會去掉值裡的雙引號、展開 `$`，同一個檔案 systemd 讀得到、shell 讀不到。實測 `DASHBOARD_ALLOWED_ORIGINS=["https://a.example"]` 會變成 `[https://a.example]`，`get_settings()` 解析清單欄位失敗（`starlib/settings.py:127-151`），密碼含 `$` 時還會被悄悄改掉。一律讓 systemd 解析同一個檔案，並以服務使用者執行：

```sh
sudo systemd-run --pty --wait --uid=<服務使用者> \
  -p EnvironmentFile=/etc/xingyubot/env -p WorkingDirectory=<暫存目錄> \
  -E APP_ENV=production <暫存目錄>/.venv/bin/python scripts/db_migrate.py current
```

- `--pty` 必須有：seed 腳本與寫入類子指令要在 TTY 輸入庫名確認，沒有 TTY 會拒絕執行。
- 一律用暫存目錄的 `.venv/bin/python`，不用 `uv run`：環境檔若設了 `UV_PROJECT_ENVIRONMENT`（`run_main.sh` 支援），載入後的 `uv` 指令會動到正式 venv。`uv sync` 在載入環境檔之前、以乾淨的環境執行。
- 暫存目錄是以服務使用者另 `git clone` 的獨立複本，不用 `git worktree add`：worktree 會在正式 repo 的 `.git` 留下檔案，若由別的帳號建立，服務帳號之後寫不進去，`ExecStartPre` 的 `git pull` 會失敗，服務起不來。

逐步的前置條件檢查（每一步用到的程式、套件、環境變數，在那個時間點是否已存在）：

| 步驟 | 動作 | 用到什麼 | 這個時間點存在嗎 |
|---|---|---|---|
| 1 | `pg_dump`、比對 | 資料庫存取、B-01 的差異比對手冊 | 手冊是 repo 文件，維護者在本機讀；不需要正式機有新程式 |
| 2 | 以服務使用者 `git clone` 到暫存目錄，檢出待發版 commit，`uv sync` | 遠端有該 commit（發版分支，尚未合併進追蹤分支）、網路 | 有。暫存目錄有獨立的 `.venv`，裝 Alembic，不動正式目錄與正式 venv |
| 3、4 | `... db_migrate.py stamp-baseline --yes-this-database`、`... db_migrate.py upgrade --yes-this-database`（用上面的 `systemd-run` 形式） | 暫存目錄的 Alembic 與 `scripts/db_migrate.py`、`DB_*`、`APP_ENV=production` | 有。只新增表，正式機運行中的舊程式不讀新表，也不會因版本表而出錯；不加旗標會被拒絕（B-01） |
| 5 | 維護者換密碼、更新 repo 外檔案 | repo 外的值檔 | 維護者持有 |
| 6 | `... seed_guild_features.py --config <repo 外路徑> --dry-run`，確認後去掉 `--dry-run` 再跑一次 | 暫存目錄的腳本、第 4 步建好的表、版本在 head、`Entry.SCRIPT` 所需設定（`OWNER_IDS` 預設為空，腳本進入點不必填） | 都有；`--pty` 讓確認提示可輸入 |
| 7 | 編輯 `/etc/xingyubot/env`，並同步寫進 shark-ansible | 新鍵：`OWNER_IDS` 等 | 舊程式 `extra="ignore"`，多出來的鍵無害。環境檔與 unit 由 shark-ansible 管理（`docs/spec/identity-migration-spec.md:37`），只手改檔案的話，下次套用會被蓋掉，`OWNER_IDS` 消失後 bot 起不來 |
| 8 | 合併、重啟 | `ExecStartPre` 的 `git pull` 拿到新程式，`run_*.sh` 的 `uv sync` 裝 Alembic，新程式啟動時 B-02 版本檢查 | 資料庫已在 head、`OWNER_IDS` 已補、設定列已寫，所以通過；Twitch process 同樣通過 |
| 9 | 讀啟動 log、刪除暫存目錄 | A-02 的 `describe()` | 有 |

服務在步驟 2 到 8 之間自行重啟：載入的仍是尚未合併的追蹤分支，也就是舊程式；舊程式對已新增的表與環境檔新鍵沒有反應，所以不會失敗。步驟 8 之後自行重啟：新程式需要的表、設定列與環境變數都已在，所以也不會失敗。

- 後續每次部署：沒有新 migration 與新設定時，直接做步驟 8、9；有新 migration 時做步驟 2、4、8、9；需要重新寫設定時加 6；有新環境變數時加 7，排在 8 之前。步驟 1、3 只在已有資料的正式機第一次導入 migration 時做。
- 失誤情況：
  - 程式先合併、migration 還沒跑：B-02 的版本檢查讓兩個 process 以 `StartupError` 結束並提示先 `upgrade`（已有表但沒有版本表時提示 `stamp-baseline`）；`Restart=on-failure` 在 `StartLimitBurst` 內重試（`docs/deploy-twitch-split.md`），次數用完停止；補跑步驟 2～4 後 `systemctl reset-failed` 再啟動。bot 在這段時間離線。
  - 表建了、設定沒寫：bot 照常啟動，但關鍵字防制、暱稱、懲戒集中營、生日、`/info vpn` 全部靜默關閉。步驟 9 的功能清單用來抓這個。
  - 新鍵沒補：`OWNER_IDS` 缺值或為空時 bot 啟動失敗（預期）；其他新鍵缺值只是功能關閉。
- 回退：
  - 在追蹤分支加一個 revert commit 並 push，再重啟兩個 service。不要把遠端分支退回舊 commit：正式機的本機分支在它前面，`ExecStartPre` 的 `git pull` 會回報 `Already up to date`，重啟後仍是新版（實測）。
  - 若 revert 的是 merge commit，要指定 `-m 1`。之後重新上線，要先 revert 那個 revert，直接再合併不會帶回原本的改動。
  - 若重啟次數已達 `StartLimitBurst`，先 `systemctl reset-failed`。
  - 舊程式不讀新表也不讀新環境變數，它們留著無害，環境檔的新鍵也不必刪。
  - 回退到比 B-02 新、但比目前舊的版本：資料庫 revision 比程式新，B-02 的版本檢查視為較新，記 warning 後放行。
  - 回退到導入 migration 之前的版本（舊程式啟動時 `create_all`）：版本表與設定表是多出來的，不影響舊程式。
  - 不要 `downgrade` A-02 的 migration，除非確實要丟掉設定表；設定列可以由 repo 外的檔案重新寫入。
- 本機與正式機的資料庫同名，所有 migration 與 seed 指令執行前都先看印出的主機。

## 開工前待決

### 預設清單

沒意見就照這樣，只回要改的。

- A-03：關鍵字防制的禁言秒數（60 秒）維持常數，不放進設定表；警告文字與禁言原因放進設定列，必填。
- A-03：資料庫欄位 `meatball_times`、`system_user.py` 的顯示文字、`command_option.json` 與 `README.md` 的既有用語保留，只改功能名與函式名。
- A-03：違規計數維持跨伺服器合計。
- A-04：`/role` 群組、`/registration`、`/party` 與 RPG、TRPG、VIP 仍只在主伺服器註冊；`/role count default` 與分隔線讀資料庫但可用範圍不變。
- A-04：懲戒集中營的持續時間（20 秒）與移動頻率維持常數。
- A-04：殘留在 Discord 端的指令被叫用時，沒有設定列的伺服器不會得到任何回覆（py-cord 找不到指令就直接送出 `unknown_application_command`），不新增監聽器補一句「未啟用」。
- A-05：生日訊息每個設定列的文案、頻道、月日時分都在資料庫；排程時區沿用現有排程器的時區。
- A-05：頻道不存在或彩蛋帳號不在快取時，記 warning 後略過，不再用 `assert` 中斷。
- A-01：多個擁有者時 `mention_owner` 把所有擁有者的提及以空格連接。
- A-01：沒設 `MAINTAINER_NAME` 時，`/drive` 說明只省略「或洽…」，保留其他字。
- A-01：沒有主伺服器時，指令（包含 `/findmember`）回「未設定主伺服器」，事件監聽器直接略過。
- A-02：設定寫入腳本不提供刪除功能，要移除設定列時用手動 SQL。
- A-02：沒有熱重載，改設定後重啟 bot。
- B-01：`scripts/db_migrate.py` 是唯一入口；寫入類子指令對非 `_test` 庫要加旗標；刪表刪欄要 `--allow-drop`。
- B-02：非 production 環境不跑 migration，開發庫由 `create_all` 建。
- B-01：`revision` 自己建立暫時資料庫比對 model，不連開發庫。
- E-01：`e2e/scenarios/__init__.py` 改成自動載入目錄下所有情境檔；`e2e/runner.py` 固定 `DEBUG_GUILDS=[]`。
- A-06：TRPG 選項名稱去掉維護者名字，改成「劇情開始：米爾」。
- A-06：測試與 E2E 的假 ID 統一為 16 位的 `91…` 系列。
- A-07：`/info` 的選項清單仍列出 `vpn`，沒有設定列的伺服器與私訊選了得到「沒有這項說明」。
