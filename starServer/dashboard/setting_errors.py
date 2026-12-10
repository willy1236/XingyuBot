"""`setting_changes` 的錯誤轉成後台回應，規則見 `starDiscord.setting_changes.errors`。"""

from starDiscord.setting_changes.errors import SettingConflict, SettingError, SettingExists

from .conflict import Conflict
from .errors import DashboardError


def setting_error_to_http(e: SettingError) -> DashboardError:
    if isinstance(e, SettingConflict):
        return Conflict(e.current).to_error()
    if isinstance(e, SettingExists):
        existing = {"existing": list(e.existing)} if e.existing else {}
        return DashboardError(409, "already_exists", current=e.current, **existing)
    # 沒有指到特定欄位時回應不帶 field
    field = {} if e.field is None else {"field": e.field}
    reason = {"reason": e.reason} if e.code == "invalid_field" else {}
    return DashboardError(400, e.code, **field, **reason)
