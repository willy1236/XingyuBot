"""把賽事網站的名單資料整理成 Discord embed，只做格式轉換，不連網。"""

import discord

from starlib.cup_site import CupFeed, Event, Match, Standing, Team

SCHEDULE_TBD = "賽程待定"
NO_SEASON = "目前沒有進行中的屆別"
FINISHED_LIMIT = 5
_STATUS_LABEL = {"scheduled": "未開始", "live": "進行中", "finished": "已結束"}
_MAX_DESCRIPTION = 4096
# 保留給「還有 N 人」那一行
_MORE_RESERVE = 32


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


def _with_account(text: str, account: str | None) -> str:
    return f"{text}　{account}" if account else text


def solo_embed(feed: CupFeed, event: Event) -> discord.Embed:
    """Solo 賽的參賽者名單；放不下時列出前面的人，其餘只給人數。"""
    lines = [
        _with_account(member["displayName"], member["gameAccount"])
        for team in event_teams(feed, event["id"])
        for member in team["members"]
    ]
    shown, length = 0, 0
    for line in lines:
        length += len(line) + 1
        if length > _MAX_DESCRIPTION - _MORE_RESERVE:
            break
        shown += 1
    body = lines[:shown]
    if shown < len(lines):
        body.append(f"還有 {len(lines) - shown} 人")
    return discord.Embed(
        title=f"{event['name']}｜參賽者",
        url=f"{feed['siteUrl']}/events/{event['id']}",
        description="\n".join(body) or "還沒有人報名",
    ).set_footer(text=f"共 {len(lines)} 人")


def my_signups_embed(feed: CupFeed, account_id: str) -> discord.Embed | None:
    """Solo 賽報名與個人報名，一個項目一行；隊伍另外用 team_embed。"""
    lines = []
    for event in feed["events"]:
        if event["mode"] == "solo":
            lines += [
                _with_account(f"{event['name']}：已報名", member["gameAccount"])
                for team in event_teams(feed, event["id"])
                for member in team["members"]
                if member["accountId"] == account_id
            ]
            continue
        status = "目前是候補" if event["assigned"] else "已個人報名，等待分隊"
        lines += [
            _with_account(f"{event['name']}：{status}", entry["gameAccount"])
            for entry in feed["individuals"]
            if entry["eventId"] == event["id"] and entry["accountId"] == account_id
        ]
    if not lines:
        return None
    return discord.Embed(title="我的報名", url=feed["siteUrl"], description="\n".join(lines)[:_MAX_DESCRIPTION])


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
