"""A-24：成員用講的取消語氣（`Extracted.forget_tone`）。"""

from __future__ import annotations

from datetime import timedelta

import pytest

from starlib.utils import nowtz
from tests.ai_chat.fakes import next_guild_id, next_id, remember, style_of

pytestmark = pytest.mark.usefixtures("real_memory")


def test_given_a_tone_when_forgotten_then_it_is_cleared_and_older_messages_cannot_restore_it(real_memory):
    user, guild = next_id(), next_guild_id()
    real_memory.append(user)
    said_before = nowtz() - timedelta(seconds=30)
    remember(user, guild, tone="teasing")

    assert remember(user, guild, forget_tone=True) is True
    remember(user, guild, said_at=said_before, tone="teasing")

    assert style_of(user, guild) is None
    remember(user, guild, tone="gentle", forget_tone=True)
    assert "溫柔" in style_of(user, guild), "有新語氣時忽略 forget_tone"
