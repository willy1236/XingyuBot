"""E2E runner 對「已知失敗」情境的結束代碼與提示。"""

from e2e.runner import Result, _format, _summarize


def result(ok: bool, known: str | None = None) -> Result:
    return Result("dashboard/x", ok, 1.0, "步驟", "訊息", known)


def test_known_failure_is_listed_but_does_not_fail_the_run():
    failed = result(False, "等前端")

    assert _summarize([result(True), failed]) == ("總結：1/2 個情境通過，1 個已知失敗", 0)
    assert "已知失敗" in _format(failed) and "等前端" in _format(failed)


def test_other_failures_and_empty_runs_still_fail():
    assert _summarize([result(False), result(False, "等前端")])[1] == 1
    assert _summarize([])[1] == 1


def test_unexpected_pass_asks_to_remove_the_mark():
    assert "移除 known_failure" in _format(result(True, "等前端"))
    assert _summarize([result(True, "等前端")])[1] == 0
