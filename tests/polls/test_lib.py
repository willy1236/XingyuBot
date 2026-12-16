"""starlib.polls 的純函式：可見範圍、管理資格、欄位驗證。"""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from starlib.polls import can_manage, results_mode, validate_poll_input, viewer_role, visibility

NOW = datetime(2026, 11, 18, 12, 0, 30, tzinfo=UTC)


def poll(*, check=True, only_initiator=False, show_name=True, ended=False, creator_id=1):
    return SimpleNamespace(
        check_results_in_advance=check,
        results_only_initiator=only_initiator,
        show_name=show_name,
        end_at=NOW if ended else None,
        creator_id=creator_id,
    )


class TestVisibility:
    def test_creator_only_in_progress(self):
        p = poll(only_initiator=True)
        assert visibility(p, "creator") == (True, True)
        assert visibility(p, "member") == (False, False)

    @pytest.mark.parametrize("role", ["member"])
    def test_after_end_hides_everyone_in_progress(self, role):
        assert visibility(poll(check=False), role) == (False, False)

    def test_check_off_overrides_only_initiator(self):
        p = poll(check=False, only_initiator=True)
        assert results_mode(p) == "after_end"
        assert visibility(p, "creator") == (False, False)

    @pytest.mark.parametrize("p", [poll(check=False, only_initiator=True)])
    def test_ended_shows_everyone(self, p):
        p.end_at = NOW
        assert visibility(p, "member") == (True, True)

    def test_anonymous_never_names(self):
        assert visibility(poll(show_name=False), "creator") == (True, False)
        assert visibility(poll(show_name=False, ended=True), "member") == (True, False)


class TestViewerRole:
    def test_other_member(self):
        assert viewer_role(poll(creator_id=5), 6, is_owner=False, creator_in_guild=True) == "member"

    def test_bot_owner(self):
        assert viewer_role(poll(creator_id=5), 6, is_owner=True, creator_in_guild=True) == "creator"

    def test_can_manage(self):
        assert can_manage("creator") is True
        assert can_manage("member") is False


def valid(**overrides):
    args = {
        "title": "標題",
        "options": ["甲", "乙"],
        "number_of_user_votes": 1,
        "role_weights": {},
        "deadline": None,
        "now": NOW,
    }
    args.update(overrides)
    return validate_poll_input(**args)


def paths(errors):
    return [e["path"] for e in errors]
