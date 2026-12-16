"""/user_info 顯示析域帳號狀態：repository（真實 PostgreSQL，交易結束後 rollback）與指令 callback（假的 auth server）。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest

from starDiscord import checks
from starDiscord.cmds import system_user as user_cog
from starlib.database import DiscordIdentity, LinkedAccount, PlatformType
from starlib.identity import IdentityResolver, LinkedPassport
from starlib.identity import resolver as resolver_module
from starlib.utils import nowtz
from tests.helpers.identity import TTL, FakeDirectory, _account

CALLER = 900000000000000010
TARGET = 900000000000000011
OTHER = 900000000000000012


def _record(discord_id: int, user_id, *, formal: bool) -> DiscordIdentity:
    return DiscordIdentity(
        discord_id=discord_id,
        user_id=user_id,
        is_formal=formal,
        username=None,
        roles=[],
        suspended=False,
        checked_at=nowtz(),
    )


# ─── Repository ─────────────────────────────────────────────────────────────


class TestGetDiscordIdsByUser:
    def test_returns_all_sorted_and_excludes_other_users(self, repo):
        uid = uuid4()
        repo.merge(_record(OTHER, uid, formal=True))
        repo.merge(_record(CALLER, uid, formal=True))
        repo.merge(_record(TARGET, uuid4(), formal=True))

        assert repo.get_discord_ids_by_user(uid) == [CALLER, OTHER]


# ─── 指令 callback ──────────────────────────────────────────────────────────


class FakeCtx:
    def __init__(self, discord_id: int = CALLER):
        self.author = SimpleNamespace(id=discord_id, avatar=None)
        self.guild_id = 0
        self.responses: list[SimpleNamespace] = []
        self.deferred = False
        self.events: list[str] = []

    async def defer(self, **kwargs):
        self.deferred = True
        self.events.append("defer")

    async def respond(self, content=None, **kwargs):
        self.responses.append(SimpleNamespace(content=content, **kwargs))

    @property
    def embeds(self):
        return self.responses[-1].embeds

    @property
    def account_text(self) -> str:
        """第一個 embed（析域帳號區塊）的所有欄位文字。"""
        return "\n".join(f"{f.name}\n{f.value}" for f in self.embeds[0].fields)

    @property
    def all_text(self) -> str:
        return "\n".join(
            f"{e.title}\n{e.description}\n" + "\n".join(f"{f.name}\n{f.value}" for f in e.fields) for e in self.embeds
        )


def member(discord_id: int) -> SimpleNamespace:
    return SimpleNamespace(id=discord_id, avatar=None)


@pytest.fixture
def directory() -> FakeDirectory:
    return FakeDirectory()


@pytest.fixture
def env(monkeypatch, repo, directory):
    """指令與 with_identity 都走同一個解析器（假的 auth server＋真實 DB）。"""
    resolver = IdentityResolver(directory, repo, TTL)
    monkeypatch.setattr(checks, "resolve_identity", resolver.resolve)
    monkeypatch.setattr(user_cog, "resolve_identity", resolver.resolve)
    monkeypatch.setattr(user_cog, "sclient", SimpleNamespace(sqldb=repo))
    # 即時查外部帳號走真實的 fetch_linked_passports，只把解析器換成用假 auth server 的那個
    monkeypatch.setattr(resolver_module, "_get_default", lambda: resolver)
    return SimpleNamespace(repo=repo, directory=directory, resolver=resolver)


def run(ctx: FakeCtx, target=None):
    cog = user_cog.system_user(SimpleNamespace())
    asyncio.run(user_cog.system_user.user_info.callback(cog, ctx, target))
    return ctx


class TestUserInfoCommand:
    def test_temporary_user_shows_unregistered_without_any_id(self, env):
        ctx = run(FakeCtx())

        record = env.repo.get_discord_identity(CALLER)
        assert record is not None and not record.is_formal
        assert "析域帳號\n未註冊" in ctx.account_text
        assert str(record.user_id) not in ctx.all_text
        assert "Cloud ID" not in ctx.all_text

    def test_formal_user_shows_username(self, env):
        env.directory.accounts[CALLER] = _account(username="citizen-a")
        ctx = run(FakeCtx())

        assert "析域帳號\ncitizen-a" in ctx.account_text
        assert "未註冊" not in ctx.account_text

    def test_suspended_target_twitch_is_hidden(self, env):
        env.directory.accounts[TARGET] = _account(
            username="target", suspended=True, twitch_passports=(LinkedPassport("2", "targetTV"),)
        )

        first = run(FakeCtx(), member(TARGET)).account_text  # 解析時剛查到
        second = run(FakeCtx(), member(TARGET)).account_text  # TTL 內走即時查

        assert "析域帳號\ntarget" in first
        assert "targetTV" not in first and "targetTV" not in second

    def test_leftover_linked_account_rows_are_hidden(self, env):
        account = _account(minecraft_passports=(LinkedPassport("mc-new", "NewSteve"),))
        env.directory.accounts[CALLER] = account
        # 上線前留下的舊資料，直接寫表模擬
        env.repo.session.add(
            LinkedAccount(
                user_id=account.account_id,
                platform=PlatformType.Twitch,
                external_id="tw-old",
                display_name="oldstreamer",
            )
        )
        env.repo.session.add(
            LinkedAccount(
                user_id=account.account_id,
                platform=PlatformType.Google,
                external_id="g-old",
                display_name="a@gmail.com",
            )
        )
        env.repo.session.add(
            LinkedAccount(
                user_id=account.account_id,
                platform=PlatformType.Minecraft,
                external_id="mc-old",
                display_name="OldSteve",
            )
        )
        env.repo.commit()

        text = run(FakeCtx()).account_text

        assert "Twitch" not in text and "oldstreamer" not in text
        assert "Google" not in text and "a@gmail.com" not in text
        assert "OldSteve" not in text
        assert "Minecraft：NewSteve" in text

    def test_query_other_shows_their_data_not_callers(self, env):
        env.directory.accounts[CALLER] = _account(
            username="caller", minecraft_passports=(LinkedPassport("mc-caller", "CallerMC"),)
        )
        env.directory.accounts[TARGET] = _account(
            username="target", minecraft_passports=(LinkedPassport("mc-target", "TargetMC"),)
        )

        text = run(FakeCtx(), member(TARGET)).account_text

        assert "target" in text and "TargetMC" in text
        assert "caller" not in text and "CallerMC" not in text

    def test_query_never_seen_user_shows_unregistered_and_creates_no_record(self, env):
        ctx = run(FakeCtx(), member(TARGET))

        assert "析域帳號\n未註冊" in ctx.account_text
        assert env.repo.get_discord_identity(TARGET) is None
        assert env.repo.get_discord_identity(CALLER) is not None  # 呼叫者自己照 with_identity 拿到 ID

    def test_suspended_caller_is_blocked(self, env):
        env.directory.accounts[CALLER] = _account(suspended=True)
        ctx = run(FakeCtx())

        assert ctx.responses[-1].content == checks.SUSPENDED_MESSAGE
        assert not hasattr(ctx.responses[-1], "embeds")
