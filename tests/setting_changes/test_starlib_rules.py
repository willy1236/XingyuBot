"""A-01：頻道／身分組驗證與通知種類表搬到 starlib 後，公開名稱存在且行為與搬移前相同。"""

from starlib.database import NotifyChannelType
from starlib.guild_validity import channel_invalid_reason, role_invalid_reason
from starlib.notify_fields import (
    channel_spec,
    fields_problem,
)
from tests.helpers.dashboard_notifies import (
    GUILD_ID,
    LOCKED_ROLE,
    MANAGED_ROLE,
    NO_SEND_CHANNEL,
    OK_CHANNEL,
    OK_ROLE,
    VOICE_CHANNEL,
    fake_guild,
)


class TestGuildValidity:
    def test_channel(self):
        guild = fake_guild()
        assert channel_invalid_reason(guild, OK_CHANNEL, False) is None
        assert channel_invalid_reason(guild, 15, False) is None  # 公告頻道
        assert channel_invalid_reason(guild, 999, False) == "頻道不存在"
        assert channel_invalid_reason(guild, VOICE_CHANNEL, False) == "不支援的頻道類型"
        assert channel_invalid_reason(guild, NO_SEND_CHANNEL, False) == "bot 缺少 Send Messages"

    def test_role(self):
        guild = fake_guild()
        assert role_invalid_reason(guild, OK_ROLE) is None
        assert role_invalid_reason(guild, 999) == "身分組不存在"
        assert role_invalid_reason(guild, GUILD_ID) == "@everyone 不能使用"
        assert role_invalid_reason(guild, MANAGED_ROLE) == "由 bot 或整合服務管理，無法使用"
        assert role_invalid_reason(guild, LOCKED_ROLE) == "bot 無法 tag（未開啟「允許任何人提及」）"


class TestFieldsProblem:
    """`fields_problem(guild, spec, fields)`：自訂文字長度、頻道、身分組依序檢查，回 (欄位, 原因)。"""

    member_join = staticmethod(lambda: channel_spec(NotifyChannelType.MemberJoin))
    announcements = staticmethod(lambda: channel_spec(NotifyChannelType.AllAnnouncements))
    weather = staticmethod(lambda: channel_spec(NotifyChannelType.WeatherForecast))

    def test_valid_fields(self):
        guild = fake_guild()
        assert fields_problem(guild, self.member_join(), {"channel_id": OK_CHANNEL, "message": "歡迎"}) is None
        assert fields_problem(guild, self.announcements(), {"channel_id": OK_CHANNEL, "role_id": OK_ROLE}) is None
        assert fields_problem(guild, self.announcements(), {"channel_id": OK_CHANNEL, "role_id": None}) is None

    def test_invalid_channel(self):
        assert fields_problem(fake_guild(), self.member_join(), {"channel_id": 999, "message": None}) == (
            "channel_id",
            "頻道不存在",
        )

    def test_invalid_role(self):
        assert fields_problem(fake_guild(), self.announcements(), {"channel_id": OK_CHANNEL, "role_id": 999}) == (
            "role_id",
            "身分組不存在",
        )
