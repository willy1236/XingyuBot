# 資料庫 migration

資料庫結構變更一律用 Alembic 追蹤，唯一入口是 `scripts/db_migrate.py`，不要直接下 `alembic`。

```
uv run python scripts/db_migrate.py current
uv run python scripts/db_migrate.py upgrade [REV]          # 預設 head
uv run python scripts/db_migrate.py stamp-baseline
uv run python scripts/db_migrate.py revision -m "說明" [--allow-drop]
```

連線設定讀 `DB_*`（與程式相同的環境檔）。本機與正式機的庫名相同、是不同的 instance，庫名分不出環境，所以寫入類指令（`upgrade`、`stamp-baseline`）會先印出連線的主機與庫名。

## 寫入守衛 `--yes-this-database`

目標庫名稱含 `_test` 時直接執行；其餘一律拒絕，加 `--yes-this-database` 才繼續。這個旗標是用「第二個開關」換取不會對錯的庫寫入，加之前先看輸出的主機與庫名。`revision` 只動自己建立的暫時資料庫，不需要旗標。

## 改 model 的流程

1. 改 model。
2. `revision -m "說明"`：指令用連線帳號在同一台主機建立名稱含 `_test` 的暫時資料庫、升到 head、與 model 比對產生檔案，結束（含中途失敗）刪除；不連 `DB_NAME` 指向的庫。帳號需要建立資料庫的權限，沒有時指令失敗並說明，不會退回去連原本的庫。
3. 審 `migrations/versions/` 產生的檔案後 commit。
4. 偵測到刪表或刪欄時指令中止並列出物件；確認後加 `--allow-drop`，產生的檔案仍要人工審過。

Alembic 的 autogenerate 看不出 CHECK 約束與 `server_default` 的差異。改這兩種要手寫 migration，漏寫由 `tests/helpers/schema_signature.py` 的結構比對測試抓出。

## 正式機以 baseline 標成起點

正式機的資料表是 `create_all` 加手動 ALTER 建出來的，沒有版本表。baseline 是「空庫建出完整 schema」的 migration，把正式機標成這個起點，之後只跑 baseline 之後的 migration，不動既有表。空資料庫不能 `stamp-baseline`（會拒絕並指向 `upgrade`）：標了之後 `upgrade` 只建 baseline 之後的表，其餘全缺。

標記前先確認正式機的實際結構與 baseline 一致，四步，**標「正式機」的步驟只能在正式機做**：

1. 備份（正式機）：`pg_dump` 完整備份，並先在還原的備份副本上演練後續全部步驟。
2. 取 schema-only dump（正式機）：`pg_dump --schema-only --no-owner` 存檔，帶回本機。
3. 與 model 比對差異（本機）：本機用 `upgrade` 建一個 `_test` 庫，對它與還原的 schema-only dump 各跑 `tests/helpers/schema_signature.py` 的 `schema_signature()`，比對兩份結果。需要逐項處理三類差異：
   - 手動 ALTER 漏跑：正式機缺欄位、約束或預設值，先在正式機補上，或寫成 baseline 之後的 migration。
   - 5 張以 `Base` 定義、手動建立的表（`stardb_basic.invite_record`、`reaction_role_message`、`reaction_role`、`users`、`posts`）：欄位與索引要與 model 一致。
   - model 已刪、資料庫還留著的欄位或表：baseline 不會刪它們；決定保留（寫進差異清單）或下一個 migration 以 `--allow-drop` 處理。
4. `stamp-baseline`（正式機）：用下一節的形式執行 `scripts/db_migrate.py stamp-baseline --yes-this-database`，只寫入版本表，不改任何資料表；再用 `current` 確認為 `0001_baseline`。

## 在正式機執行 scripts/ 指令

人工 shell 不能用 `set -a; . /etc/xingyubot/env` 載入環境檔：bash 會去掉值裡的雙引號、展開 `$`，同一個檔案 systemd 讀得到、shell 讀不到。`DASHBOARD_ALLOWED_ORIGINS=["https://a.example"]` 會變成 `[https://a.example]`，清單欄位解析失敗，密碼含 `$` 時還會被悄悄改掉。一律讓 systemd 解析同一個檔案，並以服務使用者執行：

```sh
sudo systemd-run --pty --wait --uid=<服務使用者> \
  -p EnvironmentFile=/etc/xingyubot/env -p WorkingDirectory=<暫存目錄> \
  -E APP_ENV=production <暫存目錄>/.venv/bin/python scripts/db_migrate.py current
```

- `--pty` 必須有：seed 腳本寫入前要在 TTY 輸入庫名確認，沒有 TTY 會拒絕執行。`db_migrate.py` 的寫入子指令（`upgrade`、`stamp-baseline`）改用 `--yes-this-database` 旗標確認。
- 一律用暫存目錄的 `.venv/bin/python`，不用 `uv run`：環境檔若設了 `UV_PROJECT_ENVIRONMENT`（`run_main.sh` 支援），載入後的 `uv` 指令會動到正式 venv。`uv sync` 在載入環境檔之前、以乾淨的環境執行。
- 暫存目錄是以服務使用者另 `git clone` 的獨立複本，不用 `git worktree add`：worktree 會在正式 repo 的 `.git` 留下檔案，若由別的帳號建立，服務帳號之後寫不進去，`ExecStartPre` 的 `git pull` 會失敗，服務起不來。

本文其他地方的 `uv run python scripts/...` 是本機與暫時資料庫的寫法，不要用在正式機。

## 環境與啟動檢查

正式機由 `scripts/run_main.sh` 在啟動主程式前自動執行 `db_migrate.py upgrade --yes-this-database`，失敗就不啟動。`scripts/run_twitch.sh` 不跑 migration，只檢查版本；兩個服務同時重啟時，Twitch 若早於主程式啟動會因版本落後而失敗，靠 `Restart=on-failure` 重試。

只有 `APP_ENV=production` 靠 migration 管理結構：主程式啟動時只檢查版本，不建表、不升版（升版由 `run_main.sh` 在啟動前執行），落後 head 或沒有版本表時啟動失敗並提示該跑的指令（`upgrade` 或 `stamp-baseline`）。其他環境（`development`、測試、E2E）不跑 migration，也不檢查版本，表由 `create_all` 建；開發庫因此沒有版本表，`upgrade` 無法直接套上去（表已存在）。要驗證 migration，用暫時資料庫或重建開發庫。

## 版本表

版本表是預設的 `public.alembic_version`；`schema_signature` 與比對測試都排除它。
