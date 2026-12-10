"""A-21：對話紀錄的 `tool_calls`（`[{name, args, result, ok}]`）：記哪些呼叫、遮蔽、截斷、記憶只記條數。

`args`、`result` 是遮蔽並截斷後的字串（含「…」最多 300 字）；字串結果原樣存，其他型別序列化成 JSON。
經管線讀回紀錄；假的 MCSManager 讓 `query_mcserver_status` 的參數與結果內容可控。

不能自動測：「對話紀錄」頁展開查看的畫面（前端另一個 repo）。
"""

from __future__ import annotations

import json

import pytest
from pydantic_ai.exceptions import ModelHTTPError, ModelUnavailableError

from starlib.ai_chat import memory
from tests.ai_chat.analytics import (  # noqa: F401  pytest fixtures
    call_tools,
    chat,
    persona_file,
    run_pipeline,
    say,
    script,
)
from tests.ai_chat.fakes import patch_seam

MASK = "[遮蔽]"
LIMIT = 300
QUERY = "query_mcserver_status"

# 假的敏感值在執行時拼出來，原始碼裡不放長得像真 token 的字串
SECRETS = {
    "ipv4": "203.0.113.77",
    "ipv4_port": "198.51.100.23:25565",
    "ipv6": "2001:0db8:85a3:0000:0000:8a2e:0370:7334",
    "ipv6_short": "2001:db8::8a2e:7334",
    "google_key": "AIza" + "Sy" + "B7" * 16 + "x",
    "sk_key": "sk-" + "a1B2c3D4" * 6,
    "github_token": "ghp_" + "Z9y8X7w6V5" * 3 + "abcdef",
    "discord_token": ".".join(["MTAx" + "NDk2" * 5, "GaBcDe", "q1W2e3R4t5" * 3 + "abcdefgh"]),
    "bearer": "Bearer " + "eyJ0" + "kP9s" * 8,
    "url_credentials": "https://" + "admin:" + "hunter2secret" + "@example.com/panel",
}
#: 每種敏感值裡不能出現在紀錄中的片段
FRAGMENTS = {
    "ipv4": ["203.0.113", "113.77"],
    "ipv4_port": ["198.51.100"],
    "ipv6": ["2001:0db8", "8a2e:0370"],
    "ipv6_short": ["2001:db8", "8a2e:7334"],
    "google_key": ["AIzaSy", "B7B7B7"],
    "sk_key": ["a1B2c3D4"],
    "github_token": ["Z9y8X7w6"],
    "discord_token": ["NDk2NDk2", "q1W2e3R4"],
    "bearer": ["kP9skP9s"],
    "url_credentials": ["hunter2secret"],
}


@pytest.fixture
def mc(chat, mcsm, mcserver_guild, privileges):
    """提供 Minecraft 的伺服器與假 MCSManager。"""
    mcserver_guild(chat.guild.id)
    return mcsm


def query(server: str | None):
    return (QUERY, {"server": server})


def trace(chat, *steps) -> list[dict]:
    row = run_pipeline(chat, script(*steps)).row
    calls = row["tool_calls"]
    assert calls, row
    return calls


def assert_shape(call: dict) -> None:
    assert set(call) == {"name", "args", "result", "ok"}
    assert isinstance(call["args"], str) and isinstance(call["result"], str)
    assert isinstance(call["ok"], bool)
    assert len(call["args"]) <= LIMIT and len(call["result"]) <= LIMIT


def test_mcserver_query_is_recorded_with_args_and_result(chat, mc):
    mc.add("生存服")

    [call] = trace(chat, call_tools(query("生存服")), say())

    assert_shape(call)
    assert (call["name"], call["ok"]) == (QUERY, True)
    assert json.loads(call["args"]) == {"server": "生存服"}
    assert "生存服" in call["result"]


def test_calls_are_listed_in_order_across_rounds(chat, mc):
    calls = trace(
        chat,
        call_tools(query("一"), ("lookup_member_memory", {"user_id": "1"})),
        call_tools(query("二")),
        say(),
    )

    assert [c["name"] for c in calls] == [QUERY, "lookup_member_memory", QUERY]
    assert "一" in calls[0]["args"] and "二" in calls[2]["args"]


def test_reply_without_tools_records_nothing(chat):
    assert not run_pipeline(chat).row["tool_calls"]


def unavailable():
    return ModelHTTPError.for_category(ModelUnavailableError, status_code=503, model_name="m")


@pytest.mark.parametrize("failure", ["model_error", "request_limit"])
def test_calls_before_a_failure_are_kept(chat, mc, monkeypatch, failure):
    from starDiscord.ai_chat import agent

    monkeypatch.setattr(agent, "RETRY_DELAY_SECONDS", 0)
    steps = [call_tools(query("一"))]
    if failure == "model_error":
        steps.append(unavailable())

    row = run_pipeline(chat, script(*steps)).row

    assert row["outcome"] == "error"
    assert row["tool_calls"] and {c["name"] for c in row["tool_calls"]} == {QUERY}
    assert len(row["tool_calls"]) >= 1 and row["tool_calls"][0]["ok"] is True


def test_invalid_arguments_are_listed_as_failed(chat, mc):
    [call] = trace(chat, call_tools((QUERY, {"server": {"不是": "字串"}})), say())

    assert_shape(call)
    assert (call["name"], call["ok"]) == (QUERY, False)


def test_unknown_tool_is_listed_as_failed(chat):
    [call] = trace(chat, call_tools(("no_such_tool", {"a": "b"})), say())

    assert_shape(call)
    assert (call["name"], call["ok"]) == ("no_such_tool", False)


# ── 截斷 ──────────────────────────────────────────────────


def test_long_args_and_result_are_truncated_with_ellipsis(chat, mc):
    mc.add("生存服")

    [call] = trace(chat, call_tools(query("長" * 500)), say())

    assert_shape(call)
    assert call["args"].endswith("…") and call["result"].endswith("…")


@pytest.mark.parametrize("over", [0, 1], ids=["exactly_300", "301"])
def test_result_boundary(chat, mc, over):
    mc.add("生存服")
    template = "沒有名稱符合「{}」的伺服器，可以查的伺服器：生存服"
    server = "長" * (LIMIT - len(template.format("")) + over)

    [call] = trace(chat, call_tools(query(server)), say())

    full = template.format(server)
    if over:
        assert len(call["result"]) <= LIMIT and call["result"].endswith("…")
        assert call["result"][:-1] == full[: len(call["result"]) - 1]
    else:
        assert call["result"] == full


# ── 遮蔽 ──────────────────────────────────────────────────


@pytest.mark.parametrize("kind", SECRETS)
def test_secret_is_masked_in_args_and_result(chat, mc, kind):
    mc.add("生存服")

    [call] = trace(chat, call_tools(query(f"連到 {SECRETS[kind]} 的那台")), say())

    for field in ("args", "result"):
        assert MASK in call[field], (field, call[field])
        for fragment in FRAGMENTS[kind]:
            assert fragment not in call[field], (field, call[field])


def test_secret_in_structured_result_is_masked(chat, mc):
    mc.add(f"備用 {SECRETS['ipv4']}")

    [call] = trace(chat, call_tools(query(None)), say())

    assert MASK in call["result"] and "203.0.113" not in call["result"]
    assert "備用" in call["result"]


def test_secret_in_failed_call_is_masked(chat):
    [call] = trace(chat, call_tools(("no_such_tool", {"host": SECRETS["ipv4"]})), say())

    assert "203.0.113" not in call["args"] + call["result"]


def test_ordinary_text_is_not_masked(chat, mc):
    mc.add("生存服")
    plain = "成員 123456789012345678 在 12:30:45 問 1.21.4 版 https://example.com/wiki?page=2"

    [call] = trace(chat, call_tools(query(plain)), say())

    assert MASK not in call["args"] + call["result"]
    assert plain in call["result"]


@pytest.mark.parametrize("kind", ["ipv4", "google_key", "url_credentials", "discord_token"])
def test_secret_across_the_300th_character_leaves_no_fragment(chat, mc, kind):
    """敏感值起點掃過第 300 字前後：先遮蔽再截斷，半截的值不會留下。"""
    mc.add("生存服")
    secret = SECRETS[kind]
    pads = range(LIMIT - len(secret) - 25, LIMIT, 3)

    calls = trace(chat, call_tools(*(query("字" * pad + " " + secret) for pad in pads)), say())

    assert len(calls) == len(pads)
    # 開頭的幾個字元就算一個片段
    head = {"ipv4": "203.", "google_key": "AIza", "url_credentials": "admin:", "discord_token": "MTAx"}[kind]
    for call in calls:
        assert_shape(call)
        for field in ("args", "result"):
            for fragment in [head, *FRAGMENTS[kind]]:
                assert fragment not in call[field], (field, call[field])


# ── 記憶只記條數 ──────────────────────────────────────────


@pytest.mark.parametrize(
    ("name", "args", "seam"),
    [
        ("lookup_member_memory", {"user_id": "5"}, "memories_in_guild"),
        ("recall_my_memories", {}, "memories_elsewhere"),
    ],
)
@pytest.mark.parametrize("count", [0, 2])
def test_memory_tools_record_only_the_count(chat, monkeypatch, name, args, seam, count):
    secrets = ["喜歡吃香菜", "住在花蓮"][:count]
    patch_seam(monkeypatch, memory, seam, lambda user_id, guild_id: list(secrets))

    [call] = trace(chat, call_tools((name, args)), say())

    assert (call["name"], call["ok"], call["result"]) == (name, True, f"回傳 {count} 條記憶")
    assert "香菜" not in call["args"] and "花蓮" not in call["args"]


# ── 每個 tool 都要登記 ────────────────────────────────────


def test_every_registered_tool_declares_how_its_result_is_recorded():
    """新 tool 沒在 `tool_trace.RESULT_MODES` 登記記全文摘要或只記條數就失敗。"""
    from starDiscord.ai_chat.agent import reply_agent
    from starlib.ai_chat import tool_trace

    registered = set(reply_agent._function_toolset.tools)

    assert set(tool_trace.RESULT_MODES) == registered
    assert {name for name, mode in tool_trace.RESULT_MODES.items() if mode == "count"} == {
        "lookup_member_memory",
        "recall_my_memories",
    }
    assert set(tool_trace.RESULT_MODES.values()) == {"summary", "count"}
