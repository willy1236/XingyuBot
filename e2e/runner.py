"""E2E 的流程：暫時資料庫 → 假依賴與 Web API → 前端 → 情境 → 清理。

`run()` 先啟動 coverage，再以暫時資料庫初始化 runtime。
結束代碼：0 全部通過，1 有情境失敗，2 環境或服務啟動失敗。
"""

from __future__ import annotations

import json
import os
import sys
import time
import traceback
from dataclasses import dataclass

from e2e.args import TIMEOUT_ACTION, TIMEOUT_PAGE, Args, StartupError
from e2e.context import SESSION_COOKIE, Ctx, Failure
from e2e.fakes import OWNER_IDS
from e2e.redis_env import isolated_redis_url, prepare_redis

#: 要收覆蓋的伺服器端目錄
COVERED_DIRS = ("starServer", "starlib", "starDiscord")


@dataclass
class Result:
    name: str
    ok: bool
    seconds: float
    step: str = ""
    message: str = ""
    skipped: bool = False


def _prepare_env(args: Args) -> None:
    """後台設定走環境變數：CORS 的 origin 在 `dashboard.install` 時就固定，必須在 import 之前設好。"""
    os.environ.update(
        DASHBOARD_FRONTEND_URL=args.frontend_url,
        DASHBOARD_ALLOWED_ORIGINS=json.dumps([args.frontend_url]),
        DASHBOARD_OIDC_CLIENT_ID="e2e-client",
        DASHBOARD_OIDC_CLIENT_SECRET="e2e-secret",
        DASHBOARD_OIDC_REDIRECT_URI=f"{args.api_url}/oauth/domalyze",
        HAPPYCAMP_GUILD="[9100000000001001]",
        # 固定為空：E2E 的 bot 代號是 4，DEBUG_GUILDS 有值時全域指令會改註冊到 debug 伺服器，結果隨本機設定改變
        DEBUG_GUILDS="[]",
        OWNER_IDS=json.dumps(list(OWNER_IDS)),
        MPLBACKEND="Agg",
    )


def _prepare_db(repo) -> None:
    from sqlalchemy import delete, select

    from starlib.database import AccessToken, APIType, Credential
    from tests.helpers import seed

    seed.prepare(repo)
    absent = select(Credential.id).where(Credential.source.in_((APIType.CWA, APIType.Line)))
    repo.session.execute(delete(AccessToken).where(AccessToken.credential_id.in_(absent)))
    repo.session.commit()
    repo.release_session()


def _start_coverage(args: Args):
    import coverage

    from e2e.services import ROOT

    args.cov_out.parent.mkdir(parents=True, exist_ok=True)
    cov = coverage.Coverage(data_file=str(args.cov_out), include=[f"{ROOT}/{d}/*" for d in COVERED_DIRS])
    cov.erase()
    cov.start()
    return cov


def _format(result: Result) -> str:
    if result.skipped:
        return f"  略過  {result.name}：{result.message}"
    if result.ok:
        return f"  通過  {result.name}  ({result.seconds:.1f}s)"
    return f"  失敗  {result.name}  ({result.seconds:.1f}s)\n        步驟：{result.step}\n        {result.message}"


def _run_isolated(scenario) -> Result:
    """`@scenario(kind, env={...})` 的情境：設定在 import 時讀取，所以另開子 process，帶著自己的環境變數跑完。"""
    import subprocess

    from e2e.isolated import RESULT_PREFIX
    from e2e.services import ROOT

    started = time.monotonic()
    env = {**os.environ, **scenario.env, "PYTHONUTF8": "1"}
    if env.get("REDIS_URL"):
        env["REDIS_URL"] = isolated_redis_url(env["REDIS_URL"])
    try:
        done = subprocess.run(
            [sys.executable, "-m", "e2e.isolated", scenario.name],
            cwd=ROOT,
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=240,
        )
    except subprocess.TimeoutExpired:
        return Result(scenario.name, False, time.monotonic() - started, "子 process", "子 process 超過 240 秒沒有結束")
    seconds = time.monotonic() - started
    for line in done.stdout.splitlines():
        if line.startswith(RESULT_PREFIX):
            data = json.loads(line[len(RESULT_PREFIX) :])
            return Result(scenario.name, data["ok"], seconds, data["step"], data["message"])
    tail = "\n".join((done.stdout + done.stderr).splitlines()[-15:])
    return Result(
        scenario.name, False, seconds, "子 process", f"子 process 結束（exit {done.returncode}）沒有回報結果：\n{tail}"
    )


def _run_scenario(scenario, ctx: Ctx) -> Result:
    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import TimeoutError as PlaywrightTimeout
    except ImportError:  # --no-browser 不需要 playwright
        PlaywrightError = PlaywrightTimeout = ()

    started = time.monotonic()
    try:
        scenario.run(ctx)
        return Result(scenario.name, True, time.monotonic() - started)
    except Failure as e:
        message = str(e)
    except (KeyError, IndexError, TypeError) as e:
        message = f"回應內容與預期的結構不符（{type(e).__name__}: {e}），最後一次請求：{ctx.last_request or '無'}"
    except AssertionError as e:
        # playwright 的 expect 以 AssertionError 回報，訊息含定位器與預期；只留前幾行，不印整頁 snapshot
        message = "畫面上的元素與預期不符：" + " / ".join(line.strip() for line in str(e).strip().splitlines()[:3])
    except PlaywrightTimeout as e:
        message = f"畫面上找不到或等不到預期的元素：{str(e).strip().splitlines()[0]}"
    except PlaywrightError as e:
        message = f"瀏覽器錯誤：{str(e).strip().splitlines()[0]}"
    except Exception:  # noqa: BLE001 情境裡的任何錯誤都要報成這個情境失敗，而不是中斷整個 E2E
        message = traceback.format_exc(limit=4)
    finally:
        ctx.close()
    return Result(scenario.name, False, time.monotonic() - started, ctx.current_step, message)


def run(args: Args) -> int:
    try:
        from e2e.services import preflight

        checked = preflight(args)
        redis = prepare_redis()
    except StartupError as e:
        print(f"\nE2E 無法啟動：{e}", file=sys.stderr)
        return 2

    _prepare_env(args)
    from starlib import runtime
    from tests.helpers import temp_db

    cov = _start_coverage(args)
    services = []
    patches = None
    bot = None
    discord_fake = None
    sqldb = None
    exit_code = 2
    try:
        from starlib import sclient, sqldb  # noqa: F811

        rt = temp_db.init_runtime(_prepare_db)
        temp_db.assert_test_database(sqldb.engine.url.database)

        from e2e import data, fake_discord, fakes
        from e2e.services import ApiServer, Frontend
        from starServer import bot_website
        from tests.helpers.dashboard_setup import Patches, install_fakes

        patches = Patches()
        from starlib.database import APIType

        credential = sqldb.get_oauth_client(APIType.Discord, 4)
        fake_oauth = install_fakes(
            patches.setattr,
            frontend_url=args.frontend_url,
            allowed_origins=[args.frontend_url],
            credential_id=credential.credential_id,
        )
        discord_fake = fake_discord.FakeDiscord(fakes.default_guilds())
        bot = discord_fake.start(rt, on_created=lambda b: patches.setattr(sclient, "bot", b))
        session_id = data.seed(sqldb)

        print(f"E2E：暫時資料庫 {sqldb.engine.url.database}")
        api = ApiServer(bot_website.app, args.api_port, checked.cert, checked.key)
        services.append(api)
        api.start()
        if args.browser:
            frontend = Frontend(args.api_url, args.frontend_port, checked.frontend)
            services.append(frontend)
            print(f"E2E：Web API {args.api_url} 已啟動，啟動 domalyze_frontend（首次編譯較慢）…")
            t0 = time.monotonic()
            frontend.start()
            print(f"E2E：dashboard {args.frontend_url} 已就緒（{time.monotonic() - t0:.0f}s）")
        else:
            print(f"E2E：Web API {args.api_url} 已啟動（--no-browser：不啟動 frontend 與 chromium）")

        from e2e.scenarios import load_all

        selected = [
            s
            for s in load_all()
            if (args.browser or s.kind != "dashboard") and (not args.only or any(o in s.name for o in args.only))
        ]
        if args.browser:
            _prewarm(args)
        results = _run_scenarios(args, session_id, rt.db, selected, bot, fake_oauth.moderators, discord_fake, redis)
        passed = sum(r.ok for r in results)
        skipped = sum(r.skipped for r in results)
        summary = f"，{skipped} 個略過" if skipped else ""
        print(f"\n總結：{passed}/{len(results) - skipped} 個情境通過{summary}")
        exit_code = 0 if results and passed + skipped == len(results) else 1
    except StartupError as e:
        print(f"\nE2E 無法啟動：{e}", file=sys.stderr)
    except Exception:  # noqa: BLE001
        print("\nE2E 發生未預期的錯誤：", file=sys.stderr)
        traceback.print_exc()
    finally:
        for service in reversed(services):
            service.stop()
        if discord_fake is not None:
            discord_fake.stop()
        if patches is not None:
            patches.undo()
        if redis is not None:
            redis.close()
        cov.stop()
        cov.save()
        temp_db.drop(*([sqldb.engine] if runtime.is_initialized() else []))
        print(f"E2E：覆蓋資料 {args.cov_out}")
    return exit_code


def _prewarm(args: Args) -> None:
    """next dev 第一次請求某個路由才編譯它：先逐一請求，瀏覽器情境就不必等編譯。"""
    import httpx

    from e2e.scenarios.dashboard import PREWARM

    t0 = time.monotonic()
    for path in PREWARM:
        try:
            httpx.get(args.frontend_url + path, verify=False, timeout=TIMEOUT_PAGE)
        except httpx.HTTPError as e:
            raise StartupError(
                "frontend", f"預熱 {path} 失敗：{e!r}。next dev 編譯該頁時出錯，請看 frontend 輸出。"
            ) from e
    print(f"E2E：dashboard 路由預熱完成（{time.monotonic() - t0:.0f}s）")


def _run_scenarios(args: Args, session_id: str, db, selected, bot, moderators, discord_fake, redis) -> list[Result]:
    import contextlib

    import httpx

    results: list[Result] = []
    headers = {"Origin": args.frontend_url}
    with contextlib.ExitStack() as stack:
        http = stack.enter_context(
            httpx.Client(
                base_url=args.api_url,
                verify=False,
                headers=headers,
                cookies={SESSION_COOKIE: session_id},
                timeout=30,
            )
        )
        browser = None
        twitch = None
        if args.browser:
            from playwright.sync_api import sync_playwright

            pw = stack.enter_context(sync_playwright())
            browser = pw.chromium.launch(headless=not args.headed)
            stack.callback(browser.close)
        eventsub = redis is not None and any(s.requires_redis for s in selected)
        for scenario in selected:
            if scenario.requires_redis and redis is None:
                result = Result(scenario.name, False, 0, message="未設定 E2E_REDIS_URL", skipped=True)
                results.append(result)
                print(_format(result), flush=True)
                continue
            if scenario.env:
                result = _run_isolated(scenario)
                results.append(result)
                print(_format(result), flush=True)
                continue
            if scenario.kind == "twitch" and twitch is None:
                from e2e.scenarios.twitch_chat import start_chat

                twitch = stack.enter_context(start_chat(db, eventsub=eventsub))
            browser_context = None
            if scenario.kind == "dashboard":
                browser_context = browser.new_context(ignore_https_errors=True)
                browser_context.set_default_timeout(TIMEOUT_ACTION * 1000)
                browser_context.set_default_navigation_timeout(TIMEOUT_PAGE * 1000)
                browser_context.add_cookies(
                    [
                        {
                            "name": SESSION_COOKIE,
                            "value": session_id,
                            "domain": "localhost",
                            "path": "/",
                            "secure": True,
                            "httpOnly": True,
                            "sameSite": "Lax",
                        }
                    ]
                )
            ctx = Ctx(
                args,
                session_id,
                http,
                db,
                bot,
                moderators,
                browser_context,
                discord=discord_fake,
                twitch=twitch,
                redis=redis,
            )
            result = _run_scenario(scenario, ctx)
            if browser_context is not None:
                browser_context.close()
            results.append(result)
            print(_format(result), flush=True)
    return results
