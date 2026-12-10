"""設定寫入服務共用的錯誤型別。

`setting_changes` 底下的服務只丟這三種錯誤（加上無法預期的例外），呼叫端依型別轉成自己的回應。
後台 handler 的轉換：
- `SettingConflict` → 409 `conflict`
- `SettingExists` → 409 `already_exists`，帶 `current`，有 `existing` 時一併帶上
- 其他 `SettingError` → 400 `code`：`invalid_field` 帶 `field` 與 `reason`，`invalid_request` 只帶 `field`
"""

from collections.abc import Sequence
from typing import Any, Literal

type SettingErrorCode = Literal["invalid_field", "invalid_request"]


class SettingError(Exception):
    """`code` 對應後台的錯誤碼；`reason` 是中文說明，`invalid_field` 時與後台回的 reason 同一套字串。"""

    def __init__(self, code: SettingErrorCode, field: str | None, reason: str):
        super().__init__(code, field, reason)
        self.code: SettingErrorCode = code
        self.field = field
        self.reason = reason


class SettingConflict(SettingError):
    """條件式更新或刪除沒有命中（rowcount 0）：設定在呼叫端讀取之後被改過，`current` 為 None 表示已被刪除。"""

    def __init__(self, current: dict[str, Any] | None):
        super().__init__("invalid_request", None, "設定已被變更")
        self.current = current

    @property
    def deleted(self) -> bool:
        return self.current is None


class SettingExists(SettingError):
    """新增時設定已存在。

    `current` 在社群推播是 `{種類鍵: {欄位: 值}}`；`existing` 是社群推播已存在的種類鍵，其他設定為空。
    """

    def __init__(self, current: dict[str, Any] | None = None, existing: Sequence[str] = ()):
        super().__init__("invalid_request", None, "設定已存在")
        self.current = current
        self.existing = existing
