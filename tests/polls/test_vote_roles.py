"""投票按鈕的資格與倍數（假 Discord、假資料庫）。

E2E 走一般投票流程；身分組設定與持有狀況的組合多、算錯會記下錯的票數，所以在這裡從按鈕 callback 逐一驗證。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from starDiscord.uiElement.view import PollOptionButton, PollView
from starlib.database import Poll, PollOption, PollRole
from starlib.utils import nowtz

POLL_ID = 1
OPTION_ID = 1
VOTER = 7002
LIMIT, LIMIT_B, WEIGHT, WEIGHT_B, WEIGHT_C = 601, 602, 611, 612, 613


class FakeRepo:
    """只提供投票按鈕會用到的讀寫；votes 是實際存下的 (成員, 選項, 倍數)。"""

    def __init__(self, roles: dict[int, tuple[bool, int]]):
        self.roles = roles
        self.votes: list[tuple[int, int, int]] = []

    def get_poll_fresh(self, poll_id: int):
        return make_poll()

    def get_poll_options(self, poll_id: int):
        return [PollOption(poll_id=poll_id, option_id=OPTION_ID, option_name="甲")]

    def get_poll_role(self, poll_id: int, is_only_role: bool | None = None):
        return [
            PollRole(poll_id=poll_id, role_id=role_id, is_only_role=only, role_magnification=weight)
            for role_id, (only, weight) in self.roles.items()
            if is_only_role is None or only == is_only_role
        ]

    def set_user_poll(
        self, poll_id, discord_id, vote_option=None, vote_at=None, vote_magnification=1, max_can_vote=None
    ):
        self.votes.append((discord_id, vote_option, vote_magnification))
        return 1


class FakeMember:
    id = VOTER
    mention = f"<@{VOTER}>"

    def __init__(self, role_ids: set[int]):
        self.roles = [SimpleNamespace(id=role_id) for role_id in sorted(role_ids)]

    def get_role(self, role_id: int):
        return next((role for role in self.roles if role.id == role_id), None)


def make_poll() -> Poll:
    return Poll(
        poll_id=POLL_ID,
        title="投票",
        creator_id=7001,
        created_at=nowtz(),
        guild_id=1001,
        number_of_user_votes=1,
        ban_alternate_account_voting=False,
        show_name=False,
        check_results_in_advance=True,
        results_only_initiator=False,
    )


def press(roles: dict[int, tuple[bool, int]], held: set[int]) -> tuple[list[tuple[int, int, int]], list[str]]:
    """持有 held 的成員按下選項按鈕；回傳 (存下的票, 回覆)。roles 為 {身分組: (是否限定, 倍數)}。"""
    repo = FakeRepo(roles)
    replies: list[str] = []

    async def send_message(content, **kwargs):
        replies.append(content)

    async def go():
        view = PollView(make_poll(), repo, None)
        [button] = [item for item in view.children if isinstance(item, PollOptionButton)]
        await button.callback(
            SimpleNamespace(user=FakeMember(held), response=SimpleNamespace(send_message=send_message), message=None)
        )

    asyncio.run(go())
    return repo.votes, replies


LIMIT_AND_WEIGHT = {LIMIT: (True, 1), WEIGHT: (False, 3)}


@pytest.mark.parametrize(
    ("roles", "held", "magnification"),
    [
        pytest.param({}, set(), 1, id="no_settings"),
        pytest.param({WEIGHT: (False, 3)}, {WEIGHT}, 3, id="weight_only-held"),
        pytest.param({WEIGHT: (False, 3)}, set(), 1, id="weight_only-not_held"),
        pytest.param({LIMIT: (True, 1)}, {LIMIT}, 1, id="limit_only-held"),
        pytest.param({LIMIT: (True, 1)}, set(), None, id="limit_only-not_held"),
        pytest.param(LIMIT_AND_WEIGHT, {LIMIT}, 1, id="both-limit_held_without_weight"),
        pytest.param(LIMIT_AND_WEIGHT, {LIMIT, WEIGHT}, 3, id="both-both_held"),
        pytest.param(LIMIT_AND_WEIGHT, {WEIGHT}, None, id="both-weight_held_without_limit"),
        pytest.param(
            {LIMIT: (True, 3), LIMIT_B: (True, 2)}, {LIMIT_B}, 2, id="weighted_limits-one_held_uses_its_own_weight"
        ),
        pytest.param(
            {LIMIT: (True, 1), WEIGHT: (False, 2), WEIGHT_B: (False, 5), WEIGHT_C: (False, 8)},
            {LIMIT, WEIGHT, WEIGHT_B},
            5,
            id="many_weights-highest_held",
        ),
    ],
)
def test_vote_eligibility_and_magnification(roles, held, magnification):
    """given 身分組設定與持有的身分組，when 按下選項，then 依資格存票並用本人持有的最高倍數；None 為不能投"""
    votes, replies = press(roles, held)
    assert votes == ([] if magnification is None else [(VOTER, OPTION_ID, magnification)]), replies
    assert len(replies) == 1
