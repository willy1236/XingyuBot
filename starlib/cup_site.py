"""賽事網站是隊伍與身分組資格的唯一來源。"""

from typing import Annotated, Literal, Protocol, TypedDict

import aiohttp
from pydantic import StringConstraints, TypeAdapter, ValidationError

Snowflake = Annotated[str, StringConstraints(pattern=r"^[0-9]{1,20}$")]


class Season(TypedDict):
    id: int
    name: str
    seasonLabel: str


class Event(TypedDict):
    id: int
    name: str
    mode: Literal["team", "solo"]
    assigned: bool
    discordRoleId: Snowflake | None


class Individual(TypedDict):
    eventId: int
    accountId: str
    displayName: str
    gameAccount: str | None


class TeamMember(TypedDict):
    accountId: str
    displayName: str
    isCaptain: bool
    gameAccount: str | None


class Team(TypedDict):
    id: int
    eventId: int
    name: str
    sizeLabel: str
    url: str
    members: list[TeamMember]


class Match(TypedDict):
    id: int
    eventId: int
    eventName: str
    teamAId: int
    teamA: str
    teamBId: int
    teamB: str
    startsAt: str | None
    status: Literal["scheduled", "live", "finished"]
    scoreA: int | None
    scoreB: int | None


class Standing(TypedDict):
    rank: int
    teamId: int
    teamName: str
    wins: int
    draws: int
    losses: int
    points: int


class EventStandings(TypedDict):
    eventId: int
    eventName: str
    rows: list[Standing]


class CupFeed(TypedDict):
    season: Season | None
    events: list[Event]
    teams: list[Team]
    individuals: list[Individual]
    desiredRoles: dict[Snowflake, list[Snowflake]]
    revocationsAllowed: bool
    matches: list[Match]
    standings: list[EventStandings]
    siteUrl: str


class RoleIssue(TypedDict):
    code: Literal["unassignable", "dangerous", "reaction_role"]
    message: str


class RoleReport(TypedDict):
    id: str
    name: str
    color: int
    position: int
    issue: RoleIssue | None


class MemberReport(TypedDict):
    discordId: str
    roleIds: list[str]


class CupReport(TypedDict):
    roles: list[RoleReport]
    members: list[MemberReport]


class CupSiteUnavailable(Exception):
    """網站沒給出足以同步或查詢的回應。"""


class CupSite(Protocol):
    async def fetch_feed(self) -> CupFeed: ...
    async def post_report(self, report: CupReport) -> None: ...


_feed_adapter = TypeAdapter(CupFeed)


class HttpCupSite:
    def __init__(self, base_url: str, token: str):
        self._url = f"{base_url.rstrip('/')}/api/cup/discord"
        self._headers = {"Authorization": f"Bearer {token}"}
        self._timeout = aiohttp.ClientTimeout(total=2)

    async def _request(self, method: str, endpoint: str, report: CupReport | None = None) -> bytes:
        try:
            async with aiohttp.ClientSession(headers=self._headers, timeout=self._timeout) as session:
                async with session.request(
                    method, f"{self._url}/{endpoint}", json=report, allow_redirects=False
                ) as response:
                    if not 200 <= response.status < 300:
                        raise CupSiteUnavailable(f"HTTP {response.status}")
                    return await response.read()
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise CupSiteUnavailable("賽事網站連線失敗") from exc

    async def fetch_feed(self) -> CupFeed:
        data = await self._request("GET", "feed")
        try:
            feed = _feed_adapter.validate_json(data, strict=True)
        except ValidationError as exc:
            raise CupSiteUnavailable("名單資料格式不符") from exc
        configured = {event["discordRoleId"] for event in feed["events"]} - {None}
        if set(feed["desiredRoles"]) != configured or (feed["season"] is None and feed["events"]):
            raise CupSiteUnavailable("名單與身分組設定不一致")
        return feed

    async def post_report(self, report: CupReport) -> None:
        await self._request("POST", "report", report)
