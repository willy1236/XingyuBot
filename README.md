# Xingyu-Bot

一個功能豐富的多平台機器人，以 Discord Bot 為核心，同時整合 Twitch Chat Bot、LINE Bot 與 Web API 服務。

## 大撈油水杯 Discord 整合

設定 `CUP_SITE_URL` 為賽事網站的公開網址，`CUP_SITE_TOKEN` 與網站的
`CUP_DISCORD_TOKEN` 相同，`CUP_GUILD_ID` 為賽事 Discord 群 ID。三項齊全時，
bot 每 60 秒比對名單。bot 必須有管理身分組的權限，而且最高身分組的位階要高於賽事項目的身分組。
`CUP_GUILD_ID` 設定後，該群會出現 `/大撈油水杯` 指令群組，子指令有「隊伍」「賽程」「戰績」「我的隊伍」，Solo 賽與個人報名也查得到；
`CUP_SITE_URL` 或 `CUP_SITE_TOKEN` 缺值時指令仍顯示，執行時只對本人回覆「此功能未設定」。
正式環境請先依 `docs/db-migration.md` 將資料庫升到包含 `guilds.cup_managed_role` 的 head，再部署 bot。

## 功能總覽

### 伺服器管理

- **跨群警告系統**：整合各 Discord 伺服器的警告紀錄，一個伺服器的違規可同步到其他伺服器
- **管理指令**：訊息清理、禁言、踢除、停權，並支援自訂刪除訊息時間範圍
- **反應身分組**：透過反應自助取得身分組
- **私人頻道（Ticket）系統**：使用者可建立私人頻道與管理員溝通
- **動態語音頻道**：有人進入大廳時自動建立語音房，無人時自動刪除

### 自動通知

- **社群通知**：Twitch 開台 / 新影片 / 新剪輯、YouTube 影片、Twitter/X 推文
- **天氣通知**：中央氣象署地震報告、天氣預報、天氣警特報（自動排程檢查）
- **伺服器事件**：成員加入 / 離開通知、語音進出紀錄、全群公告廣播

### 遊戲系統

- **遊戲資料查詢**：League of Legends（Riot API）、Osu、Apex Legends、Steam、Dead by Daylight
- **玩家資料庫**：綁定遊戲帳號後可快速查詢自己或他人的遊戲資訊
- **LOL 詳細戰績**：對戰紀錄、時間軸分析、英雄數據
- **Minecraft 伺服器管理**：伺服器狀態查詢、RCON 遠端指令、MCSS API 整合

### 經濟與互動系統

- **經濟系統**：星塵（⭐）、PT 點數、Rcoin 三種貨幣，支援轉帳與查詢
- **賭盤系統**：類似 Twitch 實況預測的投注系統
- **投票 & 抽獎**：建立互動式投票與抽獎活動
- **寵物系統**：認養、查看寵物資訊
- **RPG 冒險系統**：角色、裝備、冒險玩法（開發中）

### 音樂系統

- 支援 YouTube 等平台的音樂播放，具備歌曲佇列、循環、隨機播放等功能
- 使用 yt-dlp 與 FFmpeg 進行音訊串流

### AI 整合

- **Google Gemini AI**：對話、貢丸偵測等功能
- **Pydantic AI Agent**：支援 MCP（Model Context Protocol）、DuckDuckGo / Tavily 搜尋工具
- **LINE Bot 防詐分析**：自動分析使用者提供的網址，評估詐騙風險（開發中）

### Web API 服務

- 基於 **FastAPI** 的 Web 伺服器，提供 OAuth 認證、Webhook 接收等功能
- 支援 **Discord / Twitch / Google OAuth** 授權流程
- **YouTube PubSubHubbub** 推播接收
- **LINE Messaging API** Webhook 整合

### Twitch Chat Bot

- 與 Discord Bot 連動的 Twitch 聊天機器人
- 支援 EventSub 事件監聽（追隨、開台等）
- 可自訂頻道指令與管理功能

## 技術架構

```plaintext
XingyuBot/
├── main.py                      # Discord bot 進入點（含 web、排程）
├── twitch_main.py               # Twitch bot 進入點（獨立 process）
├── pyproject.toml               # 專案設定與依賴管理
├── starDiscord/                 # Discord Bot 模組
│   ├── bot.py                   # Bot 主類別（基於 Py-cord）
│   ├── checks.py               # 權限檢查與裝飾器
│   ├── command_options.py       # 指令選項定義
│   ├── extension.py             # Cog 擴充基底類別
│   ├── ai_chat/                 # Discord AI 對話管線：觸發判斷、context、回覆
│   ├── cmds/                    # Slash Command 指令集
│   └── uiElement/               # UI 元件
├── starlib/                     # 核心函式庫
│   ├── base/                    # 基礎類別（BaseThread、BaseAPI 等）
│   ├── core/                    # 核心管理物件（StarController）
│   ├── database/                # 資料庫層
│   │   ├── postgresql/          #   PostgreSQL 操作、模型、列舉、快取
│   │   └── mongodb/             #   MongoDB 操作
│   ├── providers/               # 外部 API 資料供應層
│   │   ├── game/                #   遊戲 API（Riot、Osu、Apex、Steam 等）
│   │   ├── social/              #   社群 API（Twitch、YouTube、Twitter 等）
│   │   ├── general/             #   通用 API（天氣、Google Cloud、Notion 等）
│   │   └── web.py               #   HTTP 請求工具
│   ├── fileDatabase/            # 檔案資料庫（JSON、CSV）
│   ├── messaging/               # 跨 process 通訊（Redis：事件、請求／回應、快取失效）
│   ├── oauth/                   # OAuth 認證模組（Discord、Twitch、Google）
│   ├── utils/                   # 工具函式與日誌系統
│   ├── exceptions.py            # 自訂例外
│   ├── instance.py              # 全域 API 實例與設定
│   ├── settings.py              # 時區等基礎設定
│   ├── ai_chat/                 # Discord AI 對話：Gemini 模型、角色設定、開關與各功能的資料層
│   └── starAgent_line.py        # Pydantic AI Agent（LINE 防詐分析）
├── starServer/                  # 伺服器服務
│   ├── auth.py                  # OAuth 客戶端設定（Authlib）
│   ├── bot_website.py           # FastAPI Web 服務
│   ├── scheduler.py             # APScheduler 排程器
│   ├── twitch_chatbot.py        # Twitch Chat Bot
│   └── tunnel_threads.py        # Ngrok 隧道管理
├── database/                    # 設定檔與靜態資料
├── scripts/                     # 啟動與更新腳本
├── e2e/                         # E2E：假 Discord、假 Twitch 與情境（見 docs/testing-strategy.md）
└── tests/                       # 測試（依功能分子目錄，見 docs/testing-strategy.md）
```

## 技術堆疊

| 類別 | 技術 |
| ------ | ------ |
| 語言 | Python 3.13 |
| Discord 框架 | [Py-cord](https://github.com/Pycord-Development/pycord) |
| Web 框架 | FastAPI + Uvicorn |
| 主要資料庫 | PostgreSQL（SQLModel / SQLAlchemy） |
| 排程 | APScheduler |
| TwitchBot | TwitchAPI（EventSub + Chat） |
| Twitter/X | Tweepy |
| LINE | LINE Bot SDK v3 |
| 音樂 | yt-dlp + FFmpeg |
| 認證 | OAuth 2.0（Discord / Twitch / Google）、JWT |

## 環境需求

- Python ~3.13.0
- PostgreSQL
- Redis 7.0 以上：Discord bot 與 Twitch bot 之間的跨 process 通訊，設定見 `.env` 的 `REDIS_URL`。沒開 Redis 兩個 bot 仍會啟動，但 Twitch 事件送不到 Discord
- FFmpeg（音樂功能需要）

## 安裝與執行

Discord bot 與 Twitch bot 是兩個獨立的 process，需要哪個就啟動哪個：

```bash
# 安裝依賴
uv sync

# 啟動 Discord bot（含 web 與排程）
uv run python -m main

# 啟動 Twitch bot
uv run python -m twitch_main
```

或使用提供的腳本：

```bash
scripts/run_main.bat     # Discord bot
scripts/run_twitch.bat   # Twitch bot
```

[scripts/run_main.bat](scripts/run_main.bat) 會先執行 [scripts/run_update.bat](scripts/run_update.bat) 走 git 同步流程，再執行 `uv sync`；若更新失敗會直接中止，不會繼續啟動主程式。[scripts/run_twitch.bat](scripts/run_twitch.bat) 只做 `uv sync`，git 更新交給 `run_main.bat`。正式機用對應的 `.sh` 版本，由 systemd 呼叫，部署方式見 [docs/deploy-twitch-split.md](docs/deploy-twitch-split.md)。

跨 process 訊息的格式見 [docs/messaging-contract.md](docs/messaging-contract.md)。

## 設定

目前設定採用 `.env` + SQL 的單一規則：

1. `BOT_CODE`、各頻道 ID、guild 清單與部署開關都放在 `.env.*`。
2. SQL 連線、Minecraft RCON、JWT secret 這些敏感值全部由 `.env` 提供。
3. 啟動時會由 `pydantic_settings` 讀取並驗證，缺少必要欄位會直接失敗。

環境檔載入規則：

- 先讀 `APP_ENV`
- 優先載入 `.env.{APP_ENV}`
- 找不到時才讀 `.env`

可直接複製 [.env.example](.env.example) 建立本機設定檔。啟動腳本 [scripts/run_main.bat](scripts/run_main.bat) 會預設使用 `APP_ENV=production`。

### 外部服務憑證

憑證存在資料庫的 credentials 資料表。缺少的非必須憑證只會關閉對應功能：Discord bot 照常上線，使用者執行需要它的指令時只有自己看得到「此功能未設定」，啟動 log 會用一行 warning 列出被關閉的功能。憑證資料列存在但必要欄位是空字串，視同未設定。

| 憑證 | 資料庫位置 | 開啟的功能 |
|---|---|---|
| CWA | CWA seq 1 | 天氣與地震指令、地震／天氣／天氣警特報／預報排程 |
| Osu | Osu seq 1 | Osu 指令 |
| Apex | ApexStatue seq 1 | Apex 指令、Apex 地圖輪替排程 |
| Steam | Steam seq 1 | Steam 指令 |
| Riot | Riot seq 1 | Riot 指令 |
| ZeroTier | ZeroTier seq 1 | ZeroTier 指令 |
| NetBird | NetBird seq 1 | NetBird 指令 |
| MCSManager | MCSMANAGER seq 1 | Minecraft 面板與伺服器指令、Minecraft AI 工具 |
| MCSS | MCSS seq 1 | MCSS 伺服器管理 |
| Twitch API | Twitch seq 1 | Twitch 指令、Twitch 通知排程、社群通知 AI 工具的 Twitch 選項 |
| Google API | Google seq 1 | YouTube 指令、YouTube 通知排程、社群通知 AI 工具的 YouTube 選項、/youtube_push 推播處理 |
| Google WebSub | Google seq 4 | YouTube 推播訂閱排程、web 端點 /youtube_push |
| Google AI（LINE） | Google seq 5 | web 端點 /callback/linebot |
| Google AI（對話） | Google seq 6 | Discord AI 對話、AI 話題分析排程 |
| Google Drive OAuth（個人） | Google seq 2 | Google Drive 指令與個人雲端硬碟後台 |
| Google Drive OAuth（重新授權） | Google seq 3 | Google Drive 指令與個人雲端硬碟後台 |
| Twitter API | Twitter seq 1 | Twitter API client |
| Rettiwt | Rettiwt seq 1 | Twitter 指令與通知排程 |
| LINE | Line seq 1 | web 端點 /callback/linebot |
| DocAccount | DocAccount seq 1 | web 文件端點 |
| Discord OAuth | Discord seq 4 | web 後台 Discord 登入 |
| Twitch OAuth | Twitch seq 3 | web 後台 Twitch 登入與實況主授權 |

各進入點的必須元件，缺少或無效時以 exit code 1 結束：

| 進入點 | 必須元件 | 可取用的外部服務 |
|---|---|---|
| Discord bot（含 web） | 資料庫、Discord bot token | 全部 |
| Twitch bot | 資料庫、Twitch bot 應用程式的 client ID 與 client secret（Twitch seq 2） | Twitch API |
| 腳本 | 資料庫 | 無 |
| 測試與 e2e | 資料庫 | 全部 |

## 使用素材 

[[使用素材]](/docs/material.md)
