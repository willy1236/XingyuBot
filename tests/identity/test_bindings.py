"""VPN、NetBird、雲端資料夾綁定：repository（真實 PostgreSQL，交易結束後 rollback）與改用 with_identity 的指令 callback。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session

from starDiscord import checks
from starDiscord.cmds import command as command_cog
from starDiscord.cmds import system_game as game_cog
from starlib import drive_share, netbird_setup, sqldb
from starlib.database import LinkedAccount, PlatformType
from starlib.database.postgresql.client import SQLRepository
from starlib.identity import IdentityUnavailable

# ─── Repository ─────────────────────────────────────────────────────────────


@pytest.fixture
def repo():
    """綁在外層交易上的 repository，repository 內的 commit 只會提交 savepoint，測試結束整個 rollback。"""
    connection = sqldb.engine.connect()
    transaction = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint")
    repository = SQLRepository(sqldb.engine, session)
    try:
        yield repository
    finally:
        session.close()
        transaction.rollback()
        connection.close()


@pytest.fixture
def user_id() -> UUID:
    return uuid4()


class TestLinkedAccountTable:
    def test_unique_user_platform_blocks_duplicates(self, repo, user_id):
        repo.session.add(LinkedAccount(user_id=user_id, platform=PlatformType.Minecraft, external_id="a"))
        repo.session.flush()
        repo.session.add(LinkedAccount(user_id=user_id, platform=PlatformType.Minecraft, external_id="b"))
        with pytest.raises(IntegrityError):
            repo.session.flush()


# ─── 指令 callback ──────────────────────────────────────────────────────────

GAME = game_cog.system_game


class FakeCtx:
    def __init__(self, discord_id: int = 900000000000000002):
        self.author = SimpleNamespace(id=discord_id, mention=f"<@{discord_id}>")
        self.responses: list[SimpleNamespace] = []

    async def defer(self, **kwargs):
        pass

    async def respond(self, content=None, **kwargs):
        self.responses.append(SimpleNamespace(content=content, **kwargs))
        return SimpleNamespace(content=content)

    @property
    def text(self) -> str:
        return "\n".join(str(r.content) for r in self.responses)


async def _report(*args, **kwargs):
    pass


def make_cog(cls):
    return cls(SimpleNamespace(report=_report))


def call(command, cog, ctx, *args, **kwargs):
    return asyncio.run(command.callback(cog, ctx, *args, **kwargs))


@pytest.fixture
def cog_repo(monkeypatch, repo):
    """指令內的 sclient.sqldb 換成綁外層交易的 repository。"""
    fake = SimpleNamespace(sqldb=repo)
    monkeypatch.setattr(game_cog, "sclient", fake)
    monkeypatch.setattr(command_cog, "sclient", fake)
    monkeypatch.setattr(netbird_setup, "sqldb", repo)
    monkeypatch.setattr(drive_share, "sqldb", repo)
    return repo


class TestIdentityUnavailable:
    def test_identity_unavailable_stops_before_command(self, monkeypatch, cog_repo):
        async def down(discord_id, *, create=True):
            raise IdentityUnavailable()

        monkeypatch.setattr(checks, "resolve_identity", down)
        ctx = FakeCtx()
        call(GAME.netbird, make_cog(GAME), ctx)
        assert "暫時無法連線" in ctx.text


@pytest.mark.parametrize("command", [GAME.netbird_setup])
def test_commands_use_with_identity(command):
    """靜態斷言：decorator 已換成 with_identity，不再走 ensure_registered。"""
    wrapper_code = command.callback.__code__
    assert wrapper_code.co_filename.endswith("checks.py")
    assert "resolve_identity" in wrapper_code.co_names
    assert "RegisterView" not in wrapper_code.co_names
