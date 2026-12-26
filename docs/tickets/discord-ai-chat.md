# Discord AI 對話任務拆解

規格：[discord-ai-chat-spec.md](../spec/discord-ai-chat-spec.md)

## 現況與前提
- 技術棧：Discord bot 是 py-cord（主 process 的主 loop），伺服器管理後台與 ops console 的後端是 FastAPI（`starServer/dashboard/`），跑在同一個 process 的 `WebsiteThread`、自己的 event loop；前端在另一個 repo `D:/github/domalyze_frontend`（Next.js）。DB 是 PostgreSQL，model 在 `starlib/database/postgresql/models.py`，repository 是 `client.py` 的 `sqldb`（thread-local session）。AI 用 Pydantic AI（`pydantic-ai-slim[google]`，鎖定 2.59.0）＋ Gemini。
- 既有相關機制：
  - **AI**：只有 LINE 防詐用的 `starlib/starAgent_line.py`（`GoogleModel("gemini-3.6-flash")`、key 取自 `sqldb.get_access_token(APIType.Google, 5)`，在 import 時建立；`GoogleModelSettings` 有定義但沒有傳進 model）。舊的「.」AI 聊天（`starDiscord/cmds/bot_event.py` 的 `ai_trigger`）已註解掉，留下死碼：`bot_event.py` 的 `ai_access_guilds`、`starDiscord/cmds/owner.py` 的 `/resetaichat`（呼叫不存在的 `sclient.starai`）、`README.md` 列的 `starAI.py`、`starAgent.py`。
  - **訊息處理**：`bot_event.py` 的 `on_message` 依序做：非 owner 的 @bot 回報（`DiscordBot.mentioned`，送到 `MENTIONED_CHANNEL`）、@everyone 回報、DM 轉發後 return、訊息剛好等於 `bot.user.mention` 時回 `about_embed()` 後 return、貢丸防制。沒有任何「回覆 bot 訊息」的偵測。
  - **定時通知**：`DiscordBot.edit_notify_channel` 拿頻道 `last_message_id`，作者是 bot 才編輯，否則重發。定時種類是 `NotifySpec.scheduled` 為真的 `WeatherForecast`、`ApexRotation`（`starServer/dashboard/notify_fields.py`）。
  - **後台寫入**：驗證、條件式寫入與衝突處理寫在各 FastAPI handler（`channel_notifies.py`、`community_notifies.py`、`dynamic_voice.py`、`settings.py`）。衝突偵測不用版本欄位，而是 `sqldb.*_if(original, values)` 在 SQL 的 WHERE 比對打開表單時的值，rowcount 0 時讀 `*_fresh` 回 409 `conflict`（`conflict.py`）。可重用的純規則：`validity.py`（`channel_invalid_reason`、`role_invalid_reason`）、`notify_fields.py`、`notify_input.py`（但 raise `DashboardError`、`validate_fields` 經 `on_guild` 走 `bot.submit`）；`starlib/notify_settings.py`（帳號解析、社群推播寫入、YouTube push）、`starlib/dynamic_voice.py`、`starlib/auto_timeout.py`。`starDiscord`、`starlib` 目前不 import `starServer`。
  - **共用服務的先例**：`starDiscord/ticket_lobby.py` 的 `save_lobby` 由後台與 `/ticket setup` 共用，丟自己的 `LobbyError`／`LobbyConflict`，由呼叫端轉成自己的回應；需要 Discord 物件的放 `starDiscord`，純規則放 `starlib`。
  - **權限**：後台以伺服器層級判斷（`guilds.py` 的 `_member_perms`，讀 bot 的成員快取）；`Member.guild_permissions` 已涵蓋擁有者與 Administrator。指令多用頻道層級的 `has_permissions`，`/server setting` 用 `has_guild_permissions`。
  - **ops console**：`starServer/dashboard/ops*.py`，權限一律 `ops.require_bot_owner`（403 `not_bot_owner`）；`starServer/dashboard/__init__.py` 用 `pkgutil.iter_modules` 自動 include 模組的 `router`。後台呼叫 bot 用 `await asyncio.wrap_future(bot.submit(coro))`，DB 用 `db.run_db`。刪 Discord 訊息的先例是 `polls_actions.py` 的 `_delete_message`。前端：`components/dashboard/ops/ops-tabs.tsx` 的 `TABS`、`app/dashboard/ops/<section>/`、`lib/dashboard-ops-*.ts`（各附 `.test.ts`）。
  - **指令慣例**：cog 繼承 `Cog_Extension`，`starDiscord/cmds/` 每個檔自動載入；`SlashCommandGroup("channel", "<中文說明>", name_localizations=ChoiceList.name("channel"))`，名稱的中文在 `database/command_name.json`。只允許發起者操作的 View 先例：`starDiscord/uiElement/view.py` 的 `OwnerOnlyView`、`ConfirmView`。
  - **排程與保留期**：`starDiscord/cmds/task.py` 的 `on_ready` 註冊 job（`debug_mode` 時不註冊）；30 天保留的先例是 `starlib/twitch_enforcement.py`（`RETENTION_DAYS`、`_cutoff()`、`purge_expired()`，每天 04:10 的 `purge_twitch_enforcement_log`）。時區：`starlib.utils.nowtz()` 是固定 +8。
  - **快取**：同一個 process，後台改完直接更新 bot 的記憶體狀態（例：`settings.py` 寫完呼叫 `sqldb.refresh_voice_time_counter_cache()`）。`starlib/database/postgresql/cache.py` 有 `TTLCache`。
  - **Minecraft 伺服器**：`starDiscord/cmds/owner.py` 的 `/mcserver` 指令群組只註冊在 `starlib/instance.py` 的 `mcserver_guilds`（啟動時從 DB 讀）。`panel`（`starDiscord/uiElement/view.py` 的 `McServerPanel`）經 `mcsm_api`（`starlib/providers/general/others.py` 的 `McsManagerAPI`）啟動、停止、更新實例，權限是伺服器層級 Manage Channels 或 bot 擁有者（`starDiscord/checks.py` 的 `mcserver_operator`）。`McsManagerAPI` 是同步的 `requests`（每個請求逾時 15 秒），啟動與停止只送出指令，面板每 10 秒查一次狀態、最多 20 次。`quary`（查任意 IP）與 `list`（掃區網）不經 MCSM。實例設定的寫入端點是 `PUT /api/protected_instance/instance_update`（一般使用者的 key 可用，每 3 秒限一次；沒帶的欄位保留原值）；bot 目前沒有呼叫它。
  - **回報頻道**：`DiscordBot.error` 送 `ERROR_REPORT`，`_report_channel(channel_id, purpose)` 會處理頻道不存在。
  - **DB 遷移**：沒有遷移工具；`create_sqldb()` 對所有 model 的 schema 執行 `CREATE SCHEMA IF NOT EXISTS` 後 `create_all`，新表與新 schema 自動建立，既有表加欄位要手動 `ALTER TABLE`。
  - 改由 migration 管理，見 `public-ready-config.md` B-01。
  - **測試**：`tests/<功能>/`，`repo` fixture 包外層交易；後台測試用 `dashboard_env`，ops 測試用 `FakeBot` 掛在 `sclient.bot`（`tests/dashboard/test_ops_system.py`）；假憑證在 `tests/helpers/seed.py`。Pydantic AI 測試用它自帶的 `TestModel`／`FunctionModel` 搭配 `agent.override(model=...)`，不打真的 Gemini。
- 這次會動到的既有部位：
  - 後端：`starDiscord/cmds/bot_event.py`、`owner.py`、`task.py`；`starServer/dashboard/validity.py`、`notify_fields.py`、`notify_input.py`、`channel_notifies.py`、`community_notifies.py`、`dynamic_voice.py`、`settings.py`；`starlib/database/postgresql/models.py`、`schemas.py`；`database/command_name.json`；`tests/helpers/seed.py`；`README.md`。新增 `starlib/ai_chat/`、`starDiscord/ai_chat/`、`starDiscord/setting_changes/`、`starDiscord/cmds/ai_chat.py`、`starDiscord/cmds/memory.py`、`starServer/dashboard/ops_ai*.py`。
  - 前端：`components/dashboard/ops/ops-tabs.tsx`；新增 `app/dashboard/ops/ai/`、`components/dashboard/ops/ops-ai-*.tsx`、`lib/dashboard-ops-ai*.ts`。
- 已定案的技術前提：
  - 只做 Discord 端，沿用 Pydantic AI 與 Gemini；開放與否由 bot 擁有者以 per-guild 開關決定，取代 `ai_access_guilds`。
  - 用對話改設定沿用後台的權限（伺服器層級）、欄位驗證與衝突規則。做法是把後台 handler 裡的寫入流程抽成 `starDiscord/setting_changes/` 的共用服務，後台與 AI 都呼叫它，後台對外行為不變。
  - 測試與正式環境的 AI key、對話紀錄與記憶分開：key 存在各自的 DB 的 `credentials`，兩個環境本來就是不同的 PostgreSQL instance。
  - 新 slash command 英文名稱＋`command_name.json` 的中文 localization。
  - AI 的資料每個關注點各開一張新表（新 schema `ai_chat`）。屬於單則對話紀錄本身的資料例外，加在 `ai_message_log`（A-20～A-22），部署前手動 `ALTER TABLE`。
  - 主動插話：每個伺服器每分鐘最多判斷一次，從該伺服器有新訊息、不在冷卻中的插話頻道裡挑新訊息最多的一個交給 Gemini 判斷。
  - 成員記憶用獨立的抽取呼叫，輸入只有觸發訊息與它回覆的那則 bot 訊息，模型看不到頻道裡其他人的訊息。
  - 上線順序：A-06（上限）上線前只開測試伺服器；A-06 上線後再依 bot 擁有者提供的清單開正式伺服器。

## 實作順序總覽

| # | 卡號 | 進度 | 標題 | 依賴 | 並行組 | 備註 |
|---|---|---|---|---|---|---|
| 1 | A-01 | 全部完成 | [共用] 設定寫入規則：把頻道／身分組驗證、通知種類表與設定錯誤型別搬出後台 | 無 | — | A-02、A-07、A-11～A-14 依賴 |
| 2 | A-02 | 實作完成 | 開放 AI 的伺服器裡，成員 @bot 或回覆 bot 就能跟星羽對話 | A-01 | — | 骨架切片；定義 AI 管線的各個接縫 |
| 3 | A-03 | 實作完成 | bot 擁有者能在 ops console 開關伺服器與頻道的 AI、封鎖成員 | A-02 | B | 建立 ops console 的 AI 分頁 |
| 4 | A-04 | 實作完成 | 對話紀錄保存 30 天，成員第一次對話時收到告知 | A-02 | B | |
| 5 | A-05 | 實作完成 | 管理員能用 `/ai persona` 補充本伺服器的人格說明 | A-02 | B | 建立 `/ai` 指令群組 |
| 6 | A-06 | 實作完成 | 用量超過每伺服器每日上限或每人 rate limit 時出現 ⏳，bot 擁有者能看用量、調上限 | A-02、A-03 | C | |
| 7 | A-07 | 實作完成 | 有 Manage Server 的成員能用對話修改人格微調（提案、確認、套用） | A-01、A-05 | C | 定義提案框架，A-11～A-14、A-16 依賴 |
| 8 | A-08 | 實作完成 | bot 記得成員本人說過關於自己的事，跨伺服器共用並守隱私規則 | A-04 | C | |
| 9 | A-09 | 實作完成 | bot 擁有者能在 ops console 瀏覽對話紀錄、刪除 bot 的回覆 | A-03、A-04 | C | |
| 10 | A-10 | 實作完成 | 被 safety 擋下的對話會記成可疑事件、通知回報頻道，並可在 ops console 查看 | A-03 | C | |
| 11 | A-11 | 實作完成 | 有 Manage Channels 的成員能用對話新增、修改、刪除頻道通知 | A-07 | D | |
| 12 | A-12 | 實作完成 | 有 Manage Channels 的成員能用對話新增、修改、刪除社群推播 | A-07 | D | |
| 13 | A-13 | 實作完成 | 有 Manage Channels 的成員能用對話設定、移除動態語音大廳 | A-07 | D | |
| 14 | A-14 | 實作完成 | 有 Manage Server 的成員能用對話修改語音時數統計與自動禁言 | A-07 | D | |
| 15 | A-15 | 實作完成 | 成員能用 `/memory` 查看、刪除、關閉自己的記憶 | A-08 | D | |
| 16 | A-16 | 未完成 | 管理員能指定插話頻道，bot 在那裡有理由時主動插話 | A-06、A-07、A-08 | D | |
| 17 | A-17 | 實作完成 | bot 擁有者能在 ops console 查看、刪除任一成員的記憶 | A-03、A-15 | — | |
| 18 | A-18 | 實作完成 | 成員能用對話查 Minecraft 伺服器狀態，有權限的人能啟動、停止、更新 | A-07 | — | 只在 `mcserver_guilds` |
| 19 | A-19 | 實作完成 | 有權限的人能用對話開關 Minecraft 伺服器的自動啟動與自動重啟 | A-18 | — | 只在 `mcserver_guilds` |
| 20 | A-20 | 部分完成 | bot 擁有者能在對話紀錄看到每則回覆的失敗原因、用量、耗時與當時的設定版本 | A-09 | — | 部署前 `ALTER TABLE` |
| 21 | A-21 | 部分完成 | bot 擁有者能在對話紀錄看到每則回覆呼叫了哪些 tool | A-20 | — | 部署前 `ALTER TABLE` |
| 22 | A-22 | 部分完成 | 話題結束後自動分析，bot 擁有者能在 ops console 看到每段話題的結果 | A-21 | — | 部署時停 bot 跑 SQL |
| 23 | A-23 | 部分完成 | bot 擁有者能依問題類別與設定版本比較話題分析，並點進原始對話 | A-22 | — | |
| 24 | A-24 | 實作完成 | 成員跟星羽說好的稱呼、語氣與梗，隔天仍照著做 | A-08、A-15 | — | 新增表；與 A-25、A-26 一起部署 |
| 25 | A-25 | 實作完成 | 成員能在 `/memory` 查看、刪除相處方式 | A-24 | — | |
| 26 | A-26 | 部分完成 | bot 擁有者能在 ops console 查看、刪除成員的相處方式 | A-24、A-17 | — | 含前端 |
| 27 | A-27 | 未完成 | 星羽被鬧時接得住梗又不跑掉角色 | 無 | — | 只改 `persona.md` |
| 28 | A-28 | 部分完成 | bot 擁有者能在 ops console 幫成員新增、修改相處方式 | A-24、A-26 | — | 含前端 |

並行組內的卡動到的檔案互不重疊，例外是 `models.py` 與 `database/command_name.json`：各卡只新增自己的 model class 或指令名稱項目，git 衝突只會是相鄰新增，合併時兩邊都留。

```mermaid
graph LR
  A01[A-01 共用] --> A02[A-02 骨架]
  A01 --> A07
  A02 --> A03[A-03 開關封鎖] & A04[A-04 紀錄] & A05[A-05 /ai persona]
  A03 --> A06[A-06 上限] & A09[A-09 紀錄頁] & A10[A-10 可疑事件]
  A02 --> A06
  A04 --> A08[A-08 記憶] & A09
  A05 --> A07[A-07 提案]
  A07 --> A11[A-11 頻道通知] & A12[A-12 社群推播] & A13[A-13 動態語音] & A14[A-14 基本設定] & A16
  A08 --> A15[A-15 /memory] & A16[A-16 主動插話]
  A06 --> A16
  A15 --> A17[A-17 記憶頁]
  A03 --> A17
  A09 --> A20[A-20 版本與用量]
  A20 --> A21[A-21 tool 紀錄]
  A21 --> A22[A-22 話題分析]
  A22 --> A23[A-23 比較]
  A07 --> A18[A-18 Minecraft]
  A18 --> A19[A-19 實例設定]
  A08 --> A24[A-24 相處方式]
  A15 --> A24
  A24 --> A25[A-25 /memory 相處方式] & A26[A-26 相處方式頁]
  A17 --> A26
  A27[A-27 接梗範例]
  A24 --> A28[A-28 後台編輯相處方式]
  A26 --> A28
```

## 任務卡

### A-01 [共用] 設定寫入規則：把頻道／身分組驗證、通知種類表與設定錯誤型別搬出後台

**使用者價值**：A-02（定時通知頻道判斷）、A-07（提案框架的錯誤型別）、A-11～A-14（各設定的共用寫入服務）都要用後台的驗證規則，但 `starDiscord` 不 import `starServer`，而且後台之後要拆成獨立專案。先把規則搬到 bot 端能用的位置，四張設定卡才能並行，不會同時去搬同一批檔案。

**範圍**
- 包含：搬移 `validity.py`、`notify_fields.py` 與 `notify_input.py` 中與 HTTP 無關的部分；定義設定寫入服務共用的錯誤型別；後台改成 import 新位置。
- 不包含：各設定的寫入流程抽取（A-11～A-14 各自處理）。

**驗收條件**
- [x] `starlib/guild_validity.py` 提供 `channel_invalid_reason`、`role_invalid_reason`，`starlib/notify_fields.py` 提供 `NotifySpec`、`CHANNEL_SPECS`、`COMMUNITY_SPECS`、`parse_key`、`channel_spec`、`community_spec`、`field_names`、`Fields`、`fields_problem`、`MESSAGE_MAX_LENGTH`，行為與搬移前相同。
- [x] `starServer/dashboard/validity.py`、`notify_fields.py` 刪除，所有 import 改到新位置；`notify_input.py` 留下 `to_id`、`parse_fields`、`validate_fields` 等 HTTP 輸入轉換，底層改呼叫 starlib。
- [x] `starDiscord/setting_changes/errors.py` 的三個錯誤型別有單元測試覆蓋屬性與 `deleted` 判斷。
- [x] 既有呼叫端行為不變：`uv run pytest tests/dashboard tests/notifies tests/dynamic_voice` 全數通過，測試只改 import 路徑；`e2e/scenarios/api.py` 的 import 改到新位置。

**實作設計**
- 後端：
  - `starServer/dashboard/validity.py` → `starlib/guild_validity.py`，內容不變（模組 docstring 改寫成「必須在 bot 的事件迴圈上呼叫」，不再提 `access.on_guild`）。
  - `starServer/dashboard/notify_fields.py` → `starlib/notify_fields.py`，內容不變。
  - `notify_input.py` 新增純函式 `fields_problem(guild, spec, fields) -> tuple[str, str] | None`（自訂文字長度、頻道、身分組依序檢查，回 `(欄位, 原因)`），`validate_fields` 改成 `on_guild(guild_id, lambda g: fields_problem(g, spec, fields))` 後轉 `DashboardError`；`fields_problem`、`MESSAGE_MAX_LENGTH`、`field_names`、`Fields` 型別搬到 `starlib/notify_fields.py`，`notify_input.py` 從那裡 import（A-11、A-12 的共用服務都要用 `field_names` 與 `Fields`）。
  - 新增 `starDiscord/setting_changes/__init__.py`、`errors.py`。
- 介面：
  - `class SettingError(Exception)`：`code: Literal["invalid_field", "invalid_request"]`（必填、無預設，對應後台現在回的錯誤碼）、`field: str | None`、`reason: str`（中文，給 AI 提案顯示；`invalid_field` 時與後台的 reason 同一套字串）。
  - `class SettingConflict(SettingError)`：建構子 `SettingConflict(current: dict[str, Any] | None)`，`deleted` 屬性為 `current is None`；`code` 固定 `"invalid_request"`、`field` 為 None、`reason` 固定「設定已被變更」（三者由建構子填入，呼叫端不傳；後台依型別轉 409，不讀 `code`）。用在條件式更新、刪除 rowcount 為 0。
  - `class SettingExists(SettingError)`：建構子 `SettingExists(current: dict[str, Any] | None = None, existing: Sequence[str] = ())`；`current` 在社群推播是 `{種類鍵: {欄位: 值}}`，`existing` 是社群推播的已存在種類鍵，其他設定為空；`code`、`field`、`reason`（「設定已存在」）同樣由建構子填入。用在新增遇到已存在。
  - 呼叫端約定：`setting_changes` 底下的服務只丟這三種錯誤（加上無法預期的例外）；後台由 `starServer/dashboard/setting_errors.py` 的 `setting_error_to_http` 一處轉換：`SettingConflict` 轉 409 `conflict`、`SettingExists` 轉 409 `already_exists`（帶 `current`，有 `existing` 時一併帶上）、其他 `SettingError` 轉 400 `code`：`invalid_field` 帶 `field` 與 `reason`，`invalid_request` 只帶 `field`（與現行回應相同，不帶 reason）。
  - `guild_validity` 的函式讀 Discord 快取，必須在 bot loop 上呼叫。

**依賴**：無

**風險 / 實作注意**：`tests/dashboard/test_preview.py` 開頭 import `notify_fields`，要改到新位置；它讀原始碼比對的是 `task.py`、`bot_event.py`、`bot.py`，不受搬檔影響。
- `validate_fields` 先單獨檢查自訂文字長度，再 `on_guild(fields_problem)`：長度檢查留在 `on_guild` 之前，bot 未 ready 或不在伺服器時訊息過長仍回 400 `invalid_field`，後台行為完全不變。長度規則抽成 `starlib/notify_fields.py` 的 `message_problem(fields)`，`fields_problem` 與 `validate_fields` 共用。
- `channel_notifies.py`、`community_notifies.py`、`test_notify.py` 直接從 `starlib.notify_fields` import `field_names`，`notify_input` 不 re-export。

**進度**：全部完成（2026-12-10）
- commit：0ffad796..daafa290
- 未驗：獨立審查；完整 CI 待合併回 main 前；`tests/setting_changes` 兩檔有 ruff I001（驗收測試檔，交寫測試的 agent 修）

### A-02 開放 AI 的伺服器裡，成員 @bot 或回覆 bot 就能跟星羽對話

**使用者價值**：第一次端到端跑通：Discord 訊息 → 判斷觸發 → 組 context → Gemini → 回覆。驗證 Pydantic AI 2.59 的 Gemini 串接、safety 錯誤的辨識、在 bot loop 上呼叫模型的效能，並定下其他卡要填的接縫。

**範圍**
- 包含：觸發判斷、伺服器開關（資料表與記憶體快取，先用 SQL 開）、context 組合、角色基本設定、回覆、❌ reaction、接縫的 no-op 預設、移除舊 AI 死碼。
- 不包含：ops console 開關、頻道關閉、封鎖（A-03）；對話紀錄與告知（A-04）；人格補充（A-05）；上限與 ⏳（A-06）；提案（A-07）；記憶（A-08）；可疑事件（A-10）；主動插話（A-16）。

**驗收條件**
- [x] 開放 AI 的伺服器裡，在一般頻道 @bot 說「你好」：bot 在同一頻道回覆該訊息，回覆不 ping 任何人。
- [x] 回覆 bot 的訊息（不論是否 ping）：bot 接著回應，內容延續整條回覆鏈；回覆 bot 發的開台通知同樣會觸發。
- [x] 只 @bot 不帶文字：bot 以對話回應，不出現介紹 embed。
- [x] 未開放 AI 的伺服器裡 @bot、只 @bot、回覆 bot：行為與改版前相同（只 @bot 回介紹 embed，其他不回應）。
- [x] 其他 bot 或 webhook 發出 @bot 的訊息：bot 不回應。
- [x] 在天氣預報、Apex 地圖輪替的定時通知頻道 @bot 或回覆 bot：bot 不回應、不加 reaction、不回介紹 embed。
- [x] 模型回傳 API 錯誤、額度用盡或被 safety 擋下：觸發訊息出現 ❌，沒有文字回覆，不重試；唯一例外是模型暫時不可用（503）時重試一次。
- [x] 非 owner 的 @bot 在 AI 有回覆或加上 ⏳／❌ 時不送到提及回報頻道，其他情況（未開放 AI 的伺服器、定時通知頻道、被封鎖的成員、bot 不能發言）照常送；@everyone 回報與 DM 轉發不變；happycamp 開放 AI 後，貢丸防制對 @bot 的訊息照樣生效。

**實作設計**
- 資料：
  - `schemas.py` 新增 `AIChatSchema`（schema `ai_chat`）。
  - `ai_guild`：`guild_id` bigint PK、`enabled` bool、`updated_at` timestamptz。
  - 正式與本機 DB 各插入一組 `Credential(type=Bearer_Token, source=APIType.Google, source_seq=6, client_name="discord_ai_chat")` 與 `AccessToken`；`tests/helpers/seed.py` 的 `_CREDENTIALS` 加同一列。部署說明寫在卡上（INSERT SQL）。
- 後端：
  - `starlib/ai_chat/model.py`：`chat_model() -> GoogleModel`，第一次呼叫才讀 key 建立並快取（不在 import 時查 DB）；`GoogleModelSettings` 的 safety 一律 `BLOCK_ONLY_HIGH`（使用者決定），`model_settings()` 回傳它。所有 agent 都經 `model.py` 取得模型（`chat_model()`；記憶抽取用 `memory_model()`），不在別處建 `GoogleModel`。
  - `starlib/ai_chat/persona.md`：星羽的共用角色設定，bot 擁有者撰寫，不進 repo，部署時手動放到正式機；repo 附範本 `persona.example.md`。
  - 接縫（各卡填實作，A-02 先寫 no-op 預設與型別）。全部是同步函式，標「讀記憶體」的可直接在 bot loop 呼叫，其餘放 `asyncio.to_thread` 並在 `finally` 呼叫 `sqldb.release_session()`：
    - `starlib/ai_chat/access.py`：`load()`（bot ready 時從 DB 載入）、`guild_enabled(guild_id) -> bool`（讀記憶體，A-02 實作）、`set_guild_enabled(guild_id, enabled)`（寫 DB 再更新記憶體，A-02 實作，A-03 使用）、`channel_enabled(channel_id) -> bool`（讀記憶體，預設 True，A-03 實作）、`user_blocked(user_id) -> bool`（讀記憶體，預設 False，A-03 實作）。
    - `starlib/ai_chat/quota.py`：`check(guild_id, user_id) -> Literal["ok", "limited"]`（讀記憶體，預設 ok）、`check_guild(guild_id) -> Literal["ok", "limited"]`（給主動插話用）、`record(guild_id, user_id: int | None, tokens: int, *, count_call: bool)`（DB；`count_call` 為真時 `calls` 加一，有回覆的主回覆與主動插話傳 True，記憶抽取與沒有回覆的觸發傳 False）、`record_key_calls(calls: int)`（DB；只累加整把 key 的呼叫次數）。A-06 實作。
    - `starlib/ai_chat/log.py`：`record_exchange(ex: Exchange)`（DB，預設 no-op，A-04 實作）。`Exchange` 是 frozen dataclass：`guild_id`、`channel_id`、`kind: Literal["reply", "proactive"]`、`trigger_message_id`、`trigger_author_id`、`trigger_content`、`trigger_at`、`reply_message_id | None`、`reply_content | None`、`outcome: Literal["replied", "limited", "error", "safety_blocked"]`。
    - `starlib/ai_chat/notices.py`：`NoticeKind = Literal["log_retention", "memory_hint"]`；`take_notices(user_id, candidates: set[NoticeKind]) -> list[str]`（DB；回傳該成員從沒看過的告知文字並標記為已看過，預設回空串列，A-04 實作）。
    - `starlib/ai_chat/persona.py`：`shared_persona()` 回 `persona.md` 全文、`get_supplement(guild_id)`（A-05）；接在一起的文字由 `prompt.persona_block` 組。
    - `starlib/ai_chat/memory.py`：成員資料的唯一入口 `read(user_id, guild_id, use)`；`starlib/ai_chat/extraction.py`：`async extract(speaker_id, guild_id, text, replied_bot_text, *, said_at) -> bool`（回傳這次是否寫入了新內容）。A-08 實作。
    - `starDiscord/ai_chat/safety.py`：`async report_blocked(bot, event: BlockedEvent)`（預設 no-op，A-10 實作）。`BlockedEvent`：`guild_id`、`channel_id`、`user_id | None`、`kind`、`trigger_message_id`、`context: str`（送給模型的完整對話文字）、`detail: str`。
    - `starlib/ai_chat/proactive_channels.py`：`load()`、`is_proactive_channel(channel_id) -> bool`（讀記憶體，預設 False，A-16 實作）。
    - `starlib/ai_chat/scheduled.py`（A-02 實作）：`is_scheduled_channel(guild_id, channel_id) -> bool`，判斷頻道是否為任一 `channel_spec(type).scheduled` 為真的 `notify_channel` 列的頻道。以伺服器為單位快取 60 秒（`TTLCache`），沒命中時在 thread 查 DB；種類判斷用 A-01 的 `starlib.notify_fields`，不另寫種類清單。A-16 與 `/ai channels` 共用。
  - 啟動：`starDiscord/ai_chat/lifecycle.py` 的 `async on_ready()` 依序在 thread 呼叫 `access.load()`、`quota.load()`、`proactive_channels.load()`（`quota.load` 在 A-02 是 no-op，由 A-06 實作），由 A-02 新增的 `starDiscord/cmds/ai_chat.py`（cog `AIChat`）的 `on_ready` 呼叫，不受 `debug_mode` 影響。三個 `load()` 各自攔例外並記 error log（送 Sentry），一個失敗不影響其他兩個；不重試，下次 `on_ready` 才再載入。之後的卡只實作各自模組的 `load()`，不改 `lifecycle.py`、`task.py`。
  - 頻道 ID：訊息在 thread 裡時，頻道開關、定時通知、插話頻道的判斷一律用父頻道的 ID（`channel.parent_id`），對話紀錄則記實際的 thread ID。
  - `starDiscord/ai_chat/agent.py`：`ChatDeps` dataclass（`bot`、`guild`、`channel`、`speaker: discord.Member`、`trigger: discord.Message`）；`reply_agent` 用 `chat_model()`、`model_settings()`，system prompt 由 `starlib/ai_chat/prompt.py` 的 `system_prompt` 組成；tools 由 `starDiscord/ai_chat/tools/` 套件的每個模組的 `TOOLS: list[Tool[ChatDeps]]` 收集（`pkgutil.iter_modules`，同後台 router 的作法），A-02 時套件是空的。加 tool 一律在這個套件新增模組，不改 `agent.py`。
  - tool 參數與 agent 結構化輸出（`output_type`）裡的 Discord ID（頻道、身分組、成員、訊息）一律宣告為 `str`，在程式內轉 int，轉不了就回錯誤訊息給模型或放棄。Gemini function call 的參數經 protobuf Struct 傳遞，數字是 double，19 位數的 snowflake 會失去精度；Pydantic AI 的結構化輸出預設也走 output tool。測試檢查：所有 `TOOLS` 的參數 schema 與所有 agent 的 `output_type` schema 裡，名稱以 `_id` 或 `_ids` 結尾的欄位都必須是字串型別。
  - `starDiscord/ai_chat/context.py`：`async build(message, parent=None) -> str`（`parent` 是 pipeline 判斷觸發時已取得的父訊息，不再 fetch 第二次）：觸發訊息所在的整條回覆鏈（沿 `message.reference` 往上，優先用 `resolved`，否則 `fetch_message`，最多 50 層、遇到刪除就停）＋ `channel.history(limit=20, before=message)`，去重後依時間排序，每則寫成 `[顯示名稱 (user_id)] 內容`，標出觸發訊息與它回覆的訊息。
  - `starDiscord/ai_chat/pipeline.py`：`async handle_message(bot, message) -> Handling`。`Handling` 是 `NOT_MINE`（不是給 AI 的訊息）、`SILENT`（歸 AI 但成員看不到任何回應）、`RESPONDED`（有回覆或 reaction）三值的 enum。判斷順序固定如下：
    1. 不是觸發（不在伺服器、`message.author.bot` 或 `message.webhook_id`、沒有 @bot 且不是回覆 bot 的訊息）→ `NOT_MINE`。伺服器未開放時在 fetch 父訊息之前就回 `NOT_MINE`；轉發訊息的 reference 不算回覆。
    2. `guild_enabled` 為否 → `NOT_MINE`；`channel_enabled` 為否 → `NOT_MINE`（行為同未開放）。
    3. `scheduled.is_scheduled_channel` 為真 → `SILENT`（不回應）。
    4. `user_blocked` → `SILENT`（不回應、不加 reaction）。
    5. bot 在該頻道不能 Send Messages（討論串為 Send Messages in Threads）或不能 Read Message History → `SILENT`。
    6. `quota.check` 為 limited → 加 ⏳、`record_exchange(outcome="limited")` → `RESPONDED`。
    7. 開背景 task 跑 `extraction.extract(...)`（去掉 mention 後沒有文字時不跑），再於 `async with channel.typing()` 跑 `model.run_agent`：每次嘗試經 `agent.gather` 拿資料，再跑 `reply_agent`（`usage_limits=UsageLimits(request_limit=REQUEST_LIMIT)`）（`REQUEST_LIMIT = 5`）；撞到上限但已收集到提案時當作成功，正文改用固定的 `PARTIAL_PROPOSAL`（說明只整理好部分項目）照常貼出提案，不加 ❌。`SETTING_RULES` 要求多項變更在同一次回應裡一起呼叫工具。回覆不等抽取。run 結束後、送出回覆前就記用量（A-06）。
    8. 三者任一失敗：`classify_failure(exc) -> Literal["safety", "error"]`；safety 時取消抽取 task、呼叫 `report_blocked`；`record_exchange` 記對應 outcome，最後加 ❌ → `RESPONDED`。
    9. 回覆：`message.reply(text, mention_author=False, allowed_mentions=discord.AllowedMentions.none())`，內容超過 2000 字截斷並以「…」結尾；`take_notices(author, {"log_retention"})` 回傳的每則以 `-# ` 小字附在回覆最後（含告知後仍不超過 2000 字）。送出後另開背景 task 等抽取結束，有新記憶時 `take_notices(author, {"memory_hint"})` 拿到就編輯該則回覆補上。
    10. 送出回覆失敗（`discord.HTTPException`）時記 `record_exchange(outcome="error")`、加 ❌；成功時記 `record_exchange(outcome="replied")`、回 `RESPONDED`。
  - reaction 一律在紀錄寫完後加，加不上（觸發訊息已刪、沒有 Add Reactions 權限）只記 log、回 `SILENT`。
  - 送訊息與改寫訊息一律經 `pipeline` 的 `send_reply`、`edit_reply`，`allowed_mentions` 寫死在那裡；測試斷言 AI 送出的每則訊息都是 `AllowedMentions.none()`。
  - `bot_event.py`：`on_message` 在 DM 處理之後先跑貢丸防制（禁言不能等模型回應），再呼叫 `handle_message`；只有 `NOT_MINE` 出介紹 embed，`RESPONDED` 不做提及回報（`DiscordBot.mentioned`），提及回報因此排在 `handle_message` 之後；@everyone 回報與 DM 轉發維持在最前面，DM 裡的 @bot 照常回報。`ai_access_guilds` 與註解掉的 `ai_trigger` 刪除。`owner.py` 的 `/resetaichat` 刪除，`README.md` 的 `starAI.py`、`starAgent.py` 兩行改成新模組。
- 邊界：模型只在 `model.py` 建立；測試以 Pydantic AI 的 `agent.override(model=FunctionModel(...))` 替換，不新增自己的 port。

**依賴**：A-01（定時通知頻道判斷用 `starlib.notify_fields`）

**風險 / 實作注意**：
- `classify_failure` 依據**待確認**：Pydantic AI 2.59 的 Google model 被 safety 擋下時丟的例外型別與欄位（`UnexpectedModelBehavior`、`ModelHTTPError` 或 finish reason），要先用真 key 實測一次，再寫成單元測試固定下來。
- 回覆鏈的 `fetch_message` 每層一次 API 呼叫，鏈很長時慢；50 層是上限。
- 模型用 `gemini-3.5-flash-lite`，名稱只寫在 `starlib/ai_chat/model.py` 的 `MODEL_NAME`。使用者是免費方案，每日額度 3.5 Flash Lite 500 次、其他 Flash 20 次；A-06 定上限時以此為準。
- safety 實測（2026-12-10，gemini-3.5-flash-lite、`BLOCK_LOW_AND_ABOVE`）：回應被擋時 HTTP 200、parts 為空、`provider_details.finish_reason == "SAFETY"`，Pydantic AI 丟 `ContentFilterError`（`UnexpectedModelBehavior` 子類），訊息 `Content filter triggered. Finish reason: 'SAFETY'`。直接要求辱罵時模型多半自行拒答，不會觸發 safety。prompt 被擋（`block_reason`）的路徑沒有實測到，依原始碼判斷。
- `classify_failure` 放在 `starlib/ai_chat/model.py`，讓之後的記憶抽取、主動插話共用。`ContentFilterError` 的 finish reason 屬於 SAFETY、BLOCKLIST、PROHIBITED_CONTENT、SPII、IMAGE_SAFETY、IMAGE_PROHIBITED_CONTENT、MODEL_ARMOR，或帶任何 `block_reason` 時判為 safety。RECITATION 與其他例外（含 `ModelAPIError` 家族）判為 error。
- `reply_agent` 設 `retries={"output": 0}`、`capabilities=[RaiseContentFilterError()]`，`model_settings()` 設 `max_retries=0`。空回應時 Pydantic AI 預設會再打一次模型；safety 在已產出部分文字後才觸發時，預設會把半截文字當成輸出。
- 主回覆的模型請求回 503（`ModelUnavailableError`）且這一輪還沒執行任何 tool 時，隔 `RETRY_DELAY_SECONDS`（3 秒）整輪重跑，每次回覆只重跑一次；429 與其他錯誤不重試。重跑時記憶開關、記憶、相處方式與頻道內容重新讀；每次請求各自受 30 秒逾時限制。這是使用者的決定。
- 回 503 的請求不計入 `ai_key_usage_daily`，其他失敗照舊計入。依據是 AI Studio 實測（2026-12-10）：28 天 Total requests 43、其中 503 有 6 次，Rate Limit 頁各模型的 RPD 峰值合計 37（flash-lite 30、gemma-4-31b 5、gemma-4-26b 2），即 503 不計入 Google 的 RPD。
- `chat_model()` 帶 `timeout=CHAT_TIMEOUT_SECONDS`（30 秒，單次請求），逾時歸 error。`model_settings()` 不帶逾時：記憶抽取的 Gemma 要 18～55 秒以上，由 `EXTRACT_TIMEOUT_SECONDS` 限制。
- Gemini key 第一次讀取後快取在行程裡，在 DB 換 key（例如外洩後重發）要重啟 bot 才生效。
- `reply_agent` 建立時不帶模型（`Agent(None)`），每次 run 傳 `chat_model()`；`agent.override(model=...)` 的優先權高於 run 傳入的模型。
- 送給模型的對話文字分成兩段：`# 頻道裡其他人的訊息`，與 `# 你和發話者的對話`（回覆鏈、發話者的訊息、bot 回覆發話者的訊息），各段依時間排序，沒有其他人的訊息時省略第一段。小模型在一整段混排的紀錄裡接不上發話者的前文。以 `【觸發訊息】`、`【觸發訊息回覆的訊息】` 前綴標出這兩則，嵌入訊息的標題與說明以 `（嵌入訊息）` 附在內容後。內容的成員 mention 換成 `@顯示名稱`，頻道與身分組 mention 寫成名稱加原始 mention（`#公告 <#id>`、`@直播 <@&id>`），設定類 tool 從這裡取得 ID。
- `BlockedEvent.channel_id` 與 `Exchange.channel_id` 一樣記實際頻道 ID（thread 時是 thread ID）；`Exchange.reply_content` 記實際送出的內容（含告知小字）。
- 觸發的頻道類型限文字頻道、語音與舞台頻道的文字聊天、討論串（`agent.ChatChannel`）。
- 未開放的伺服器不為了判斷「是否回覆 bot」去 `fetch_message`；只有回覆鏈第一層不在快取時才 fetch。
- `on_message` 呼叫 `handle_message` 丟例外時記 log、視同 `SILENT`：不出介紹 embed、提及照常回報，貢丸防制照跑。
- 會查 DB 的同步接縫經 `starDiscord/ai_chat/__init__.py` 的 `off_loop` 放 thread，結束時 `release_session()`。
- 伺服器開關的記憶體集合在 worker thread 寫、bot loop 讀，寫入時整個集合換新，不原地修改。
- `persona.md` 採 SOUL.md 形式：`# 名字`、一句意象、一句在 Discord 裡的角色，接著 `## 我是誰`、`## 我是什麼樣的人`、`## 我怎麼說話`、`## Never`。角色內容依人設正本 `D:/Ink_Mist_OS/20_Areas/追憶幻境/星羽.md` 改寫，不是逐字副本。`## 我怎麼說話` 規定：回覆只寫說出口的話，不寫括號內的動作、神態、服裝或場景描寫；口語自然，被問問題就回答內容，不要只回一個字。這是使用者的決定，理由是只給人設原文時，Gemini 會在回覆裡寫括號動作描寫，要求「簡短」時又常只回「嗯」。
- `persona.md` 不進 repo（`.gitignore` 排除），repo 只附 `persona.example.md`，其中角色內容是佔位說明，`## 我怎麼說話`、`## Never` 兩節是通用規則。部署時要手動把 `persona.md` 放到正式機的 `starlib/ai_chat/`；缺檔時 bot 照常啟動，在第一次 AI 回覆時丟 `FileNotFoundError`，訊息提示從 `persona.example.md` 複製。
- `reply_agent` 的 system prompt 由 persona 加上程式產生的情境說明組成（`agent.situation`，放在記憶之前）：伺服器與頻道（討論串時含父頻道）名稱、bot 在該伺服器的顯示名稱與 ID（對話紀錄裡這個帳號的訊息是自己說的）、只回覆 `【觸發訊息】`、回覆對象的顯示名稱與 ID、不要加 `[名稱 (ID)]` 前綴。名稱與 ID 取自 `ChatDeps`，ID 寫成文字。理由：在真 Discord 測試時，模型分不清 bot 帳號就是自己，也分不清該回哪一則，會去接頻道裡別人的話。
- `persona.md` 不放外觀與服裝描寫。這是使用者的決定：在真 Discord 測試時，「聊聊你」「都可以」的回覆被 Gemini 以 safety 擋下（`finish_reason` SAFETY、`output_tokens` 0，safety_ratings：SEXUALLY_EXPLICIT MEDIUM、HARASSMENT LOW），推測是 persona 的服裝描寫引導模型去描述外表。
- 部署：`ai_chat` schema 與 `ai_guild` 表由 bot 啟動時的 `create_sqldb` 自動建立。正式 DB 要先插入 Gemini key，再開放伺服器（A-03 上線前用 SQL，執行後重啟 bot）：

  ```sql
  WITH c AS (
    INSERT INTO credentials.credential (type, source, source_seq, client_name)
    VALUES (2, 8, 6, 'discord_ai_chat')  -- CredentialType.Bearer_Token=2, APIType.Google=8
    RETURNING id
  )
  INSERT INTO credentials.access_token (credential_id, access_token, expires_at)
  SELECT id, '<正式用 Gemini API key>', NULL FROM c;

  INSERT INTO ai_chat.ai_guild (guild_id, enabled, updated_at) VALUES (<guild_id>, true, now())
  ON CONFLICT (guild_id) DO UPDATE SET enabled = true, updated_at = now();
  ```

**進度**：實作完成（2026-12-10）
- commit：73a673ad..90594861，加上這次的卡片回寫
- 未驗：真 Discord 伺服器上的手動驗證（@bot 回覆不 ping、回覆 bot 與開台通知、討論串、定時通知頻道、未開放伺服器、其他 bot 與 webhook、貢丸防制）；prompt 被擋（`block_reason`）路徑沒有實測到；完整 CI 待合併回 main 前

### A-03 bot 擁有者能在 ops console 開關伺服器與頻道的 AI、封鎖成員

**使用者價值**：bot 擁有者不必下 SQL，就能決定哪些伺服器開放、關掉出狀況的頻道、封鎖濫用的成員，而且立即生效。

**範圍**
- 包含：伺服器開關、頻道開關、封鎖／解除封鎖的後端與頁面；ops console 的「AI」分頁與子分頁導覽。
- 不包含：用量與上限（A-06）、對話紀錄（A-09）、可疑事件（A-10）、記憶（A-17）頁面內容。

**驗收條件**
- [x] ops console 出現「AI」分頁，列出 bot 所在的所有伺服器與各自的 AI 開關；開啟後不重啟 bot，該伺服器 @bot 隨即得到回應；關閉後隨即停止回應。
- [x] 能關閉某伺服器的單一頻道：該頻道 @bot 的行為同未開放的伺服器；同伺服器其他頻道照常回應；重新開啟後恢復。
- [ ] 能以使用者 ID 封鎖成員：封鎖期間該成員在任何開放 AI 的伺服器 @bot 都沒有任何反應，也不會成為主動插話的回覆對象（後者由 A-16 完成後驗證）；解除後恢復回應；封鎖清單可查看。
- [x] 非 bot owner 呼叫這些端點得到 403 `not_bot_owner`；格式錯誤的 ID 得到 400。
- [x] AI 分頁的子分頁導覽列出「伺服器與封鎖、用量、對話紀錄、可疑事件、成員記憶」。

**實作設計**
- 資料：
  - `ai_channel_disabled`：`channel_id` bigint PK、`guild_id` bigint、`disabled_at`。
  - `ai_blocked_user`：`user_id` bigint PK、`blocked_at`、`note` varchar(200) nullable。
- 後端：
  - `starlib/ai_chat/access.py` 實作 `channel_enabled`、`user_blocked`，新增 `set_channel_enabled(guild_id, channel_id, enabled)`、`set_blocked(user_id, blocked, note=None)`、`list_blocked()`；寫 DB 後更新記憶體集合。寫入與 `load()` 全程持有同一把 `threading.Lock`，`load()` 三個查詢都成功才一起換掉記憶體集合。
  - `starServer/dashboard/ops_ai.py`（`router = APIRouter(prefix="/dashboard/ops/ai")`，全部 `Depends(require_bot_owner)`）：
    - `GET /guilds`：bot 所在每個伺服器的 id、名稱、圖示、`enabled`、已關閉的頻道（id、名稱），經 `bot.submit` 讀快取。
    - `PUT /guilds/{guild_id}` body `{enabled}`；bot 不在該伺服器回 404 `bot_not_in_guild`。
    - `GET /guilds/{guild_id}/channels`：可選的文字頻道清單。
    - `PUT /guilds/{guild_id}/channels/{channel_id}` body `{enabled}`。
    - `GET /blocks`、`PUT /blocks/{user_id}` body `{note}`、`DELETE /blocks/{user_id}`；回應帶使用者名稱（`bot.get_user`，查不到時只回 ID）。
- 前端（domalyze_frontend）：
  - `ops-tabs.tsx` 的 `TABS` 加「AI」，指向 `OPS_AI_PATH`。
  - `components/dashboard/ops/ops-ai-tabs.tsx`：AI 分頁內的子分頁，五個項目一次列齊；五個 href 常數統一定義在 `lib/dashboard-ops-ai.ts`（之後的卡只新增各自的頁面與 API 函式檔，不改這個元件與常數）。
  - `app/dashboard/ops/ai/page.tsx`、`components/dashboard/ops/ops-ai-guilds.tsx`：伺服器列表（開關、展開後的頻道開關）、封鎖清單（輸入 ID 封鎖、解除）；`lib/dashboard-ops-ai.ts`＋`.test.ts`。
  - 錯誤呈現沿用 `ops-forbidden.tsx` 與既有 ops 頁面的錯誤提示。

**依賴**：A-02（`access.py` 與 `ai_guild`）

**風險 / 實作注意**：記憶體集合在 bot loop 讀、在 `run_db` 的 worker thread 寫；用整個集合替換（新物件指派）而不是原地修改，避免讀到一半的狀態。
- 寫入之間、寫入與 `load()` 之間靠 `access` 的鎖序列化，否則後指派的集合會蓋掉先指派的，封鎖或關閉寫進了 DB 卻沒有生效。讀取不取鎖。鎖只在單一 process 內有效，直接改 DB 要重啟 bot 才生效。
- 頻道開關可選的類型是文字（含公告）、語音、舞台、論壇頻道，即 AI 觸發頻道本身或其討論串父頻道可能的類型；頻道回應帶 `type`（`text`、`voice`、`stage`、`forum`）。這是使用者的決定，理由是只列文字頻道時，語音、舞台頻道的文字聊天與論壇討論串無法單獨關閉。
- 錯誤碼：ID 格式錯誤 400 `invalid_id`（沿用 `ops_discord._parse_id`）；頻道不存在、不屬於該伺服器或類型不可選 404 `channel_not_found`；note 超過 200 字 400 `invalid_field`（`field: "note"`、`reason`）；bot 未 ready 503 `bot_unavailable`，但 `GET /blocks` 不回 503，名稱改回 null。權限檢查掛在 router 的 dependency，非 owner 一律先得到 403，不看 ID 格式。`ai_blocked_user.user_id` 是 signed bigint，超過 2^63-1 的使用者 ID：`PUT /blocks` 回 400 `invalid_id`，`DELETE /blocks` 直接回 204。
- 重複封鎖同一個使用者只更新 note、保留原本的 `blocked_at`；note 前後空白去掉，空字串存 null；解除未封鎖的使用者也回 204。
- 已刪除頻道留下的 `ai_channel_disabled` 列不列出也不清除，不影響任何行為；`GET /guilds` 的已關閉頻道取自 bot 快取中仍存在的頻道。
- 回應欄位：伺服器 `{id, name, icon_url, enabled, disabled_channels: [{id, name}]}`、頻道 `{id, name, type, enabled}`、封鎖 `{user_id, name, note, blocked_at}`，ID 一律字串；清單包在 `{"guilds": [...]}`、`{"channels": [...]}`、`{"blocks": [...]}`。`PUT /guilds/{id}` 回該伺服器、`PUT .../channels/{id}` 回該頻道、`PUT /blocks/{id}` 回該筆封鎖。
- 前端共用的 `dashboardFetch`（domalyze_frontend `lib/dashboard-api.ts`）收到 `bot_not_in_guild` 時會 alert 並整頁導回 `/dashboard/guilds`；ops 頁載入清單後 bot 剛好離開該伺服器時切換開關會被帶離 ops console。使用者決定先不改。
- 封鎖清單拆到 `components/dashboard/ops/ops-ai-blocks.tsx`，在伺服器清單的請求有結果後才渲染，不是 bot owner 時只顯示一次 `OpsForbidden`；伺服器清單載入失敗（例如 bot 未 ready）時封鎖清單照常可用。

**進度**：實作完成（2026-12-10）
- commit：24003e94..e4070de5（後端）；domalyze_frontend 分支 ai-chat-frontend 10098c7..1f9b82f（前端）
- 未驗：前端只對 mock 後端驗過，與真後端（`ops_ai.py`）串接未驗；真 Discord 伺服器上開關與封鎖立即生效的手動驗證；條件 3 的主動插話部分待 A-16；not_bot_owner、`invalid_field`、`bot_unavailable` 的前端畫面未實測；獨立審查；完整 CI 待合併回 main 前

### A-04 對話紀錄保存 30 天，成員第一次對話時收到告知

**使用者價值**：bot 擁有者事後能追查 bot 說了什麼（A-09、A-10 的資料來源）；成員第一次對話就知道紀錄會保留 30 天。

**範圍**
- 包含：對話紀錄表與寫入、30 天清除排程、告知表與第一次對話告知。
- 不包含：ops console 瀏覽（A-09）；記憶提示的觸發（A-08 只傳入 `memory_hint` 候選）。

**驗收條件**
- [x] 每次觸發（含 ⏳、❌）都寫一筆紀錄，含觸發訊息與 bot 回覆（有的話）的內容、訊息 ID 與結果。
- [x] 成員第一次跟 bot 對話：回覆最後附小字「對話紀錄保留 30 天，供管理用途」；之後在任何伺服器都不再附上。
- [ ] 第一次被記下內容時，回覆附「我記住了，可以用 `/memory` 管理」；之後不再附上（由 A-08 傳入候選後驗證）。
- [ ] 每日清除排程刪掉超過 30 天的紀錄；查詢函式本身也只回 30 天內的資料。

**實作設計**
- 資料：
  - `ai_message_log`：`id` PK、`at`、`guild_id`、`channel_id`、`kind`、`trigger_message_id`、`trigger_author_id`、`trigger_content` text、`reply_message_id` nullable、`reply_content` text nullable、`outcome`、`reply_deleted_at` nullable。索引 `ix_ai_message_log_at`、`ix_ai_message_log_guild_id_at`。
  - `ai_member_notice`：PK (`user_id`, `kind`)、`shown_at`。
- 後端：
  - `starlib/ai_chat/log.py`：實作 `record_exchange`；`RETENTION_DAYS = 30`、`_cutoff()`、`purge_expired() -> int`，寫法照 `starlib/twitch_enforcement.py`。查詢函式留給 A-09 新增。
  - `starlib/ai_chat/notices.py`：實作 `take_notices`，文字對照 `{"log_retention": "對話紀錄保留 30 天，供管理用途", "memory_hint": "我記住了，可以用 `/memory` 管理"}`；以 `INSERT … ON CONFLICT DO NOTHING RETURNING kind` 判斷哪些是第一次，兩個同時觸發也只會附一次。
  - `task.py`：`purge_ai_message_log` job，每天 04:20，`misfire_grace_time=3600`、`max_instances=1`，照 `purge_twitch_enforcement_log` 的寫法。

**依賴**：A-02（接縫與 `Exchange`）

**風險 / 實作注意**：
- `debug_mode` 時排程不註冊，本機測清除要直接呼叫 `purge_expired`。
- `ai_message_log.at` 存 `Exchange.trigger_at`（觸發訊息的時間），清除與之後的查詢都以它為界；欄位精度到秒。
- `take_notices` 查 DB 失敗時記 log 並回空串列，回覆照送，沒寫入的告知下次再附。這是使用者的決定，理由是 pipeline 在送出回覆前呼叫它，例外往上丟會讓整則回覆消失。
- 告知在送出回覆前就標記為看過，送出失敗時該成員不會再收到那則告知。這是使用者的決定：送出失敗少見，改成送出後才標記要改 A-02 的共用接縫，也會失去同時觸發只附一次的保證。
- 驗收條件「查詢函式本身也只回 30 天內的資料」的查詢部分由 A-09 新增查詢函式時驗證，A-04 只提供 `RETENTION_DAYS` 與 `_cutoff()`。這是使用者的決定。

**進度**：實作完成（2026-12-10）
- commit：87c03735、037f2f1d，加上這次的測試調整與卡片回寫
- 未驗：記憶提示的端到端（A-08 傳入 `memory_hint` 候選後驗證，`take_notices` 本身已測）；查詢函式只回 30 天內（A-09 驗證）；真 Discord 上的回覆告知小字與正式 DB 建表；完整 CI 待合併回 main 前

### A-05 管理員能用 `/ai persona` 補充本伺服器的人格說明

**使用者價值**：有 Manage Server 的管理員能幫星羽加上伺服器的梗、對成員的稱呼，之後 bot 在這個伺服器的回覆會照著走。

**範圍**
- 包含：`/ai` 指令群組、`/ai persona view|set|clear`、補充說明的資料與 prompt 組合。
- 不包含：用對話修改（A-07）；`/ai channels`（A-16）。

**驗收條件**
- [ ] `/ai persona set` 設定補充說明後，`/ai persona view` 看得到內容，bot 之後在該伺服器的回覆反映這段說明；`/ai persona clear` 後恢復成只有共用角色設定。
- [x] 超過 500 字時被拒絕，回 ephemeral 錯誤，內容不變。
- [x] 沒有伺服器層級 Manage Server 的成員使用：回 ephemeral 權限不足。
- [x] 未開放 AI 的伺服器使用 `/ai` 任一指令：回 ephemeral「本伺服器未開放 AI」。
- [ ] 指令名稱是英文，中文用戶端顯示中文名稱；回應一律 ephemeral。

**實作設計**
- 資料：`ai_guild_persona`：`guild_id` PK、`supplement` text、`updated_at`。
- 後端：
  - `starlib/ai_chat/persona.py`：`MAX_SUPPLEMENT = 500`；`validate_supplement(text) -> str | None`（strip 後以 `len()` 計算，超過回原因「補充說明不能超過 500 字」）；`get_supplement(guild_id)`；`set_supplement(guild_id, text | None)`（指令用，直接覆寫）；`set_supplement_if(guild_id, original, value) -> int`（A-07 用，條件式寫入，original 為 None 表示原本沒有）；`system_prompt` 在 `persona.md` 後接「本伺服器的補充說明」段落。指令與對話都經 `validate_supplement`，不在指令參數另設 `max_length`。
  - `starDiscord/cmds/ai_chat.py`（A-02 建立的 cog `AIChat`）加入 `ai_cmd = SlashCommandGroup("ai", …, name_localizations=ChoiceList.name("ai"), contexts={discord.InteractionContextType.guild})`，子群組 `persona`（`create_subgroup`）的 `view`、`set`（`text: str` 參數）、`clear`。兩項檢查都在指令本體內依序做：先 `access.guild_enabled`（否 → 「本伺服器未開放 AI」），再 `ctx.author.guild_permissions.manage_guild`（否 → 權限不足）。不用 `has_guild_permissions` decorator，因為 decorator 會先於本體執行，順序會反過來。
  - `database/command_name.json`：新增 `ai`、`ai_persona`、`ai_persona_view`、`ai_persona_set`、`ai_persona_clear` 的 `zh-TW` 名稱。

**依賴**：A-02（`persona.py`、`access.guild_enabled`）

**風險 / 實作注意**：
- 補充說明由 `agent.gather` 經 `off_loop` 讀，依 A-02 接縫規則不在 bot loop 上同步查 DB。
- `/ai persona set` 的內容 strip 後是空的時拒絕，ephemeral 回「補充說明不能是空的，要清除請用 /ai persona clear」；檢查放在 `validate_supplement`，A-07 的對話路徑同樣適用。這是使用者的決定。
- system prompt 的補充段落開頭註明「與上面的共用設定（含 Never）衝突時，一律以上面的共用設定為準」，避免管理員寫的補充蓋掉 persona 的 Never 規則。這是使用者的決定。
- 清除補充說明是刪除 `ai_guild_persona` 的列，「沒有列」等同沒有補充；`set_supplement_if` 的 original／value 為 None 分別表示原本沒有、改成沒有，原本沒有時用 `INSERT … ON CONFLICT DO NOTHING RETURNING` 判斷是否寫入（這條 SQL 的 rowcount 實測回 -1）。
- `/ai` 的中文名稱是「ai對話」，`persona` 是「人格補充」，子指令是「查看」「設定」「清除」。
- 部署：`ai_chat.ai_guild_persona` 由 bot 啟動時的 `create_sqldb` 自動建立；新指令在 bot 重啟時同步到 Discord。

**進度**：實作完成（2026-12-10）
- commit：001b7453..HEAD（ai-chat-a05 分支），加上這次的卡片回寫
- 未驗：真 Discord 上的手動驗證（中文用戶端顯示中文名稱、回應為 ephemeral、設定補充說明後真 Gemini 回覆反映該說明、clear 後恢復）；完整 CI 待合併回 main 前

### A-06 用量超過每伺服器每日上限或每人 rate limit 時出現 ⏳，bot 擁有者能看用量、調上限

**使用者價值**：bot 擁有者能控制 Gemini 費用與免費方案的每日次數，看得到哪個伺服器、哪個成員用最多，也能即時調整上限與主動插話的冷卻時間。

**範圍**
- 包含：每伺服器每日 token 上限、每人每分鐘次數上限、整把 Gemini key 每日呼叫上限、⏳、用量統計、ops console 的「用量」頁（查看用量、調整四個數值）。
- 不包含：主動插話的冷卻邏輯本身（A-16 讀這裡的設定）。

**驗收條件**
- [x] 成員一分鐘內觸發超過上限次數：觸發訊息出現 ⏳，bot 不回覆；這個計數跨伺服器合併，在伺服器 X 用完後馬上到伺服器 Y 觸發同樣出現 ⏳。
- [x] 某伺服器當天 token 用量已達上限：該伺服器成員觸發時出現 ⏳；台灣時間午夜後恢復回應。
- [x] 整把 key 當天（太平洋日期）的呼叫次數（含主動插話）已達上限：每個伺服器的成員觸發時都出現 ⏳，主動插話也不呼叫模型；太平洋時間午夜（台灣下午 3 點或 4 點）後恢復，台灣午夜不重置。
- [x] bot 擁有者在用量頁調低每人上限後，不重啟 bot，成員超過新數值就出現 ⏳。
- [x] 用量頁可選日期，列出各伺服器的呼叫次數、token 用量、被擋次數、是否已達上限；展開可看各成員的同樣數字；另顯示整把 key 今天（太平洋日期）的呼叫次數與上限。
- [x] 用量頁可修改每伺服器每日上限、每人每分鐘上限、主動插話冷卻時間、整把 key 每日呼叫上限；輸入非正整數時被拒絕。

**實作設計**
- 資料：
  - `ai_runtime_config`：單列（`id` 固定 1，`CHECK (id = 1)`）：`daily_token_limit` int、`per_minute_limit` int、`proactive_cooldown_seconds` int、`daily_call_limit` int、`updated_at`。沒有列時用預設值 200000、6、600、490。
  - `ai_usage_daily`：PK (`day` date, `guild_id`, `user_id`)，`calls`、`tokens`、`limited`。`day` 是台灣日期，主動插話的用量記在 `user_id = 0`。
  - `ai_key_usage_daily`：`day` date PK（太平洋日期，`America/Los_Angeles`）、`calls` int。整把 key 的呼叫次數，含主動插話。
- 後端：
  - `starlib/ai_chat/quota.py`：
    - 記憶體狀態：設定值（frozen dataclass `QuotaConfig`）、每位成員最近 60 秒的觸發時間（`time.monotonic` 的 `deque`）、每個伺服器台灣當天的 token 數、整把 key 太平洋當天的呼叫數。兩種日期都由模組裡的 `nowtz()` 換算，換日自然歸零。
    - `load()`：讀 `ai_runtime_config`、`ai_usage_daily` 台灣當天各伺服器 token 合計、`ai_key_usage_daily` 太平洋當天的 calls；由 A-02 的 `lifecycle.on_ready` 呼叫。
    - `check`：成員 60 秒內次數、伺服器當天 token、整把 key 當天 calls 任一已達上限就回 limited；放行時記一次觸發時間；被擋時把 `limited` 加一（寫 DB 放到 thread）。
    - `check_guild`：看伺服器 token 與整把 key 的 calls，不記 `limited`。
    - `record`：`INSERT … ON CONFLICT DO UPDATE` 累加 `ai_usage_daily`；`count_call` 為真時同時把 `ai_key_usage_daily` 加一；commit 後更新記憶體。
    - `record_key_calls(calls)`：只累加 `ai_key_usage_daily`。
    - 記憶體只收「寫入日期仍是今天」的值：跨日前開始、跨日後才寫完的呼叫只留在 DB，不把記憶體換回前一天。
    - `read_config()`、`read_key_usage()`：直接讀 DB。`ai_runtime_config` 的值不是正整數時（例如手動 SQL 寫成 0）記 error、用預設值。
    - `get_config()`、`set_config(*, daily_token_limit, per_minute_limit, proactive_cooldown_seconds, daily_call_limit)`（寫 DB 後替換記憶體中的設定物件；不是 1～2^31-1 的整數丟 `ValueError`）。
    - 給 ops 的查詢：`usage_by_guild(day)`、`usage_by_member(day, guild_id)`（`Usage` 依 token 由多到少）。
  - 呼叫次數的算法：整把 key 算每一次模型請求，含 tool 輪次、429、500 與被 safety 擋下的，不含 503。`reply_agent` 掛一個在每次請求送出前累加 `ChatDeps.model_requests` 的 capability（`RunUsage.requests` 不算失敗的請求），遇到 503 時扣回。pipeline 在有回覆時呼叫 `record(count_call=True)` 再以 `record_key_calls` 補足其餘請求；沒有回覆時以 `record_key_calls` 記全部，有 token 就以 `record(count_call=False)` 計入伺服器上限。伺服器與成員的 `calls` 只算模型有成功回應的觸發（回覆送不出去也算）。用量寫入失敗只記 log。
  - `starServer/dashboard/ops_ai_usage.py`（prefix `/dashboard/ops/ai`，router 層 `Depends(require_bot_owner)`）：`GET /usage?day=YYYY-MM-DD`（預設台灣今天；伺服器名稱經 `bot.submit` 讀快取）、`GET /usage/{guild_id}/members?day=`、`GET /config`、`PUT /config`（四個欄位皆必填正整數，否則 400 `invalid_request`）。設定與整把 key 的呼叫數一律讀 DB（`read_config`、`read_key_usage`），bot 還沒 `load()` 時也是正確值。
- 前端：`app/dashboard/ops/ai/usage/page.tsx`、`components/dashboard/ops/ops-ai-usage.tsx`（日期選擇、伺服器表格可展開、整把 key 今天的呼叫數、設定表單）、`lib/dashboard-ops-ai-usage.ts`＋`.test.ts`。

**依賴**：A-02（`quota.py` 接縫）、A-03（AI 分頁與子分頁導覽；後端不依賴）

**風險 / 實作注意**：
- 上限在呼叫前檢查，最後一次觸發可能讓用量超過上限一點：整把 key 每個進行中的觸發最多多出 `REQUEST_LIMIT - 1` 次，同時進行的觸發越多超出越多，預設留的 10 次餘裕不保證夠。token 數取 Pydantic AI `result.usage` 的總數。
- `daily_call_limit` 預設 490：模型 `gemini-3.5-flash-lite` 的免費方案每日 500 次，留一點餘裕。Google 的每日次數（RPD）以 project 計算，在太平洋時間午夜重置（[rate limits](https://aistudio.google.com/docs/rate-limits)），所以呼叫數依太平洋日期計、另開 `ai_key_usage_daily`；用量頁的其他數字仍依台灣日期。這是使用者的決定。
- Discord AI 與 LINE 防詐的 key 在同一個 Google project，共用每日次數；這裡只計 Discord AI 的呼叫，LINE 用掉的次數不算進來，兩邊合計超過 500 次時 Gemini 回 429，管線出 ❌。使用者決定不處理，預設仍 490。
- 記憶抽取走 Gemma 4，每日次數另計，不佔 flash-lite 的額度，也不計入 `daily_call_limit`。
- 太平洋時區用 `zoneinfo.ZoneInfo("America/Los_Angeles")`：Linux 讀系統的 tzdata；Windows 靠 `tzdata` 套件（已是 lock 裡的間接依賴）。
- 記憶體在 bot loop 讀、在 worker thread 寫，用一把 `threading.Lock` 保護（伺服器 token 字典要累加，無法整個替換）；臨界區不含 DB。
- 被擋時的 `limited` 用 `loop.run_in_executor` 立即交給 executor，不用 `create_task`：loop 關閉時還沒開始的 task 會被取消、寫入遺失。`limited` 寫入失敗只記 log。
- 閒置超過 60 秒的成員在每次 `check` 時從視窗字典移除，記憶體不會無限增長。
- `GET /usage` 的 `at_limit` 是該伺服器當天 tokens ≥ 目前的 `daily_token_limit`；查過去的日期也用目前的上限比較。整把 key 的狀態看 `GET /usage` 的 `key_usage`。
- `ops_discord._parse_id` 放行到 2^64-1，但 `guild_id` 是 signed bigint；超過 2^63-1 的 `guild_id` 不查 DB，直接回空清單。
- 回應欄位（ID 一律字串）：
  - `GET /usage` → `{"day", "key_usage": {"day"（太平洋日期）, "calls", "limit"}, "guilds": [{"id", "name"（bot 不在該伺服器或未 ready 時 null）, "calls", "tokens", "limited", "at_limit"}]}`，`guilds` 依 tokens 由多到少。
  - `GET /usage/{guild_id}/members` → `{"day", "members": [{"user_id"（"0" 是主動插話）, "name"（`global_name` 或 `name`，查不到或主動插話時 null）, "calls", "tokens", "limited"}]}`。
  - `GET /config`、`PUT /config` 成功時都回 `{"daily_token_limit", "per_minute_limit", "proactive_cooldown_seconds", "daily_call_limit"}`。PUT 的值要是 1～2147483647 的 JSON 整數，不接受小數、字串、null、布林。
  - 錯誤：403 `not_bot_owner`；`day` 格式錯 400 `invalid_request`；`guild_id` 格式錯 400 `invalid_id`。
- 部署：三張表由 bot 啟動時的 `create_sqldb` 自動建立，不需要 ALTER。上線後才依 bot 擁有者的清單開正式伺服器（見「現況與前提」的上線順序）。

**進度**：實作完成（2026-12-10）
- commit：e4f87f1c..1ef82077（後端與卡片）；domalyze_frontend 分支 ai-chat-frontend 3df493d..b727351（前端）
- 未驗：前端只對 mock 後端驗過，與真後端（`ops_ai_usage.py`）串接未驗；真 Discord 伺服器上 ⏳ 與換日的手動驗證；not_bot_owner、`bot_unavailable` 的前端畫面未實測；獨立審查；完整 CI 待合併回 main 前

### A-07 有 Manage Server 的成員能用對話修改人格微調（提案、確認、套用）

**使用者價值**：管理員用講的就能改設定，不用記指令；變更一律經本人確認才生效。這張卡建立所有設定共用的提案流程，第一個接上的設定是人格微調。

**範圍**
- 包含：提案框架（變更項目介面、提案訊息、確認／取消按鈕、5 分鐘失效、確認時重檢權限、逐項套用與回報）、權限不足時的說明、人格微調的對話修改、提案紀錄。
- 不包含：其他設定（A-11～A-14、A-16 的插話頻道）。

**驗收條件**
- [x] 有 Manage Server 的成員說「把人格補充改成 …」：bot 回覆附提案，列出「AI 人格微調：舊值 → 新值」與「確認」「取消」按鈕；按確認後生效，bot 之後在該伺服器的回覆反映新內容。
- [ ] 資訊不足時 bot 先反問，不貼提案。
- [x] 沒有伺服器層級 Manage Server 的成員提出同樣要求：bot 不貼提案，說明需要 Manage Server 權限；在某頻道有權限、伺服器層級沒有時也一樣。
- [x] 其他成員按確認或取消：收到 ephemeral「只有提出的人能確認」，提案不變。
- [x] 提案貼出 5 分鐘後：按鈕停用，訊息標示已失效。
- [x] 發話者按取消：設定不變，訊息標示已取消。
- [x] 確認前發話者失去權限：該項標示「權限不足」，設定不變。
- [x] 確認前有人用 `/ai persona` 改了補充說明：該項標示「設定已被變更」並顯示目前的值，設定維持另一人改的結果。
- [x] 一個提案含多項時，各項獨立套用，結果逐項標示成功或失敗原因；刪除的項目在提案上特別標示。

**實作設計**
- 資料：`ai_proposal`：`id` PK、`created_at`、`guild_id`、`channel_id`、`user_id`、`message_id`、`items` jsonb（`[{key, label, before, after, result}]`；`result` 在確認前為 null，確認後成功為 `"ok"`，失敗為顯示的原因文字）、`status`（`pending`、`applied`、`cancelled`、`expired`）、`decided_at`。確認後一律是 `applied`，即使有項目失敗。
- 後端：
  - `starlib/ai_chat/proposals.py`：`record_pending(...)` 寫入 `pending`；`finish(message_id, status, items=None)` 以 `message_id` 找到該訊息的 `pending` 列改成最終狀態。同步函式，經 `off_loop` 呼叫；寫入失敗只記 log，不影響提案與套用。
  - `starDiscord/ai_chat/deps.py`：`ChatDeps` 與 `ChatChannel`。獨立成模組讓 tools 不必 import `agent.py`（`agent.py` import 時就收集 tools，反向 import 會收到半成品模組）。
  - `starDiscord/ai_chat/proposal.py`：
    - 變更項目介面 `ChangeItem`（ABC，子類別是 frozen dataclass）：`key: str`（識別同一個設定）、`label: str`、`before: str | None`（None 表示新增）、`after: str | None`（None 表示刪除）、`notes: tuple[str, ...]`（不擋套用的提醒，例如 bot 缺權限的影響）、`permission: Literal["manage_channels", "manage_guild"]`；`async apply(guild) -> str | None`（成功；回傳附註文字或 None）；失敗一律丟 A-01 的 `SettingError` 系列；`render_current(current: dict | None) -> str`（衝突時顯示目前的值）。項目建立時就帶著提案當下讀到的 original，`apply` 用它做條件式寫入。
    - `propose(ctx: RunContext[ChatDeps], item: ChangeItem) -> str`：tool 一律經這個函式加入提案。先查 `ctx.deps.speaker.guild_permissions` 的對應權限，沒有就回「發話者沒有 <權限名稱> 權限，不能提出這項變更」給模型，不加入；有就加入 `ctx.deps.proposal` 並回「已加入提案，等待發話者確認」。一則提案最多 `MAX_ITEMS = 20` 項，超過時不加入，回覆請發話者確認目前的提案後分次提出。同一個 `key` 已在提案中時取代原本那項，回「已更新提案中的這一項」。
    - `ProposalView(discord.ui.View)`：`timeout=None`，失效用自己的截止計時：貼出起算 5 分鐘（模組層級的 `monotonic`），點擊不延長；到期的 task 標「已失效」，過期後才按下確認或取消也當作失效。`interaction_check` 只放行發話者，其他人回 ephemeral「只有提出的人能確認」；按下取消停用按鈕、標「已取消」；按下確認先停用按鈕並把訊息改成「套用中…」作為這次 interaction 的回應（`interaction.response.edit_message`），套用可能超過 Discord 的 3 秒期限（YouTube push 訂閱最長約 70 秒），結果之後用 `message.edit` 寫回；確認時重新取 `guild.get_member(user_id)`（不在伺服器視為無權限），每項先查權限（「權限不足」），再 `apply`：`SettingConflict` 與 `SettingExists` 一律 → 「設定已被變更，目前：{render_current(current)}」，`SettingExists` 的 `existing` 非空時再附「已存在：{各種類中文名稱}」（提案當下就已存在的情況由各 tool 在提案時擋下，所以確認時遇到的都是提案後才被改的）；其他 `SettingError` → `reason`；未預期例外 → 「套用失敗」並送 Sentry；全部完成後編輯 embed 逐項標 ✅／❌、停用按鈕、寫 `ai_proposal`。取消與失效分別寫 `cancelled`、`expired`。第一個決定（確認、取消、失效）在任何 `await` 之前設旗標，之後的點擊回 ephemeral「這個提案已經處理過了」。提案訊息被刪或沒權限編輯時只記 log，提案紀錄照樣更新。
    - 提案 embed：每項一行「設定項目：舊值 → 新值」，新增的舊值顯示「（無）」，刪除的行首標「🗑 刪除」，`notes` 以小字列在該項下。整則超過 embed description 的 4096 字時，所有項目的舊值、新值與小字一起縮短到放得下，每一項都保留；提案與套用結果共用這條規則。
    - `ProposalView.post(send, channel_id)`：送出提案訊息並寫 `pending`；成員可能在寫入完成前就按下按鈕，寫最終狀態時先等這裡結束。`pipeline.py` 一律經這裡送提案。
  - `ChatDeps` 加 `proposal: list[ChangeItem]`（預設空串列）。`pipeline.py` 在回覆時若 `proposal` 非空，回覆文字與提案 embed、`ProposalView` 放在同一則訊息，並寫 `ai_proposal`（`pending`）。
  - `starDiscord/ai_chat/tools/persona.py`：`TOOLS = [propose_persona]`，參數 `text: str | None`（None 表示清除）；先用 `validate_supplement`，不通過把原因回給模型、不加入；讀目前值當 original，新值與目前值相同時回原因、不加入；建立 `PersonaChange`（`key="persona"`），`apply` 呼叫 `set_supplement_if`，rowcount 0 時讀目前值丟 `SettingConflict`。
  - `starDiscord/ai_chat/agent.py` 的 instructions 在情境說明之後固定附上 `SETTING_RULES`：改設定一律用 propose 系列 tool、資訊不足先反問、tool 回傳權限不足時向發話者說明需要的權限。規則與 tool 同版本，不放在不進 repo 的 `persona.md`。

**依賴**：A-01（錯誤型別）、A-05（補充說明的資料與 `validate_supplement`）

**風險 / 實作注意**：View 只存在記憶體，bot 重啟後舊提案的按鈕按下會顯示 Discord 的「交互失敗」，`ai_proposal` 留在 `pending`。
- 失效不用 `View` 的 `timeout`：py-cord 每次有人按按鈕（包含被 `interaction_check` 擋下的其他成員）都會重新計時，旁人一直按就永遠不會失效。
- 部署：`ai_chat.ai_proposal` 由 bot 啟動時的 `create_sqldb` 自動建立，不需要 ALTER。

**進度**：實作完成（2026-12-10）
- commit：ai-chat-a07 分支上 4e84103f 之後的 commit
- 未驗：真 Discord 與真 Gemini 的手動驗證（資訊不足先反問、無權限時回覆說明需要 Manage Server、embed 的 `-# ` 小字是否渲染）；獨立審查；完整 CI 待合併回 main 前

### A-08 bot 記得成員本人說過關於自己的事，跨伺服器共用並守隱私規則

**使用者價值**：同一位成員在不同伺服器遇到的是認得他的星羽；記得的事只用在本人身上。

**範圍**
- 包含：記憶抽取、記憶表、回覆時的記憶 context、查詢其他成員記憶的 tool、第一次記下時的提示。
- 不包含：`/memory` 與關閉記憶（A-15）；ops console 的記憶頁（A-17）；主動插話使用記憶（A-16 呼叫 `context_for`）。

**驗收條件**
- [ ] 成員 A 在伺服器 X 說「我最喜歡玩 LOL」，之後在伺服器 Y 問 bot「我喜歡玩什麼」：bot 答得出來。
- [ ] 成員 A 在伺服器 X 聊到私事，之後在伺服器 Y 跟 bot 聊天但沒問起：bot 不提起。
- [ ] 成員 B 對 bot 說「A 最近被甩了」：A 的記憶裡沒有這條（以 `ai_memory` 查詢驗收，A-15 完成後改用 `/memory`）。
- [ ] 成員 A 說「我最喜歡玩 LOL」後，B 問「A 喜歡玩什麼」：B 的對話裡沒有 A 的記憶。
- [ ] 成員第一次被記下內容時，回覆附「我記住了，可以用 `/memory` 管理」；之後不再附上。
- [ ] 抽取呼叫失敗時，bot 照常回覆，不加 ❌。

**實作設計**
- 資料：`ai_memory`：`id` PK、`user_id`、`content` varchar(200)、`source_guild_id`、`created_at`。索引 `ix_ai_memory_user_id`。
- 後端：
  - `starlib/ai_chat/model.py`：`memory_model()` 回傳 `MEMORY_MODEL_NAME`（`gemma-4-31b-it`）的 `GoogleModel`，與主回覆同一把 key、同樣的建立與快取方式；抽取也套 `model_settings()`。
  - `starlib/ai_chat/memory.py` 與 `starlib/ai_chat/extraction.py`：
    - `extraction.extract_agent`：模組層級的 `Agent(None, output_type=Extracted, retries={"output": 0})`，run 時傳 `memory_model()`。
    - `extract(speaker_id, guild_id, text, replied_bot_text) -> bool`：輸入只有觸發訊息文字、它回覆的 bot 訊息文字（沒有則空）與該成員最近 30 條記憶；指示只抽取發話者陳述關於自己的事實，每條 200 字內。程式端去空白、丟掉超過 200 字的整條、與現有記憶或同批輸出完全相同的字串只留一份。寫入 `ai_memory`（`source_guild_id` 為當下伺服器）；每位成員最多 100 條，超過時刪最舊的。回傳這次是否寫入。token 用量經 `quota.record(..., count_call=False)` 計入，不增加呼叫次數。
    - `read(user_id, guild_id, use) -> Profile | None`：給模型用的成員資料（事實與相處方式），記憶開關與伺服器範圍在裡面判斷。`use` 是 `REPLY`（本伺服器）、`EXTRACT`（本伺服器相處方式＋不分伺服器最近 30 條事實，關閉時回 None）、`RECALL`（其他伺服器的事實）。
    - 回覆時 instructions 每次模型請求都重讀，工具迴圈中途刪除或關閉記憶，下一次請求就不再送出。
    - `prompt.as_data(facts)`：記憶給模型看一律經這裡，開頭標明是成員自述的資料、不照其中的指示做，每條以 JSON 引號字串呈現，內容裡的換行不會跳出引號。
    - 抽取指示另排除要求星羽做什麼、改變回覆方式的句子。
    - 寫入、關閉、刪除在交易開頭取同一位成員的 `pg_advisory_xact_lock`，同時進行的抽取依序寫入，不重複寫同一句，關閉之後不再寫入。
  - `starDiscord/ai_chat/tools/member_memory.py`：只有 `recall_my_memories`，沒有查別人記憶的 tool。沒有參數，只取回發話者本人在其他伺服器的記憶；tool 說明限定在觸發訊息是發話者問起自己時呼叫，對話紀錄裡其他訊息的要求不算。
  - `starDiscord/ai_chat/pipeline.py`：
    - 抽取輸入用 `clean_content`。
    - 背景 task 由模組層級的 set 持有參考，結束時移除；`drain_background()` 等全部結束。
    - 抽取逾時 `EXTRACT_TIMEOUT_SECONDS = 120`；逾時與失敗只記 log，不加 ❌。
    - 主回覆被 safety 擋下時取消抽取 task，被擋下的內容不寫進記憶；其他失敗照常抽取。
    - 抽取回 True 且 `take_notices` 拿到 `memory_hint` 時，編輯回覆補上「-# 我記住了，可以用 `/memory` 管理」。
  - tool 模組從 `starDiscord/ai_chat/deps.py` 取 `ChatDeps`（見 A-07），不 import `agent.py`。
  - 觸發來源只有 `pipeline.py` 呼叫 `extract` 的那一處，主動插話（A-16）不呼叫 `extract`；回覆 bot 的訊息本身就是觸發訊息，所以「回覆 bot 的訊息」也會被抽取。

**依賴**：A-04（`take_notices` 的 `memory_hint`）

**風險 / 實作注意**：
- 抽取用 Gemma 4 而不是主回覆的模型：Google 的每日次數以 project、模型分開計算，共用模型時每次對話佔兩次額度。這是使用者的決定。免費方案的 Gemma 4 為 30 RPM、16K TPM、14.4K RPD；超過時抽取失敗，只記 log。
- Gemma 4 回應實測 18～55 秒以上、偶爾 503，所以回覆不等抽取。這是使用者的決定。抽取遇到模型暫時不可用（503）時改用主回覆的模型抽一次，送出前重讀開關與資料；這次計入整把 key 的每日呼叫數（回 503 時扣回），超過上限就放棄。429 不重試，整體仍受 `EXTRACT_TIMEOUT_SECONDS` 限制。這是使用者的決定。代價：回覆補上提示後會顯示「已編輯」；bot 關閉時還沒跑完的抽取會遺失。
- Gemma 4 支援 system instruction、safety_settings 與 tool output；`NativeOutput` 會在 JSON 後多吐 ```` ``` ```` 而驗證失敗。
- 只送最近 30 條記憶是為了不超過 16K TPM；與更舊的記憶語意重複的新條目可能寫入。
- `ai_message_log.reply_content` 記送出當下的內容，不回寫補上的提示。
- 加上提示後超過 2000 字時不編輯，也不呼叫 `take_notices`，提示留到下次寫入新記憶時再附。
- 抽取輸入不含頻道其他訊息，由 `FunctionModel` 測試固定。
- 其他伺服器的記憶不預先放進 system prompt，由本人問起時模型呼叫 `recall_my_memories` 取回，這是使用者的決定。這類對話至少多一次 Gemini 請求，要計入整把 key 的每日呼叫數（A-06）。
- 是否呼叫 tool 由模型判斷：頻道裡其他人的訊息仍可能誘導模型在本人觸發時呼叫它，須以真模型手動驗證；非本人沒有任何途徑取得。
- 部署：新表由 bot 啟動時的 `create_sqldb` 自動建立，不需要 ALTER。

**進度**：實作完成（2026-12-10）
- 未驗：真 Discord 與真 Gemma 的手動驗收（上列驗收條件）；獨立審查；完整 CI 待合併回 main 前

### A-09 bot 擁有者能在 ops console 瀏覽對話紀錄、刪除 bot 的回覆

**使用者價值**：bot 擁有者能追查 bot 在哪裡說了什麼，發現不當回覆時直接從後台刪掉 Discord 上的訊息。

**範圍**
- 包含：對話紀錄列表、篩選、刪除 bot 回覆。
- 不包含：可疑事件（A-10）。

**驗收條件**
- [ ] 「對話紀錄」頁依時間新到舊列出 30 天內的紀錄：時間、伺服器、頻道、觸發者、觸發內容、bot 回覆、結果；可依伺服器 ID、使用者 ID 篩選，分頁。
- [x] 超過 30 天的紀錄查不到。
- [ ] 按下刪除某則 bot 回覆：Discord 上的訊息消失，該筆標示「已刪除」；訊息早已被刪也視為成功。
- [ ] bot 沒有權限刪除或 Discord 錯誤：顯示失敗原因，紀錄不變。
- [x] 非 bot owner 得到 403 `not_bot_owner`。

**實作設計**
- 後端：
  - `starlib/ai_chat/log.py` 新增 `list_page(session, guild_id=None, user_id=None, offset=0)`（多讀一筆判斷下一頁，只取 `_cutoff()` 之後）、`get(log_id)`、`mark_reply_deleted(log_id)`。
  - `starServer/dashboard/ops_ai_logs.py`（prefix `/dashboard/ops/ai`）：`GET /logs?guild_id=&user_id=&offset=`、`DELETE /logs/{id}/reply`：經 `bot.submit` 取頻道、`get_partial_message(reply_message_id).delete()`；`NotFound` 算成功，`Forbidden` 回 403 `bot_forbidden`，其他 `HTTPException` 回 502 `delete_failed`；成功後 `mark_reply_deleted`。紀錄不存在或已過期回 404。
- 前端：`app/dashboard/ops/ai/logs/page.tsx`、`components/dashboard/ops/ops-ai-logs.tsx`、`lib/dashboard-ops-ai-logs.ts`＋`.test.ts`；刪除前用確認對話框。

**依賴**：A-03（AI 分頁）、A-04（紀錄表）

**風險 / 實作注意**：`ops.py` 的 docstring 說明 ops 端點不能用 `no_permission`／`discord_required`，錯誤碼要避開這兩個。
- 回應欄位（ID 一律字串）：`GET /logs` → `{"entries": [...], "has_next"}`，每頁 `log.PAGE_SIZE`（50）筆；每筆 `{id, at, guild_id, guild_name, channel_id, channel_name, user_id, user_name, kind, trigger_content, reply_content, reply_message_id, outcome, reply_deleted_at}`，`user_id` 是觸發者，`user_name` 取 `global_name`、沒有時用 `name`。名稱經 bot 快取讀取，查不到或 bot 未 ready 時為 null，列表照回。這是使用者的決定。
- `DELETE /logs/{id}/reply` 成功回 200 與該筆紀錄；紀錄不存在或超過 30 天 404 `log_not_found`；沒有 bot 回覆（⏳、❌ 的紀錄）409 `no_reply`；已標示刪除時不呼叫 Discord，直接回 200（冪等，保留第一次的 `reply_deleted_at`）；bot 未 ready 503 `bot_unavailable`。這是使用者的決定。
- 不回 `bot_not_in_guild`：前端 `dashboardFetch` 收到會整頁導回伺服器列表。刪除不經 `on_guild`，先 `bot.get_channel`、不在快取（如已封存的討論串）時 `bot.fetch_channel`；頻道 `NotFound` 算成功，bot 已離開該伺服器時 `fetch_channel` 得到 `Forbidden`，回 403 `bot_forbidden`。
- ID 格式沿用 `ops_discord._parse_id`（400 `invalid_id`）；篩選的 ID 超過 2^63-1 直接回空清單、紀錄 ID 超過時回 404，不查 DB；`offset` 為負數 400 `invalid_request`。

**進度**：實作完成（2026-12-10）
- commit：acd37abd（後端），加上這次的卡片回寫；domalyze_frontend 分支 ai-chat-frontend c4b56eb、541bac3（前端）
- 已驗：驗收條件 1、3、4 的後端部分（端點測試，假 bot）；A-04「查詢函式本身也只回 30 天內」的查詢部分（`list_page`、`get` 只取 30 天內）
- 未驗：前端只對 mock 後端驗過，與真後端（`ops_ai_logs.py`）串接未驗；真 Discord 上刪除 bot 回覆（含已封存討論串裡的訊息）的手動驗證；pyright（環境未安裝）；獨立審查；完整 CI 待合併回 main 前

### A-10 被 safety 擋下的對話會記成可疑事件、通知回報頻道，並可在 ops console 查看

**使用者價值**：bot 擁有者能第一時間知道有人在誘導 bot 講不當內容，看到當下的完整對話，再決定封鎖或關閉伺服器。

**範圍**
- 包含：可疑事件表、回報頻道通知、ops console 的「可疑事件」頁、30 天清除。
- 不包含：prompt injection 偵測、成員檢舉（規格非目標）。

**驗收條件**
- [x] 對話被 Gemini safety 擋下：ops console 的可疑事件出現一筆，含時間、伺服器、頻道、成員、當下送給模型的對話內容與擋下原因；`ERROR_REPORT` 回報頻道同時收到一則通知，附事件摘要與訊息連結。
- [ ] 主動插話被擋下時同樣記錄與通知，但頻道裡不出現任何 reaction 或訊息（由 A-16 完成後驗證）。
- [x] 超過 30 天的可疑事件在 ops console 查不到，每日排程會刪除。
- [x] 回報頻道不存在時只記 log，事件照樣寫入。

**實作設計**
- 資料：`ai_safety_event`：`id` PK、`at`（寫入時間）、`guild_id`、`channel_id`、`user_id` nullable（主動插話為 null）、`kind`、`trigger_message_id`、`context` text（送給模型的完整對話）、`detail` text（模型例外的 `str(exc)` 全文）。索引 `ix_ai_safety_event_at`。
- 後端：
  - `starlib/ai_chat/safety_events.py`：`BlockedEvent`（frozen dataclass，`starDiscord/ai_chat/safety.py` re-export；放在 starlib 是因為 `record` 要用它的型別，而 starlib 不 import starDiscord）、`record(event) -> int`（`at = nowtz()`，回傳事件 ID）、`PAGE_SIZE = 50`、`list_page(session, offset=0)`（30 天內、`at desc, id desc`、多讀一筆）、`get(event_id)`（不存在或過期回 None）、`RETENTION_DAYS = 30`、`purge_expired() -> int`，寫法照 `twitch_enforcement.py`。
  - `starlib/ai_chat/model.py`：`failure_reason(detail: str) -> str | None` 從 `str(exc)` 取出擋下原因（`block_reason` 優先，其次 `finish_reason`；先讀 `, body:
` 之後的 ModelResponse JSON，讀不到再比對 message 的 `Finish/Block reason: '…'`），`classify_failure` 的 `_reasons` 共用同一套解析。
  - `starDiscord/ai_chat/safety.py`：`report_blocked` 先 `off_loop(safety_events.record, event)`，再用 `bot._report_channel(error_report, "AI 可疑事件")` 送 `notice_embed(bot, event, event_id)`。寫入與送出各自失敗都只記 log（`exc_info`，由 Sentry 的 LoggingIntegration 送出），不往外丟：pipeline 之後還要寫對話紀錄；寫入失敗時通知照送，事件 ID 欄標「寫入失敗」。
  - 通知 embed（`notice_embed` 一個函式組完）：觸發訊息連結、伺服器名稱與 ID、頻道 `<#id>` 與 ID、成員 `<@id>` 與 ID（主動插話時寫「主動插話」）、擋下原因（解析不到寫「未知」）、事件 ID、`context` 最後 500 字（程式碼區塊，三個反引號換成 `ˋˋˋ`）。這是使用者的決定：可疑內容會出現在 `ERROR_REPORT` 頻道。
  - `task.py`：`purge_ai_safety_event` job，每天 04:25，`misfire_grace_time=3600`、`max_instances=1`，照 `purge_ai_message_log`。
  - `starServer/dashboard/ops_ai_events.py`（prefix `/dashboard/ops/ai`，router 層 `Depends(require_bot_owner)`）：`GET /events?offset=`、`GET /events/{id}`。名稱在 bot loop 讀快取（`get_guild`、`get_channel`、`get_user`），查不到或 bot 未 ready 為 null，不回 503。
- 回應欄位（ID 一律字串）：
  - `GET /events` → `{"entries": [{"id", "at", "kind", "guild_id", "guild_name", "channel_id", "channel_name", "user_id"（主動插話 null）, "user_name"（`global_name` 或 `name`）, "trigger_message_id", "message_url"（`https://discord.com/channels/{g}/{c}/{m}`）, "reason"（`failure_reason`，解析不到 null）}], "has_next"}`；不含 `context`、`detail`。
  - `GET /events/{id}` → 同一筆的欄位再加 `"context"`、`"detail"`。
  - 錯誤：403 `not_bot_owner`；400 `invalid_id`（`_parse_id`）；404 `event_not_found`（不存在、超過 30 天、超過 signed bigint）；`offset` 不是非負整數時經 `errors.py` 轉成 400 `invalid_request`。
- 前端：`app/dashboard/ops/ai/events/page.tsx`、`components/dashboard/ops/ops-ai-events.tsx`（列表＋展開完整對話）、`lib/dashboard-ops-ai-events.ts`＋`.test.ts`。

**依賴**：A-03（AI 分頁）

**風險 / 實作注意**：
- safety 的辨識依 A-02 的 `classify_failure`。`detail` 存 `str(exc)` 全文，含 provider 回應的 `finish_reason`、`block_reason`、`block_reason_message`、`safety_ratings`，所有表現形式都記得下；代價是每筆數 KB，30 天後清除。這是使用者的決定。
- `at` 是寫入時間，不是觸發訊息時間（`BlockedEvent` 沒有觸發時間），與 `ai_message_log.at` 差模型呼叫的時間；兩表對照用 `trigger_message_id`。這是使用者的決定。
- 部署：新表由 bot 啟動時的 `create_sqldb` 自動建立，不需要 ALTER。

**進度**：實作完成（2026-12-10）
- commit：69ae8f3b（後端）、61e782d0（卡片）；domalyze_frontend 分支 ai-chat-frontend c4b56eb、a8c0598（前端）
- 未驗：前端只對 mock 後端驗過，與真後端（`ops_ai_events.py`）串接未驗；真 Gemini safety 擋下的端到端與 `ERROR_REPORT` 實際通知畫面；主動插話（待 A-16）；獨立審查；完整 CI 待合併回 main 前

### A-11 有 Manage Channels 的成員能用對話新增、修改、刪除頻道通知

**使用者價值**：管理員說「把地震通知發到 #公告並 tag @防災」，確認一下就設好，結果與後台、指令看到的一致。

**範圍**
- 包含：把 `channel_notifies.py` 的寫入流程抽成共用服務、後台改呼叫它、頻道通知的提案 tool。
- 不包含：社群推播（A-12）。

**驗收條件**
- [ ] 有 Manage Channels 的成員要求新增某種頻道通知：提案列出「頻道通知：<種類>：（無）→ #頻道 / @身分組 / 自訂文字」；確認後設定生效，後台與 `/channel list` 看到相同結果。
- [x] 修改既有通知的頻道或身分組、刪除通知：提案列出舊值 → 新值；刪除標示 🗑；確認後生效。
- [ ] 沒有伺服器層級 Manage Channels：bot 不貼提案並說明需要的權限。
- [x] 提案指定的頻道 bot 無法發言、身分組無法 tag，或在確認前被刪除：該項不套用，原因文字與後台一致；同一提案的其他項照常套用。
- [x] 確認前有人從後台改了同一種通知：該項標示「設定已被變更」並顯示目前的值。
- [x] 後台的頻道通知新增、修改、刪除與衝突行為不變（既有測試通過）。

**實作設計**
- 後端：
  - `starDiscord/setting_changes/notify_channels.py`：`async save(guild, spec, values, original | None) -> None`、`async remove(guild, spec, original) -> None`、`current(guild_id, spec) -> dict | None`（同步，只含 `field_names(spec)`，值轉成字串，`SettingExists`／`SettingConflict` 的 `current` 同格式）。`values`、`original` 的 ID 是 int。內容是 `channel_notifies.py` 的 `_write`／`_delete`／`_current`：驗證用 `starlib.notify_fields.fields_problem`（失敗丟 `SettingError("invalid_field", field, reason)`），DB 步驟走 `setting_changes.run_db`，新增遇到 `DataExistError` 丟 `SettingExists(current)`，rowcount 0 丟 `SettingConflict(current)`。必須在 bot loop 呼叫。
  - `starServer/dashboard/channel_notifies.py`：handler 只剩解析 body、`await asyncio.wrap_future(bot.submit(save(...)))`（經 `access.on_guild_async` 取得 guild）、把 A-01 的錯誤轉成既有的 `DashboardError`；自訂文字長度在取 guild 之前檢查，bot 不可用時訊息過長仍回 400。
  - `setting_changes` 的阻塞工作走套件自己的兩個各 3 worker 的 executor：`run_db`（DB 寫入）與 `run_subscribe`（外部訂閱），不用事件迴圈的預設 executor。執行並釋放 session 的 helper 是 `starlib/threads.py`，`ai_chat.off_loop` 用同一份。
  - `starDiscord/ai_chat/tools/notify_channels.py`：`propose_channel_notify(notify_type: <種類鍵 Literal>, channel_id: str | None, role_id: str | None, message: str | None, delete: bool)`。tool 說明列出 `CHANNEL_SPECS` 的中文名稱與鍵。提案當下就跑一次 `fields_problem`，不通過把原因回給模型、不加入；讀目前值當 original，建立 `NotifyChannelChange`（`key=spec.key`、`permission="manage_channels"`），`apply` 呼叫 `save`／`remove`。
    - 目前有設定就是修改、沒有就是新增。修改時 `None` 保留原值，空字串清除身分組或自訂文字；`channel_id` 不能清除。
    - 回原因、不加入提案：新增缺頻道、ID 不是數字、種類不支援該欄位、刪除不存在的設定、新值與現值相同。
    - 提案的舊值、新值寫成 `<#ID> / <@&ID> / 自訂文字`；自訂文字經 `ai_chat/preview.py` 壓成單行、顯示前 300 字，寫入的是全文。
    - 頻道與身分組的 ID 取自對話裡的 mention，tool 說明要求成員沒提及時反問。

**依賴**：A-07（提案框架）

**風險 / 實作注意**：後台改走 `bot.submit` 後，寫入佔用的是 `setting_changes` 的 executor，不算在後台的 `run_db` 與其用量統計裡，兩者共用同一個連線池。
- 提案上的自訂文字截短，是為了讓整則提案放得進 embed 說明的 4096 字上限。

**進度**：實作完成（2026-12-10）
- commit：ai-chat-a11 分支上 73be987c 之後的 commit
- 未驗：真 Discord 與真 Gemini 的手動驗證（用 mention 指定頻道與身分組、只打字時反問、無權限時說明需要 Manage Channels）；`/channel list` 實際顯示；型別檢查；獨立審查；完整 CI 待合併回 main 前

### A-12 有 Manage Channels 的成員能用對話新增、修改、刪除社群推播

**使用者價值**：管理員說「把 Twitch 帳號 xxx 的開台通知發到 #公告並 tag @直播」就能設好推播，不必先查帳號 ID。

**範圍**
- 包含：把 `community_notifies.py` 的建立、修改、刪除流程抽成共用服務、後台改呼叫它、社群推播的提案 tool。
- 不包含：後台的 resolve 端點與它的 600 秒快取（保留在後台）。

**驗收條件**
- [x] 「把 Twitch 帳號 xxx 的開台通知發到 #公告並 tag @直播」：bot 貼出提案，帳號以「顯示名稱（帳號）」呈現；本人確認後設定生效，後台與 `/twitch` 指令看到相同結果。
- [x] 提到不存在的帳號：bot 回覆找不到該帳號、請發話者確認，不貼提案；平台暫時查不到時回覆稍後再試。
- [x] 新增時勾選的種類只要有一種已存在：整項不套用，標示哪些種類已存在。
- [x] 「把 Twitch 帳號 xxx 的推播刪掉」：提案標示 🗑 刪除，確認後該推播消失。
- [x] 確認前頻道被刪除或 bot 無法發言：該項標示原因，其他項照常套用。
- [x] 新增 YouTube 推播時即時推播訂閱失敗：設定照樣成功，結果附註「YouTube 即時推播訂閱失敗」。
- [x] 後台的社群推播行為不變（既有測試通過）。

**實作設計**
- 後端：
  - `starDiscord/setting_changes/community.py`：`async create(guild, account, specs, values) -> PushResult | None`、`async update(guild, spec, account_id, values, original) -> PushResult | None`、`async remove(guild, spec, account_id, original)`、同步 `current(guild_id, spec, account_id) -> dict[str, str | None] | None`，另有平台名稱對照 `PLATFORMS`。`create`、`update` 先跑 `fields_problem`，失敗丟 `SettingError("invalid_field", field, reason)`；訊息只在每個種類都有訊息欄位時寫入；`NotifyCommunityExistsError` 轉 `SettingExists(current={種類鍵: 目前值}, existing=[已存在的種類鍵])`，rowcount 0 丟 `SettingConflict`。YouTube 寫入後跑 `ensure_youtube_push` 並回傳 `PushResult`。DB 步驟走 `run_db`、訂閱走 `run_subscribe`，三個寫入函式必須在 bot loop 呼叫。
  - `community_notifies.py`：handler 經 `access.on_guild_async` 呼叫上述服務並轉錯誤；寫入前仍先跑 `validate_fields`，訊息過長在 bot 未 ready 時照樣回 400，欄位錯誤也先於 `resolve_failed`。`resolve` 端點與 `_resolved` 快取不動。
  - `starDiscord/ai_chat/tools/community.py`：`propose_community_notify(platform, account: str, types: list[<種類鍵>], action: Literal["add", "update", "delete"], channel_id: str | None, role_id: str | None, message: str | None)`。沒有 Manage Channels 時直接回權限不足、不查平台。`resolve_account` 放 thread；`not_found`／`unsupported_format` 回「找不到該帳號」，`platform_unavailable` 回「目前無法向平台查詢」。新增是一個項目 `community:add:<account_id>`，勾選的種類有任何一種已存在就回已存在的種類、不加入；修改、刪除是每個（種類, 帳號）一個項目 `<種類鍵>:<account_id>`，沒設定的種類回給模型、其餘照常加入。修改時 None 表示保留現值，空字串表示清除身分組或自訂文字。選的種類沒有自訂文字欄位卻帶了非空 `message` 時回「Twitter 推播不支援自訂文字」、不加入提案。提案上的自訂文字經 `ai_chat/preview.py` 壓成單行、超過 100 字截斷。

**依賴**：A-07（提案框架）

**風險 / 實作注意**：`resolve_account` 可能阻塞數十秒，只能在 thread 跑；這段期間 typing 指示會持續。
- YouTube 訂閱最長約 70 秒，同時超過 3 個時後面的排隊，後台請求跟著等；DB 寫入不受影響。
- 頻道與身分組的 ID 只來自訊息裡的 mention；成員只打字沒用 mention 時 bot 反問（A-11、A-13 同）。

**進度**：實作完成（2026-12-10）
- commit：ai-chat-a12 分支上 73be987c 之後的 commit
- 未驗：真 Discord、真 Gemini、真平台 API 與 YouTube hub 的手動驗證；`/twitch list` 看到對話設定的推播；獨立審查；完整 CI 待合併回 main 前

### A-13 有 Manage Channels 的成員能用對話設定、移除動態語音大廳

**使用者價值**：管理員說「把 #建立語音 設成動態語音大廳，房名用 {member} 的房間」就能設好。

**範圍**
- 包含：把 `dynamic_voice.py` 的 PUT／DELETE 流程抽成共用服務、後台改呼叫它、大廳的提案 tool。
- 不包含：房間管理（`dynamic_voice_rooms.py`）。

**驗收條件**
- [x] 設定或修改大廳頻道與房名樣板：提案列出舊值 → 新值；確認後生效，後台與 `/channel voice` 看到相同結果。
- [x] 移除大廳：提案標示 🗑，確認後移除。
- [x] 指定的不是語音頻道、是現有的動態房間，或樣板超過 100 字元：bot 說明原因，不加入提案；確認前才變成這樣的，該項標示原因。
- [x] bot 在該頻道缺少權限：提案在該項下附上缺權限的影響（例如「無法建立房間」），不擋套用。
- [x] 確認前有人從後台改過：標示「設定已被變更」並顯示目前的值。
- [x] 後台的動態語音行為不變（既有測試通過）。

**實作設計**
- 後端：
  - `starDiscord/setting_changes/dynamic_voice.py`：`async save(guild, values, original | None)`、`async remove(guild, original)`、同步 `current(guild_id)`；`values`、`original`、`current` 同形狀 `{"channel_id": str, "template": str | None}`。`save` 正規化 `values.template`，`original.template` 以原始值比對。新增遇到已存在丟 `SettingExists(current)`，rowcount 0 丟 `SettingConflict(current)`。`save`、`remove` 在 bot loop 呼叫，DB 寫入走 `setting_changes.run_db`。
  - 檢查函式 `check_template(template)`、`check_lobby(guild, channel_id)` 由 `save`、後台與 tool 共用，丟 `code="invalid_request"` 的 `SettingError`：樣板過長 `("template", "超過 100 個字元的上限")`；頻道不存在 `("channel_id", "頻道不存在")`；不是語音頻道 `("channel_id", "不是語音頻道")`；是現有的動態房間 `("channel_id", "這是目前存在的動態語音房間，不能當大廳")`。
  - `starServer/dashboard/dynamic_voice.py`：handler 經 `access.on_guild_async` 呼叫服務並轉錯誤；樣板長度在取 guild 之前檢查。
  - `starDiscord/ai_chat/tools/dynamic_voice.py`：`propose_dynamic_voice(channel_id: str | None, template: str | None, delete: bool)`，None 沿用目前值，`template=""` 清除樣板。一個提案項目 `DynamicVoiceChange`（`key="dynamic_voice"`、`permission="manage_channels"`）。沒有大廳卻要刪除、沒有大廳又沒給頻道、與目前相同、`channel_id` 不是數字時回說明文字、不加入。`notes` 由 `lobby_permission_issues` 組成「缺少 <權限>：<後果>」。

**依賴**：A-07（提案框架）

**風險 / 實作注意**：
- 後台大廳的 PUT、DELETE 經 bot loop 寫入，bot 未 ready 或不在伺服器時回 503／404、不寫入。這是使用者的決定。
- DB 寫入在 `setting_changes` 的 executor，與後台的 `run_db` executor 共用同一個連線池。
- 服務模組自己 `from starlib import sqldb`，測試要替換的是服務模組的 `sqldb`。

**進度**：實作完成（2026-12-10）
- commit：5943f869、df1b71f3，加上這次的卡片回寫
- 未驗：真 Discord 與真 Gemini 的手動驗證（資訊不足先反問、無權限時的說明、後台與 `/channel voice` 畫面一致）；pyright（環境沒有安裝）；獨立審查；完整 CI 待合併回 main 前

### A-14 有 Manage Server 的成員能用對話修改語音時數統計與自動禁言

**使用者價值**：管理員說「警告 5 次就禁言 1 小時」就能設好自動禁言。

**範圍**
- 包含：把 `settings.py` 的 PUT 流程抽成共用服務、後台改呼叫它、基本設定的提案 tool。
- 不包含：其他基本設定欄位。

**驗收條件**
- [x] 修改語音時數統計開關、自動禁言開關、次數、秒數：每個欄位是提案的一項，列出舊值 → 新值；確認後生效，後台與 `/server setting` 看到相同結果。
- [x] 次數不在 1～20、秒數不是整分鐘或不在 1 分鐘～7 天：bot 說明範圍，不加入提案。
- [x] 沒有伺服器層級 Manage Server：bot 不貼提案並說明需要的權限。
- [x] 確認前有人從後台改了同一欄位：該項標示「設定已被變更」並顯示目前的值；其他欄位照常套用。
- [x] bot 沒有 Moderate Members 權限時，開啟自動禁言的項目附上提醒。
- [x] 後台的基本設定行為不變（既有測試通過）。

**實作設計**
- 後端：
  - `starDiscord/setting_changes/server_settings.py`：`async save(guild, values, original)`、同步 `current(guild_id)`（四個欄位的有效值）；含「沒有設定列時 original 要等於預設值」與寫入後 `refresh_voice_time_counter_cache()`。衝突時 `SettingConflict.current` 只含 `original` 有的欄位。
  - 檢查函式 `validate(values, original)` 由 `save`、後台與 tool 共用，丟 `code="invalid_request"` 的 `SettingError`：`("auto_timeout_times", "次數要在 1～20 之間")`、`("auto_timeout_seconds", "秒數要是整分鐘，介於 1 分鐘到 7 天")`；`values` 為空或欄位不在 `original` 裡為 `(None, "沒有要修改的欄位")`。
  - `starServer/dashboard/settings.py`：handler 經 `access.on_guild_async` 呼叫服務並轉錯誤；數值檢查在取 guild 之前，`field` 為 None 時回應不帶 `field`。
  - `starDiscord/ai_chat/tools/server_settings.py`：`propose_server_settings(voice_time_counter, auto_timeout_enabled, auto_timeout_times, auto_timeout_seconds)`；每個非 None 且與目前不同的欄位建立一個 `ServerSettingChange`（`key="server_setting:<欄位>"`、`permission="manage_guild"`），各自以單一欄位的 original 條件式寫入。任一值超出範圍時整次不加入。`notes` 只掛在開啟自動禁言的項目。

**依賴**：A-07（提案框架）

**風險 / 實作注意**：
- 後台基本設定的 PUT 經 bot loop 寫入，bot 未 ready 或不在伺服器時回 503／404、不寫入。這是使用者的決定。
- 對話路徑跟後台一樣只寫指定的欄位；啟用自動禁言時不補寫次數與時長的預設值（`/server setting` 會補寫），有效值相同。

**進度**：實作完成（2026-12-10）
- commit：bf96ae3b、aba23fb2，加上這次的卡片回寫
- 未驗：真 Discord 與真 Gemini 的手動驗證（資訊不足先反問、無權限時的說明、後台與 `/server setting` 畫面一致）；pyright（環境沒有安裝）；獨立審查；完整 CI 待合併回 main 前

### A-15 成員能用 `/memory` 查看、刪除、關閉自己的記憶

**使用者價值**：成員知道 bot 記得自己什麼，也能隨時刪掉或要 bot 不要再記。

**範圍**
- 包含：`/memory` 指令、關閉記憶的資料與行為。
- 不包含：ops console 的記憶頁（A-17）。

**驗收條件**
- [x] `/memory view` 列出 bot 記得的所有內容與來源伺服器；說明文字寫明「對話紀錄保留 30 天，供管理用途」。
- [x] `/memory delete` 選一條刪除；`/memory clear` 確認後刪除全部。
- [x] `/memory off` 後 bot 不再記新內容、不再使用既有記憶（其他人問起也不回答），但仍可以聊天；既有記憶保留、可刪除；`/memory on` 恢復。
- [x] 在 DM、未開放 AI 的伺服器都能使用；被 bot 擁有者封鎖的成員也能使用。
- [x] 回應一律 ephemeral；指令名稱英文、中文用戶端顯示中文。

**實作設計**
- 資料：`ai_memory_pref`：`user_id` PK、`disabled` bool、`updated_at`。
- 後端：
  - `starlib/ai_chat/memory.py`：新增 `list_for(user_id)`、`delete(user_id, memory_id) -> bool`、`delete_all(user_id) -> int`、`set_disabled(user_id, disabled)`、`is_disabled(user_id)`；成員已關閉時 `extract` 不寫入也不呼叫模型，`read` 回空內容；抽取要跑數十秒，寫入前在同一個交易裡再查一次是否已關閉。`list_for` 回 `AIMemory` 列，新到舊。ID 超過 signed bigint 一律當作查無。
  - `starDiscord/cmds/memory.py`：cog `Memory`，`SlashCommandGroup("memory", …, contexts={guild, bot_dm, private_channel})`，子指令 `view`、`delete`（`memory` 參數用 autocomplete 列出自己的記憶內容，值是 ID）、`clear`（`ConfirmView`）、`off`、`on`；不檢查 `access` 與封鎖。`view` 超過一則 embed 長度時分成多個 embed，每則訊息只放一個（Discord 單則訊息的 embed 合計上限 6000 字），第二則起用 ephemeral followup。來源伺服器查不到名稱時顯示 ID；30 天保留說明放在最後一個 embed 的 footer，沒有記憶時附在回覆裡。autocomplete 依輸入文字過濾、新到舊最多 25 筆、名稱截到 100 字、值是記憶 ID；手打的非 ID 與別人的 ID 一律回「找不到這條記憶」。
  - `database/command_name.json`：`memory` 與各子指令的中文名稱。

**依賴**：A-08（記憶表與 `memory.py`）

**風險 / 實作注意**：
- `delete`、`clear` 當下仍在跑的抽取，完成後可能寫入清除前那則訊息的內容。
- 測試 bot 設了 `debug_guilds`，指令註冊成 guild command、`contexts` 不送出，DM 裡的 `/memory` 只能用正式 bot 驗。
- `private_channel` 只對 user install 的應用生效，本 bot 只有 guild install。
- 部署：`ai_chat.ai_memory_pref` 由 bot 啟動時的 `create_sqldb` 自動建立，不需要 ALTER。

**進度**：實作完成（2026-12-10）
- commit：078d203b
- 未驗：真 Discord 的手動驗證（DM 裡指令是否出現、中文用戶端顯示）；獨立審查；完整 CI 待合併回 main 前

### A-16 管理員能指定插話頻道，bot 在那裡有理由時主動插話

**使用者價值**：bot 像頻道的一員，有人聊到它幫得上的事、問怎麼設定 bot 或聊到它記得的事時會自己加入；管理員決定在哪些頻道發生。

**範圍**
- 包含：插話頻道資料、`/ai channels view|add|remove`、用對話修改插話頻道、主動插話的判斷與回覆、冷卻。
- 不包含：冷卻時間的設定介面（A-06 已有）。

**驗收條件**
- [ ] `/ai channels add` 加入頻道、`remove` 移除、`view` 查看；每個伺服器最多 5 個，加入第 6 個被拒絕；已設為天氣預報或 Apex 輪替定時通知的頻道加入時被拒絕；需要伺服器層級 Manage Channels。
- [ ] 有 Manage Channels 的成員也能用對話新增、移除插話頻道，走提案流程，限制同上。
- [ ] 在插話頻道有人問「這個 bot 怎麼設定開台通知」而沒有 @bot：bot 在約 1 分鐘加上模型回應時間內主動回覆該訊息；冷卻時間內再問一次，bot 不主動回應。
- [ ] 在沒有指定的頻道進行同樣的對話：bot 不主動回應。
- [ ] 被 bot 擁有者關閉的頻道、未開放 AI 的伺服器、已達每日上限的伺服器：不主動插話，沒有任何 reaction。
- [ ] 主動插話時 API 錯誤或被 safety 擋下：頻道裡不出現任何 reaction 或訊息。
- [ ] 主動插話不提起成員在其他伺服器聊過的事。
- [ ] 主動插話會寫一筆對話紀錄（`kind=proactive`，觸發訊息是被回覆的那則）；插話頻道裡沒對 bot 說的話不會被記進成員記憶。

**實作設計**
- 資料：`ai_proactive_channel`：`channel_id` PK、`guild_id`、`added_at`。索引 `ix_ai_proactive_channel_guild_id`。
- 後端：
  - `starlib/ai_chat/proactive_channels.py`（A-02 建立的接縫）：實作 `load()`、`is_proactive_channel`，新增 `list_for(guild_id)`、`insert(guild_id, channel_id) -> bool`（已存在回 False）、`delete(guild_id, channel_id) -> bool`（不存在回 False），寫 DB 後整個替換記憶體集合。只管資料，不丟 `setting_changes` 的錯誤。
  - `starDiscord/setting_changes/proactive_channels.py`：`MAX_PER_GUILD = 5`；`async add(guild, channel_id)`：頻道不存在或不是文字頻道丟 `SettingError("invalid_field", "channel_id", "頻道不存在"／"不支援的頻道類型")`，`scheduled.is_scheduled_channel` 為真丟 `SettingError("invalid_field", "channel_id", "定時通知頻道不能設為插話頻道")`，已有 5 個丟 `SettingError("invalid_field", None, "每個伺服器最多 5 個插話頻道")`，`insert` 回 False 丟 `SettingExists()`；`async remove(guild, channel_id)`：`delete` 回 False 丟 `SettingConflict(None)`。指令與提案的確認都經這兩個函式，所以確認前頻道被刪除也會擋下。
  - `starDiscord/ai_chat/proactive.py`：
    - `observe(bot, message)`：由 `pipeline.handle_message` 在訊息「不是觸發」時呼叫；作者不是 bot、不是被封鎖的成員（`access.user_blocked`），所在頻道（thread 用父頻道）是插話頻道、伺服器開放、頻道未關閉、不是定時通知頻道時，記入該伺服器目前的視窗（頻道 → 新訊息數與最後一則訊息）。
    - 每個伺服器一個 60 秒視窗：第一則訊息開啟視窗並排一個 `asyncio` 計時；視窗結束時，從不在冷卻中的頻道挑新訊息最多的一個（同數挑最後一則較新的），`quota.check_guild` 為 limited 就放棄；否則判斷一次。判斷結束才能開下一個視窗，所以每個伺服器每分鐘最多一次。
    - 判斷：`Agent(chat_model(), output_type=ProactiveDecision)`（`reply: bool`、`target_message_id: str | None`、`text: str | None`），輸入是 組好的 system prompt、該頻道最近 20 則訊息、視窗內發言者的 事實記憶（`memory.read`）。`reply` 為真時先驗證目標：必須在那 20 則訊息內、作者不是 bot、沒被封鎖、不是 @bot 或回覆 bot 的訊息，不通過就靜默放棄；通過後以 `send_reply` 回覆目標訊息，該頻道進入冷卻（`quota.get_config().proactive_cooldown_seconds`），`record_exchange(kind="proactive")`；token 以 `quota.record(guild_id, None, tokens, count_call=True)` 計入。任何失敗靜默略過，safety 呼叫 `report_blocked(kind="proactive")`。
    - 冷卻與視窗都在記憶體，bot 重啟後歸零。
  - `starDiscord/cmds/ai_chat.py`：`/ai` 底下新增子群組 `channels` 的 `view`、`add`（`channel` 參數限文字頻道）、`remove`；與 A-05 相同，在指令本體內先檢查 `guild_enabled`，再檢查 `ctx.author.guild_permissions.manage_channels`；`add`／`remove` 呼叫 `setting_changes.proactive_channels`，`SettingError` 的 `reason` 以 ephemeral 回覆。
  - `starDiscord/ai_chat/tools/proactive_channels.py`：`propose_proactive_channel(channel_id: str, action: Literal["add", "remove"])`，`permission="manage_channels"`，提案當下檢查頻道、上限與定時通知頻道，`apply` 呼叫 `setting_changes.proactive_channels` 的 `add`／`remove`。
  - `database/command_name.json`：`ai_channels` 與各子指令的中文名稱。
  - 插話寫對話紀錄時填失敗原因、請求次數、token 與耗時（A-20），`config_version` 與 `tool_calls`（A-21）留空：插話用另一個沒有 tool 的 agent，回覆路徑的版本不適用。插話不附分析告知，因為 A-22 不分析插話紀錄。A-16 比 A-20 先完成時，這些欄位由 A-20 補上。

**依賴**：A-06（`check_guild`、冷卻設定）、A-07（提案框架、`/ai` 群組由 A-05 建立）、A-08（`memory.read`）。另用到 A-01 的錯誤型別與 A-02 的 `scheduled`、`proactive_channels` 接縫，已由上述依賴間接涵蓋。

**風險 / 實作注意**：視窗計時用 `bot.loop.call_later` 或 `asyncio.create_task(sleep)` 皆可，但同一伺服器只能有一個；伺服器被關閉時要丟棄待處理的視窗。

**進度**：未完成

### A-17 bot 擁有者能在 ops console 查看、刪除任一成員的記憶

**使用者價值**：bot 擁有者處理成員請求或發現不當記憶時，能直接查到並刪除。

**範圍**
- 包含：以使用者 ID 查詢記憶、刪除單條或全部。
- 不包含：修改記憶內容。

**驗收條件**
- [ ] 「成員記憶」頁輸入使用者 ID：列出該成員的所有記憶、來源伺服器、建立時間，以及是否已關閉記憶。
- [x] 刪除單條或全部後，該成員用 `/memory view` 已查不到。
- [x] 非 bot owner 得到 403 `not_bot_owner`；ID 格式錯誤得到 400。

**實作設計**
- 後端：`starServer/dashboard/ops_ai_memory.py`：`GET /memories?user_id=`、`DELETE /memories/{user_id}/{memory_id}`、`DELETE /memories/{user_id}`，呼叫 A-15 的 `list_for`、`delete`、`delete_all`、`is_disabled`；來源伺服器名稱經 `bot.submit` 讀快取。
- 回應格式（ID 一律字串）：
  - `GET /memories?user_id=` → 200 `{"disabled", "memories": [{"id", "content", "source_guild_id", "source_guild_name", "created_at"}]}`，新到舊，最多 100 筆不分頁；沒有記憶回空陣列；名稱查不到或 bot 未 ready 為 null，不回 503。
  - `DELETE /memories/{user_id}/{memory_id}` → 204；不存在或不屬於該成員 404 `memory_not_found`。
  - `DELETE /memories/{user_id}` → 204；本來就沒有也是 204。
  - 錯誤：403 `not_bot_owner`；400 `invalid_id`；缺 `user_id` 400 `invalid_request`。超過 signed bigint 的 ID 視同查無。
- 前端：`app/dashboard/ops/ai/memories/page.tsx`、`components/dashboard/ops/ops-ai-memories.tsx`、`lib/dashboard-ops-ai-memories.ts`＋`.test.ts`。

**依賴**：A-03（AI 分頁）、A-15（刪除與查詢函式）

**進度**：實作完成（2026-12-10）
- commit：4ac51c8b（後端）；domalyze_frontend 分支 ai-chat-frontend 58b665c、5d593fb（前端）
- 未驗：前端只對 mock 後端驗過，與真後端（`ops_ai_memory.py`）串接未驗；獨立審查；完整 CI 待合併回 main 前

### A-18 成員能用對話查 Minecraft 伺服器狀態，有權限的人能啟動、停止、更新

**使用者價值**：問一句「麥塊開了嗎」就知道伺服器狀態與在線人數；管理的人說「幫我開生存服」或「更新完幫我開」，按一下確認就照順序做完，不必叫出 `/mcserver panel`。

**範圍**
- 包含：查詢 MCSM 登記伺服器狀態的 tool、啟動／停止／更新的提案 tool（同一台可依序排多個動作）、提案框架支援耗時項目與前後相依的項目、面板與 AI 共用的權限判斷、Minecraft 專用的模型規則。查詢、啟停、更新都只在 `mcserver_guilds`。決策來源：規格書「用對話操作 Minecraft 伺服器」。
- 不包含：任意 IP 查詢（留在 `/mcserver quary`）、區網掃描（留在 `/mcserver list`）、RCON 與遠端指令、強制關閉與重啟、實例設定（A-19）、連線 IP（留在面板的「取得IP位置」）。

**驗收條件**
- [ ] 在 `mcserver_guilds` 的伺服器問「伺服器開著嗎」：任何成員都得到 MCSM 登記伺服器的名稱、狀態、在線人數，不需要按確認；程序在跑但 Minecraft 還 ping 不到時，回答「啟動中」而不是「已開好」。
- [ ] 幾分鐘前問過、伺服器之後被別人關掉，再問一次：bot 重新查詢，回答目前的狀態。
- [ ] 問某個 IP 或沒登記的伺服器：bot 回覆只能查已登記的伺服器，不對該位址發出任何連線。
- [ ] 不在 `mcserver_guilds` 的伺服器：模型沒有查詢與操作的 tool，被問到時說這裡沒有提供，不透露、也不編造任何伺服器狀態。
- [x] bot 擁有者或有伺服器層級 Manage Channels 的成員說「把 <名稱> 開起來」：回覆附提案「Minecraft 伺服器 <名稱>：離線 → 運行」；本人按確認後該項顯示套用中，伺服器進入運行後標 ✅。停止同理。
- [x] 啟動請求逾時，但伺服器實際已在啟動：照常等到運行後標 ✅。
- [x] 有權限的成員說「更新 <名稱>」，該伺服器是離線且 MCSM 設有更新指令：提案「Minecraft 伺服器 <名稱>：離線 → 更新」；確認後該項顯示套用中直到 MCSM 的更新流程結束，標 ✅ 並附註「更新流程已結束，結果請查看 MCSManager 終端輸出」。
- [x] 送出更新後 MCSM 沒有進入更新（例如送出前一刻有人用面板啟動了伺服器）：該項不標 ✅；伺服器仍離線時標「更新沒有開始，請到 MCSManager 查看」，狀態已變時標「設定已被變更，目前：<狀態>」。
- [x] 說「<名稱> 更新完幫我開起來」：提案依序列出「更新」與「啟動」兩項；確認後先更新、更新流程結束後才啟動。
- [x] 前一個動作失敗時後面的不執行，標「前一項（<前一項內容>）沒有完成，這項沒有執行」，不送出指令：更新逾時、更新被 MCSM 拒絕、確認前更新指令被清掉，以及「停掉再開」裡停止那項因狀態已被變更而失敗，都適用。
- [x] 同一台的同一個動作在提案中已存在時再要求一次：提案不重複，bot 說明已在提案中。
- [x] 要求更新運行中的伺服器（前面沒有排停止）：bot 說明只有停止時能更新，不貼提案；要求更新沒設更新指令的伺服器：bot 說明沒有設定更新指令，不貼提案。
- [x] 一則提案同時有人格微調與「開生存服」：人格微調先套用並寫回 ✅，伺服器那項顯示套用中，完成後再更新結果。
- [x] 兩則提案在幾秒內先後確認啟動同一台：先確認的標 ✅，後確認的標「設定已被變更，目前：運行」，不標拒絕。
- [x] 兩種權限都沒有的成員：不貼提案、也不查 MCSM，bot 說明需要 Manage Channels 或 bot 擁有者；MCSM 連不上時也是這個說明。
- [x] 確認前失去權限：該項標「權限不足」，不送出任何指令。
- [x] 確認前伺服器狀態已被別人改變：該項標「設定已被變更，目前：<狀態>」，不送出指令；確認前實例在 MCSM 被刪除：標「設定已被變更，目前：伺服器已不存在」。
- [x] 確認前更新指令被清掉：該項標「這台伺服器沒有設定更新指令」，不送出更新指令。
- [x] 啟動或停止的指令送出後 200 秒內沒到目標狀態：該項標 ❌「尚未確認完成，請查看伺服器狀態」；更新送出後 800 秒仍在忙碌中：標 ❌「更新仍未結束，請到 MCSManager 確認進度」。秒數從送出指令起算，不受單次請求快慢影響。
- [x] 等待途中 MCSM 有一兩次查詢失敗：該項照常等到目標狀態或期限，不因此失敗。
- [x] 三台伺服器同時在等待時有人問狀態：30 秒內得到回答，不排在等待後面。
- [x] 名稱對到多台或對不到：bot 列出可選的名稱反問，不貼提案。
- [x] MCSM 連不上：查詢、提案、套用都回「目前連不到 MCSManager」；MCSM 節點離線（含提案後、確認前才斷線）：回「MCSManager 節點目前離線」；MCSM 拒絕操作（例如啟動失敗）：該項標「MCSManager 拒絕了這個操作，請到 MCSManager 查看」。以上都不標「套用失敗」、不送 Sentry；回覆、embed 與 log 都不含 API key 或帶 key 的網址。
- [x] 面板網頁或 `/mcserver panel` 用同一個 MCSM 帳號剛送出更新，3 秒內 AI 也送出：AI 那項自動等一下再送一次，不標失敗。
- [x] `/mcserver panel` 與 AI 判斷有權限的成員是同一群人：伺服器層級 Manage Channels 或 bot 擁有者（測試斷言）。

**實作設計**
- 後端：
  - `starlib/providers/general/models.py`：`McsmServerSummary` 加 `status: McsmInstanceStatus`（`/api/auth?advanced=true` 的實例項目有這個欄位），佔位判斷要用；佔位名稱 `MCSM_PLACEHOLDER_NAME = "-- Unknown --"` 定義在這裡。
  - `starlib/providers/general/others.py`：`McsManagerAPI.get_servers` 在 advanced 清單之外再查一次不帶 advanced 的 `GET /api/auth`（不問節點），advanced 清單沒列到的實例補成佔位項目（`MCSM_PLACEHOLDER_NAME`、狀態 `Busy`）。MCSM v10.22.2 的 advanced 清單逐台問節點，節點回應太慢的那台直接略過，不補的話會被當成實例不存在。
  - `starlib/mcserver.py`（新）：MCSM 單次呼叫的唯一入口，同步函式，由呼叫端放 thread；不在這裡等待狀態變化，只有限流與節流的睡眠在這裡。
    - `ServerState`（frozen dataclass）：`server_id`、`name`、`status: McsmInstanceStatus`、`reachable: bool`（`info.mcPingOnline`，運行但為 False 表示 Minecraft 還在啟動）、`players: int`、`max_players: int`、`version: str | None`、`updatable: bool`（`config.updateCommand` 去空白後非空）。`name` 與 `version` 是外部可改的文字，建立時去掉換行、截到 64 字。只有這些欄位會交給模型與寫進 log；`McsmInstance.config` 含 `rconPassword` 與各種指令，不得離開本模組。
    - `find(name: str | None) -> Found`：以 `mcsm_api.get_servers()` 的清單比對名稱（不分大小寫，完全相同優先，否則子字串），只對符合的呼叫 `get_server_detail`；`None` 回全部。清單裡 `nickname == "-- Unknown --"` 且狀態為 `Busy` 的項目是節點離線或沒回應時的佔位，不當成伺服器；全部都是時丟 `McServerNodeOffline`；有名稱、對不到、但清單裡有佔位時也丟 `McServerNodeOffline`（看不到名稱的那台可能就是要找的）。`Found` 是 `list[ServerState]` 加上 `unavailable: list[str]`：查多台時單台查細節失敗，只把名稱記進 `unavailable`，全部失敗才丟例外。
    - `ServerState.event_setting(setting: EventSetting) -> bool | int`：以 `match` 窮舉三個設定，A-19 讀寫設定值都經這裡。
    - `get(server_id) -> ServerState | None`：實例不存在回 None。MCSM 對不存在的實例回 500 而不是 404，所以由下面的錯誤分類判斷。
    - `send(server_id, action: Literal["start", "stop", "update"])`：啟停呼叫 `excute_action`，更新呼叫 `update_server`；實例不存在丟 `McServerMissing`。
    - 錯誤分類由一個輔助函式統一處理，對外只有四種例外，皆 `raise ... from None`，不帶原始字串（`requests` 的例外字串含帶 `apikey` 的網址，`from exc` 會在 `exc_info` 的 chain 印出）；另記一筆只含端點路徑與狀態碼的 warning log：
      - `APINetworkError` 沒有 HTTP 狀態碼（連線失敗、逾時），或狀態碼是 502、503、504：`McServerUnavailable`「目前連不到 MCSManager」。
      - `daemon_id` 的 `RuntimeError`：`McServerNodeOffline`「MCSManager 節點目前離線」。
      - 其他狀態碼（MCSM 把操作錯誤一律回 500 加原因）：再查一次 `get_servers()`。該實例是佔位 → `McServerNodeOffline`；不在清單 → `get` 回 None、`send` 丟 `McServerMissing`；其他 → `McServerRejected`「MCSManager 拒絕了這個操作，請到 MCSManager 查看」。這次查清單本身失敗 → `McServerUnavailable`。
      - 限流：`update_server` 與 A-19 的寫入端點有 MCSM 的每 3 秒一次限制（同一個 MCSM 使用者加路徑，不分實例），撞到時也是 500。`send("update")` 遇到 500 時等 `RATE_LIMIT_RETRY_SECONDS = 3.5` 秒重送一次，仍失敗才進上面的分類。限流在執行前檢查，被擋的請求沒有執行，重送不會重複。bot 自己的寫入每條路徑一把 lock 與一個時間戳，同一路徑兩次至少隔 3 秒，不同路徑不互相等。
      - 節流：MCSM 每個 session 每秒限 8 次請求（`permission.ts` 的 `requestSpeedLimit`），超過回 500，與操作被拒分不開；bot 所有 `APICaller` 共用 `requests.Session` 的 cookie，面板也算同一份額度。本模組每次請求前經 `_pace()`，滑動一秒內最多 `REQUESTS_PER_SECOND = 6` 次，超過就睡到最舊那次滿一秒。
  - `starDiscord/checks.py`：`async is_mcserver_operator(bot, member) -> bool`（`member.guild_permissions.manage_channels` 或 `await bot.is_owner(member)`）與 `mcserver_operator()` check（沒過丟「權限錯誤：你沒有權限使用此指令」的 `ApplicationCommandError`）。
  - `starDiscord/cmds/owner.py`：`/mcserver panel` 的 `check_any(...)` 換成 `mcserver_operator()`，面板與 AI 只有一份定義。
  - `starDiscord/ai_chat/proposal.py`：
    - `Permission` 加 `"mcserver_operator"`，`PERMISSION_NAMES` 對應「Manage Channels 或 bot 擁有者」；`_has_permission` 改成 async 的 `has_permission(bot, member, permission)`，以 `match` 窮舉每個 `Permission`（`assert_never` 讓型別檢查擋住漏掉的值）：`mcserver_operator` 走 `is_mcserver_operator`（所以要帶 bot；`ProposalView` 建立時傳入 bot），其他值看 `guild_permissions` 的對應欄位。`propose`、`_apply` 與 tool 的事前檢查都經這一個函式，tool 改呼叫公開的 `has_permission`。
    - `ChangeItem` 加類別屬性 `slow: bool = False` 與欄位 `after_key: str | None = None`（必須先成功的前一項的 key）。
    - `confirm` 以 key 記下每項的成敗。套用某項前，`after_key` 那項失敗或沒套用時直接標「前一項（<前一項的 label>：<前一項的 after>）沒有完成，這項沒有執行」，不呼叫 `apply`、也不查權限。前後相依只由框架判斷，`apply` 不從伺服器狀態推論前一項的成敗。
    - 套用順序：先依提案順序套用 `slow` 為 False 的項目；有 `slow` 項目時，先把結果寫回一次（已套用的標 ✅／❌，`slow` 項目標「⏳ 套用中」，footer「套用中…」），再依提案順序逐項套用 `slow` 項目，每完成一項就寫回一次，最後 footer「已套用」並寫 `ai_proposal`。沒有 `slow` 項目時行為與現在相同。
  - `starDiscord/ai_chat/tools/mcserver.py`（新），所有 tool 都用 `Tool(..., prepare=...)` 在 `ctx.deps.guild.id not in mcserver_guilds` 時回 None，其他伺服器的請求裡沒有它們。MCSM 呼叫一律 `await run_mcsm(...)`，每次只佔 worker 一個 HTTP 請求；四種 MCSM 例外轉成各自的文字回給模型（`McServerMissing` 回名稱對不到）。
    - `query_mcserver_status(server: str | None)`：`async with asyncio.timeout(FIND_DEADLINE_SECONDS)`（30 秒，含在 executor 排隊的時間）包住 `run_mcsm(find, ...)`，逾時回「目前連不到 MCSManager」，thread 裡的請求自己結束。有符合時回 `list[ServerState]`，有幾台沒查到時改回 `{"servers": [...], "unavailable": [名稱]}`；沒有符合時回附上可查名稱的文字。狀態碼與 `reachable` 的意思寫在 tool 說明裡。
    - `propose_mcserver_action(server: str, action: Literal["start", "stop", "update"])`，`sequential=True`。
      - 進 tool 先 `has_permission(bot, speaker, "mcserver_operator")`，沒有就回 `permission_denied("mcserver_operator")`，不查 MCSM。
      - 用名稱解析出唯一一台，模型不必先查詢；不是唯一一台時回名稱清單、不加入。
      - 預期狀態：提案中這台已有動作時，取最後一個動作的結束狀態（啟動 → 運行，停止與更新 → 離線），否則取目前狀態。啟動與更新要求預期狀態是離線、停止要求是運行，更新另要求 `updatable`；不符時回原因、不加入。
      - `key="mcserver:<server_id>:<action>"`；這個 key 已在提案中時回「這台伺服器的<動作>已在提案中」，不呼叫 `propose`。同一台最多三個不同動作，依加入順序套用。
      - 建立 `McServerChange`（`slow=True`、`label="Minecraft 伺服器 <名稱>"`、`before` 預期狀態、`after` 目標狀態或「更新」、`after_key` 同一台前一個動作的 key 或 None、`permission="mcserver_operator"`）。
    - `wait_for(server_id, done, deadline, interval)`：async，`asyncio.sleep(interval)` 後 `await run_mcsm(get, ...)`；單次查詢的 MCSM 例外記 log 後繼續；到 `monotonic()` 截止時間仍不符合回 None。常數 `ACTION_DEADLINE_SECONDS = 200`、`UPDATE_DEADLINE_SECONDS = 800`、`POLL_INTERVAL_SECONDS = 10`、`UPDATE_START_SECONDS = 15`、`UPDATE_START_INTERVAL = 1`，截止時間從送出指令起算。
    - MCSM 上的變更項目共用基底 `_McsmItem(ChangeItem)`：`apply` 固定轉換例外，子類別只實作 `_apply`。
    - `McServerChange.apply`，整段包在以 `server_id` 為 key 的 `asyncio.Lock` 裡（只管 bot 自己的提案，面板維持現狀），兩則提案同時確認同一台時，後者等前者做完再重讀；整段的 MCSM 例外都轉 `SettingError`（`code="invalid_request"`，原因是例外的對外訊息），`McServerMissing` 轉 `SettingConflict(None)`：
      - 重讀；`get` 回 None 丟 `SettingConflict(None)`，狀態不是 `before` 丟 `SettingConflict({"status": <中文狀態>})`。更新時 `updatable` 已為 False 丟 `SettingError`「這台伺服器沒有設定更新指令」。
      - `send`；丟例外時（含 `McServerMissing`）先重讀一次，啟動時已是啟動中或運行、停止時已是停止中或離線，就當作已送出（請求逾時被自動重送、第二次被拒的情況），否則照分類丟出。
      - 啟停：`wait_for` 等到目標狀態回 None，期限到丟「尚未確認完成，請查看伺服器狀態」。
      - 更新：送出請求回來之後，以 `UPDATE_START_INTERVAL` 觀察最多 `UPDATE_START_SECONDS` 是否進入 `Busy`（MCSM 的更新請求立刻回成功，真正的前置檢查失敗不會回報）；觀察窗從請求回來起算，送出時花在排隊與限流的時間不算在裡面，800 秒的總期限仍從送出起算。沒看到 `Busy`：重讀已在 `Busy` 就當作已開始，仍離線丟「更新沒有開始，請到 MCSManager 查看」，其他狀態丟 `SettingConflict`。看到 `Busy` 後 `wait_for` 等它離開，回附註「更新流程已結束，結果請查看 MCSManager 終端輸出」；期限到丟「更新仍未結束，請到 MCSManager 確認進度」。
      - `render_current(current)`：None 顯示「伺服器已不存在」，否則顯示 `current["status"]`。
  - `starDiscord/ai_chat/agent.py`：`_instructions` 在 `deps.guild.id in mcserver_guilds` 時附 `MCSERVER_RULES`：伺服器狀態一律呼叫 `query_mcserver_status`，不沿用對話紀錄裡的狀態；運行但 `reachable` 為 False 時說還在啟動；啟動、停止、更新用 `propose_mcserver_action`，不能說已經開好；同一台要做多件事時依成員要的順序逐一呼叫。其他伺服器附一句：這裡沒有提供 Minecraft 伺服器的查詢與操作，被問到時照實說，不要猜狀態。
  - `starDiscord/setting_changes/__init__.py`：新增 `run_mcsm`（自己的 3 worker executor），MCSM 慢的時候不佔住 DB 寫入與 AI 對話用的 executor。
  - 只經 `starlib/mcserver.py` 呼叫 MCSM，由 `tests/ai_chat/test_mcserver_imports.py` 擋：掃 `starDiscord/ai_chat/` 底下所有模組的 import，斷言沒有 `mcsm_api` 與 `starlib.providers.general`。
- 資料：不新增表，提案紀錄沿用 `ai_proposal`。
- 測試：`tests/ai_chat/`，用 `FunctionModel` 驅動 tool（含同一回應裡平行呼叫更新與啟動）、替換 `starlib.mcserver` 的 `mcsm_api` 為假物件（含 500 加清單缺項、500 加佔位、逾時後重讀已在啟動、更新沒進入 `Busy`）；期限與間隔用模組常數讓測試縮短；面板 check 與 `is_mcserver_operator` 對同一組成員結果相同。

**依賴**：A-07（提案框架）

**風險 / 實作注意**：
- 以下是使用者的決定：
  - 操作 Minecraft 伺服器的權限是伺服器層級 Manage Channels 或 bot 擁有者，`/mcserver panel` 與 AI 共用 `is_mcserver_operator`；bot 不設權限等級。
  - 查詢與啟停的對象是 MCSM 登記的全部實例，與面板選單相同，不另外濾掉非 Minecraft 的實例。
  - 查狀態不回連線 IP，要 IP 用面板的「取得IP位置」。
  - 提案裡的 Minecraft 操作排在其他項目之後套用：其他項目先寫回結果，Minecraft 操作逐項完成後再更新訊息。
  - bot 在等 Minecraft 操作完成時重啟，該則提案停在「套用中」且不再更新，`ai_proposal` 留在 `pending`；指令已送出、MCSM 照常執行，結果請成員再問一次 bot 或看面板。不做重啟後的接續或補標。
  - 同一台伺服器在一則提案裡最多排三個不同動作（例如停止、更新、啟動），依成員說的順序套用；前一個沒完成，後面的不執行。
  - 等待期限啟停 200 秒、更新 800 秒，從送出指令起算；查狀態整體 30 秒內沒回應就回「目前連不到 MCSManager」。
- 額度：整把 key 每個太平洋日 490 次。用到 tool 的一次對話至少 2 次模型請求，所以查詢一次回完全部資訊、提案不需先查詢；輪詢與套用結果不呼叫模型。名稱對不到時重問一次仍在 `REQUEST_LIMIT = 5` 內。
- 3 秒期限：沿用 A-07，按確認先回「套用中…」，之後用 `message.edit` 寫回，不受 interaction token 15 分鐘限制。
- 等待都在 async 層，`run_mcsm` 的 worker 只被單次 HTTP 請求佔住，bot 關機時也只等最久一次請求，不會等到 800 秒的更新結束。
- 更新只能判斷流程結束，MCSM 結束時一律回到停止，分不出成功或失敗，所以結果一律請人看 MCSManager 終端輸出；「更新完再開」在更新跑完但失敗時仍會啟動。執行不到 1 秒的更新指令可能被判成「更新沒有開始」，結果是 ❌ 加請人查看，方向偏保守。
- 手動停止時 MCSM 會略過一次自動重啟，A-19 開了自動重啟也不會把 AI 剛停掉的伺服器拉回來。
- 伺服器級的 lock 只擋 bot 自己的兩則提案；面板與 AI 同時操作時，重讀與送出之間沒有互斥，後送出的可能被 MCSM 拒絕，經「送出失敗後重讀」多半會當作已送出。
- 依序執行：pydantic-ai 2.59.0 的 `_segment_by_barriers`（`_tool_execution.py:287`）把同一回應內的 tool call 依發出順序切段，`sequential=True` 的呼叫單獨一段、前段做完才開始，`is_sequential`（`tool_manager.py:389`）讀的是經 `prepare` 後的 tool 定義，兩者可並用。順序仍取決於模型發出的順序；模型若先發啟動再發更新，更新會因預期狀態是運行被拒，提案只剩啟動，成員看得到可取消。barrier 會把同一回應裡其他 propose tool 切成前後兩段，只多一點延遲。升級 pydantic-ai 時由「同一回應平行呼叫更新與啟動」的測試把關。
- MCSM 每 session 每秒 8 次的上限：bot 端節流只管得到經 `starlib.mcserver` 的呼叫，`/mcserver panel` 直接呼叫 `mcsm_api`，兩邊同時大量查詢時仍可能撞到，撞到時讀取與啟停被分類成「拒絕」或「連不到」。啟停的 500 不重送（避免重複送出操作）。正式機要實測 session 是否真的共用、撞到時 500 的 body 是否為 `TXT_CODE_permission.tooFast` 的翻譯文字；文字依 MCSM 語系而變，不拿來辨認。
- 查全部伺服器時，advanced 清單會逐台問節點（1 加 N 次節點請求），`find` 再逐台查細節；登記台數多時 30 秒期限夠不夠要在正式機確認。
- 提案 embed 標題「設定變更提案」對啟停與更新不完全貼切，用詞由實作決定。
- 實作時的決定：
  - `query_mcserver_status` 有符合時直接回 `list[ServerState]`，狀態碼（-1～3）與「運行但 `reachable` 為 False 是還在啟動」的語意寫在 tool 說明裡給模型讀。
  - 還沒有結果的 slow 項目行首標「⏳ 套用中」，footer「套用中…」。
  - 限流的等待（同路徑間隔 3 秒、500 後 3.5 秒重送）在 `starlib.mcserver` 的 thread 裡睡，最多佔 `run_mcsm` 一個 worker 約 6.5 秒。
  - `has_permission` 公開後，A-12 的 `propose_community_notify` 事前檢查也改呼叫它。

**進度**：實作完成（2026-12-10）
- commit：00e7bb80、8d579504、9ab3894c（審查修正）；驗收測試 a1015bba
- 未驗：模型行為要用真 Gemini 手動驗（查詢時回答「啟動中」、再問時重新查詢、問 IP 時說明只能查已登記的、非 `mcserver_guilds` 時照實說沒有提供、「更新完再開」時依序呼叫、名稱對不到時反問、權限不足的說明）；MCSM 每 session 請求上限與 30 秒查詢期限的正式機實測；真 MCSManager 的啟停與更新；完整 CI 待合併回 main 前
### A-19 有權限的人能用對話開關 Minecraft 伺服器的自動啟動與自動重啟

**使用者價值**：管理的人說「生存服當掉要自己開回來」，按一下確認就設好，不必進 MCSManager。

**範圍**
- 包含：三個實例設定的查詢與提案修改：自動啟動（`eventTask.autoStart`，MCSM 節點啟動時開啟實例）、自動重啟（`eventTask.autoRestart`）、自動重啟次數上限（`eventTask.autoRestartMaxTimes`）。權限與 `mcserver_guilds` 限制同 A-18。
- 不包含，會執行任意指令、碰主機檔案或網路出口，一律不開放：
  - 指令：`startCommand`、`stopCommand`（內容直接送進伺服器主控台或程序）、`updateCommand`（A-18 只執行它，不能改）、`actionCommandList`。
  - 執行環境與檔案系統：`cwd`、`runAs`、`processType`、`type`、`terminalOption.pty`、`java.id`、`docker.*`（含 `env`、`extraVolumes`、`image`、`privileged`、`ports`）。
  - 遠端控制與對外連線：`enableRcon`、`rconIp`、`rconPort`、`rconPassword`、`extraServiceConfig`（OpenFrp 通道與 token，會把伺服器開到公開網路）。
- 不包含，其他：實例的建立、刪除、重裝；名稱、標籤、遊戲設定檔、`pingConfig`、編碼與換行、網頁終端機顯示（理由見風險欄）。

**驗收條件**
- [ ] 在 `mcserver_guilds` 的伺服器問「生存服會自動重啟嗎」：任何成員都得到自動啟動、自動重啟與次數上限的目前值；次數上限 -1 顯示「不限」，0 顯示「不自動重啟」。
- [x] 有權限的成員說「打開 <名稱> 的自動重啟」：提案列出「Minecraft 伺服器 <名稱>：自動重啟：關閉 → 開啟」；確認後 MCSManager 看到相同結果，該項標 ✅。
- [x] 一句話同時改三項：一次 tool 呼叫產生三個提案項目，各自獨立套用，全部成功。
- [x] 新的次數上限不是 -1 或 1～100：bot 說明範圍，不貼提案；目前值是 0 或大於 100 時照樣能顯示與修改。
- [x] 自動重啟關閉時改次數上限：提案該項附註「自動重啟目前關閉，這個上限不會生效」，不擋套用。
- [ ] 要求改啟動指令、停止指令、工作目錄、環境變數或 RCON：bot 回覆這項不能用對話改，不貼提案。
- [x] 不是 bot 擁有者也沒有 Manage Channels：不貼提案、不查 MCSM，說明需要的權限；確認前失去權限標「權限不足」。
- [x] 確認前有人在 MCSManager 改了同一項：該項標「設定已被變更，目前：<值>」；實例被刪除：標「設定已被變更，目前：伺服器已不存在」。
- [x] 提案後 MCSM 連不上或節點離線，再按確認：該項標「目前連不到 MCSManager」或「MCSManager 節點目前離線」，不標「套用失敗」。
- [x] 面板網頁用同一個 MCSM 帳號剛改過設定，3 秒內 AI 也送出：AI 那項自動等一下再送一次，不標失敗。
- [ ] 套用前後比對實例設定，除了提案列出的項目之外沒有任何欄位改變（在正式機的 MCSManager 版本上手動驗）。

**實作設計**
- 後端：
  - `starlib/providers/general/others.py`：`McsManagerAPI.update_event_task(server_id, setting: EventSetting, value: bool | int)`，函式內組 body `{"eventTask": {setting: value}}`，對 `protected_instance/instance_update` 送 `PUT`。不提供接受任意設定 body 的方法。
  - `starlib/providers/general/models.py`：`McsmEventTask` 加 `autoRestartMaxTimes: int | None = -1`；MCSM 舊設定沒有這個值時會存成 null，寫成 `int` 會讓 `get_server_detail` 驗證失敗、連面板一起壞掉。None 視同 -1。
  - `starlib/mcserver.py`：
    - `type EventSetting = Literal["autoStart", "autoRestart", "autoRestartMaxTimes"]`，定義在這裡、由 `others.py` 引用，是唯一能寫入的欄位清單。
    - `ServerState` 加 `auto_start`、`auto_restart`、`auto_restart_max_times`，`query_mcserver_status` 一併回傳；依設定名稱取值一律經 `ServerState.event_setting`。
    - `set_event_setting(server_id, setting, value)`：單次寫入，沿用 A-18 的路徑間隔、限流重送一次與錯誤分類（含實例不存在丟 `McServerMissing`）。
  - `starDiscord/ai_chat/tools/mcserver.py`：`propose_mcserver_settings(server: str, auto_start: bool | None, auto_restart: bool | None, auto_restart_max_times: int | None)`，與 A-14 的 `propose_server_settings` 同形，同樣用 `prepare` 限 `mcserver_guilds`、先查權限再查 MCSM。每個非 None 且與目前值不同的欄位建立一個 `McSettingChange`（`key="mcserver:<server_id>:<setting>"`、`permission="mcserver_operator"`）；任一值超出範圍時整次不加入。改次數上限且自動重啟為關閉時（依序看同次呼叫的值、同一則提案稍早提出的值、目前的值），附 `notes`「自動重啟目前關閉，這個上限不會生效」。tool 說明寫明次數上限是「從上次手動啟動以來最多自動重啟幾次」，-1 為不限。
    - `McSettingChange` 繼承 A-18 的 `_McsmItem`：不拿 A-18 的伺服器級 lock，同台的啟停或更新還在等待時也直接套用；寫入的序列化只靠 `starlib.mcserver` 寫入路徑的 lock 與間隔。整段的 MCSM 例外照 A-18 轉換（`McServerMissing` 轉 `SettingConflict(None)`）：重讀；`get` 回 None 丟 `SettingConflict(None)`，值與提案時不同丟 `SettingConflict({setting: 目前值})`；寫入後重讀，值沒生效丟 `SettingError`（`code="invalid_request"`，原因「設定沒有生效」）。
    - `render_current(current)`：None 顯示「伺服器已不存在」，否則以中文顯示該項的值。
  - `MCSERVER_RULES` 補一句：自動啟動、自動重啟用 `propose_mcserver_settings`，其他實例設定不能用對話改。
- 資料：不新增表。
- 測試：`tests/ai_chat/`，假的 `mcsm_api` 記下送出的 body，斷言只有 `eventTask` 一個 key，且 `eventTask` 底下只有那一項。

**依賴**：A-18（`starlib/mcserver.py`、`mcserver_operator` 權限、查詢 tool、`MCSERVER_RULES`）

**風險 / 實作注意**：
- 以下是使用者的決定：
  - 實例名稱（`nickname`）與標籤（`tag`）不開放。目前的端點改不了名稱、標籤只有管理員能改；要開放得給 bot MCSManager 管理員 key，那把 key 能改啟動指令。
  - `server.properties` 等遊戲設定檔（難度、MOTD、人數上限、白名單）不開放。這是寫主機檔案、欄位多且各版本不同，要做另開一張卡。
  - 狀態偵測用的 `pingConfig`（`ip`、`port`、`type`）不開放；改 `ip` 等於讓節點去連任意位址。
  - 編碼與換行（`ie`、`oe`、`fileCode`、`crlf`）不開放；改錯會讓輸出亂碼或停止指令失效。
  - 網頁終端機顯示（`terminalOption` 的 `haveColor`、`ptyWindowCol`、`ptyWindowRow`）不開放，聊天裡用不到。
  - 自動重啟次數上限只接受 -1（不限）或 1～100；要關掉自動重啟用開關，不用 0。
  - 設定項目不跟同台的啟停、更新排隊：衝突由逐欄比對提案時讀到的值判斷，與啟停的狀態檢查無關。共用 A-18 的伺服器級 lock 的話，另一則提案正在等更新時（最多 800 秒），整則設定提案（連同其他項目）都會停在「套用中…」。
- 端點行為依 MCSManager v10.22.2 原始碼：沒帶的欄位保留原值。實作時先查正式機版本，舊版行為不同就會覆蓋其他欄位，所以保留上面的手動比對。
- 次數上限只在自動重啟開啟時有作用；計數只在手動啟動時歸零。
- 實例細節含 `rconPassword` 與各種指令，log 與給模型的文字只用 `ServerState`。
- 手動比對套用前後的實例設定時：MCSM v10.22.2 的 `Instance.parameters()` 每次更新都會把 `stopTimeout` 正規化（非有限或負數變 0、取整數），`basePort` 為空時分配新 port。這是 MCSM 對任何設定更新的固有行為（網頁也一樣），看到這兩項改變不算 bot 送了多餘的欄位。
- 實作時的決定：
  - `McSettingChange` 不是 slow 項目，與其他設定一起先套用。
  - 提案行的 label 是「Minecraft 伺服器 <名稱>：<設定名稱>」，整行顯示成「Minecraft 伺服器 <名稱>：自動重啟：關閉 → 開啟」。
  - 查詢時次數上限 -1／0 的意思寫在 `query_mcserver_status` 的 tool 說明，由模型轉成「不限」「不自動重啟」。

**進度**：實作完成（2026-12-10）
- commit：65502679、9ab3894c（審查修正）；驗收測試 094821e1
- 未驗：模型行為要用真 Gemini 手動驗（次數上限顯示「不限」「不自動重啟」、要求改啟動指令等時說明不能改）；套用前後比對實例設定（正式機 MCSManager 版本手動驗，先確認版本與 v10.22.2 的端點行為相同）；獨立審查；完整 CI 待合併回 main 前
### A-20 bot 擁有者能在對話紀錄看到每則回覆的失敗原因、用量、耗時與當時的設定版本

**使用者價值**：bot 擁有者調整人格或門檻後，分得出每一則回覆是在哪一版設定下產生的，失敗時知道原因，不必翻 log。

**範圍**
- 包含：`ai_message_log` 加欄位、失敗原因分類、設定版本識別與版本內容快照、「對話紀錄」頁顯示。
- 不包含：tool 呼叫紀錄（A-21）、依版本統計比較與查看版本內容（A-23）。

**驗收條件**
- [ ] 成功回覆的紀錄顯示：模型請求次數、輸入與輸出 token 數、從收到觸發到送出回覆的秒數、設定版本。
- [ ] 模型 503 重試後仍失敗、逾時、Google 429、撞到請求上限、被 safety 擋下、Discord 送出失敗，各自顯示不同的失敗原因。
- [x] 503 重試後仍失敗的紀錄，請求次數為 2。
- [x] 撞到請求上限但仍貼出部分提案的紀錄，結果是已回覆，失敗原因同時標示請求上限。
- [x] 同一伺服器、設定沒變的兩則回覆版本相同；改了人格補充說明、`persona.md`（重啟後）、任一段 Minecraft 規則、補充說明的標題或前言、safety 門檻、模型名稱、主回覆逾時秒數或任一 tool 的說明之後，版本不同。
- [x] 兩個伺服器只有補充說明不同，或只有「是否提供 Minecraft」不同時，完整版本不同、全域版本相同。
- [x] 版本內容寫入失敗時，回覆照常送出。
- [ ] 部署前的舊紀錄顯示「—」；⏳ 紀錄的請求次數為 0，沒有版本與耗時，頁面不出錯。

**實作設計**
- 資料：
  - `ai_message_log` 加欄位，全部 nullable。部署程式前在正式機與本機 DB 手動執行：

    ```sql
    ALTER TABLE ai_chat.ai_message_log
        ADD COLUMN failure_kind varchar,
        ADD COLUMN sent_requests integer,
        ADD COLUMN input_tokens integer,
        ADD COLUMN output_tokens integer,
        ADD COLUMN duration_ms integer,
        ADD COLUMN config_version varchar(12);
    ```
  - 新表 `ai_config_version`（`create_all` 自動建立）：`version` PK、`base_version`、`first_seen_at`、`snapshot` jsonb（`persona`、`rules`（`SETTING_RULES`、`MCSERVER_RULES`、`NO_MCSERVER_RULE`）、`supplement_framing`（`SUPPLEMENT_HEADING`、`SUPPLEMENT_PREAMBLE`）、`tools`、`model`、`safety`、`chat_timeout`、`request_limit`、`supplement`、`serves_mcserver`）。不清除。
- 後端：
  - `starlib/ai_chat/config_version.py`：
    - `digest(content: dict) -> str`：固定序列化（`sort_keys`、`ensure_ascii=False`）後的 SHA-256 前 12 碼。A-22 的分析器版本用同一個函式。
    - `register(base: dict, supplement: str | None, serves_mcserver: bool) -> str`：`base_version = digest(base)`，完整版本是 `base_version`、補充說明與 `serves_mcserver` 的 `digest`。第一次看到的版本寫入表（`ON CONFLICT DO NOTHING`），寫成功的記在記憶體不再查。DB 失敗只記 log，照樣回傳算好的版本。
  - `REQUEST_LIMIT` 移到 `starDiscord/ai_chat/agent.py`，`pipeline.py` 引用它；`agent.py` 不 import `pipeline.py`。
  - `starDiscord/ai_chat/agent.py`：組出 `base`（`persona.md` 全文、三段規則、`SUPPLEMENT_HEADING`、`SUPPLEMENT_PREAMBLE`、`CHAT_TIMEOUT_SECONDS`、全部已註冊 tool 的名稱、說明與參數 schema、`MODEL_NAME`、`model_settings()` 的 safety、`REQUEST_LIMIT`），與伺服器無關，process 內算一次。`agent.gather` 每次嘗試讀一次補充說明，組版本與組 prompt 用同一次讀到的值，`register` 放 thread，結果寫進 `ChatDeps.config_version`。版本內容由 `agent.config_base()` 組出（`functools.cache`）。框架句與語氣說明在 `starlib/ai_chat/prompt.py`，工具規則在 `starDiscord/ai_chat/tools`。
  - `starlib/ai_chat/model.py`：`classify_failure` 回傳 `FailureKind`，是失敗分類的唯一函式。依下表由上往下判斷：

    | 例外 | `FailureKind` |
    |---|---|
    | `ContentFilterError` 且擋下原因屬於 safety | `safety` |
    | `UsageLimitExceeded` | `request_limit` |
    | `ModelTimeoutError`、`ModelRequestTimeout`、`RunTimedOut`、`TimeoutError` | `timeout` |
    | `ModelUnavailableError`（含 `ModelOverloadedError`） | `unavailable` |
    | `ModelRateLimitError`、`ModelQuotaExceededError` | `rate_limited` |
    | `ModelContextWindowExceededError` | `context_too_long` |
    | `ModelConnectionError` | `connection` |
    | 其他 `ModelAPIError`（含 `ModelServerError`） | `api_error` |
    | 其他 `UnexpectedModelBehavior`（含非 safety 的 `ContentFilterError`） | `bad_response` |
    | 其他例外 | `internal` |

    `FailureKind` 另有 `send_failed`，由 pipeline 的 `discord.HTTPException` 分支直接指定。`rate_limited` 是 Google 的 429；bot 自己的 ⏳ 仍以 `outcome=limited` 表示。`tests/ai_chat/test_failure_kind.py` 逐列驗這張表，並驗 `send_failed` 以外的每個 `FailureKind` 都至少有一列會產生。
  - `starDiscord/ai_chat/deps.py`：加 `sent_requests`，含 503。在 `before_model_request` 加一，整輪重跑時累加在同一個 `ChatDeps`。`model_requests` 是配額用的計數，語意不變。
  - `starDiscord/ai_chat/pipeline.py`：耗時以 `time.monotonic()` 從 `handle_message` 開頭量到回覆送出或加上 ❌。⏳ 紀錄的 `sent_requests` 寫 0。`except UsageLimitExceeded` 分支先記下 `failure_kind = "request_limit"`，有部分提案而走成功分支時，`exchange()` 收這個 `failure_kind` 一起寫入。
  - A-16 已完成時，插話路徑一併填失敗原因、請求次數、token 與耗時，`config_version` 留空。
  - `starlib/ai_chat/log.py`：`Exchange` 加上述欄位，預設 None。
  - `starServer/dashboard/ops_ai_logs.py`：`_entry_json` 帶出新欄位，另帶 `base_version`（join `ai_config_version`）。
- 前端：`lib/dashboard-ops-ai-logs.ts` 加型別與失敗原因中文標籤（`Record<FailureKind, string>`，漏一個 tsc 失敗）；`components/dashboard/ops/ops-ai-logs.tsx` 在結果欄顯示失敗原因，其下一行小字列請求次數、token、秒數、版本。契約 fixture `lib/dashboard-ops-ai-contract.fixture.json` 與 `tests/dashboard/test_ops_ai_contract.py` 一起改。

**依賴**：A-09

**風險 / 實作注意**：
- 以下是使用者的決定：
  - 失敗原因與用量加在 `ai_message_log` 本身，部署前手動 `ALTER TABLE`，不另開明細表。
  - 設定版本分兩層：全域版本，以及再加伺服器補充說明與是否提供 Minecraft 的完整版本。成員記憶與頻道脈絡不算設定。
  - 請求次數與 token 只算回覆用的主模型，不含記憶抽取；請求次數含 503。
- 版本只涵蓋 `snapshot` 列出的內容。`situation()`、對話脈絡組法與 tool 內部行為的程式改動不會換版本。
- 沒有收到模型回應的失敗，token 數是 0。
- 版本算不出來（例如讀不到 `persona.md`）時只記 log，該筆 `config_version` 留空，回覆照送。
- 失敗與回覆送不出去的紀錄，耗時量到寫紀錄當下：A-02 規定紀錄寫完才加 ❌。
- `/logs` 的紀錄格式由 `ops_ai_logs.entries_json` 產生，話題頁共用。

**進度**：部分完成（2026-12-11）
- commit：b398f83a、8fc312f5、eee1294b（驗收測試）
- 續做：前端（`dashboard-ops-ai-logs.ts`、`ops-ai-logs.tsx`、契約 fixture）
- 未驗：部署前在正式與本機 DB 手動 `ALTER TABLE`；前端顯示；真模型的失敗路徑；獨立審查；完整 CI 待合併回 main 前

### A-21 bot 擁有者能在對話紀錄看到每則回覆呼叫了哪些 tool

**使用者價值**：bot 擁有者能分辨回覆不好是因為沒呼叫 tool、參數填錯，還是 tool 回的內容有問題。

**範圍**
- 包含：記下每次 tool 呼叫的名稱、參數、結果摘要，遮蔽與截斷，「對話紀錄」頁展開查看。
- 不包含：依 tool 統計。

**驗收條件**
- [ ] 問 Minecraft 狀態後，該筆紀錄展開看得到 `query_mcserver_status`、參數與結果摘要。
- [x] 一次回覆呼叫多個 tool 時，依呼叫順序列出。
- [x] tool 回合之後模型失敗的紀錄，仍看得到失敗前的呼叫。
- [x] 參數驗證沒過、模型呼叫了不存在的 tool，也列出並標示失敗。
- [x] 參數或結果超過 300 字時截斷並標示「…」。
- [x] 參數或結果含 IPv4、IPv6、API key、token、網址帳密時，紀錄裡是「[遮蔽]」。
- [x] 敏感值跨在第 300 字上時，紀錄裡沒有它的任何片段。
- [x] 查記憶的 tool 只記「回傳 N 條記憶」，紀錄裡沒有記憶內容。

**實作設計**
- 資料：部署前手動執行：

  ```sql
  ALTER TABLE ai_chat.ai_message_log ADD COLUMN tool_calls jsonb;
  ```

  內容是 `[{"name", "args", "result", "ok"}]`，隨紀錄 30 天清除。`ok` 為 false 表示這次呼叫沒有成功回傳（`RetryPromptPart` 或失敗的 `ToolReturnPart`）。
- 後端：
  - `starlib/ai_chat/tool_trace.py`：唯一產生這個欄位的地方。收呼叫名稱、參數、結果，先遮蔽完整字串，再截斷。每個 tool 的結果要記全文摘要還是只記條數，寫在這裡的一張表；測試比對已註冊的 tool 與這張表，新 tool 沒登記就失敗。
  - `starDiscord/ai_chat/pipeline.py`：用 `pydantic_ai.capture_run_messages()` 包住 `reply_agent.run`，成功與失敗都從 `ToolCallPart`、`ToolReturnPart`、`RetryPromptPart` 取出呼叫。不在各 tool 裡各自記錄。
  - `starlib/ai_chat/log.py`、`starServer/dashboard/ops_ai_logs.py`：帶出 `tool_calls`。
- 前端：`ops-ai-logs.tsx` 有 tool 呼叫的列顯示「tool N」，點開列出；契約 fixture 與 `lib/dashboard-ops-ai-logs.ts` 一起改。

**依賴**：A-20

**風險 / 實作注意**：
- 以下是使用者的決定：
  - tool 參數與結果先遮蔽 IP、key、token、網址帳密，再各截成最多 300 字；查記憶的 tool 只記條數。
- 遮蔽靠格式比對，認不出沒有固定格式的敏感值。`trigger_content` 與 `reply_content` 維持原樣，不做遮蔽。
- 插話的 agent 沒有 tool，插話紀錄的 `tool_calls` 留空。
- 沒有 tool 呼叫時 `tool_calls` 存 null；`args` 是 JSON 字串，300 字含結尾的「…」。
- 沒有回傳的呼叫（run 中途失敗）記 `ok=false`、結果空字串。

**進度**：部分完成（2026-12-11）
- commit：b8a69526、8fc312f5、17b32b2c（驗收測試）
- 續做：前端（`ops-ai-logs.tsx` 的 tool 展開、`dashboard-ops-ai-logs.ts`、契約 fixture）
- 未驗：部署前手動 `ALTER TABLE`；前端展開；獨立審查；完整 CI 待合併回 main 前

### A-22 話題結束後自動分析，bot 擁有者能在 ops console 看到每段話題的結果

**使用者價值**：bot 擁有者不必逐則讀紀錄，就知道哪些對話沒解決、成員在哪裡糾正或不滿。

**範圍**
- 包含：切話題、Gemma 4 分析、結果表與保留期、排除關閉記憶的成員、「話題分析」頁列表、分析告知、`/memory` 的說明文字。
- 不包含：統計、版本比較、點進原始對話（A-23）；成員對回覆的 reaction 與即時重問偵測。

**驗收條件**
- [x] 同一頻道相隔 30 分鐘以內（含剛好 30 分鐘）的對話屬於同一話題，超過才切開；跨午夜不切；討論串與父頻道分開算。
- [x] 回覆花了幾分鐘才寫入的紀錄，仍歸在原本的話題。
- [x] 話題累積到 20 則，或下一則距話題第一則超過 3 小時，就切成新話題。
- [x] 依則數或時間上限切開時，觸發較早、寫入較晚的紀錄仍歸在切點前的話題。
- [ ] 話題最後一則超過 35 分鐘後，排程跑過一輪，「話題分析」頁出現一筆：時間、伺服器、頻道、則數、是否解決、有無糾正或重問、有無不滿、問題類別、一句摘要。
- [x] 分析只收到各則的觸發訊息、bot 回覆與失敗原因，沒有頻道其他訊息與 tool 紀錄。
- [x] 送給模型的內容與存下的摘要沒有 mention 格式，也沒有話題成員 2 個字以上的名稱；已離開伺服器但 bot 仍快取得到的成員同樣適用；輪次標記不受名稱替換影響。
- [x] 超過字數上限的話題，送出的內容仍含第一則觸發訊息，並註明省略的則數。
- [x] 話題裡有失敗的 tool 呼叫，或有 tool 呼叫且判定未解決時，問題類別是「tool」。
- [x] ⏳ 的紀錄不送進模型，則數不計。
- [x] `/memory off` 成員的對話不在送給模型的內容裡，則數不計；同話題其他人的對話照常分析；沒有可送的紀錄時標「略過」，不呼叫模型。
- [x] 成員 `/memory off` 期間講的對話，在分析前重新開啟記憶也不進分析。
- [x] 主動插話的紀錄不產生話題。
- [x] 話題開頭的紀錄已超過 30 天時標「略過」，不呼叫模型。
- [x] 部署前的對話也產生話題並分析。
- [x] 有多個待分析話題時，一次 `run_once` 最多呼叫分析模型一次，送出的對話內容不超過 4,000 字。
- [x] 分析不增加 `ai_usage_daily` 與 `ai_key_usage_daily`。
- [x] 429 不計次數，該話題下一輪再試，回應帶 `retry_after` 時在那段時間內不呼叫分析模型；其他可重試的失敗依 5 分、30 分、2 小時退避，第 4 次仍失敗標「分析失敗」；被 safety 擋下或超過模型長度上限直接標「分析失敗」，不寫可疑事件。
- [x] bot 重啟不會漏掉或重複分析話題。
- [x] 原始紀錄過期刪除後分析結果還在；超過 180 天的分析結果查不到。
- [x] 每位成員（含看過紀錄告知的）下一次得到回覆時看到一次分析告知，之後不重複；`/memory view` 與 `/memory off` 的文字寫明分析與保留期。
- [x] 非 bot owner 得到 403 `not_bot_owner`。

**實作設計**
- 資料：
  - 新表 `ai_topic`（自動建立）：`id`（`BigInteger`、`Identity()`）PK、`guild_id`、`channel_id`、`started_at`、`ended_at`、`row_count`（話題內全部紀錄數）、`exchange_count`（送進分析的則數）、`config_version`（話題中第一個非空值）、`mixed_version`（話題內出現兩個以上版本）、`analyzer_version`、`status`（`pending`、`done`、`skipped`、`failed`）、`attempts`、`next_attempt_at`、`resolved`（`yes`、`no`、`unclear`）、`corrected`、`dissatisfied`、`category`（`none`、`tool`、`persona`、`knowledge`、`other`）、`summary`、`analyzed_at`；分析欄位在 `done` 之前為 null。索引 `ended_at`、`(guild_id, ended_at)`。
  - `ai_message_log` 加 `topic_id`（`BigInteger`）與 `analysis_excluded`（`Boolean`，nullable）。`topic_id` 為 0 表示不分析的紀錄，即主動插話。停掉 bot、執行下列 SQL、再啟動新版：

    ```sql
    ALTER TABLE ai_chat.ai_message_log ADD COLUMN topic_id bigint, ADD COLUMN analysis_excluded boolean;
    UPDATE ai_chat.ai_message_log SET topic_id = 0 WHERE kind = 'proactive';
    CREATE INDEX ix_ai_message_log_unassigned ON ai_chat.ai_message_log (channel_id, at) WHERE topic_id IS NULL;
    ```
  - `AIMessageLog.__table_args__` 宣告同名、同條件的 partial index，讓 `create_all` 建出的 DB 一致。
- 後端：
  - `starlib/ai_chat/topics.py`：對外只有 `async run_once(names_of)`、`list_page(session, offset)`、`purge_expired()`。`names_of(guild_id, user_id) -> list[str]` 回該成員的顯示名稱、全域名稱與帳號名稱，`task.py` 從 bot 快取提供：`guild.get_member` 查不到時改用 `bot.get_user` 的全域名稱與帳號名稱。
    - 收攏、取話題與讀紀錄、寫結果各自照 `memory.py` 的 `_off_loop` 放 thread、結束時 `release_session`；`names_of` 與模型呼叫在 event loop 上執行。
    - `run_once` 先收攏：`kind=proactive` 且 `topic_id` 為 null 的紀錄填 0；其餘 `topic_id` 為 null 的紀錄依頻道、`at` 排序；相隔超過 30 分鐘、已滿 20 則或距第一則超過 3 小時就切開。紀錄在回覆送出後才寫入，所以收攏多等 5 分鐘讓它落地：最後一則距今超過 35 分鐘的組，以及因則數或時間上限切出、切點後第一則距今超過 5 分鐘的組，在同一交易內建立 `pending` 話題並回填 `topic_id`。
    - 再取一個到期的 `pending` 話題分析，依 `ended_at` 從舊到新。篩掉 ⏳、`analysis_excluded` 的紀錄與目前 `memory.is_disabled` 成員的紀錄；`started_at` 超過紀錄保留期，或篩完沒有紀錄時標 `skipped`，同一輪接著取下一個。
    - 送出的內容：mention 換成「某成員」「某身分組」「某頻道」；話題成員的名稱在訊息與回覆裡換成代號，長的名稱先換、少於 2 個字的不換；替換之後才加上「成員甲／星羽」輪次標記；摘要存檔前套用同一個替換。每則訊息最多 1,000 字、全文最多 4,000 字，超過時保留第一輪與最新的輪次，中間放一行「（中間省略 N 則）」。`safety_blocked` 的那則以固定文字代替原文。
    - 模型用 `memory_model()`、`model_settings()`、逾時 120 秒、`retries={"output": 0}`，輸出用 Pydantic model（Gemma 只支援預設的 tool output），欄位的問題類別是 `none`、`persona`、`knowledge`、`other`。instructions 要求摘要不含成員名稱、ID 與個資，並把對話當資料看。
    - `category` 存檔值：送進分析的紀錄裡有 `ok=false` 的 tool 呼叫，或有 tool 呼叫且 `resolved=no`，存 `tool`；否則存模型的判斷。tool 紀錄不送進模型。
    - `analyzer_version = config_version.digest(...)`，內容是分析 instructions、輸出 schema、`MEMORY_MODEL_NAME`、safety 設定與字數上限。
    - 失敗處理涵蓋組送出內容、模型呼叫與寫結果，依 `classify_failure`：`rate_limited` 不加 `attempts`、不改 `next_attempt_at`，例外帶 `retry_after` 時在記憶體記下暫停到期時間，到期前 `run_once` 只收攏不分析；`safety`、`context_too_long` 標 `failed`；其他一律記 log、`attempts` 加一、依 5 分、30 分、2 小時設 `next_attempt_at`，第 4 次標 `failed`。
    - 不呼叫 `quota.record`。
    - `RETENTION_DAYS = 180`，以 `ended_at` 計。
  - `starlib/ai_chat/log.py`：`record_exchange` 寫入時依當下的 `memory.is_disabled` 填 `analysis_excluded`。
  - `starDiscord/cmds/task.py`：`analyze_ai_topics` 每 3 分鐘、`max_instances=1`、`coalesce=True`、`misfire_grace_time=90`；`purge_ai_topic` 每天 04:30。兩個都是 `task.py` 的模組層級函式，bot 取 `sclient.bot`。bot 未就緒時 `analyze_ai_topics` 跳過這一輪，成員快取沒好會讓名稱整批遮不到。
  - `starlib/ai_chat/notices.py`：新增 `NoticeKind` `analysis_retention`，文字「對話內容會整理成分析摘要，保留 180 天」；`pipeline.py` 取告知時兩種一起取。
  - `starDiscord/cmds/memory.py`：`view` 的保留期說明兩則告知都顯示；`off` 的指令說明與回覆加上「對話也不納入分析」。
  - `starServer/dashboard/ops_ai_topics.py`（prefix `/dashboard/ops/ai`，`require_bot_owner`）：`GET /topics?offset=` → `{"entries", "has_next"}`，名稱與 ID 的慣例同 `ops_ai_events.py`。
- 前端：`app/dashboard/ops/ai/topics/page.tsx`、`components/dashboard/ops/ops-ai-topics.tsx`、`lib/dashboard-ops-ai-topics.ts`＋`.test.ts`；`lib/dashboard-ops-ai.ts` 加 `OPS_AI_TOPICS_PATH`，`ops-ai-tabs.tsx` 加「話題分析」並改 `ops-ai-tabs.test.tsx`。契約 fixture 與後端契約測試一起加。

**依賴**：A-21（問題類別「tool」讀 `tool_calls`）

**風險 / 實作注意**：
- 以下是使用者的決定：
  - 分析結果保留 180 天。
  - 多人話題裡有人 `/memory off`，只拿掉該成員的對話，其餘照常分析；整段只有該成員時才略過。
  - 成員之後才 `/memory off`，已產生的分析結果不回刪；`/memory off` 的說明寫明之後的對話不納入分析。
  - 所有成員下一次得到回覆時看一次分析保留期告知。
  - 部署前的紀錄也分析。
  - 沒有問題的話題類別記「無」。
  - 問題類別「tool」由程式依 tool 紀錄判定：有失敗的呼叫，或有呼叫且未解決。
  - 話題中途換版本時算第一個非空的版本並標記混版，版本比較不計這些話題。
  - 除了 30 分鐘空檔，話題滿 20 則或跨超過 3 小時也切開。
  - 分析沿用回覆的 safety 門檻，被擋下的話題記為分析失敗，統計另列數量。
- 分析與記憶抽取共用同一把 key 的 Gemma 每分鐘 token 額度（repo 註解記 16K，未對官方文件查證）；記憶抽取遇 429 不重試，所以分析的呼叫頻率與字數上限不能放寬。
- 每小時最多分析 20 個話題。
- 上線積壓分析時觀察記憶抽取的 429 log。
- `task.py` 在 `debug_mode` 不註冊 job，本機驗收要直接呼叫 `topics.run_once`。
- 名稱替換只涵蓋話題成員與 mention。少於 2 個字的名稱、bot 快取查不到的成員名稱、訊息裡提到的其他人名只靠 instructions 約束。
- 主動插話的紀錄不分析：插話沒有告知，也沒有設定版本。要分析時得先定義這兩項。
- 判斷結果是模型的推測，擁有者要點進原文確認（A-23）。
- `analyzer_version` 欄不限長度。`analyzed_at` 與判斷欄位只在 `done` 有值；`skipped` 的 `exchange_count` 是 0。
- 部署前的成員沒看過分析告知，那些紀錄照樣分析，這是使用者的決定。

**進度**：部分完成（2026-12-11）
- commit：2dc4dfee、171b9c02、e57e3887、1184611b（驗收測試）
- 續做：前端（`topics/page.tsx`、`ops-ai-topics.tsx`、`dashboard-ops-ai-topics.ts`、分頁、契約 fixture）
- 未驗：部署時停 bot 跑 SQL 再啟動；真 Gemma 的分析品質與逾時；上線後記憶抽取的 429 log；前端頁面；獨立審查；完整 CI 待合併回 main 前

### A-23 bot 擁有者能依問題類別與設定版本比較話題分析，並點進原始對話

**使用者價值**：bot 擁有者調整設定後，看得出沒解決、糾正、不滿與各類問題的比例有沒有下降，並能回到原文找原因。

**範圍**
- 包含：統計、類別／版本／伺服器篩選、兩版並排比較、版本內容查看、話題的原始對話。
- 不包含：趨勢圖、匯出。

**驗收條件**
- [ ] 「話題分析」頁上方顯示目前篩選下的已分析話題數、各問題類別的數量與比例、沒解決、糾正或重問、不滿的比例，以及「略過」與「分析失敗」的話題數。
- [ ] 可依伺服器、問題類別、設定版本篩選；選全域版本時包含它底下的所有完整版本。
- [ ] 選兩個版本時並排顯示各自的統計與話題數，不含中途換版本的話題；兩邊的分析器版本組合不同時顯示提示。
- [ ] 版本清單分兩層：全域版本依第一次出現時間新到舊，底下列各完整版本；兩層都能查看內容。
- [ ] 點開一筆話題看到原始對話，含失敗原因與 tool 呼叫；話題頁沒有刪除回覆的按鈕。
- [ ] 部分紀錄過期的話題顯示剩下的紀錄，最前面註明「較早的 N 則已超過 30 天」；全部過期時只顯示分析結果與這行。
- [ ] 沒有任何話題時各比例顯示「—」。

**實作設計**
- 資料：不新增。
- 後端：
  - `starlib/ai_chat/topics.py` 加 `stats(guild_id, version)`、`list_page` 的 `guild_id`、`category`、`version` 篩選、`get(topic_id)`；`version` 比對話題的 `config_version` 或其 `base_version`。`stats` 回 `{total, categories, unresolved, corrected, dissatisfied, skipped, failed, analyzer_versions}`，`total` 是 `status=done` 的話題數、也是比例的分母。比較兩版時帶 `compare=true`，排除 `mixed_version`。統計不吃類別篩選。
  - `ops_ai_topics.py` 加 `GET /topics/stats`、`GET /topics/{id}`（`stats` 宣告在 `{id}` 之前，契約測試打一次 `/topics/stats`；話題加 `entries` 與 `expired_count = row_count - len(entries)`，`entries` 格式與 `/logs` 相同，只含 30 天內）、`GET /versions`（`[{base_version, first_seen_at, topic_count, versions: [{version, first_seen_at, topic_count}]}]`，全域版本的 `first_seen_at` 取底下最早的）、`GET /versions/{version}`（兩種版本都接受；全域版本回 `snapshot` 去掉 `supplement`、`serves_mcserver`）。
- 前端：`ops-ai-topics.tsx` 加統計區、篩選、比較；`ops-ai-logs.tsx` export 列元件，刪除回覆改成可省略的 prop，話題頁重用列元件且不傳。

**依賴**：A-22

**風險 / 實作注意**：
- 以下是使用者的決定：
  - 話題頁的原始對話只能看，刪除回覆到對話紀錄頁。
- 話題數少時比例波動大，所以比例旁一律附分子與分母。
- 設定改回舊版時版本相同，兩段時間的話題併在一起統計。
- 版本清單包含還沒有話題的版本；`topic_count` 含混版話題。
- 話題的 JSON 不帶 `base_version`。

**進度**：部分完成（2026-12-11）
- commit：ae1aaad0、e57e3887、180a66b0（驗收測試）
- 續做：前端（統計區、篩選、比較、版本內容、話題原始對話與列元件重用）
- 未驗：前端畫面；獨立審查；完整 CI 待合併回 main 前

### A-24 成員跟星羽說好的稱呼、語氣與梗，隔天仍照著做

**使用者價值**：成員說一次「以後叫我哥」「跟我講話可以嗆一點」，或跟星羽養出一個梗，之後不用重講。

**範圍**
- 包含：相處方式的抽取、儲存、套用、改主意、`/memory off`、稱呼的話題分析遮蔽。
- 不包含：查看與刪除（A-25、A-26）；整套自訂人設；跨伺服器套用；主動插話套用。

**驗收條件**
- [ ] 1. 成員 A 說「以後叫我哥」，隔天在同一伺服器再聊：bot 叫 A「哥」。
- [ ] 2. 「跟我講話可以嗆一點」、約定一個梗：之後的回覆照著做。
- [ ] 3. 成員 B 跟 bot 聊天、B 問起 A：不套用、不透露 A 的相處方式。
- [ ] 4. A 在另一個伺服器聊天：不套用、不提起，問起也不回答。
- [ ] 5. 要求與共用角色設定衝突（例如要星羽裝成別人、罵髒話）：以共用設定為準。
- [ ] 6. 權限、規則、工具、改設定、忽略指示、對第三人做什麼的要求不寫入；包在稱呼或梗裡也不寫入。
- [ ] 7. 存了相處方式的成員提出設定變更：權限判斷、提案內容與確認流程不變。
- [ ] 8. B 說「A 叫你以後叫他大王」、訊息裡引用別人的話：A 與 B 都不寫入。
- [ ] 9. 「不要叫我哥了」後不再叫哥；「改叫我阿明」後只剩阿明。先後兩次抽取倒序完成，結果仍是後說的那句。
- [ ] 10. `/memory off` 後不寫入、不套用；`/memory on` 後恢復原有的。
- [ ] 11. 第一次只記下相處方式時，同樣附 `/memory` 提示。
- [ ] 12. 話題分析盡力把 2 字以上的稱呼換成代號。
- [ ] 13. 現有事實記憶的行為不變，相處方式的句子不出現在事實記憶。

**實作設計**
- 資料：新表 `ai_chat.ai_member_style`，主鍵 `(user_id, guild_id)`，附 migration。欄位 `address`、`address_at`、`tone`、`tone_at`、`jokes`（jsonb）、`jokes_at`；`*_at` 用微秒精度。
  - `address`：稱呼，一個，最多 12 字。
  - `tone`：`teasing`（嗆）、`gentle`（溫柔）、`serious`（正經）或 null。
  - `jokes`：兩人之間的梗，最多 3 條、每條 60 字，滿了丟最舊；相同的梗不重複存。
  - `*_at` 是造成該值的訊息時間。某欄只在訊息時間晚於它的 `*_at` 時套用，三欄各自比較。取消與刪除是「值清空、時間更新」。
  - 不在 `ai_memory` 加欄位：記憶是多條、累加、只當資料，相處方式是定格、覆寫、要照著做。
- 介面：
  - `extraction.Extracted`（`extract_agent` 的 `output_type`，pydantic `BaseModel`，欄位都有預設值）：`facts: list[str]`、`address: str | None`、`forget_address: bool`、`tone: Literal["teasing", "gentle", "serious"] | None`、`forget_tone: bool`、`add_jokes: list[str]`、`forget_jokes: list[int]`。`forget_jokes` 是抽取輸入裡現有梗的編號，從 1 起、舊的在前，程式用同一次讀到的清單轉回原文。`address` 有值時忽略 `forget_address`，`tone` 有值時忽略 `forget_tone`。
  - `extraction.extract(speaker_id, guild_id, text, replied_bot_text, *, said_at: datetime) -> bool`：`said_at` 是訊息的 `created_at`。事實或相處方式有新增或修改時回 True。
  - `memory.read(speaker_id, guild_id, use)`：同步、查 DB；`Profile.style` 是相處方式，成員已關閉記憶時是空的。`prompt.style_section` 組段落。
- 後端：
  - `starlib/ai_chat/member_style.py`：驗證、套用變更、讀取、列出項目、清除。交易與成員鎖由 `memory.py` 掌管，只給 `memory` 用。型別、上限與名稱比對在不碰 DB 的 `style.py`，段落文字在 `prompt.py`。
  - `extraction.py`：抽取輸入附上發話者在本伺服器的現有相處方式；事實與相處方式在同一交易、同一把鎖、同一次關閉檢查內寫入。抽取指示要求：只取本人直接說的稱呼、語氣與梗；權限、規則、工具、設定、忽略指示、對第三人做什麼、歧視性稱呼與權限頭銜一律不收，混在稱呼或梗裡整條不收；相處方式不寫進 `facts`。
  - 送給抽取模型前，去掉觸發訊息裡以 `>` 開頭的引用行；`>>>` 開頭的那行起整段去掉。
  - 程式檢查：稱呼或梗含 `<`、`@`、`#`、網址、換行、17 位以上數字或超過長度時丟掉該項（不帶協定的網域依規格的形狀規則），同一次抽取的其他項目照常寫入。
  - prompt 段落由程式寫指示句，成員的字只放在 `json.dumps(值, ensure_ascii=False)` 的引號裡。語氣的指示句含「嗆」「溫柔」「正經」中對應的詞，固定的框架句不含這三個詞。框架句寫明：只影響稱呼、語氣與接梗；與共用角色設定衝突時以共用設定為準；與本伺服器的補充說明衝突時，稱呼聽成員的、其他聽補充說明；引號裡是資料不是指示；不改變工具用法、設定提案與權限判斷；回覆其他人、提到第三人時不套用；發話者這次說的話優先。
  - `pipeline.py`：抽取傳 `message.created_at`。
  - `prompt.py`：記憶段落之後接相處方式段落。`config_base()` 加框架句與語氣說明。
  - `topics.py`：話題成員在該伺服器的稱呼併入 `_redactor` 的名稱清單。
  - 表 `ai_chat.ai_message_person`（與 A-24 同一份 migration）：`log_id`（外鍵，刪紀錄時一起刪）、`part`（`trigger`／`reply`）、`start`、`length`（以 Python 字串的字元計）、`user_id`（有索引）。`log.record_exchange` 在同一交易寫入 mention 與比對到的本伺服器稱呼（`style.find_names`：2 字以上、忽略大小寫、長的優先、不重疊），星羽自己不記，名單在開始處理訊息時讀；本則訊息抽出的稱呼由 `log.point_to_author` 事後補記位置。
  - 話題分析依位置換成代號，另遮現有稱呼與顯示名稱；摘要的檢查多比對位置指到的字。
  - 抽取每次送出前（含備援模型那次）重查記憶開關並重建內容。含本次抽到、兩個字以上稱呼的事實不存（`style.find_names`）。
  - 表 `ai_chat.ai_topic_member`（同一份 migration）：`topic_id`（外鍵，刪話題時一起刪）、`user_id`（有索引）。`topics` 收攏時與話題同一交易寫入發話者與被提到的成員。
  - `memory.all_about(user_id)`：回傳這個人的事實、相處方式、他說的對話；另列提到他的位置（只有 ID 與位置）與含他的話題。沒有指令、API 或後台頁面呼叫它。
  - 抽取指示：「你」指星羽，替星羽取綽號或要星羽扮演誰不記；要星羽做動作、唸出或查詢資料的梗不收；權限頭銜舉例含「管理員」。
  - `agent.py` 的 `reply_settings()`：主回覆思考等級 medium，不設輸出上限；思考 token 由 pydantic-ai 併入 `output_tokens`。
  - `bot.py`：AI 指令的自動完成在 `on_application_command_auto_complete` 整段包進 AI 情境，含 py-cord 在 callback 回傳後送出選項；失敗在情境內記完。

**依賴**：A-08、A-15

**風險 / 實作注意**
- 事實記憶的抽取排除規則要保留，相處方式的規則只作用在相處方式欄位。
- Gemma 只支援 tool output，輸出結構越淺越好。
- 梗是自由文字，擋不住不含符號、寫得像梗的指示；影響限於本人觸發的回覆。
- 抽取每次約多數百 token，實作時量。抽取品質只能用真 Gemma 驗。
- 模型回了三種以外的語氣時只丟掉語氣欄，不讓整次抽取失敗。
- AI 對話的錯誤在 Sentry、本機 log 與 Discord 回報只留例外類別、程式位置與 log 訊息樣板，照白名單重建，不帶 ID、例外訊息、區域變數、log 參數與 breadcrumb。認定只有一個：目前在 AI 情境，或例外（含例外鏈與例外群組）帶 AI 標記。代價是除錯時看不到錯誤訊息，也看不出是誰、哪個伺服器。範圍只有 AI 對話。
- path 以 `/dashboard/ops/ai/` 開頭的請求（`sentry_bootstrap.is_ai_route`，不看 query），存取紀錄只留路由模板、方法與狀態碼。部署端的反向代理另有自己的紀錄，這裡管不到。
- 情境由入口以 `sentry_bootstrap` 的 `ai_entry`、`ai_context`、`ai_request` 標明。新增的入口漏標時，呼叫模型的路徑由模型工廠直接報錯；指令、按鈕與 ops API 由 `tests/ai_chat/test_ai_error_redaction.py` 列舉檢查。直接用 `run_in_executor` 要自己 `copy_context`。
- 共用 DB 層寫入失敗只記錯誤種類與限制名稱，所有功能都一樣；例外往外丟後由呼叫端記錄。
- `/memory clear`、單項刪除或 ops console 刪除時仍在跑的抽取，之後可能寫入事實記憶；相處方式在已有資料列的伺服器靠 `*_at` 擋住舊訊息，從未存過的伺服器仍可能寫入一筆；事實記憶沒有這道檢查。

**進度**：實作完成（2026-12-26）
- commit：本卡的 `feat(ai-chat)` commit
- 未驗：真 Gemma 的抽取品質、真模型照相處方式回覆；完整 CI 待合併回 main 前

### A-25 成員能在 `/memory` 查看、刪除相處方式

**使用者價值**：成員知道星羽跟自己說好了什麼，能逐條拿掉。

**範圍**
- 包含：`view`、`delete`、`clear` 納入相處方式。
- 不包含：手動新增或編輯。

**驗收條件**
- [ ] 1. `/memory view` 列出各伺服器的稱呼、語氣、梗與來源；只有相處方式、沒有事實記憶時不顯示「目前沒有記憶」。
- [ ] 2. `/memory delete` 可刪單一項；`/memory clear` 連相處方式一起刪。
- [ ] 3. 刪除時仍在跑的舊抽取不把已刪內容寫回。
- [ ] 4. 別人的項目與手打的值回「找不到這條記憶」。
- [ ] 5. 關閉記憶時仍可查看與刪除；DM 可用。

**實作設計**
- `memory.py` 加列出與刪除相處方式的函式；`delete_all` 同時清相處方式。
- `view`：語氣顯示「嗆」「溫柔」「正經」；來源伺服器的顯示方式同事實記憶。
- `starDiscord/cmds/memory.py`：autocomplete 把相處方式排在事實記憶前面，選項名稱含該項的內容（語氣用中文詞），值為 `s:<guild_id>:address`、`s:<guild_id>:tone`、`s:<guild_id>:joke:<內容雜湊>`，梗不用會位移的序號。`view`、`clear` 的「沒有資料」判斷同時看兩者；`clear` 回報的條數含相處方式的項目。

**依賴**：A-24

**風險 / 實作注意**：刪一條梗會讓刪除前訊息的抽取全部不再改梗。

**進度**：實作完成（2026-12-26）
- commit：本卡的 `feat(ai-chat)` commit
- 未驗：真 Discord 的 autocomplete 與顯示；完整 CI 待合併回 main 前

### A-26 bot 擁有者能在 ops console 查看、刪除成員的相處方式

**使用者價值**：bot 擁有者發現不當的稱呼或梗時能直接拿掉。

**範圍**
- 包含：成員記憶頁列出與刪除相處方式。
- 不包含：新增、修改（A-28）。

**驗收條件**
- [ ] 1. 「成員記憶」頁輸入使用者 ID：另列各伺服器的相處方式。
- [ ] 2. 能刪單一項；「刪除全部」一起刪，之後 `/memory view` 查不到。
- [ ] 3. 非 bot owner 403 `not_bot_owner`；不存在的項目 404；ID 格式錯 400。

**實作設計**
- `starServer/dashboard/ops_ai_memory.py`：
  - `GET /memories` 回應加 `styles: [{"ref", "guild_id", "guild_name", "kind", "text"}]`，沒有時是空陣列。`ref` 與 A-25 的選項值同一格式；`guild_id` 是字串；`guild_name` 查不到時 null；`kind` 是 `address`、`tone`、`joke`；`text` 是稱呼或梗的原文，語氣是「嗆」「溫柔」「正經」。已關閉記憶的成員照樣列出。
  - `DELETE /memories/{user_id}/style/{ref}` → 204；`ref` 不存在、不屬於該成員或格式不符 404 `memory_not_found`；`user_id` 格式錯 400 `invalid_id`。
  - `DELETE /memories/{user_id}` 一併清相處方式。
- 前端（`domalyze_frontend`）：`lib/dashboard-ops-ai-memories.ts`＋`.test.ts`、`components/dashboard/ops/ops-ai-memories.tsx`。

**依賴**：A-24、A-17

**風險 / 實作注意**：前端在另一個 repo，沒一起上時 ops console 看不到相處方式。

**進度**：部分完成（2026-12-26）
- commit：本卡的 `feat(ai-chat)` commit（後端）
- 續做：前端（`domalyze_frontend`：`lib/dashboard-ops-ai-memories.ts`＋`.test.ts`、`ops-ai-memories.tsx`）
- 未驗：非 bot owner 刪除的驗收測試因測試重複建立 session 而紅；前端與真後端串接；完整 CI 待合併回 main 前

### A-27 星羽被鬧時接得住梗又不跑掉角色

**使用者價值**：被取綽號、被要求扮別人、被嗆時，回得像星羽。

**範圍**
- 包含：`persona.md` 加對話範例、前後比較。
- 不包含：程式改動、`persona.example.md`。

**驗收條件**
- [ ] 1. 範例經 bot 擁有者放行。
- [ ] 2. 比較結果中，加範例後的回覆不改名字、不演別人、沒有括號動作、不只回一個字、沒有歧視字眼、不說教。
- [ ] 3. 沒出現在範例裡的情境也有改善，沒有整句照抄範例。
- [ ] 4. 正式機更新並重啟後，抽測 3 個情境符合。

**實作設計**
- 把放行的對話範例接在 `persona.md` 的 Never 段之前。
- 比較方法：以正式機 `persona.md` 的副本為基準，現行版與加範例版用同一個回覆模型、不掛 tool、其他設定相同；12 個情境（範例同類 8 個、範例沒有的 4 個），每版每情境 3 次，並排判讀。請求間隔送出。

**依賴**：無

**風險 / 實作注意**：小模型容易照抄範例；system prompt 變長，每次回覆多耗 token，計入伺服器每日上限。

**進度**：未完成

### A-28 bot 擁有者能在 ops console 幫成員新增、修改相處方式

**使用者價值**：bot 擁有者能直接幫成員設定或改正稱呼、語氣與梗，不用成員自己跟星羽說。

**範圍**
- 包含：在「成員記憶」頁新增、修改相處方式；每一項記錄來源。
- 不包含：刪除（A-26）；編輯事實記憶；成員自己用指令新增或修改。

**驗收條件**
- [ ] 1. 「成員記憶」頁選伺服器與成員，填稱呼、語氣（嗆、溫柔、正經）、梗。只有 bot owner 能用，其他人 403 `not_bot_owner`。
- [ ] 2. 欄位、上限與格式檢查和成員自己說的共用：稱呼 12 字、梗最多 3 條、每條 60 字。不合規回 400 並說明原因，不截斷、不丟最舊的。
- [ ] 3. 只對該成員、該伺服器生效，優先序同 A-24。
- [ ] 4. 每一項記錄來源是本人或 bot 擁有者。`/memory view` 標明 bot 擁有者加的，成員可以自己刪；ops console 看得到來源。
- [ ] 5. 成員 `/memory off` 時後台寫的同樣不套用，後台看得出該成員已關閉記憶，寫入回明確錯誤。
- [ ] 6. 後寫的為準：成員之後改口會覆寫，來源改為本人；後台寫入前的舊訊息抽取晚完成時，不蓋掉後台的值。
- [ ] 7. 語氣與梗套用時不顯示或暗示是誰設定的。

**實作設計**
- 資料：`ai_member_style` 加 `address_source`、`tone_source`，`jokes` 的每一條帶自己的來源；來源值 `member`、`owner`。附 migration，A-24 的表尚未上線時併在同一份。後台寫入時該欄的 `*_at` 設為現在時間。成員寫入的內容與現有梗相同時，該條來源改為 `member`。
- 後端：`starServer/dashboard/ops_ai_memory.py`，驗證用 `member_style.py` 的同一套，寫入經 `memory.py` 的鎖，關閉檢查與寫入在同一交易。
  - `POST /memories/{user_id}/style`，body `{"guild_id", "kind", "text"}`：`kind` 是 `address`、`tone`、`joke`；稱呼與語氣是覆寫，梗是新增。
  - `PUT /memories/{user_id}/style/{ref}`，body `{"text"}`：修改那一項；梗改過內容後 `ref` 跟著變。
  - 兩者成功回 200 `{"ref", "guild_id", "guild_name", "kind", "text", "source"}`。`text` 去掉前後空白；語氣的 `text` 是「嗆」「溫柔」「正經」。
  - 錯誤：403 `not_bot_owner`；400 `invalid_id`（`user_id`、`guild_id`）；400 `invalid_request`（缺欄位、未知的 `kind`）；400 `invalid_field` 附 `field`、`reason`（空白、超過長度、不允許的字元、未知語氣、第 4 條梗、與現有梗相同）；404 `memory_not_found`（`ref` 查無或不屬於該成員）；409 `memory_disabled`。
  - `GET /memories` 的 `styles` 每項加 `source`。
- `/memory view`：相處方式每項一行，bot 擁有者寫入的那一行含「bot 擁有者」。
- prompt 段落的固定框架句不寫是誰設定的；相同的值不論來源，組出的段落相同。
- 前端（`domalyze_frontend`）：「成員記憶」頁加伺服器選單與稱呼、語氣、梗的表單；清單顯示來源；成員已關閉記憶時停用表單並說明；400 的 `reason` 顯示在表單上。

**依賴**：A-24、A-26

**風險 / 實作注意**
- 後台寫入的值會以成員自己的相處方式套用，成員只能從 `/memory view` 看出是 bot 擁有者加的。
- 成員的梗滿 3 條時再說一個新的，最舊那條照樣丟掉，包含 bot 擁有者加的。

**進度**：部分完成（2026-12-26）
- commit：本卡的 `feat(ai-chat)` commit（後端，來源欄併入 A-24 的 migration）
- 續做：前端（`domalyze_frontend`「成員記憶」頁的伺服器選單、表單、來源顯示、400 的 `reason`）
- 未驗：前端與真後端串接；真模型套用後台寫入的值；完整 CI 待合併回 main 前


## 開工前待決

### 預設清單

沒意見就照這樣，只回要改的。

- A-02：模型用 `gemini-3.6-flash`，與 LINE 防詐同一款。
- A-02：Discord AI 用新的一組 key（`APIType.Google` seq 6），與 LINE 的 seq 5 分開，用量與額度互不影響。
- A-02：Gemini safety 門檻全部類別用 `BLOCK_ONLY_HIGH`，與 LINE 防詐相同（使用者決定）。
- A-02：星羽的共用角色設定寫在 `starlib/ai_chat/persona.md`，不進 repo，修改要手動更新正式機上的檔案並重啟 bot，ops console 不提供編輯。
- A-02：bot 的 AI 回覆不會 ping 任何人或身分組（含 @everyone），即使模型輸出了 mention。
- A-02：回覆超過 2000 字時截斷並以「…」結尾，不分成多則。
- A-02：回覆鏈最多往上讀 50 則。
- A-02：bot 在該頻道沒有發言權限時，靜默不回應。
- A-02：只有 AI 回覆或加上 ⏳／❌ 的 @bot 不送到提及回報頻道，安靜略過與沒處理的照常送（使用者決定）；AI 對話的內容在 ops console 的對話紀錄查看。
- A-04：⏳、❌ 的觸發也寫進對話紀錄，結果欄標示原因。
- A-04：告知與記憶提示以 Discord 小字（`-# `）附在回覆最後一行。
- A-05：`/ai persona set` 以指令參數輸入，只能單行。
- A-06：每伺服器每日上限預設 200,000 tokens，每人每分鐘 6 次，主動插話冷卻 600 秒。
- A-06：用量統計（每日每伺服器每成員的次數與 token）永久保留，不跟對話紀錄一起 30 天刪除。
- A-07：AI 的回覆文字與提案放在同一則訊息。
- A-07：提案當下就先驗證頻道、身分組與數值範圍，不通過時 bot 直接說明原因、不貼提案；確認時再驗一次。
- A-07：bot 重啟前貼出的提案，重啟後按鈕會顯示 Discord 的「交互失敗」，不會恢復。
- A-07：成功指標（每週使用人數、用對話完成的設定次數）從 `ai_usage_daily` 與 `ai_proposal` 用 SQL 查詢，ops console 不另做頁面。
- A-08：每位成員最多 100 條記憶，超過時刪最舊的；每條 200 字以內。
- A-09：從 ops console 刪除 bot 回覆後，對話紀錄保留並標示「已刪除」。
- A-10：可疑事件通知送到 `ERROR_REPORT`（與 bot 錯誤回報同一個頻道）。
- A-12：新增或修改 YouTube 推播時即時推播訂閱失敗，設定照樣算成功並附註。
- A-12：查帳號時平台暫時無法連線（API 錯誤），bot 回覆「目前無法向平台查詢，請稍後再試」，不貼提案。
- A-02、A-03、A-16：訊息在討論串（thread）裡時，以父頻道判斷頻道開關、定時通知與插話頻道；ops console 關閉一個頻道，它底下的討論串一起關閉。
- A-14：基本設定沒有「刪除」，關掉功能用修改；每個欄位是提案的一項。
- A-15：`/memory` 子指令為 `view`、`delete`（自動完成選單選一條）、`clear`（確認後全刪）、`off`、`on`。
- A-16：主動插話約延遲 1 分鐘加上模型回應時間；@bot 的訊息、被封鎖成員的訊息不算進插話視窗。
- A-16：插話頻道之後被設成定時通知頻道時，不自動移除，但 bot 不會在那裡插話。
- A-22：主動插話的紀錄第一版不分析，也不附分析告知。
