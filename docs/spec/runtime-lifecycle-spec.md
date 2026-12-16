# XingyuBot 執行期初始化：import 不做 I/O、必須元件失敗即停、缺憑證只關功能

## 背景與動機

XingyuBot 有多處程式在模組被 import 時就連資料庫、讀憑證、建立外部服務的 client：

| 位置 | import 時做的事 |
|---|---|
| `starlib/database/__init__.py` | 連資料庫、建 schema 與資料表；連線失敗時吞掉例外，把資料庫物件設成 None |
| `starlib/instance.py` | 建立十多個外部 API client，讀 Twitter 憑證，查「共用雲端資料夾」與「Minecraft 伺服器」兩份 guild 清單 |
| `starServer/bot_website.py` | 讀 Discord OAuth、LINE、YouTube WebSub、DocAccount 的憑證 |
| `starlib/starAgent_line.py` | 讀 Google 憑證，建立 LINE 防詐分析用的 AI agent |
| `starDiscord/cmds/bot_event.py` | 查戶籍資料 |
| `starDiscord/cmds/system_game.py` | 建立 Riot API client，建立時讀 Riot 憑證 |

`docs/overall-audit-2026-10-01.md` P3「模組 import 時就查 DB、連外部服務」已經點出這個問題，它造成：

1. **出錯時不會停在出錯的地方。** 資料庫連不上時程式照樣往下跑，之後在不相干的地方才以「None 沒有這個屬性」的錯誤爆出，很難看出真正的原因。任何一個憑證缺了，import 就直接失敗，整個 bot 起不來，即使缺的只是一個很少用的功能。
2. **沒辦法單獨測試，也很難拆分。** 只要 import 就會連線，測試必須在 import 之前先把資料庫轉向暫時的測試資料庫。Twitch bot 拆成獨立 process 後，仍然因為 import 而連帶建立所有 client、執行所有查詢。
3. **不適合公開營運與讓人自架。** 自架的人不一定有每一種憑證，例如沒有 Riot key。現在只要缺一個，整個 bot 就無法啟動。

Twitch bot 拆分的規格（`docs/spec/twitch-bot-process-split-spec.md`）已經處理 `starServer/twitch_chatbot.py` 自己的部分，並把 `starlib/instance.py`、`bot_website.py`、資料庫初始化明確排除在外，留給這份規格。

## 目標與非目標

**目標**
- import 任何模組都不連資料庫、不讀憑證、不建外部 client。所有初始化都在各進入點啟動時明確執行。
- 必須元件失敗就停：資料庫或該進入點的登入憑證有問題時，process 以失敗結束，並寫清楚原因。
- 缺少非必須的憑證時，只關掉需要它的功能，其他功能照常運作。
- 測試不再需要靠「在 import 之前先轉向資料庫」的順序技巧。
- 建立一條自動化檢查，讓全域取用共用元件的寫法只減不增，逐步收斂成「依賴由呼叫端明確傳入」。

**非目標**
- import 時不載入用不到的第三方套件，例如 Twitch bot 不必載入 Discord、Google、排程套件。這需要整理 `starlib` 內部模組之間的依賴，留給 Twitch 拆分的下一步，在這次建好的初始化方式上進行。
- 憑證或 guild 清單在資料庫更新後不必重啟就生效。維持啟動時載入一次，改了就重啟。
- 新登記的 Twitch 頻道不必重啟就生效：Twitch 拆分規格已另案處理。
- 多 process 執行所需的跨 process 快取同步、共用的用量計數、排程只執行一份。
- 一次把所有全域取用都改成由參數傳入。
- 已經有重新載入機制的資料庫快取與 AI 對話設定，這次不動。它們本來就在 bot 啟動或 ready 時才載入，不在 import 時。
- 私人功能寫死的 guild、身分組、頻道 ID 改成設定。這屬於公開營運的另一項工作。

## 已定案的前提

- **採漸進方式。** 這次建立各進入點明確初始化的機制。現有的全域名稱，例如資料庫物件、各外部 API client，保留原名繼續可用，改成在初始化後才取得值，所以既有的呼叫處大多不必修改。
- **長期方向是依賴由呼叫端明確傳入。** 新增的程式，以及這次改寫到本體的函式，都改成這種寫法；其餘既有程式只改成初始化後取值。舊的全域用法由自動化檢查限制成只減不增。
- **憑證與 guild 清單在啟動時載入一次**，資料庫裡的值改了要重啟才生效。

## 範圍

- 資料庫連線、schema 與資料表建立，從 import 時移到初始化時。
- 背景表格列的六處，全部改成初始化時才執行。
- 進入點：Discord bot（`main.py`）、Twitch bot（`twitch_main.py`）、web 後端、`scripts/` 下的腳本、`e2e/` 的執行器、測試。web 目前在 Discord bot 的 process 裡以 thread 執行，這次仍把它當成獨立的進入點，之後轉成獨立專案時可以直接搬走。
- 缺憑證時關閉功能的行為，包括 Discord 指令、AI 對話工具、排程任務、web endpoint。
- 啟動時的資料庫連線重試。
- 測試的資料庫設定改成明確初始化。
- 限制全域取用的自動化檢查，做成測試，跟著現有測試在本機執行。這個 repo 沒有 CI，這次不建立。
- 文件：部署文件補上 systemd 的啟動順序與重啟間隔建議；README 加上憑證與功能的對照表。

## 詳細規格

### 必須元件與非必須元件

| 進入點 | 必須元件 |
|---|---|
| Discord bot | 資料庫、Discord bot token |
| Twitch bot | 資料庫、Twitch bot 應用程式的 client ID 與 client secret |
| web 後端 | 資料庫 |
| 腳本、e2e 執行器 | 資料庫 |

- Twitch bot 使用者的 OAuth token 不算必須元件：缺少或失效時，維持現在的行為，進入重新授權流程。
- web 後端目前在 Discord bot 的 process 裡執行，共用 Discord bot 已初始化的元件，不會重複初始化。日後 web 獨立成 process 時，由它自己的進入點初始化。
- 其他外部服務的憑證都是非必須的，包括 Riot、Steam、Osu、Apex、YouTube、Google、Twitter、CWA、MCSS、MCSManager、VirusTotal、Notion、LINE、WebSub、Discord OAuth 等。

### 必須元件失敗

- 資料庫在啟動時連不上，先重試，在 25 到 45 秒之間放棄。
- 以下情況，process 以 exit code 1 結束：資料庫重試後放棄、缺少必須的憑證、必須的憑證存在但登入被拒（例如 Discord bot token 無效）。結束前把原因寫進 log 並送出 Sentry，內容要指出是哪個元件、缺了什麼或為何失敗。
- systemd 的 `Restart=on-failure` 負責之後的重啟。`docs/deploy-twitch-split.md` 要補上建議：兩個 unit 都設定 `After=postgresql.service`、`RestartSec=10`、`StartLimitIntervalSec=120`、`StartLimitBurst=5`。效果如下：
  - 缺少必須憑證或登入被拒時，每次啟動都會立刻失敗，約每 10 秒一次，2 分鐘內就達到 5 次而停止重啟，不會無限送出 Sentry。這種情況需要人工補上憑證後再啟動。
  - 資料庫暫時連不上時，每次啟動要重試 25 到 45 秒，加上重啟間隔，2 分鐘內不會達到 5 次，會持續重啟，直到資料庫恢復。

### 尚未初始化就使用

在進入點完成初始化之前取用資料庫物件或外部 API client，直接拋出「尚未初始化」的錯誤，錯誤訊息寫明是哪個元件。不會在第一次取用時自動初始化。

### 缺少非必須憑證

- 啟動時只檢查憑證是否存在，不呼叫外部 API 驗證是否有效。「存在」是指該服務需要的所有欄位都存在且不是空值；缺任何一個欄位，都視為沒有設定。憑證存在但已失效的情況，維持現在的行為：使用時才報錯。
- 缺憑證的功能在啟動時關閉。啟動完成後，log 以一行 warning 列出所有被關閉的功能及缺少的憑證，不送 Sentry。
- 各類功能關閉後的行為：

| 類型 | 關閉後的行為 |
|---|---|
| Discord 指令 | 照常註冊、照常顯示。執行時回覆一則只有執行者看得到的「此功能未設定」，不執行原本的動作 |
| AI 對話工具 | 不提供給模型 |
| 排程任務 | 不執行 |
| 按鈕、選單等 UI 互動 | 回覆一則只有操作者看得到的「此功能未設定」 |
| 事件監聽（例如成員加入、訊息事件的處理）與背景 thread | 靜默略過，不報錯 |
| web 端點（前端 fetch 的後台 API、文件端點、LINE 與 YouTube WebSub 的 webhook） | 回應 HTTP 503，錯誤格式比照後台現有的 503 回應（例如 bot 尚未 ready 時的 `bot_unavailable`），錯誤代碼表明是功能未設定 |
| 瀏覽器整頁跳轉的後台入口（登入、頻道啟用與修復、邀請 bot，及其 OAuth callback） | 導回前端既有會顯示 notice 的頁面，帶 `notice=feature_not_configured` |

- 整個功能依賴某個憑證時，依上表處理該功能的入口：LINE 防詐分析缺 Google 憑證時，LINE webhook 回 503；後台缺 Discord OAuth 時，後台的 Discord 登入導回登入頁，其他登入方式照常。
- 程式取用一個因缺憑證而無法建立的 client 時，拋出專用的「未設定」錯誤，和「尚未初始化」錯誤分開；上表的各種行為都由這個錯誤轉成。

- 一個指令群組或 cog 裡混有多個外部服務時，只關掉缺憑證的那幾個指令。例如有 Steam key、沒有 Riot key 時，Steam 相關指令照常，Riot 相關指令回覆未設定。

### guild 清單與戶籍資料

「共用雲端資料夾」與「Minecraft 伺服器」兩份 guild 清單、戶籍資料，改成在初始化時從資料庫載入，行為與現在相同：用來決定指令註冊在哪些伺服器、AI 對話是否提供 Minecraft 工具。

### 測試

測試在啟動時明確初始化一個測試專用的資料庫，不再依賴「在任何 import 之前先把資料庫名稱轉向」的順序。

### 限制全域取用的自動化檢查

- 受管控的全域名稱：資料庫物件 `sqldb`、事件匯流排 `sclient`，以及 `starlib/instance.py` 提供的所有外部 API client。
- 以全 repo 的使用總次數為基準，第一次由工具自動產生。
- 檢查：總次數超過基準，檢查失敗；總次數低於基準時，要求把基準同步下修。
- 檔案改名、拆檔、把程式搬到別的檔案，只要總次數沒有增加就通過。

### 文件

- 部署文件：systemd unit 的啟動順序與重啟間隔建議（見〈必須元件失敗〉）。
- README：一張對照表，列出每種憑證對應哪些功能，以及各進入點的必須元件，給自架的人參考。

## 驗收條件

1. 環境沒有設定任何資料庫連線時，逐一 import `starlib`、`starDiscord`、`starServer` 底下的所有模組，以及 `main.py`、`twitch_main.py`，全部成功；過程中沒有任何資料庫或網路連線，也沒有建立任何外部 API client。以自動化測試確認。
2. 資料庫連不上時，分別啟動 Discord bot、Twitch bot、`scripts/` 下的腳本：都在 25 到 45 秒之間以 exit code 1 結束，log 與 Sentry 都寫明是資料庫連線失敗。
3. 測試資料庫刪掉 Discord bot token 後啟動 Discord bot：process 以 exit code 1 結束，log 與 Sentry 都寫明缺 Discord bot token。
4. 測試資料庫的 Discord bot token 改成無效值後啟動 Discord bot：process 以 exit code 1 結束，log 與 Sentry 都寫明登入被拒。
5. 測試資料庫刪掉 Twitch bot 應用程式的 client secret 後啟動 Twitch bot：process 以 exit code 1 結束，log 與 Sentry 都寫明缺少的設定。
6. 測試資料庫刪掉 Riot 憑證後啟動 Discord bot：bot 正常上線。執行 Riot 相關指令時，只有執行者看得到「此功能未設定」；Steam 等其他指令照常運作。啟動 log 有一行 warning 列出 Riot 功能已關閉。
7. 測試資料庫刪掉 LINE 憑證後啟動：LINE webhook 回 503，其他 web 功能照常。
8. 測試資料庫刪掉某個排程任務需要的憑證（例如 CWA）後啟動：該排程不執行，也不產生錯誤報告。
9. 測試資料庫刪掉 MCSManager 憑證後啟動，在有開放 Minecraft 功能的伺服器跟 AI 對話：模型拿到的工具清單裡沒有 Minecraft 工具。
10. 在初始化前取用資料庫物件，拋出「尚未初始化」的錯誤，並寫明元件名稱。
11. 新增一處用全域名稱取用資料庫物件的程式，總次數超過基準：檢查失敗。把一段含這種用法的程式搬到另一個檔案，總次數不變：檢查通過。提交前調高基準：檢查失敗。
12. 測試不再需要在 import 前轉向資料庫，整套測試照常通過。
13. 資料庫正常時，執行 `scripts/migrate_identity.py`、`scripts/backfill_ticket_lobby.py` 與 `e2e/` 的執行器，結果與這次修改前相同。
14. 「共用雲端資料夾」與「Minecraft 伺服器」相關指令只出現在清單裡的伺服器，與修改前相同。
15. 部署到正式機後，所有現有功能照常運作；第一次啟動的 log 裡，被關閉的功能清單是空的。

## 考慮過但捨棄的方向

- **這次只讓新增的檔案改成參數傳入。** 改動最少，但這次結束時全域取用總數幾乎不變，收斂完全要靠之後改檔時順手處理。改成這次改寫到本體的函式也一併改成參數傳入。
- **一次把所有依賴改成由參數傳入、完全拿掉全域取用。** 長期最乾淨，但要改 252 個檔案、約 800 處資料庫呼叫，風險集中、要全面重測。改成這次建好初始化機制，再用自動化檢查逐步收斂。
- **第一次使用時自動初始化。** 改動最少，但初始化時機變得難以預測，失敗會發生在任意的呼叫處，與「失敗即停」的目標牴觸。
- **缺少任何憑證都整個啟動失敗。** 不利於公開營運與自架：缺一個很少用的憑證，就讓整個 bot 停擺。
- **缺憑證時不註冊對應的指令。** 使用者體驗較乾淨，但混在同一個指令群組裡的指令要拆開，啟動時還要依憑證決定註冊哪些指令，會改變指令結構。
- **這次一併讓 import 不載入用不到的第三方套件。** 範圍與風險都變大，改留給 Twitch 拆分的下一步。
- **憑證與 guild 清單改了資料庫就立即生效。** 憑證很少更換；guild 清單要立即生效，還得連帶重新向 Discord 同步指令。成本高、效益低。

## 已知限制與風險

- 憑證存在但已失效時，啟動檢查發現不了，仍在使用時才報錯。接受的理由：啟動時呼叫每個外部 API 驗證，會讓啟動變慢，也會被外部服務的狀況拖累。
- 過渡期會同時存在全域取用與參數傳入兩種寫法。由自動化檢查限制全域寫法只減不增。
- 自動化檢查只在本機跑測試時生效，跳過測試直接提交、或已提交的基準調高，都擋不到。接受的理由：這個 repo 沒有 CI，建 CI 要準備 PostgreSQL 與測試資料，屬於另一項工作。
- 事件監聽與背景 thread 缺憑證時靜默略過，不留紀錄，營運者只能從啟動 log 的關閉清單得知。接受的理由：逐次報錯會讓自架環境的 Sentry 被灌滿。
- 開機時資料庫比 bot 晚就緒的處理，依據的是 systemd 的預設行為推論，沒有核對正式機目前的 unit 設定。部署時要依部署文件的建議檢查一次。

## 待決事項

無。

## 參考資料

- `docs/overall-audit-2026-10-01.md`：P3「模組 import 時就查 DB、連外部服務」。
- `docs/spec/twitch-bot-process-split-spec.md`：Twitch bot 拆分，排除在這份規格之外的範圍。
- `docs/deploy-twitch-split.md`：兩個 systemd unit 的現行設定說明。
