"""個人賽與找隊友報名查詢驗收，使用假的 Discord interaction、網站與析域服務。"""

from __future__ import annotations

import asyncio
import json
import re
from uuid import UUID

import pytest

from starlib.cup_site import CupSiteUnavailable, HttpCupSite
from starlib.identity.client import Account
from tests.test_cup_query import ME, ME_ACCOUNT, OTHER_ACCOUNT, SITE, STRANGER, World, text_of

ROLE = "9100000000000751"


def _entrant(number, account, name, game):
    return {
        "id": 1000 + number,
        "eventId": 3,
        "name": name,
        "sizeLabel": "",
        "url": f"{SITE}/teams/{1000 + number}",
        "members": [
            {
                "accountId": str(account),
                "displayName": name,
                "isCaptain": False,
                "gameAccount": game,
            }
        ],
    }


def _individual(event, account, name, game):
    return {"eventId": event, "accountId": str(account), "displayName": name, "gameAccount": game}


def _world():
    world = World()
    feed = world.site.feed
    for event in feed["events"]:
        event.update(mode="team", assigned=False)
    feed["events"].extend(
        [
            {"id": 3, "name": "單人賓果", "mode": "solo", "assigned": False, "discordRoleId": ROLE},
            {"id": 4, "name": "雙人接力", "mode": "team", "assigned": False, "discordRoleId": None},
            {"id": 5, "name": "小隊挑戰", "mode": "team", "assigned": True, "discordRoleId": None},
        ]
    )
    feed["teams"].extend(
        [
            _entrant(1, ME_ACCOUNT, "小樹", "TreeCraft"),
            _entrant(2, OTHER_ACCOUNT, "小雲", "CloudCraft"),
        ]
    )
    feed["individuals"] = [
        _individual(1, OTHER_ACCOUNT, "等候中的小海", None),
        _individual(4, ME_ACCOUNT, "小樹", "TreeRelay"),
        _individual(5, ME_ACCOUNT, "小樹", "TreeGroup"),
    ]
    feed["desiredRoles"][ROLE] = [str(ME)]
    return world


def _public_reply(ctx):
    assert ctx.private == []
    ((_, content, embeds),) = ctx.public
    return "\n".join([content or "", *map(text_of, embeds)]), embeds


@pytest.mark.parametrize("options", [{}, {"team": "11"}])
def test_solo_roster_is_public_without_a_team_selection(options):
    ctx = asyncio.run(_world().run("隊伍", event="3", **options))

    body, _ = _public_reply(ctx)
    assert "單人賓果" in body
    assert "小樹" in body and "TreeCraft" in body
    assert "小雲" in body and "CloudCraft" in body
    assert f"{SITE}/events/3" in body
    assert "森林隊" not in body and "隊長" not in body
    assert str(ME) not in body and ROLE not in body
    assert str(ME_ACCOUNT) not in body and str(OTHER_ACCOUNT) not in body


def test_solo_roster_publicly_reports_an_empty_signup_list():
    world = _world()
    world.site.feed["teams"] = [team for team in world.site.feed["teams"] if team["eventId"] != 3]

    body, _ = _public_reply(asyncio.run(world.run("隊伍", event="3")))

    assert "還沒有人報名" in body


def test_solo_roster_truncates_at_discord_limits_and_counts_hidden_players():
    world = _world()
    players = [
        _entrant(number, UUID(int=number), f"選手{number:03d}{'甲' * 90}", "CraftGameAccount" * 6)
        for number in range(1, 151)
    ]
    world.site.feed["teams"] = players

    body, embeds = _public_reply(asyncio.run(world.run("隊伍", event="3")))

    shown = list(map(int, re.findall(r"選手(\d{3})", body)))
    assert 0 < len(shown) < len(players)
    assert shown == list(range(1, len(shown) + 1))
    assert re.search(rf"還有\s*{len(players) - len(shown)}\s*人", body)
    assert len(embeds) <= 10
    assert sum(map(len, embeds)) <= 6000
    for embed in embeds:
        assert len(embed.title or "") <= 256
        assert len(embed.description or "") <= 4096
        assert len(embed.footer.text or "") <= 2048
        assert len(embed.fields) <= 25
        for field in embed.fields:
            assert len(field.name) <= 256
            assert len(field.value) <= 1024


def test_team_roster_requires_team_privately_and_excludes_individuals_from_public_reply():
    world = _world()
    missing = asyncio.run(world.run("隊伍", event="1"))
    assert missing.public == []
    assert len(missing.private) == 1
    assert "請再選一支隊伍" in missing.private[0]

    body, _ = _public_reply(asyncio.run(world.run("隊伍", event="1", team="11")))
    assert "森林隊" in body and "小樹（隊長）" in body
    assert "等候中的小海" not in body


def test_my_signup_lists_solo_waiting_and_waitlisted_events_in_one_reply():
    world = _world()
    world.site.feed["teams"] = [team for team in world.site.feed["teams"] if team["eventId"] == 3]

    body, _ = _public_reply(asyncio.run(world.run("我的隊伍")))

    assert "單人賓果" in body and "已報名" in body and "TreeCraft" in body
    assert "雙人接力" in body and "已報名找隊友，等待分隊" in body
    assert "小隊挑戰" in body and "目前是候補" in body
    assert "CloudCraft" not in body and "小雲" not in body
    assert str(ME) not in body and str(ME_ACCOUNT) not in body


def test_only_individual_signup_counts_as_a_signup():
    world = _world()
    world.site.feed["teams"] = []

    body, _ = _public_reply(asyncio.run(world.run("我的隊伍")))

    assert "已報名找隊友，等待分隊" in body
    assert "目前是候補" in body


def test_no_signup_is_reported_only_to_the_caller():
    world = _world()
    world.directory.account = Account(STRANGER, "fixture-stranger", (), False)

    ctx = asyncio.run(world.run("我的隊伍"))

    assert ctx.public == []
    assert len(ctx.private) == 1
    assert "你在這一屆還沒有報名" in ctx.private[0] and SITE in ctx.private[0]


def test_solo_event_has_no_team_autocomplete():
    from types import SimpleNamespace

    from starDiscord.cmds.cup_query import _team_choices

    world = _world()
    world.cog.last_feed = world.site.feed
    ctx = SimpleNamespace(bot=SimpleNamespace(get_cog=lambda name: world.cog), value="", options={"項目": "3"})

    assert asyncio.run(_team_choices(ctx)) == []


@pytest.mark.parametrize("missing", ["mode", "assigned", "individuals"])
def test_new_feed_fields_are_required_to_accept_role_updates(monkeypatch, missing):
    feed = _world().site.feed
    site = HttpCupSite(SITE, "fixture-site-token")

    async def fetch(*args, **kwargs):
        return json.dumps(feed).encode()

    monkeypatch.setattr(site, "_request", fetch)
    accepted = asyncio.run(site.fetch_feed())
    assert accepted["events"][2]["mode"] == "solo"
    assert accepted["events"][4]["assigned"] is True
    assert accepted["individuals"] == feed["individuals"]
    assert accepted["desiredRoles"] == feed["desiredRoles"]

    if missing == "individuals":
        del feed[missing]
    else:
        del feed["events"][0][missing]
    with pytest.raises(CupSiteUnavailable):
        asyncio.run(site.fetch_feed())
