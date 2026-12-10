"""通知表單欄位的轉換與驗證，頻道通知與社群推播共用。"""

from starlib.notify_fields import Fields, NotifySpec, field_names, fields_problem, message_problem

from .access import on_guild
from .errors import DashboardError


def to_id(value: str | None) -> int | None:
    """API 的 Discord ID 字串 → int；空值回 None，不是數字拋 400 invalid_request。"""
    if value is None or value == "":
        return None
    if not value.isascii() or not value.isdigit():
        raise DashboardError(400, "invalid_request")
    return int(value)


def parse_fields(spec: NotifySpec, raw: dict[str, str | None], *, strict: bool, blank_message_is_none: bool) -> Fields:
    """把 API 的字串欄位轉成資料庫的型別，只留該種類用得到的欄位。

    strict 為真時欄位必須齊全（original）；否則缺的選填欄位視為 null（values）。
    """
    if strict and any(name not in raw for name in field_names(spec)):
        raise DashboardError(400, "invalid_request")
    channel_id = to_id(raw.get("channel_id"))
    if channel_id is None:
        raise DashboardError(400, "invalid_request")
    fields: Fields = {"channel_id": channel_id}
    if spec.has_role:
        fields["role_id"] = to_id(raw.get("role_id"))
    if spec.has_message:
        message = raw.get("message")
        fields["message"] = None if blank_message_is_none and not message else message
    return fields


async def validate_fields(guild_id: int, spec: NotifySpec, fields: Fields) -> None:
    """驗證自訂文字長度，以及頻道與身分組目前是否有效；失效回 400 invalid_field 附欄位與原因。"""
    # 長度檢查不需要 bot，先在 on_guild 之外做：bot 未 ready 時訊息過長仍回 400，而不是 503
    problem = message_problem(fields)
    if problem is None:
        problem = await on_guild(guild_id, lambda guild: fields_problem(guild, spec, fields))
    if problem is not None:
        raise DashboardError(400, "invalid_field", field=problem[0], reason=problem[1])
