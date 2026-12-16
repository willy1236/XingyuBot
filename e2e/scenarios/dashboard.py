"""dashboard 情境：Playwright 操作 domalyze_frontend，先在瀏覽器設好 session cookie，用畫面上的文字與 role 定位元素。"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager

from playwright.sync_api import expect
from sqlmodel import col, update

from e2e.context import Ctx, Failure
from e2e.fakes import GUILD_ID, GUILD_NAME
from e2e.scenarios import scenario
from starlib import sqldb
from starlib.database import APIType, Credential

#: 情境會走到的路由，啟動後先請求一次讓 next dev 編譯
PREWARM = [
    "/dashboard",
    "/dashboard-login",
    "/dashboard/guilds",
    f"/dashboard/guilds/{GUILD_ID}",
    f"/dashboard/guilds/{GUILD_ID}/polls/new",
    f"/dashboard/guilds/{GUILD_ID}/polls/1",
]


#: 前後端沒有約定未設定時的文案，只要求講出「這個功能沒開」；「請稍後再試」這類通用錯誤不算。
#: 不收「沒有設定」：清單的空白狀態也用這四個字
NOT_CONFIGURED = re.compile("(未|尚未)(設定|啟用|開放|提供)")


@contextmanager
def without_credential(api_type: APIType, seq: int) -> Iterator[None]:
    """區塊內暫時資料庫查不到這組憑證，結束時還原，其他情境看到的仍是完整資料。"""

    def move(old: int, new: int) -> None:
        statement = (
            update(Credential)
            .where(col(Credential.source) == api_type, col(Credential.source_seq) == old)
            .values(source_seq=new)
        )
        moved = sqldb.session.exec(statement).rowcount
        sqldb.commit()
        if moved != 1:
            raise Failure(f"暫時資料庫沒有 {api_type.name} seq {seq} 的憑證，情境的前提不成立")

    move(seq, -seq)
    try:
        yield
    finally:
        move(-seq, seq)


@scenario("dashboard")
def guild_list(ctx: Ctx) -> None:
    ctx.step("開啟伺服器清單")
    ctx.goto("/dashboard/guilds")
    ctx.step("清單顯示伺服器名稱")
    expect(ctx.page.get_by_role("link", name=GUILD_NAME)).to_be_visible()


@scenario("dashboard")
def notify_save(ctx: Ctx) -> None:
    ctx.step("進入伺服器的通知頁")
    ctx.goto("/dashboard/guilds")
    ctx.page.get_by_role("link", name=GUILD_NAME).click()
    ctx.step("新增成員離開日誌通知")
    ctx.page.get_by_label("新增頻道通知").select_option(label="成員離開日誌")
    ctx.page.get_by_label("頻道（必填）").select_option(label="# 一般")
    ctx.step("儲存通知設定")
    ctx.page.get_by_role("button", name="儲存", exact=True).click()
    ctx.step("清單顯示剛儲存的通知")
    expect(ctx.page.get_by_role("heading", name="頻道通知")).to_be_visible()
    expect(ctx.page.get_by_role("heading", name="成員離開日誌", level=3)).to_be_visible()
    expect(ctx.page.get_by_text("編輯：成員離開日誌")).to_be_hidden()


@scenario("dashboard")
def poll_create(ctx: Ctx) -> None:
    ctx.step("開啟發起投票表單")
    ctx.goto(f"/dashboard/guilds/{GUILD_ID}/polls/new")
    ctx.step("填寫頻道、標題與選項")
    ctx.page.get_by_label("頻道", exact=True).select_option(label="# 一般")
    ctx.page.get_by_label("標題").fill("畫面午餐")
    ctx.page.get_by_label("選項 1", exact=True).fill("拉麵")
    ctx.page.get_by_label("選項 2", exact=True).fill("咖哩")
    ctx.step("送出投票")
    ctx.page.get_by_role("button", name="發起", exact=True).click()
    ctx.step("導向投票詳細頁並顯示標題")
    ctx.page.wait_for_url(f"**/dashboard/guilds/{GUILD_ID}/polls/*")
    expect(ctx.page.get_by_text("畫面午餐").first).to_be_visible()


@scenario("dashboard")
def personal_voice(ctx: Ctx) -> None:
    ctx.step("開啟個人區")
    ctx.goto("/dashboard")
    ctx.step("顯示語音時數與名次")
    expect(ctx.page.get_by_text("2 小時 5 分・第 2／3 名")).to_be_visible()


#: 後端已導回帶 notice=feature_not_configured 的頁面、或回 503 同代碼，前端還沒有對應文案
AWAITING_FRONTEND = "等 domalyze_frontend 處理 feature_not_configured"


@scenario("dashboard", known_failure=AWAITING_FRONTEND)
def twitch_login_not_configured(ctx: Ctx) -> None:
    with without_credential(APIType.Twitch, 3):
        ctx.step("在登入頁按「以 Twitch 登入」")
        ctx.goto("/dashboard-login")
        ctx.page.get_by_role("link", name="以 Twitch 登入").click()
        ctx.step("畫面說明 Twitch 登入未設定")
        expect(ctx.page.locator("body")).to_contain_text(NOT_CONFIGURED)


@scenario("dashboard", known_failure=AWAITING_FRONTEND)
def twitter_lookup_not_configured(ctx: Ctx) -> None:
    with without_credential(APIType.Rettiwt, 1):
        ctx.step("在伺服器的通知頁新增社群推播")
        ctx.goto(f"/dashboard/guilds/{GUILD_ID}")
        ctx.page.get_by_role("button", name="＋ 新增推播").click()
        ctx.step("查詢 Twitter 帳號")
        ctx.page.get_by_label("平台").select_option(label="Twitter")
        ctx.page.get_by_label("帳號名稱或網址").fill("someone")
        ctx.page.get_by_role("button", name="查詢", exact=True).click()
        ctx.step("表單說明 Twitter 通知未設定")
        form = ctx.page.locator("form").filter(has=ctx.page.get_by_role("heading", name="新增社群推播"))
        expect(form).to_contain_text(NOT_CONFIGURED)
