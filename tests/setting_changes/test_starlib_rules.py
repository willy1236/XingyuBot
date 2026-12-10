"""A-01：頻道／身分組驗證與通知種類表搬到 starlib 後，公開名稱存在且行為與搬移前相同。"""

import importlib.util

import pytest
from starlib.guild_validity import channel_invalid_reason, role_invalid_reason
from starlib.notify_fields import (
    CHANNEL_SPECS,
    COMMUNITY_SPECS,
    MESSAGE_MAX_LENGTH,
    Fields,
    NotifySpec,
    channel_spec,
    community_spec,
    field_names,
    fields_problem,
    parse_key,
)

from starlib.database import NotifyChannelType, NotifyCommunityType
from tests.helpers.dashboard_notifies import (
    GUILD_ID,
    LOCKED_ROLE,
    MANAGED_ROLE,
    NO_HISTORY_CHANNEL,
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

    def test_scheduled_needs_read_history(self):
        guild = fake_guild()
        assert channel_invalid_reason(guild, NO_HISTORY_CHANNEL, False) is None
        assert channel_invalid_reason(guild, NO_HISTORY_CHANNEL, True) == "bot 缺少 Read Message History"

    def test_role(self):
        guild = fake_guild()
        assert role_invalid_reason(guild, OK_ROLE) is None
        assert role_invalid_reason(guild, 999) == "身分組不存在"
        assert role_invalid_reason(guild, GUILD_ID) == "@everyone 不能使用"
        assert role_invalid_reason(guild, MANAGED_ROLE) == "由 bot 或整合服務管理，無法使用"
        assert role_invalid_reason(guild, LOCKED_ROLE) == "bot 無法 tag（未開啟「允許任何人提及」）"

    def test_unmentionable_role_ok_with_mention_everyone(self):
        assert role_invalid_reason(fake_guild(mention_everyone=True), LOCKED_ROLE) is None


class TestNotifyFields:
    def test_spec_tables(self):
        assert len(CHANNEL_SPECS) == 12
        assert len(COMMUNITY_SPECS) == 5
        assert all(isinstance(s, NotifySpec) for s in (*CHANNEL_SPECS, *COMMUNITY_SPECS))

    def test_deprecated_type_rejected(self):
        assert channel_spec(9) is None  # DynamicVoice 已廢棄
        with pytest.raises(KeyError):
            parse_key("channel:9")

    def test_lookup_by_key_and_type(self):
        spec = parse_key("channel:1")
        assert spec is channel_spec(NotifyChannelType(1))
        assert spec.kind == "channel" and spec.type_value == 1
        assert parse_key("community:2") is community_spec(NotifyCommunityType.Youtube)

    def test_only_weather_forecast_and_apex_rotation_are_scheduled(self):
        scheduled = {s.channel_type for s in CHANNEL_SPECS if s.scheduled}
        assert scheduled == {NotifyChannelType.WeatherForecast, NotifyChannelType.ApexRotation}

    def test_field_names(self):
        assert field_names(channel_spec(NotifyChannelType.AllAnnouncements)) == ["channel_id", "role_id"]
        assert field_names(channel_spec(NotifyChannelType.MemberJoin)) == ["channel_id", "message"]
        assert field_names(channel_spec(NotifyChannelType.JoinLog)) == ["channel_id"]
        assert field_names(community_spec(NotifyCommunityType.TwitchLive)) == ["channel_id", "role_id", "message"]
        assert field_names(community_spec(NotifyCommunityType.TwitterTweet)) == ["channel_id", "role_id"]

    def test_message_max_length(self):
        assert MESSAGE_MAX_LENGTH == 2000
        assert Fields is not None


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

    def test_message_too_long(self):
        fields = {"channel_id": OK_CHANNEL, "message": "x" * (MESSAGE_MAX_LENGTH + 1)}
        assert fields_problem(fake_guild(), self.member_join(), fields) == ("message", "自訂文字不能超過 2000 字")

    def test_message_at_limit_ok(self):
        fields = {"channel_id": OK_CHANNEL, "message": "x" * MESSAGE_MAX_LENGTH}
        assert fields_problem(fake_guild(), self.member_join(), fields) is None

    def test_invalid_channel(self):
        assert fields_problem(fake_guild(), self.member_join(), {"channel_id": 999, "message": None}) == (
            "channel_id",
            "頻道不存在",
        )

    def test_scheduled_spec_requires_read_history(self):
        assert fields_problem(fake_guild(), self.weather(), {"channel_id": NO_HISTORY_CHANNEL}) == (
            "channel_id",
            "bot 缺少 Read Message History",
        )

    def test_invalid_role(self):
        assert fields_problem(fake_guild(), self.announcements(), {"channel_id": OK_CHANNEL, "role_id": 999}) == (
            "role_id",
            "身分組不存在",
        )

    def test_check_order_message_then_channel_then_role(self):
        guild = fake_guild()
        spec = community_spec(NotifyCommunityType.TwitchLive)
        all_bad = {"channel_id": 999, "role_id": 999, "message": "x" * (MESSAGE_MAX_LENGTH + 1)}
        assert fields_problem(guild, spec, all_bad)[0] == "message"
        assert fields_problem(guild, spec, {**all_bad, "message": None})[0] == "channel_id"
        assert fields_problem(guild, spec, {**all_bad, "message": None, "channel_id": OK_CHANNEL})[0] == "role_id"


class TestDashboardImportsMoved:
    @pytest.mark.parametrize("module", ["starServer.dashboard.validity", "starServer.dashboard.notify_fields"])
    def test_old_modules_deleted(self, module):
        assert importlib.util.find_spec(module) is None

    def test_notify_input_keeps_http_conversions(self):
        from starServer.dashboard import notify_input

        for name in ("to_id", "parse_fields", "validate_fields"):
            assert callable(getattr(notify_input, name)), name
