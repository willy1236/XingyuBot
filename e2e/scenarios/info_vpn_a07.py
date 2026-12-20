"""A-07：從 Discord 斜線指令驗證 VPN 說明的可見範圍。"""

from __future__ import annotations

import logging
from contextlib import contextmanager

from e2e.context import Ctx
from e2e.fake_discord import Reply
from e2e.fakes import FRIEND, GUILD_ID, OTHER_GUILD_ID
from e2e.guild_features import set_features
from e2e.scenarios import scenario

KIND = "info_vpn_a07"
VPN_TITLE = "vpn | vpn列表"
VPN_CONTENT = "房間：A07-FICTITIOUS-ROOM\n密碼：A07-FICTITIOUS-PASS\n識別碼：9100000000000701"
PRIVATE_MARKERS = tuple(line.split("：", 1)[1] for line in VPN_CONTENT.splitlines())


class _LogCapture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(f"{self.format(record)}\n{vars(record)!r}")


def _expect_no_private_content(ctx: Ctx, output: str, surface: str) -> None:
    ctx.expect(any(marker in output for marker in PRIVATE_MARKERS), False, f"{surface}含有私人測資")


@contextmanager
def _configured_vpn(ctx: Ctx):
    root = logging.getLogger()
    records = _LogCapture()
    root.addHandler(records)
    first_error = len(ctx.discord.listener_errors)
    try:
        set_features(ctx.db, GUILD_ID, info_vpn=[])
        set_features(ctx.db, OTHER_GUILD_ID, info_vpn={"content": VPN_CONTENT})
        yield
    finally:
        root.removeHandler(records)
        try:
            _expect_no_private_content(ctx, repr(ctx.discord.listener_errors[first_error:]), "Discord 事件錯誤")
            for message in records.messages:
                _expect_no_private_content(ctx, message, "Bot log")
        finally:
            set_features(ctx.db, OTHER_GUILD_ID, info_vpn=[])


def _info(ctx: Ctx, guild_id: int | None, option: str) -> Reply:
    return ctx.discord.invoke_command(guild_id=guild_id, user_id=FRIEND, name="info", options={"選項": option})


@scenario(KIND)
def configured_guild_sees_title_and_configured_content(ctx: Ctx) -> None:
    ctx.step("有設定列的主伺服器執行 /info vpn")
    with _configured_vpn(ctx):
        reply = _info(ctx, OTHER_GUILD_ID, "vpn")
        ctx.expect(VPN_TITLE in reply.text, True, "回覆含有 VPN 標題")
        ctx.expect(VPN_CONTENT in reply.text, True, "回覆含有完整的 VPN 設定列內容")


def _expect_vpn_unavailable(ctx: Ctx, guild_id: int | None) -> None:
    with _configured_vpn(ctx):
        first_request = len(ctx.discord.requests)
        reply = _info(ctx, guild_id, "vpn")
        _expect_no_private_content(ctx, repr(reply), "Discord 回覆")
        for request in ctx.discord.requests[first_request:]:
            _expect_no_private_content(ctx, repr(request.body), "Discord REST 請求")
        ctx.expect("沒有這項說明" in reply.text, True, "回覆應顯示沒有這項說明")


@scenario(KIND)
def guild_without_row_cannot_see_vpn(ctx: Ctx) -> None:
    ctx.step("沒有設定列的另一個伺服器由同一成員執行 /info vpn")
    _expect_vpn_unavailable(ctx, GUILD_ID)


@scenario(KIND)
def direct_message_cannot_see_vpn(ctx: Ctx) -> None:
    ctx.step("同一成員用私訊執行 /info vpn")
    _expect_vpn_unavailable(ctx, None)


@scenario(KIND)
def installation_guide_is_available_in_all_three_contexts(ctx: Ctx) -> None:
    with _configured_vpn(ctx):
        for guild_id, scope in ((OTHER_GUILD_ID, "主伺服器"), (GUILD_ID, "無設定列伺服器"), (None, "私訊")):
            ctx.step(f"{scope}執行 /info vpn01")
            reply = _info(ctx, guild_id, "vpn01")
            _expect_no_private_content(ctx, repr(reply), "安裝教學回覆")
            ctx.expect("vpn01 | vpn安裝教學" in reply.text, True, "回覆含有安裝教學標題")
            ctx.expect("下載Radmin VPN" in reply.text, True, "回覆含有安裝步驟")
