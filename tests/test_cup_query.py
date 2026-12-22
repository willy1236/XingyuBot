"""杯賽查詢指令驗收：用假網站與假互動觀察公開與私人回覆。"""

from __future__ import annotations

import asyncio
import importlib
from copy import deepcopy
from types import SimpleNamespace
from uuid import UUID

import pytest

from starlib.cup_site import CupSiteUnavailable
from starlib.identity.client import Account, DirectoryUnavailable

ME = 9100000000000001
ME_ACCOUNT = UUID("00000000-0000-4000-8000-0000000000a1")
OTHER_ACCOUNT = UUID("00000000-0000-4000-8000-0000000000a2")
STRANGER = UUID("00000000-0000-4000-8000-0000000000a3")
SITE = "https://cup.example.test"
AUTH = "https://auth.example.test"


def _member(account_id, name, captain=False, game="PlayerOne"):
    return {"accountId": str(account_id), "displayName": name, "isCaptain": captain, "gameAccount": game}


def _match(match_id, event_id, status, starts, a=1, b=0):
    return {
        "id": match_id,
        "eventId": event_id,
        "eventName": "賓果" if event_id == 1 else "競速",
        "teamAId": 1,
        "teamA": "森林隊",
        "teamBId": 2,
        "teamB": "海岸隊",
        "startsAt": starts,
        "status": status,
        "scoreA": None if status == "scheduled" else a,
        "scoreB": None if status == "scheduled" else b,
    }


def make_feed():
    return {
        "season": {"id": 1, "name": "Fixture Cup", "seasonLabel": "第 1 屆"},
        "events": [
            {"id": 1, "name": "賓果", "mode": "team", "assigned": False, "discordRoleId": None},
            {"id": 2, "name": "競速", "mode": "team", "assigned": False, "discordRoleId": None},
        ],
        "teams": [
            {
                "id": 11,
                "eventId": 1,
                "name": "森林隊",
                "sizeLabel": "2 人",
                "url": f"{SITE}/teams/11",
                "members": [_member(ME_ACCOUNT, "小樹", True), _member(OTHER_ACCOUNT, "小葉", game=None)],
            },
            {
                "id": 12,
                "eventId": 2,
                "name": "海岸隊",
                "sizeLabel": "1 人",
                "url": f"{SITE}/teams/12",
                "members": [_member(ME_ACCOUNT, "小樹", True)],
            },
        ],
        "individuals": [],
        "matches": [],
        "standings": [],
        "desiredRoles": {},
        "revocationsAllowed": True,
        "siteUrl": SITE,
    }


class FakeSite:
    def __init__(self):
        self.feed = make_feed()
        self.online = True

    async def fetch_feed(self):
        if not self.online:
            raise CupSiteUnavailable("fixture offline")
        return deepcopy(self.feed)


class FakeDirectory:
    def __init__(self):
        self.account: Account | None = Account(ME_ACCOUNT, "fixture-player", (), False)
        self.online = True
        self.calls = 0

    async def find_by_discord(self, discord_id):
        self.calls += 1
        assert discord_id == ME
        if not self.online:
            raise DirectoryUnavailable("fixture offline")
        return self.account


class FakeCtx:
    def __init__(self):
        self.author = SimpleNamespace(id=ME)
        self.log: list[tuple] = []
        self.interaction = SimpleNamespace(edit_original_response=self._edit, delete_original_response=self._delete)
        self.followup = SimpleNamespace(send=self._followup)

    async def defer(self):
        self.log.append(("defer",))

    async def respond(self, content, ephemeral=False):
        self.log.append(("respond", content, ephemeral))

    async def _edit(self, content=None, embeds=()):
        self.log.append(("edit", content, list(embeds)))

    async def _delete(self):
        self.log.append(("delete",))

    async def _followup(self, content, ephemeral=False):
        self.log.append(("followup", content, ephemeral))

    @property
    def public(self):
        return [entry for entry in self.log if entry[0] == "edit"]

    @property
    def private(self):
        return [entry[1] for entry in self.log if entry[0] in ("followup", "respond") and entry[2]]


class World:
    def __init__(self, configured=True):
        from starDiscord.cmds.cup_query import CupQuery

        self.site = FakeSite()
        self.directory = FakeDirectory()
        self.cog = CupQuery(
            SimpleNamespace(get_cog=lambda name: None), self.site if configured else None, self.directory, AUTH
        )

    async def run(self, name, **options):
        command = next(c for c in self.cog.cup_cmd.subcommands if c.name == name)
        ctx = FakeCtx()
        await command.callback(self.cog, ctx, **options)
        return ctx


def text_of(embed):
    parts = [
        embed.title or "",
        embed.description or "",
        (embed.footer.text if embed.footer else "") or "",
        embed.url or "",
    ]
    parts += [f"{f.name}\n{f.value}" for f in embed.fields]
    return "\n".join(parts)


def test_commands_are_registered_only_for_the_cup_guild(monkeypatch):
    from starlib.settings import get_settings

    monkeypatch.setenv("CUP_GUILD_ID", "9100000000000999")
    get_settings.cache_clear()
    try:
        module = importlib.reload(importlib.import_module("starDiscord.cmds.cup_query"))
        assert module.CupQuery.cup_cmd.guild_ids == [9100000000000999]
        assert {c.name for c in module.CupQuery.cup_cmd.subcommands} == {"隊伍", "賽程", "戰績", "我的隊伍"}
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
        importlib.reload(importlib.import_module("starDiscord.cmds.cup_query"))


def test_team_reply_is_public_and_has_no_discord_or_account_ids():
    world = World()
    ctx = asyncio.run(world.run("隊伍", event="1", team="11"))
    assert ctx.log[0] == ("defer",)
    ((_, text, embeds),) = ctx.public
    assert text is None
    body = text_of(embeds[0])
    assert "賓果｜森林隊" in body and "2 人" in body and "小樹（隊長）　PlayerOne" in body and "小葉" in body
    assert f"{SITE}/teams/11" in body
    assert str(ME_ACCOUNT) not in body and str(OTHER_ACCOUNT) not in body
    assert ctx.private == []


def test_team_must_belong_to_selected_event():
    ctx = asyncio.run(World().run("隊伍", event="2", team="11"))
    assert ctx.public[0][1] == "找不到這個隊伍"


def test_schedule_shows_open_matches_and_five_latest_finished_scores():
    world = World()
    finished = [_match(100 + n, 1, "finished", f"2027-01-0{n}T10:00:00+08:00", n, 0) for n in range(1, 8)]
    world.site.feed["matches"] = [
        *finished,
        _match(1, 1, "live", "2027-01-09T10:00:00+08:00", 2, 1),
        _match(2, 2, "scheduled", "2027-01-10T10:00:00+08:00"),
    ]
    ctx = asyncio.run(world.run("賽程"))
    body = text_of(ctx.public[0][2][0])
    assert "進行中" in body and "2 : 1" in body and "未開始" in body and "競速" in body
    assert body.count("已結束") == 5
    assert "7 : 0" in body and "3 : 0" in body and "2 : 0" not in body
    assert f"{SITE}/#schedule" in body

    only_race = text_of(asyncio.run(world.run("賽程", event="2")).public[0][2][0])
    assert "競速" in only_race and "賓果" not in only_race


def test_schedule_and_standings_are_tbd_when_nothing_to_show():
    world = World()
    assert asyncio.run(world.run("賽程")).public[0][1] == "賽程待定"
    assert asyncio.run(world.run("賽程", event="1")).public[0][1] == "賽程待定"
    assert asyncio.run(world.run("戰績")).public[0][1] == "賽程待定"
    world.site.feed["standings"] = [
        {
            "eventId": 1,
            "eventName": "賓果",
            "rows": [
                {"rank": 1, "teamId": 11, "teamName": "森林隊", "wins": 2, "draws": 1, "losses": 0, "points": 7},
                {"rank": 2, "teamId": 12, "teamName": "海岸隊", "wins": 0, "draws": 1, "losses": 2, "points": 1},
            ],
        },
        {"eventId": 2, "eventName": "競速", "rows": []},
    ]
    body = text_of(asyncio.run(world.run("戰績")).public[0][2][0])
    assert (
        body.index("1. 森林隊") < body.index("2. 海岸隊") and "2 勝 1 和 0 敗" in body and f"{SITE}/#standings" in body
    )
    assert asyncio.run(world.run("戰績", event="2")).public[0][1] == "賽程待定"


def test_no_season_replies_publicly_for_every_command():
    world = World()
    world.site.feed["season"] = None
    for name, options in [("隊伍", {"event": "1", "team": "11"}), ("賽程", {}), ("戰績", {}), ("我的隊伍", {})]:
        ctx = asyncio.run(world.run(name, **options))
        assert ctx.public[0][1] == "目前沒有進行中的屆別"
    assert world.directory.calls == 0


def test_site_down_is_visible_only_to_the_caller():
    world = World()
    world.site.online = False
    for name, options in [("隊伍", {"event": "1", "team": "11"}), ("賽程", {}), ("戰績", {}), ("我的隊伍", {})]:
        ctx = asyncio.run(world.run(name, **options))
        assert ctx.log == [("defer",), ("delete",), ("followup", "網站暫時連不上，請稍後再試", True)]


def test_missing_site_settings_keep_commands_but_answer_privately():
    ctx = asyncio.run(World(configured=False).run("賽程"))
    assert ctx.log == [("respond", "此功能未設定", True)]


def test_my_teams_lists_every_team_of_the_caller_publicly():
    ctx = asyncio.run(World().run("我的隊伍"))
    titles = [e.title for e in ctx.public[0][2]]
    assert titles == ["賓果｜森林隊", "競速｜海岸隊"]
    assert ctx.private == []


@pytest.mark.parametrize(
    ("account", "online", "expected"),
    [
        (None, True, f"{AUTH}/account"),
        (Account(ME_ACCOUNT, "fixture-player", (), True), True, "帳號無法使用"),
        (Account(STRANGER, "fixture-other", (), False), True, f"{SITE}"),
        (None, False, "暫時無法查詢"),
    ],
)
def test_my_teams_problems_are_visible_only_to_the_caller(account, online, expected):
    world = World()
    world.directory.account = account
    world.directory.online = online
    ctx = asyncio.run(world.run("我的隊伍"))
    assert ctx.public == []
    assert ctx.log[:2] == [("defer",), ("delete",)]
    assert expected in ctx.private[0]


def test_autocomplete_comes_from_last_feed_and_filters_by_event_and_text():
    from starDiscord.cmds.cup_query import _event_choices, _team_choices

    world = World()
    world.cog.last_feed = world.site.feed
    bot = SimpleNamespace(get_cog=lambda name: world.cog)

    async def scenario():
        events = await _event_choices(SimpleNamespace(bot=bot, value="賓", options={}))
        assert [(c.name, c.value) for c in events] == [("賓果", "1")]
        teams = await _team_choices(SimpleNamespace(bot=bot, value="", options={"項目": "1"}))
        assert [(c.name, c.value) for c in teams] == [("森林隊", "11")]
        assert await _team_choices(SimpleNamespace(bot=bot, value="", options={})) == []

    asyncio.run(scenario())


def test_solo_signup_is_not_repeated_as_a_team_card():
    world = World()
    world.site.feed["events"][1]["mode"] = "solo"

    ((_, _, embeds),) = asyncio.run(world.run("我的隊伍")).public

    assert [embed.title for embed in embeds] == ["我的報名", "賓果｜森林隊"]
