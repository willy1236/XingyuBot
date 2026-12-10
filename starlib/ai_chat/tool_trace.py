"""對話紀錄的 `tool_calls` 欄位：只有這裡產生，寫進 DB 前一律先遮蔽、再截斷。

遮蔽靠格式比對，認不出沒有固定格式的敏感值。
"""

from __future__ import annotations

import ipaddress
import json
import re
from typing import Any, Literal, TypedDict

#: 參數與結果各自保留的字數上限，含結尾的「…」
MAX_LENGTH = 300
MASK = "[遮蔽]"
ELLIPSIS = "…"

#: 每個 tool 的結果怎麼記：`summary` 記遮蔽截斷後的全文，`count` 只記條數。新增 tool 要在這裡登記，測試會比對
RESULT_MODES: dict[str, Literal["summary", "count"]] = {
    "lookup_member_memory": "count",
    "recall_my_memories": "count",
    "query_mcserver_status": "summary",
    "propose_mcserver_action": "summary",
    "propose_mcserver_settings": "summary",
    "propose_channel_notify": "summary",
    "propose_community_notify": "summary",
    "propose_dynamic_voice": "summary",
    "propose_persona": "summary",
    "propose_server_settings": "summary",
}


class ToolCall(TypedDict):
    name: str
    args: str
    result: str
    #: False 表示這次呼叫沒有成功回傳
    ok: bool


_SECRET_NAME = r"(?:api[_-]?key|token|secret|passw(?:or)?d|pwd|authorization)"
#: 沒用引號包的值；`\x` 跳脫序列算在值裡
_VALUE_CHARS = r"(?:\\.|[^\s\"',&;}\\])+"
# re.ASCII：中文緊貼著英數時，`\b` 與 `\w` 仍要把中文當分界
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern, re.ASCII | re.IGNORECASE), repl)
    for pattern, repl in (
        # 網址帳密
        (r"(://)[^\s/\"']+@", rf"\1{MASK}@"),
        # 有固定開頭或形狀的 key 與 token
        (r"AIza[\w-]{30,}", MASK),
        (r"ya29\.[\w-]+", MASK),
        (r"\bsk-[\w-]{16,}", MASK),
        (r"\bgh[pousr]_[A-Za-z0-9]{20,}", MASK),
        (r"\bgithub_pat_\w{20,}", MASK),
        (r"\bxox[abprs]-[A-Za-z0-9-]{10,}", MASK),
        (r"\bAKIA[0-9A-Z]{16}", MASK),
        (r"eyJ[\w-]+\.[\w-]+\.[\w-]+", MASK),
        (r"[MNO][\w-]{23,28}\.[\w-]{6}\.[\w-]{27,}", MASK),
        (r"\b(bearer|bot|basic)(\s+)[\w.~+/=-]{16,}", rf"\1\2{MASK}"),
        # 引號包起來的值整段遮蔽，值裡可能有空白
        (rf"({_SECRET_NAME}[\"']?\s*[:=]\s*)([\"'])(?:\\.|(?!\2)[^\\])+\2", rf"\1\2{MASK}\2"),
        # `名稱=值`、`"名稱": "值"`；名稱只認明確是秘密的詞，單獨的 key 只認網址參數
        (
            rf"({_SECRET_NAME}[\"']?\s*[:=]\s*[\"']?|[?&]key=)"
            rf"(?!bearer\b|bot\b|basic\b|\[){_VALUE_CHARS}(?:[\"']{_VALUE_CHARS})*",
            rf"\1{MASK}",
        ),
    )
)
_IPV6 = re.compile(
    r"(?<![0-9A-Za-z_:.])(?:[0-9A-Fa-f]{0,4}:){2,7}(?:(?:\d{1,3}\.){3}\d{1,3}|[0-9A-Fa-f]{0,4})"
    r"(?:%[0-9A-Za-z]+)?(?![0-9A-Za-z_:])"
)
_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
_IPV4 = re.compile(rf"(?<![\d.])(?:{_OCTET}\.){{3}}{_OCTET}(?!\.?\d)")


def _mask_ipv6(match: re.Match[str]) -> str:
    address = match[0].partition("%")[0]
    if address == "::":
        return match[0]
    try:
        ipaddress.IPv6Address(address)
    except ValueError:
        return match[0]
    return MASK


def mask(text: str) -> str:
    for pattern, repl in _SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    return _IPV4.sub(MASK, _IPV6.sub(_mask_ipv6, text))


def _mask_values(value: Any) -> Any:
    """序列化前先遮蔽各個字串值：序列化後換行會變成 `\\n`，緊接的值就比對不到。"""
    if isinstance(value, str):
        return mask(value)
    if isinstance(value, dict):
        return {k: _mask_values(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask_values(v) for v in value]
    return value


def _clip(text: str) -> str:
    return text if len(text) <= MAX_LENGTH else text[: MAX_LENGTH - len(ELLIPSIS)] + ELLIPSIS


def _args_text(args: str | dict[str, Any] | None) -> str:
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return args
    return json.dumps(_mask_values(args or {}), ensure_ascii=False)


def entry(name: str, args: str | dict[str, Any] | None, result: str, ok: bool) -> ToolCall:
    """一次呼叫的紀錄。只記條數的 tool，不管成敗都不留結果內容。"""
    if RESULT_MODES.get(name) == "count":
        # `memory.as_data` 每條記憶一行、以 `- ` 開頭
        count = sum(line.startswith("- ") for line in result.splitlines()) if ok else 0
        result = f"回傳 {count} 條記憶"
    return ToolCall(
        name=_clip(mask(name)),
        args=_clip(mask(_args_text(args))),
        result=_clip(mask(result)),
        ok=ok,
    )
