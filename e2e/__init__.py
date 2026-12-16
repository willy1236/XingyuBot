"""XingyuBot 的 E2E：以暫時資料庫與假 Discord 啟動 Web API，連同 domalyze_frontend 跑 HTTP 與瀏覽器情境。

執行：`uv run python -m e2e [--no-browser] [--cov-out 路徑] [--api-port 14100] [--frontend-port 3100]`

`--no-browser` 不啟動 frontend 與 chromium，只跑 API 情境。
"""
