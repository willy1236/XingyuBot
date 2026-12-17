"""在獨立的子 process 跑一個帶 `env` 的情境：`python -m e2e.isolated <情境名稱>`。

設定（`get_settings()` 快取、`starlib.instance` 的模組變數）在 import 時讀取，同一個 process 無法在情境之間切換，
所以 `@scenario(kind, env={...})` 的情境各自啟動一組暫時資料庫與假 Discord。
這裡沒有 Web API 與瀏覽器：情境只能用 `ctx.discord`、`ctx.db`、`ctx.bot`。結果以 `RESULT_PREFIX` 開頭的一行 JSON 回報。
"""

from __future__ import annotations

import json
import sys
import traceback

RESULT_PREFIX = "E2E_ISOLATED_RESULT "


def _report(ok: bool, step: str = "", message: str = "") -> None:
    print(RESULT_PREFIX + json.dumps({"ok": ok, "step": step, "message": message}, ensure_ascii=False), flush=True)


def main(name: str) -> int:
    from e2e.args import Args
    from e2e.context import Ctx
    from e2e.scenarios import load_all

    scenario = next((s for s in load_all() if s.name == name), None)
    if scenario is None:
        _report(False, "找情境", f"沒有名稱為 {name} 的情境")
        return 1

    from pathlib import Path

    from sqlalchemy import delete, select

    from e2e import fake_discord, fakes
    from starlib import runtime, sclient, sqldb  # noqa: F401
    from starlib.database import AccessToken, APIType, Credential
    from tests.helpers import seed, temp_db

    def prepare(repo) -> None:
        seed.prepare(repo)
        absent = select(Credential.id).where(Credential.source.in_((APIType.CWA, APIType.Line)))
        repo.session.execute(delete(AccessToken).where(AccessToken.credential_id.in_(absent)))
        repo.session.commit()
        # DEBUG_MODE 關閉時 on_ready 會讀狀態文字
        repo.set_bot_activity(4, "E2E")
        repo.session.commit()
        repo.release_session()

    discord_fake = None
    ctx = None
    try:
        rt = temp_db.init_runtime(prepare)
        temp_db.assert_test_database(sqldb.engine.url.database)
        discord_fake = fake_discord.FakeDiscord(fakes.default_guilds())
        bot = discord_fake.start(rt, on_created=lambda b: setattr(sclient, "bot", b))
        args = Args(Path("isolated.coverage"), 0, 0, (), False, False)
        ctx = Ctx(args, "", None, rt.db, bot, discord=discord_fake)  # type: ignore[arg-type]
        scenario.run(ctx)
        _report(True)
        return 0
    except Exception as e:  # noqa: BLE001 任何錯誤都回報成這個情境失敗
        from e2e.context import Failure

        message = str(e) if isinstance(e, Failure) else traceback.format_exc(limit=4)
        _report(False, ctx.current_step if ctx else "啟動", message)
        return 1
    finally:
        if discord_fake is not None:
            discord_fake.stop()
        temp_db.drop(*([sqldb.engine] if runtime.is_initialized() else []))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
