"""XingyuBot 的 API、瀏覽器、Discord 與 Twitch 情境使用暫時資料庫與本機服務替身。

執行：`uv run python -m e2e [--no-browser] [--cov-out 路徑] [--api-port 14100] [--frontend-port 3100]`

`--no-browser` 略過瀏覽器情境。EventSub 需要 `E2E_REDIS_URL` 指向專用的本機 Redis，
例如 `redis://127.0.0.1:6390/0`。每輪開始前會清空該 Redis 資料庫。未設定時會略過 EventSub。
"""
