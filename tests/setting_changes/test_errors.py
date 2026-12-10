"""A-01：`starDiscord.setting_changes.errors` 三個設定錯誤型別的屬性與 `deleted` 判斷。"""

import pytest

from starDiscord.setting_changes.errors import SettingConflict, SettingError, SettingExists


class TestSettingError:
    def test_carries_code_field_and_reason(self):
        err = SettingError(code="invalid_field", field="channel_id", reason="頻道不存在")
        assert isinstance(err, Exception)
        assert (err.code, err.field, err.reason) == ("invalid_field", "channel_id", "頻道不存在")

    def test_invalid_request_without_field(self):
        err = SettingError(code="invalid_request", field=None, reason="格式錯誤")
        assert (err.code, err.field) == ("invalid_request", None)

    def test_code_is_required(self):
        with pytest.raises(TypeError):
            SettingError(field="channel_id", reason="頻道不存在")  # pyright: ignore[reportCallIssue]


class TestSettingConflict:
    def test_is_setting_error_with_fixed_code_field_reason(self):
        err = SettingConflict({"channel_id": 1})
        assert isinstance(err, SettingError)
        assert (err.code, err.field, err.reason) == ("invalid_request", None, "設定已被變更")

    def test_current_none_means_deleted(self):
        err = SettingConflict(None)
        assert err.current is None
        assert err.deleted is True

    def test_current_present_means_changed_not_deleted(self):
        current = {"channel_id": 1, "role_id": None}
        err = SettingConflict(current)
        assert err.current == current
        assert err.deleted is False


class TestSettingExists:
    def test_defaults(self):
        err = SettingExists()
        assert isinstance(err, SettingError)
        assert (err.code, err.field, err.reason) == ("invalid_request", None, "設定已存在")
        assert err.current is None
        assert list(err.existing) == []

    def test_community_current_and_existing(self):
        current = {"community:1": {"channel_id": 1, "role_id": None, "message": None}}
        err = SettingExists(current=current, existing=["community:1"])
        assert err.current == current
        assert list(err.existing) == ["community:1"]
        assert (err.code, err.field, err.reason) == ("invalid_request", None, "設定已存在")

    def test_not_a_conflict(self):
        assert not isinstance(SettingExists(), SettingConflict)
