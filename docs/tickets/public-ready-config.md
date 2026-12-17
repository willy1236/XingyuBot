# XingyuBot 公開化：寫死的 ID 搬進設定、導入 migration 任務拆解

規格書：無獨立規格書。方向與決定來自維護者的拍板，整理在「已定案」。

驗收條件前面的標記表示值得寫哪一層的自動測試，依 `docs/testing-strategy.md` 的分工，E2E 與影響大的行為優先：

| 標記 | 意思 |
|---|---|
| 【E2E】 | `e2e/scenarios/` 的情境，真的 DiscordBot、真的暫時資料庫、假 Discord |
| 【整合】 | `tests/` 內連暫時資料庫的測試 |
| 【單元】 | 純邏輯，不連資料庫 |
| 【人工】 | 只能在正式機或真 Discord 驗，不寫自動測試 |

每條自動測試依 `dev-testing` 的做法確認過：改壞對應的一行產品程式，測試必須變紅。

## 現況與前提

- 技術棧：Python 3.14、py-cord 2.8.1（`uv.lock`）、FastAPI、SQLModel／SQLAlchemy 2、psycopg 3、PostgreSQL、pydantic-settings、APScheduler；正式機以 systemd 跑兩個 process（`main.py` 含 Discord bot 與 Web API、`twitch_main.py`），見 `docs/deploy-twitch-split.md`。
- 既有相關機制：
  - 設定：`starlib/settings.py` 的 `AppSettings`（環境變數）；`starlib/instance.py:82-93` 把值暴露成模組變數。`HAPPYCAMP_GUILD`、`DEBUG_GUILDS` 與 8 個回報頻道（`settings.py:27-37`）已是環境變數，不必再搬。
  - 每個伺服器一列設定：`GuildSetting`（`models.py:1054`，表 `guilds.server_setting`）、`GuildInternalConfig`（`models.py:1068`，表 `guilds.guild_internal_configs`），主鍵是 `guild_id`。
  - 在 import 時註冊、設定在資料庫的指令：`starlib/instance.py:68-76` 宣告空 list，`runtime.init()` 在 `runtime.py:223` 呼叫 `load_database_lists` 就地填入；`command.py:579` 的 `guild_ids=drive_share_guilds` 持有同一個 list 物件。
  - 啟動時讀進記憶體、整份替換的快取：`starlib/ai_chat/access.py:25-34`。
  - schema：`models.py` 定義，`create_sqldb()`（`client.py:3681`）啟動時 `CREATE SCHEMA IF NOT EXISTS` 加 `SQLModel.metadata.create_all`。沒有 migration 工具，改既有表靠手動 ALTER（散在其他 8 份任務卡，共 37 處）。
  - 另有 5 張純 SQLAlchemy 的表（`schemas.py:36` 的 `AlchemyBasicSchema`，`models.py:939,962,972,1023,1034`）不在 `SQLModel.metadata`，`create_all` 不會建，正式機是手動建的（`tests/helpers/seed.py:76-77`）。
  - 測試資料庫：每次 pytest 建 `<原 DB 名>_test_<隨機碼>`（`tests/helpers/temp_db.py`），建表走 `create_sqldb` 或 `create_all`（`tests/runtime/harness.py:119-123`）；E2E 的 `e2e/scenarios/discord_commands.py` 用 `FakeDiscord`（`e2e/fake_discord.py`）。
  - 兩個 process 共用同一個資料庫，都在啟動時 `create_all`（`main.py:70`、`twitch_main.py:118`）。
- 這次會動到的既有部位：`starlib/settings.py`、`starlib/instance.py`、`starlib/runtime.py`、`starlib/database/postgresql/models.py`、`starlib/database/postgresql/client.py`（`create_sqldb`）、`starDiscord/bot.py`、`starDiscord/cmds/{bot_event,command,task,twitch_notify,help,debug,owner}.py`、`starServer/dashboard/config.py`、`scripts/`、`tests/`、`e2e/`、`docs/`。
- 已定案（維護者決定）：
  - 不拆 repo；程式裡寫死的 ID 搬到設定；社群專屬功能沒設定就關閉。
  - 設定跟著伺服器走的放資料庫，跟著 bot 走的放環境變數。這次不做後台編輯畫面。
  - migration 工具用 Alembic，由 B-01 的實作者加進套件。
  - `create_all` 在正式環境停用，測試與全新開發環境保留，另加「model 與 migration 一致」的檢查。
  - 寫死在 5 張 `Base` 表裡的 schema 不併入 `SQLModel`，兩個 metadata 都交給 Alembic。
  - 每日人數紀錄與 `!azusa`（代稱「彩蛋」）屬 bot 層級，放環境變數，預設關。彩蛋保留；死碼刪除。
  - 主伺服器專屬的戶籍、政黨、VIP、RPG、TRPG 不改名、不搬，沿用 `HAPPYCAMP_GUILD`，設定為空即關閉。
  - `domalyze.net` 網域預設值不動；git 歷史不重寫；repo 內的真實 ID 改成假值。
  - 順序：migration 工具與擁有者設定並行；接著加設定表、搬社群功能；最後清掉 repo 內的真實 ID。
- 代稱：「主伺服器」是 `HAPPYCAMP_GUILD` 的第一個值（`starServer/dashboard/config.py:29` 的 `main_guild_id`）；「擁有者」是 bot 擁有者的 Discord 帳號。真實值只存在 repo 外、維護者持有的檔案，任務卡、commit、測資都不寫。

### 這次動到的設定去向

| 設定 | 現況位置 | 去向 | 載體 |
|---|---|---|---|
| 擁有者 | `bot.py:54` | bot | 環境變數 `OWNER_IDS`（必填） |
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
| help 指令連結 | `bot.py:376` | 不設定 | 執行時取已註冊指令 |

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
| 戶籍、政黨、VIP、RPG、TRPG、`system_user` 的主伺服器資料、成員加入的戶籍註冊、邀請清理、審核紀錄禁言解除 | 主伺服器 | 不變 | 已定案，沿用 `HAPPYCAMP_GUILD` |

### 維護者部署後要設什麼，行為才不會改變

真實值放在 repo 外的檔案，維護者本人持有；repo 只放 `scripts/guild_features.example.toml` 的假值。對應關係：

- 環境變數：`OWNER_IDS`＝現在寫死的擁有者；`MAINTAINER_NAME`＝現在頁尾與說明的署名；`TWITCH_WHISPER_CHANNEL_ID`＝現在寫死的悄悄話頻道；`USER_COUNT_RECORDING=true`；`EASTER_EGG_BOT_ID` 與 `EASTER_EGG_FOOTER`＝現在寫死的彩蛋 bot 帳號與頁尾。
- 資料庫（由 A-02 的腳本寫入主伺服器那一列）：關鍵字防制的 3 個豁免身分組、1 個嚴格身分組與兩段規則；暱稱身分組與比對字串；分隔線身分組；懲戒集中營的 1 個身分組與 2 個頻道；`/role count default` 的 6 個使用者；生日訊息的頻道、10 月 16 日 8 點、現有文案。
- 這些值的備份檔由調查者產生在 repo 外的暫存資料夾，不在這份任務卡內。

## 實作順序總覽

| # | 卡號 | 進度 | 標題 | 依賴 | 並行組 | 備註 |
|---|---|---|---|---|---|---|
| 1 | B-01 | 未完成 | [共用] 維護者能用 migration 追蹤 schema 變更，正式機以 baseline 標成起點不重建表 | 無 | A | 地基卡；A-01 與它動到的檔案不重疊 |
| 2 | A-01 | 未完成 | 擁有者、署名、悄悄話頻道、人數紀錄與彩蛋改由環境變數提供；主伺服器設定為空也不出錯 | 無 | A | |
| 3 | B-02 | 未完成 | 部署與測試只認 migration：程式啟動只檢查版本，測試保證 model 與 migration 一致 | B-01 | — | |
| 4 | A-02 | 未完成 | [共用] 伺服器功能設定表、載入模組與寫入腳本 | B-02、A-01 | — | A-03～A-05 依賴 |
| 5 | A-03 | 未完成 | 任何有設定的伺服器能用關鍵字防制與暱稱身分組 | A-02 | B | |
| 6 | A-04 | 未完成 | 任何有設定的伺服器能用分隔線、`/role count default` 名單與懲戒集中營 | A-02 | B | |
| 7 | A-05 | 未完成 | 生日訊息、人數紀錄、悄悄話轉發與彩蛋沒設定就關閉 | A-02、A-03 | — | 與 A-03 都改 `bot_event.py`，所以排在後面 |
| 8 | A-06 | 未完成 | repo 內不含真實 ID，死碼移除 | A-03、A-04、A-05 | — | |

```mermaid
flowchart LR
    B01[B-01 Alembic 與 baseline] --> B02[B-02 部署與測試]
    A01[A-01 環境變數] --> A02
    B02 --> A02[A-02 設定表與載入]
    A02 --> A03[A-03 關鍵字防制 暱稱]
    A02 --> A04[A-04 分隔線 名單 懲戒]
    A03 --> A05[A-05 生日 人數 悄悄話 彩蛋]
    A03 --> A06[A-06 清除真實 ID]
    A04 --> A06
    A05 --> A06
```

並行組 A：B-01 與 A-01。B-01 動 `pyproject.toml`、`migrations/`；A-01 動 `settings.py`、`bot.py`、`help.py`，不重疊。並行組 B：A-03 與 A-04。A-03 動 `bot_event.py`，A-04 動 `command.py`，不重疊。

與 `test-slimming`：該分支已合併進本分支（`5f06c719`），B-02 要動的 `tests/helpers/temp_db.py`、`tests/runtime/harness.py`、`tests/helpers/seed.py`、`docs/testing-strategy.md` 是它整理過的檔案。若該分支之後還有提交，B-02 開工前先確認。

## 任務卡

### B-01 [共用] 維護者能用 migration 追蹤 schema 變更，正式機以 baseline 標成起點不重建表

**使用者價值**：A-02 以後所有 schema 變更可追蹤、可重跑；正式機已有資料，標成起點就不動既有表。A-02 與之後的任務卡依賴這張卡定下的唯一做法。

**範圍**
- 包含：加入 Alembic 套件、設定、涵蓋兩個 metadata 與所有 schema 的 baseline、`stamp` 的操作文件、正式機與 model 的差異比對手冊。
- 不包含：部署流程與測試改造（B-02）；把那 37 處歷史 ALTER 補成 migration（baseline 取代它們）；把 5 張純 SQLAlchemy 的表併入 `SQLModel`。

**驗收條件**
- [ ] 【整合】在空資料庫跑 `upgrade head` 後，所有表、欄位、索引、約束與 `SQLModel.metadata.create_all` 加 `Base.metadata.create_all` 的結果一致，比對零差異。
- [ ] 【整合】在已用 `create_all` 建好、有資料的暫時資料庫上執行 `stamp` 後再 `upgrade head`：不執行任何 DDL，每張表的列數與內容不變。
- [ ] 【整合】對 model 新增一個欄位後 `revision --autogenerate`，只產生該 `ADD COLUMN`，不產生任何 `DROP`；測試用一個暫時 model 驗證，不留在 repo。
- [ ] 【整合】autogenerate 偵測到會刪表或刪欄時，指令中止並指出哪個物件。
- [ ] 【整合】指令執行前印出連線的主機與庫名；對名稱不含 `_test` 的庫寫入時，必須帶確認旗標。
- [ ] 【人工】手冊寫明四步：備份、取 schema-only dump、與 model 比對差異、`stamp`；並標出只能在正式機做的步驟。

**實作設計**
- 新增套件：`alembic`（由實作者加進 `pyproject.toml` 並更新 `uv.lock`；選與鎖定的 `sqlalchemy` 相容的版本）。
- 位置：repo 根目錄新增 `alembic.ini` 與 `migrations/`（`env.py`、`versions/`）。連線資訊由 `env.py` 讀 `get_settings()` 的 `DB_*`，`alembic.ini` 不存密碼。
- `target_metadata = [SQLModel.metadata, Base.metadata]`，`include_schemas=True`。`Base` 來自 `starlib/database/postgresql/schemas.py:6`。版本表放哪個 schema 由實作者驗證後決定（待確認：多 schema 下的預設行為），記在這張卡的風險欄。
- baseline migration：內容由「空庫建出完整 schema」產生，並以第一條驗收條件的一致性測試把關；不取正式機 dump。正式機用 `stamp` 跳過。
- 禁止自動產生的 drop：在 `env.py` 的 `process_revision_directives` 偵測 `DropTableOp`、`DropColumnOp` 就中止。
- 確認旗標：自訂一個包裝入口 `python -m migrations`（或 `scripts/` 下的腳本）呼叫 Alembic，由它印出主機與庫名並檢查旗標；文件只教這一個入口，不教直接下 `alembic` 指令。
- 只留一種寫法：之後改 schema 只能「改 model → autogenerate → 審 → commit」。擋掉手動 ALTER 的檢查在 B-02（model 與 head 一致）。

**依賴**：無。

**風險 / 實作注意**
- 最大風險是 baseline 與正式機實際 schema 不一致：手動 ALTER 可能漏跑、5 張 `Base` 表是手動建的、可能有 model 已刪但資料庫還留著的欄位。差異比對手冊要處理這三類，並要求先在還原的備份副本上演練。
- Alembic 對 12 個 schema 與兩個 metadata 的 autogenerate 行為先在本機驗證，再寫 baseline。
- `users`、`posts` 兩張 `Base` 表（`models.py:1023,1034`）是否仍在使用待確認；仍在 baseline 內保留，不在這張卡刪。
- 本機與正式機的資料庫同名、是不同的 instance，所以庫名無法區分環境，靠印出主機加人工確認。

### A-01 擁有者、署名、悄悄話頻道、人數紀錄與彩蛋改由環境變數提供；主伺服器設定為空也不出錯

**使用者價值**：公開部署者用自己的帳號當擁有者，不會看到不屬於自己的署名與指令連結；維護者的 bot 在環境檔補設後行為不變。

**範圍**
- 包含：`OWNER_IDS`、`MAINTAINER_NAME`、`TWITCH_WHISPER_CHANNEL_ID`、`USER_COUNT_RECORDING`、`EASTER_EGG_BOT_ID`、`EASTER_EGG_FOOTER` 六個設定欄位；`</help:ID>` 連結改取執行時的指令；`HAPPYCAMP_GUILD` 為空時，直接取 `[0]` 的地方不拋例外。
- 不包含：悄悄話、人數紀錄、彩蛋的功能判斷改寫（A-05 讀這張卡加的欄位）；資料庫設定表（A-02）；關鍵字防制、暱稱、分隔線、懲戒集中營、生日（A-03～A-05 順帶處理它們所在的 `[0]`）。

**驗收條件**
- [ ] 【單元】沒設 `OWNER_IDS` 時，`runtime.init(Entry.DISCORD)` 以 `StartupError` 結束並指出缺哪個鍵（沿用 `runtime.py:273` 的必填檢查）。
- [ ] 【E2E】設 `OWNER_IDS` 後：擁有者能執行 `@commands.is_owner()` 的指令，非擁有者被拒；後台的擁有者判斷（`starServer/dashboard/auth.py:216`）與投票的擁有者判斷同樣生效。這是權限判斷，三個呼叫面各一條斷言。
- [ ] 【單元】只設 `EASTER_EGG_BOT_ID` 沒設 `EASTER_EGG_FOOTER`（或反過來）時，設定載入失敗並指出缺哪個。
- [ ] 【整合】`MAINTAINER_NAME` 有設時，`about_embed` 與 `help` 的署名顯示它；沒設時，兩處都不顯示署名那一行。
- [ ] 【整合】`about_embed` 的 help 連結來自 bot 已註冊的 `help` 指令；找不到時退回純文字 `/help`。
- [ ] 【E2E】`HAPPYCAMP_GUILD` 為空清單時 bot 啟動並處理成員加入、審核紀錄與 `/registration` 相關事件，沒有 `IndexError`；這些需要主伺服器的功能整段略過。
- [ ] 【人工】維護者在正式機環境檔補完六個鍵後重啟，署名、help 連結、擁有者指令與現況一致。

**實作設計**
- 資料：無。
- 後端：
  - `starlib/settings.py` 的 `AppSettings` 加 `OWNER_IDS: list[int]`、`MAINTAINER_NAME: str | None`、`TWITCH_WHISPER_CHANNEL_ID: int | None`、`USER_COUNT_RECORDING: bool = False`、`EASTER_EGG_BOT_ID: int | None`、`EASTER_EGG_FOOTER: str | None`；彩蛋兩個鍵的「同有或同無」寫成 `model_validator`，沿用 `settings.py` 內 `API_WEBSITE` 的驗證寫法。`.env.example` 補鍵與假值。
  - `runtime.py:273` 的 `required`：`Entry.DISCORD` 加上 `OWNER_IDS`。
  - `bot.py:54` 的 `owner_id=` 改 `owner_ids=`；`bot.py:112` 的 `owner_mention` 改成所有擁有者的提及以空格連接。擁有者判斷只剩 `bot.is_owner` 一種寫法，三個呼叫面由上面的 E2E 守住。
  - `bot.py:376` 的 `</help:ID>` 改用 `self.get_application_command("help")` 取得的指令的 `mention`，找不到時用 `/help`；`bot.py:378`、`help.py:15` 的署名改讀 `MAINTAINER_NAME`。
  - 主伺服器取值：把 `starServer/dashboard/config.py:29` 的 `main_guild_id()` 移到 `starlib/instance.py`，dashboard 改呼叫它，不複製一份。回傳 `None` 表示沒有主伺服器。這張卡處理 `bot_event.py:159,652,654,706`、`command.py:670,731`、`owner.py:425` 的 `happycamp_guild[0]`：取到 `None` 就略過該段。`command.py:127,148,172`、`bot_event.py:296,676` 由 A-03、A-04 處理。
  - 防止之後再冒出裸 `happycamp_guild[0]`：新增一個測試，掃描 `starDiscord/` 與 `starServer/` 的原始碼，出現 `happycamp_guild[0]` 就失敗（這是 repo 沒有現成 lint 規則時的守門做法，實作者若能用 ruff 規則取代就取代）。
- 前端：無。
- 測試設定：`tests/helpers/settings.py` 與 `e2e/runner.py:42` 附近加 `OWNER_IDS` 假值。

**依賴**：無。

**風險 / 實作注意**
- 正式機環境檔漏設 `OWNER_IDS` 會讓 bot 起不來，這是設計。部署步驟見「部署與回退」。
- 彩蛋文案內的 help 連結（`bot_event.py:373`）也要換成純文字，與 A-05 的改動同一處，由 A-05 做；這張卡只加設定欄位。
- `owner_ids` 改成多個之後，`bot.py:112` 在 DM、回報流程中的用法要實測一次。

### B-02 部署與測試只認 migration：程式啟動只檢查版本，測試保證 model 與 migration 一致

**使用者價值**：正式機每次部署知道資料庫是否在最新版本；沒寫 migration 就改 model 的 PR 會在測試紅燈。

**範圍**
- 包含：啟動時版本檢查、正式環境停用 `create_all`、一致性測試、部署手冊與測試手冊更新、既有任務卡內「手動 ALTER」的說明改成指向 migration。
- 不包含：把 5 張純 SQLAlchemy 的表併入 `SQLModel`；把歷史 ALTER 補成 migration。

**驗收條件**
- [ ] 【整合】`create_sqldb` 對 `Entry.TEST` 與本機開發環境維持 `create_all`；對正式環境不再 `create_all`。以 `APP_ENV` 判斷的做法由實作者定，但只能有一條判斷路徑。
- [ ] 【整合】資料庫版本落後 head 時，`runtime.init` 以 `StartupError` 結束，訊息說明要先跑 `upgrade head`，並且不會嘗試自行升版；Twitch 與 Discord 兩個進入點行為相同。
- [ ] 【整合】新增測試：「model 與 migration head 無差異」；改 model 沒寫 migration 時失敗。
- [ ] 【整合】`stamp` 後的正式型資料庫（有資料）啟動，版本檢查通過，既有資料不變。
- [ ] 【人工】兩個 systemd unit 同時重啟時只有部署步驟升版，沒有競爭；手冊寫明升版在重啟之前完成。

**實作設計**
- 後端：`runtime._connect_database`（`runtime.py:309`）連上後比對版本表與 `head`，`Entry.TEST` 與 `Entry.SCRIPT` 的版本檢查規則：`TEST` 略過、`SCRIPT` 要檢查（A-02 的腳本需要）。`create_sqldb`（`client.py:3681`）依環境決定是否 `create_all`；`tests/runtime/harness.py:119-123` 與 `tests/helpers/seed.py:77` 保持現狀。
- 文件：更新 `docs/testing-strategy.md`、`docs/deploy-twitch-split.md`，並在 8 份既有任務卡記載「手動 ALTER」的地方加一行「改由 migration 管理，見 `public-ready-config.md` B-01」，不改其歷史內容。
- 前端：無。

**依賴**：B-01。

**風險 / 實作注意**
- 版本檢查寫錯會讓正式機啟動失敗；兩個 service 啟動順序見 `docs/deploy-twitch-split.md`。
- 與 test-slimming 整理過的測試基建檔重疊，開工前確認該分支是否仍有未合併提交。
- 全新環境不再靠啟動建表，要靠 `upgrade head` 從空庫建；B-01 的一致性條件保證它能建出完整 schema。

### A-02 [共用] 伺服器功能設定表、載入模組與寫入腳本

**使用者價值**：A-03～A-05 依賴它提供「某伺服器有沒有開這個功能、設了哪些 ID」；維護者能用腳本把設定寫進資料庫，且寫錯缺 ID 的設定寫不進去。

**範圍**
- 包含：6 組設定表（7 張）與它們作為 baseline 之後第一個 migration；載入模組 `starlib/guild_features.py`；`jail_guilds` 就地填入清單；寫入腳本與假值範例；啟動時的功能啟用清單 log。
- 不包含：各功能的行為改寫（A-03～A-05）；後台編輯畫面（已定案不做）；執行期熱重載，改設定後要重啟。

**驗收條件**
- [ ] 【整合】`upgrade head` 後建出下面 7 張表；對既有各表建立前後的資料做雜湊比對，內容完全相同（migration 不動既有資料）。
- [ ] 【整合】每個功能表缺任一必要欄位的 insert 都被資料庫拒絕（`NOT NULL`、`CHECK`），包含：規則為空字串、生日月日時分超出範圍、`keyword_guard_role.mode` 不是 `exempt` 或 `strict`、`keyword_guard_role` 沒有對應的 `keyword_guard` 列。
- [ ] 【整合】`guild_features.load(db)` 讀回後，各查詢函式對有設定的伺服器回傳完整物件，對沒有設定的伺服器回傳 `None`（或空 tuple）；關鍵字防制規則以 `re.IGNORECASE` 預先編譯。
- [ ] 【整合】某列規則不是合法的正規表示式時，`load` 拋出的 `StartupError` 指出是哪個伺服器的哪張表，bot 不啟動；不靜默略過。
- [ ] 【整合】`runtime.init(Entry.DISCORD)` 之後 `instance.jail_guilds` 是同一個 list 物件被就地填入；`Entry.TWITCH` 不載入。
- [ ] 【整合】寫入腳本對同一份設定跑兩次，資料庫內容相同（可重跑）；檔案缺必要欄位、檔案在 repo 內、DB 版本落後 head，三種情況都在寫入前中止，資料庫沒有任何寫入。
- [ ] 【整合】腳本 `--dry-run` 印出各表會寫入的列數後結束，資料庫沒有任何寫入；不帶 `--dry-run` 時，輸入錯的庫名不寫入，輸入正確庫名才寫入。
- [ ] 【整合】只寫部分功能的檔案不會動到其他功能的既有列。
- [ ] 【整合】`scripts/guild_features.example.toml` 能被腳本的解析函式讀進來。
- [ ] 【E2E】`discord_commands` 情境啟動時有一列設定與沒有設定兩種情況，啟動 log 的功能清單各自正確。

**實作設計**
- 資料：以下 7 張表都是 `GuildsSchema`（schema `guilds`）的 SQLModel，沿用 `GuildSetting` 的 `BigInteger` 與 `guild_id` 主鍵寫法（`models.py:1054-1074`）。「一個功能一組表，列存在才代表啟用」，欄位全為 `NOT NULL` 且沒有預設值，所以「開了功能卻缺 ID」寫不進資料庫。

  | 表 | 欄位 | 約束 |
  |---|---|---|
  | `keyword_guard` | `guild_id` 主鍵、`pattern` text、`strict_pattern` text | 兩個規則都 `<> ''` |
  | `keyword_guard_role` | `guild_id`、`role_id`、`mode` text | 主鍵 `(guild_id, role_id)`；`guild_id` 外鍵到 `keyword_guard` `ON DELETE CASCADE`；`mode IN ('exempt','strict')` |
  | `nickname_role` | `guild_id` 主鍵、`role_id`、`pattern` text | `pattern <> ''` |
  | `role_divider` | `guild_id` 主鍵、`role_id` | — |
  | `jail_config` | `guild_id` 主鍵、`role_id`、`log_channel_id`、`jail_channel_id` | — |
  | `role_count_default_user` | `guild_id`、`user_id` | 主鍵 `(guild_id, user_id)` |
  | `birthday_message` | `guild_id` 主鍵、`channel_id`、`month` smallint、`day` smallint、`hour` smallint、`minute` smallint、`message` text | `month` 1～12、`day` 1～31、`hour` 0～23、`minute` 0～59、`message <> ''` |

  - 時間欄位用 smallint 而不用 timestamp：生日是每年重複的月日，沒有年份。
  - 這是 baseline 之後的第一個 migration：由 `revision --autogenerate` 產生、人工審過（只能有 `CREATE TABLE`）。B-02 讓正式環境不再靠 `create_all` 建表，所以這個 migration 不會與啟動建表撞名。
  - 不放進既有的 `GuildSetting`：那張表的欄位為可空，「開了缺 ID」會寫得出來；`GuildSetting` 與 `GuildInternalConfig` 的既有欄位不動。
- 後端：
  - `starlib/guild_features.py`：凍結 dataclass `KeywordGuard`、`NicknameRole`、`JailConfig`、`Birthday` 等，加上 `load(db)` 與查詢函式 `keyword_guard(guild_id)`、`nickname_role(guild_id)`、`role_divider(guild_id)`、`jail(guild_id)`、`role_count_default(guild_id)`、`birthdays()`、`describe()`。模組內以一份不可變快照存放，整份替換，沿用 `starlib/ai_chat/access.py:25-34` 的做法；查詢不連資料庫，因為關鍵字防制每則訊息都會呼叫。
  - `starlib/runtime.py:223` 的 `instance.load_database_lists(db)` 旁呼叫 `guild_features.load(db)`，只對 `Entry.DISCORD`。
  - `starlib/instance.py` 新增 `jail_guilds: list[int] = []`，由 `load_database_lists` 就地填入（`instance.py:74-76` 的做法）；`describe()` 的輸出在啟動時寫進 log，列出各功能啟用的伺服器數，不寫 ID。
  - 指令註冊時機（懲戒集中營等在 import 時註冊的指令）：
    - 設定在資料庫，所以指令的 `guild_ids` 持有 `jail_guilds` 這個空 list，在 `runtime.init()` 就地填入。`runtime.init()` 先於 cog 載入與 gateway 連線（`main.py:70` 之後才建 bot），py-cord 在 on_connect 同步指令時讀到的是填好的內容。
    - 空 list 不會變成全域註冊：py-cord 2.8.1 只把 `guild_ids is None` 的指令視為全域（`discord/bot.py:495`、`:766`），空 list 在 `bot.py:513`、`:777-784` 的伺服器註冊迴圈裡沒有任何伺服器，所以不會註冊到任何地方。`SlashCommand`、`SlashCommandGroup`、`UserCommand` 都原樣保存傳入的 list（`discord/commands/core.py:219,1267`，裝飾器參數 `:2163`）；debug 伺服器的預設值只套用在 `None`（`bot.py:145-146`）。
    - 只讀 `guild_ids` 的值，不複製它：必須用同一個 list 物件（`guild_ids=jail_guilds`），不可以寫 `jail_guilds + debug_guilds` 這種在 import 時複製的寫法（`owner.py:147` 的 `happycamp_guild + debug_guilds` 是複製，只適用環境變數這種 import 前就已知的值）。
    - 指令處理函式在執行時還要檢查 `guild_features.jail(ctx.guild.id)`，沒有設定列就回「此伺服器未啟用」。這是第二道防線：列被刪除後，Discord 端已註冊的指令不一定立即消失。
    - 設定列的增減要重啟才會改變註冊（這次沒有熱重載）。
  - 寫入腳本 `scripts/seed_guild_features.py`（沿用 `scripts/migrate_identity.py` 的 `--dry-run` 習慣與 `Entry.SCRIPT` 初始化）：
    - 用法：`python scripts/seed_guild_features.py --config <repo 外的 TOML 路徑> [--dry-run]`。
    - 從 repo 外的檔案讀值；路徑解析後落在 repo 工作目錄內就拒絕，避免真實值被 commit。
    - 以 pydantic 模型解析 TOML，缺欄位、型別錯、規則不是合法的正規表示式、生日日期不存在（如 2 月 31 日）都在寫入前中止。
    - 寫入前印出目標 `host:port/dbname` 與各表會寫入的列數，要求輸入庫名才繼續；沒有 TTY 時拒絕，不提供略過確認的旗標。測試直接呼叫內部函式並傳入確認回呼。
    - 同一個交易內，對檔案內每個有出現的功能：先刪除該伺服器該功能的列再插入；檔案內沒出現的功能與其他伺服器完全不動。要移除某功能的設定列，用手動 SQL，腳本不提供刪除。
    - 檢查資料庫版本在 head，否則中止（B-02 的檢查可用於 `Entry.SCRIPT`）。
  - 假值範例 `scripts/guild_features.example.toml`：用 `e2e/runner.py:42` 風格的假 ID（`91000000000010xx`）與假規則。
- 前端：無。

**依賴**：B-02（要有 migration 唯一做法與版本檢查）、A-01（共用 `runtime.py` 的必填檢查與 `instance.py`，避免同時改）。

**風險 / 實作注意**
- 現有規則內含 `(\S*|\s*)*` 這種巢狀量詞，在很長的訊息上可能造成正規表示式回溯爆炸。這次不改規則，行為要與現況一致；A-03 用一則長訊息驗證沒有明顯卡頓。規則本身的風險列為後續事項，不在這批卡片。
- 設定表建好但腳本還沒跑時，所有社群功能靜默關閉；啟動 log 的功能清單與部署步驟的驗證就是為了抓這個。
- 腳本寫入的是正式機資料庫，必須由人在正式機執行；調查階段與測試都只對暫時資料庫寫入。

### A-03 任何有設定的伺服器能用關鍵字防制與暱稱身分組

**使用者價值**：伺服器管理員（現階段是維護者）在資料庫設定後，該伺服器的成員說了禁語會被禁言，暱稱符合規則會自動得到身分組；沒設定的伺服器完全不受影響。

**範圍**
- 包含：`_meatball_guard`（`bot_event.py:295-340`，改名為不含社群用語的名稱）與暱稱身分組（`bot_event.py:674-686`）改讀 `guild_features`；`bot_event.py:296`、`:676` 的主伺服器判斷移除。
- 不包含：禁言秒數、警告訊息、違規計數維持現狀（常數）；`HAPPYCAMP_GUILD` 專屬的其他事件（成員加入、審核紀錄，A-01 已處理空值）。

**驗收條件**
- [ ] 【E2E】有 `keyword_guard` 列的伺服器，一般成員發出符合 `pattern` 的訊息：該成員被禁言 60 秒、頻道收到警告、資料庫的違規計數加一。
- [ ] 【E2E】`exempt` 身分組成員發同一則訊息：沒有禁言、沒有計數變化。
- [ ] 【E2E】`strict` 身分組成員發只符合 `strict_pattern` 的訊息：被處罰；一般成員發同一則訊息：不被處罰。
- [ ] 【E2E】擁有者與 bot 發同一則訊息：不被處罰。
- [ ] 【E2E】沒有 `keyword_guard` 列的伺服器內任何訊息：不處罰、沒有資料庫寫入。
- [ ] 【E2E】兩個伺服器各有不同設定時，各自套用自己的身分組與規則，不互相影響。
- [ ] 【E2E】有 `nickname_role` 列的伺服器，成員暱稱改成符合規則：得到該身分組；改回不符合：身分組被移除；沒有設定列的伺服器暱稱符合規則：沒有任何身分組變化。
- [ ] 【單元】優先順序：同時有豁免與嚴格身分組時，豁免優先；規則使用 `re.IGNORECASE`。

**實作設計**
- 後端：`bot_event.py` 的兩個監聽器開頭改成 `cfg = guild_features.keyword_guard(message.guild.id)`、`guild_features.nickname_role(after.guild.id)`，`None` 就 return；規則使用 `load` 時預先編譯的物件，不在每則訊息重編；`message.author.get_role(...)` 的判斷改成與設定列內的身分組集合比對。現況邏輯（`bot_event.py:298-314`）：擁有者豁免；豁免身分組→不處罰；嚴格身分組→用較寬的規則；其他→用基本規則；成立就禁言並記數。
- 順手修：`bot_event.py:331` 附近的 `log.exception()` 沒有訊息參數，實際發生例外時本身會再拋 `TypeError`，改成帶訊息。
- 前端：無。

**依賴**：A-02。

**風險 / 實作注意**
- 關鍵字防制是對成員處罰，漏掉豁免或誤判會直接影響人，所以驗收條件用 E2E 與單元兩層。
- 規則的回溯風險見 A-02 風險欄；用一則長訊息驗證沒有明顯卡頓（不是效能基準，只防明顯回歸）。
- `bot_event.py` 的 `_meatball_guard` 名稱改掉時，同步改呼叫處（`:277`）。

### A-04 任何有設定的伺服器能用分隔線、`/role count default` 名單與懲戒集中營

**使用者價值**：這三項在資料庫設定後可用；沒有設定的伺服器沒有懲戒集中營指令，也不會被加分隔線。

**範圍**
- 包含：`/role add`、`/role save`、`/role rsmove`（`command.py:127-185`）的分隔線身分組；`/role count default`（`command.py:79-84`）的名單；懲戒集中營（`command.py:358-380`）。主伺服器的取值改用 A-01 的 `main_guild_id()`。
- 不包含：`/role` 群組、`/registration`、`/party` 的註冊範圍（仍是 `happycamp_guild`，不變）；戶籍相關指令的主伺服器空值處理（A-01 已做）。

**驗收條件**
- [ ] 【E2E】`discord_commands` 情境：沒有 `jail_config` 列時，Fake Discord 的指令註冊紀錄裡沒有懲戒集中營（既不在全域，也不在任何伺服器）；加一列後重啟，它只註冊在那個伺服器。
- [ ] 【E2E】有 `jail_config` 列的伺服器，對成員執行：成員得到設定的身分組、設定的紀錄頻道收到警告、成員被移到設定的頻道、結束時身分組被移除；成員不在語音時不報錯。
- [ ] 【E2E】沒有設定列的伺服器直接叫用該指令（模擬 Discord 端指令殘留）：回「未啟用」，沒有加身分組、沒有發訊息。
- [ ] 【E2E】`HAPPYCAMP_GUILD` 為空時，`/role` 群組不註冊（不會變全域指令）。
- [ ] 【E2E】`/role add` 在有 `role_divider` 列的伺服器：被加身分組的成員同時得到分隔線身分組；沒有設定列：不加分隔線，也不報錯。
- [ ] 【E2E】`/role save` 與 `/role rsmove` 在主伺服器沒有 `role_divider` 列時回「找不到分隔線身分組」，不儲存也不刪除任何身分組；非擁有者被拒。
- [ ] 【整合】`/role count default`：有名單列時回傳名單內使用者的計數；沒有名單列時只查自己，不報錯。
- [ ] 【人工】維護者在正式機寫入設定後，三項指令與現況行為一致。

**實作設計**
- 後端：
  - 懲戒集中營：`@commands.user_command(name="懲戒集中營", guild_ids=jail_guilds)`（同一個 list 物件，見 A-02 指令註冊時機）；處理函式先 `cfg = guild_features.jail(ctx.guild.id)`，`None` 就回未啟用；其餘用 `cfg` 的身分組與兩個頻道取代 `command.py:363,370,372` 的常數。持續 20 秒、每 0.5 秒檢查一次維持常數。
  - 分隔線：`command.py:127-128` 改成 `guild_features.role_divider(ctx.guild.id)`；`:149-185` 兩個指令取主伺服器（`main_guild_id()`）的列，取不到就回現有的錯誤訊息。
  - 名單：`command.py:79-84` 改讀 `guild_features.role_count_default(ctx.guild.id)`；空時退回 `[ctx.author.id]`。
  - 以上取代掉 `command.py` 內與這三項相關的 `happycamp_guild[0]`（`:127,148,172`）。
- 前端：無。
- 測試：擴充 `FakeDiscord` 若尚未記錄指令註冊（`e2e/fake_discord.py` 的 REST 處理），新增記錄；改壞 `jail_guilds` 的就地填入（改成複製）時，第一條 E2E 必須變紅。

**依賴**：A-02。

**風險 / 實作注意**
- 懲戒集中營會移動語音成員，錯誤設定會影響人，所以指令註冊與處理函式的未啟用保護各有 E2E。
- 沒有熱重載：改設定列要重啟。
- `role` 群組空值時不註冊，是依 py-cord 2.8.1 原始碼的結論；測試是它的實測依據，升級 py-cord 時這條測試會抓到行為改變。

### A-05 生日訊息、人數紀錄、悄悄話轉發與彩蛋沒設定就關閉

**使用者價值**：公開部署者的 bot 不會在不認識的頻道發訊息或轉發悄悄話；維護者設定後與現況一致。

**範圍**
- 包含：`task.py:370-393` 的排程條件改成各自獨立的判斷；生日訊息每個設定列排一個任務；悄悄話轉發（`twitch_notify.py:91-94,159`）；彩蛋（`bot_event.py:366-377`）；啟動 log 內功能清單的這幾項。
- 不包含：刪除死碼（A-06）。

**驗收條件**
- [ ] 【E2E】`discord_commands` 情境以重新啟動並註冊排程（`FakeDiscord.restart(register_jobs=True)`）：沒有 `birthday_message` 列時排程中沒有生日任務；有兩列時有兩個任務，各用自己的頻道、月日時分。
- [ ] 【整合】觸發某列的生日任務：訊息發到那一列的頻道，內容是那一列的文案；頻道不存在時記 warning，不拋例外中斷排程。
- [ ] 【E2E】`USER_COUNT_RECORDING=false`（預設）時沒有每日人數紀錄任務；設 `true` 時有；與 bot 帳號 ID 無關。
- [ ] 【E2E】沒設 `TWITCH_WHISPER_CHANNEL_ID` 時收到 Twitch 悄悄話事件：不發任何 Discord 訊息；設了：發到該頻道。
- [ ] 【E2E】沒設彩蛋兩個鍵時，頻道內 `!azusa` 沒有回應；設了：回應使用設定的 bot 帳號並使用設定的頁尾，內容不含寫死的指令連結。
- [ ] 【人工】維護者在正式機設定後，生日、人數紀錄、悄悄話與彩蛋與現況一致。

**實作設計**
- 後端：
  - `task.py:370` 的 `bot.user.id == <特定帳號>` 整段拿掉：人數紀錄（`:384-393`）改成 `if get_settings().USER_COUNT_RECORDING`；生日改成對 `guild_features.birthdays()` 的每一列 `add_job(self.birthday_task, "cron", id=f"birthday_{guild_id}", args=[guild_id], month=…, day=…, hour=…, minute=…, misfire_grace_time=60)`。`birthday_task(guild_id)` 從設定列取頻道與文案；頻道不存在時 `log.warning` 後 return（取代現況的 `assert`）。
  - `twitch_notify.py:26` 的 `DEFAULT_TWITCH_CHANNEL` 移除；`_default_channel` 讀 `TWITCH_WHISPER_CHANNEL_ID`，`None` 就回 `None`，`on_whisper` 已有 `channel is None` 就 return。
  - `bot_event.py:366-377`：條件改成 `EASTER_EGG_BOT_ID` 有設，`self.bot.get_user` 用設定值，頁尾用 `EASTER_EGG_FOOTER`，說明文字內的指令連結改成純文字。
- 前端：無。

**依賴**：A-02（生日設定列）、A-03（同改 `bot_event.py`）。

**風險 / 實作注意**
- 現況的 bot 帳號條件也同時避免了「測試用 bot 共用資料庫時重複發生日訊息」。改成設定列之後，這個保護來自「開發環境的資料庫是另一個 instance，沒有設定列」（本機開發資料庫與正式機是不同的 instance）；若有人把測試 bot 指到正式資料庫，會發出重複的生日訊息。部署手冊註明。
- 生日任務在啟動時註冊，所以新增設定列要重啟才會排程。

### A-06 repo 內不含真實 ID，死碼移除

**使用者價值**：repo 公開時，目前的檔案內容不含任何真實 Discord ID 與使用者名稱。

**範圍**
- 包含：`docs/tickets/twitch-bot-process-split.md:10,240,277`、`tests/dashboard/test_channel_forward.py:158`、`scripts/scratch/sql_scratch.py:38` 的真實 ID 換成假值；`bot_event.py:60-70`（`check_event_stage`、`get_playing_ow2`）、`task.py:725-732`（`new_years_eve_task`）與註解中帶 ID 的區塊（`bot_event.py:382-392,550-565,693`、`debug.py:187,286-287`）刪除；`debug.py:148-159` 的測試指令內 3 個寫死 ID；`command.py:48` 的 TRPG 選項名稱內的維護者名字。
- 不包含：git 歷史（已定案不重寫）；`.env.development`（不在版控）；`domalyze.net` 預設網域。

**驗收條件**
- [ ] 【整合】新增一個測試，掃描追蹤中的檔案內容，出現 17～20 位連續數字且不在允許的假值範圍（`9` 開頭的 `91000000000010xx` 系列與測試專用範圍）就失敗；允許清單內容寫在測試裡。
- [ ] 【整合】`test_snowflake_ids_above_2_53_survive` 仍然使用大於 2^53 的假值並通過。
- [ ] 【整合】全部測試與 E2E 通過。
- [ ] 【人工】維護者用自己持有的真實 ID 清單在整個 repo 搜尋，零命中。

**實作設計**
- 後端：直接替換與刪除。`debug.py:148-159` 的測試指令：先 `grep` `MySelectMenusView` 的使用處，只有這個指令用就刪除指令與其 view；另有用處則把 3 個寫死的值改成指令選項。`command.py:48` 的選項名稱去掉維護者名字，改成中性的名稱（`劇情開始：米爾`）；這是使用者看得到的字串變化，列在預設清單。
- 掃描測試：只掃 `git ls-files` 列出的檔案，避免掃到 `.venv` 與 `.env.development`。
- 前端：無。

**依賴**：A-03、A-04、A-05（它們已改完同一批檔案，避免重複改）。

**風險 / 實作注意**
- 掃描測試對測試內的假 snowflake 容易誤報，允許清單要涵蓋 `tests/` 內現有的假 ID 範圍（實作者先列出現有的 17～20 位數字再決定範圍）。
- `tests/` 其他 17～20 位數字是否都是假值，調查階段沒有逐一比對；實作者開工時逐一確認。

## 部署與回退

只對 B-01、B-02、A-02 的正式機人工步驟寫順序；其餘卡片只動程式，沒有正式機資料庫步驟。

```mermaid
flowchart TD
    S1[1 備份正式資料庫] --> S2[2 取 schema-only dump，與 model 比對差異]
    S2 --> S3[3 stamp 標成起點]
    S3 --> S4[4 環境檔補 OWNER_IDS 等新鍵]
    S4 --> S5[5 upgrade head：建 7 張設定表]
    S5 --> S6[6 seed 腳本寫入設定]
    S6 --> S7[7 部署新版程式並重啟兩個 service]
    S7 --> S8[8 檢查啟動 log 的功能清單]
```

- 步驟 1～3 只在第一次導入 migration 時做；之後每次部署從 5 開始，沒有新 migration 就略過。
- 為什麼設定表要先建、設定要先寫，才部署程式：
  - 程式先上、設定表還沒建：B-02 的版本檢查讓兩個 process 都以 `StartupError` 結束並提示先跑 `upgrade head`；systemd 的 `Restart=on-failure` 在 `StartLimitBurst` 內重試（`docs/deploy-twitch-split.md`），次數用完停止，補跑 migration 後要 `systemctl reset-failed` 再啟動。bot 在這段時間離線。
  - 表建了、設定沒寫：bot 照常啟動，但關鍵字防制、暱稱、懲戒集中營、生日等全部靜默關閉。步驟 8 的功能清單用來抓這個，所以要在步驟 8 確認每項都是預期的啟用狀態。
  - 新鍵沒補：`OWNER_IDS` 缺值時 bot 啟動失敗（預期）；其他新鍵缺值只是功能關閉。
- 回退：
  - 重新部署上一版程式即可。舊程式不讀新表也不讀新環境變數，它們留著無害，環境檔的新鍵也不必刪。
  - 不要 `downgrade` A-02 的 migration，除非確實要丟掉設定表；設定列可以由 repo 外的檔案重新寫入。
  - 回退到導入 migration 之前的版本（舊程式啟動時 `create_all`）時，版本表與設定表是多出來的，不影響舊程式。
- 本機與正式機的資料庫同名，所有 migration 與 seed 指令執行前都先看印出的主機。

## 開工前待決

### 預設清單

沒意見就照這樣，只回要改的。

- A-03：關鍵字防制的處罰（禁言 60 秒、警告訊息、違規計數）維持常數，不放進設定表。
- A-03：改名後的功能名稱用「關鍵字防制」（`keyword_guard`），程式與文件不再出現原本的社群用語。
- A-04：`/role` 群組、`/registration`、`/party` 與 RPG、TRPG、VIP 仍只在主伺服器註冊；`/role count default` 與分隔線讀資料庫但可用範圍不變。
- A-04：懲戒集中營的持續時間（20 秒）與移動頻率維持常數。
- A-05：生日訊息每個設定列的文案、頻道、月日時分都在資料庫；排程時區沿用現有排程器的時區。
- A-05：頻道不存在時生日任務記 warning 後略過，不再用 `assert` 中斷任務。
- A-01：多個擁有者時 `owner_mention` 把所有擁有者的提及以空格連接。
- A-02：設定寫入腳本不提供刪除功能，要移除設定列時用手動 SQL。
- A-02：沒有熱重載，改設定後重啟 bot。
- A-06：TRPG 選項名稱去掉維護者名字，改成「劇情開始：米爾」。
- A-06：`debug.py` 的測試指令若只有它自己使用就刪除。
