"""把賽事網站的名單資料整理成 Discord embed，只做格式轉換，不連網。"""

import discord

from starlib.cup_site import CupFeed, Event, Match, Standing, Team

SCHEDULE_TBD = "賽程待定"
NO_SEASON = "目前沒有進行中的屆別"
FINISHED_LIMIT = 5
_STATUS_LABEL = {"scheduled": "未開始", "live": "進行中", "finished": "已結束"}
_MAX_DESCRIPTION = 4096


def event_by_id(feed: CupFeed, event_id: int) -> Event | None:
    return next((event for event in feed["events"] if event["id"] == event_id), None)


def event_teams(feed: CupFeed, event_id: int) -> list[Team]:
    return [team for team in feed["teams"] if team["eventId"] == event_id]


def team_embed(feed: CupFeed, team: Team) -> discord.Embed:
    event = event_by_id(feed, team["eventId"])
    lines = []
    for member in team["members"]:
        captain = "（隊長）" if member["isCaptain"] else ""
        account = f"　{member['gameAccount']}" if member["gameAccount"] else ""
        lines.append(f"{member['displayName']}{captain}{account}")
    return discord.Embed(
        title=f"{event['name'] if event else '比賽項目'}｜{team['name']}",
        url=team["url"],
        description="\n".join(lines) or "還沒有隊員",
    ).set_footer(text=team["sizeLabel"])


def _starts_at(match: Match) -> str:
    return match["startsAt"] or "9999"


def _score(match: Match) -> str:
    if match["status"] == "scheduled" or match["scoreA"] is None or match["scoreB"] is None:
        return "vs"
    return f"{match['scoreA']} : {match['scoreB']}"


def schedule_embed(feed: CupFeed, event_id: int | None) -> discord.Embed | None:
    """進行中與未開始的全部，加上最近結束的 5 場；篩選後沒有比賽時回 None。"""
    matches = [m for m in feed["matches"] if event_id is None or m["eventId"] == event_id]
    upcoming = sorted((m for m in matches if m["status"] != "finished"), key=_starts_at)
    finished = sorted((m for m in matches if m["status"] == "finished"), key=_starts_at, reverse=True)
    shown = upcoming + finished[:FINISHED_LIMIT]
    if not shown:
        return None
    lines = []
    for match in shown:
        when = f"{match['startsAt'][:16].replace('T', ' ')}　" if match["startsAt"] else ""
        lines.append(
            f"[{_STATUS_LABEL[match['status']]}] {when}{match['eventName']}｜"
            f"{match['teamA']} {_score(match)} {match['teamB']}"
        )
    return discord.Embed(
        title="賽程",
        url=f"{feed['siteUrl']}/#schedule",
        description="\n".join(lines)[:_MAX_DESCRIPTION],
    )


def _standing_line(row: Standing) -> str:
    return (
        f"{row['rank']}. {row['teamName']}　{row['wins']} 勝 {row['draws']} 和 {row['losses']} 敗　{row['points']} 分"
    )


def standings_embed(feed: CupFeed, event_id: int | None) -> discord.Embed | None:
    """選的項目沒有戰績時回 None；不選時列出所有有比賽的項目。"""
    groups = [g for g in feed["standings"] if (event_id is None or g["eventId"] == event_id) and g["rows"]]
    if not groups:
        return None
    embed = discord.Embed(title="戰績", url=f"{feed['siteUrl']}/#standings")
    for group in groups[:25]:
        embed.add_field(
            name=group["eventName"], value="\n".join(_standing_line(r) for r in group["rows"])[:1024], inline=False
        )
    return embed
