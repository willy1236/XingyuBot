"""星羽的角色設定（system prompt）：共用的 `persona.md` 加上各伺服器的補充說明。

`system_prompt`、`get_supplement`、`set_supplement`、`set_supplement_if` 會查 DB，要放 thread。
"""

from __future__ import annotations

from functools import cache
from pathlib import Path

from sqlalchemy import delete, update
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import select

from starlib.database import AIGuildPersona, sqldb
from starlib.utils import nowtz

# persona.md 不進 repo，只放在本機與正式機；範本是同目錄的 persona.example.md。
PERSONA_PATH = Path(__file__).with_name("persona.md")

MAX_SUPPLEMENT = 500

SUPPLEMENT_HEADING = "## 本伺服器的補充說明"
# 管理員寫的補充可能要模型忽略上面的規則；先講明衝突時以共用設定為準（使用者決定）
SUPPLEMENT_PREAMBLE = "以下是本伺服器管理員提供的補充。與上面的共用設定（含 Never）衝突時，一律以上面的共用設定為準。"


@cache
def _persona() -> str:
    if not PERSONA_PATH.is_file():
        raise FileNotFoundError(
            f"找不到星羽的角色設定 {PERSONA_PATH}：請從同目錄的 persona.example.md 複製一份成 persona.md 並填入角色內容"
        )
    return PERSONA_PATH.read_text(encoding="utf-8")


def validate_supplement(text: str) -> str | None:
    """補充說明不合規時回傳原因，合規回 None。指令與對話（A-07）都經這裡，以 strip 後的 `len()` 計算。"""
    stripped = text.strip()
    if not stripped:
        return "補充說明不能是空的，要清除請用 /ai persona clear"
    if len(stripped) > MAX_SUPPLEMENT:
        return f"補充說明不能超過 {MAX_SUPPLEMENT} 字"
    return None


def get_supplement(guild_id: int) -> str | None:
    """該伺服器的補充說明；沒有設定回 None。"""
    stmt = select(AIGuildPersona.supplement).where(AIGuildPersona.guild_id == guild_id)
    return sqldb.session.exec(stmt.execution_options(populate_existing=True)).one_or_none()


def set_supplement(guild_id: int, text: str | None) -> None:
    """直接覆寫（指令用）；None 表示清除。呼叫端先經 `validate_supplement`，這裡只 strip。"""
    try:
        if text is None:
            sqldb.session.exec(delete(AIGuildPersona).where(AIGuildPersona.guild_id == guild_id))  # type: ignore[call-overload]
        else:
            sqldb.session.merge(AIGuildPersona(guild_id=guild_id, supplement=text.strip(), updated_at=nowtz()))
        sqldb.session.commit()
    except Exception:
        sqldb.session.rollback()
        raise


def set_supplement_if(guild_id: int, original: str | None, value: str | None) -> int:
    """條件式寫入（A-07 用）：DB 目前的補充等於 original 才寫入 value，比對與寫入在同一條 SQL。

    original 為 None 表示原本沒有補充，value 為 None 表示清除。回傳影響的列數，0 表示已被改過。
    原本沒有且要改成沒有時，DB 仍沒有列回 1，否則回 0。
    """
    matches = AIGuildPersona.guild_id == guild_id
    try:
        if original is None and value is None:
            exists = sqldb.session.exec(select(AIGuildPersona.guild_id).where(matches)).first()
            return 0 if exists is not None else 1
        if original is None:
            stmt = (
                insert(AIGuildPersona)
                .values(guild_id=guild_id, supplement=value.strip(), updated_at=nowtz())  # type: ignore[union-attr]
                .on_conflict_do_nothing(index_elements=["guild_id"])
                # INSERT … ON CONFLICT 的 rowcount 實測回 -1，改用 RETURNING 計算有沒有插入
                .returning(AIGuildPersona.guild_id)  # type: ignore[arg-type]
            )
            count = len(sqldb.session.exec(stmt).all())  # type: ignore[call-overload]
            sqldb.session.commit()
            return count
        elif value is None:
            stmt = delete(AIGuildPersona).where(matches, AIGuildPersona.supplement == original)
        else:
            stmt = (
                update(AIGuildPersona)
                .where(matches, AIGuildPersona.supplement == original)
                .values(supplement=value.strip(), updated_at=nowtz())
            )
        count = sqldb.session.exec(stmt).rowcount  # type: ignore[call-overload]
        sqldb.session.commit()
        return count
    except Exception:
        sqldb.session.rollback()
        raise


class SystemPrompt(str):
    """組好的 system prompt，帶著組它用的補充說明，讓設定版本記到同一次讀到的內容。"""

    supplement: str | None

    def __new__(cls, text: str, supplement: str | None) -> SystemPrompt:
        prompt = super().__new__(cls, text)
        prompt.supplement = supplement
        return prompt


def shared_persona() -> str:
    """`persona.md` 全文，行程內只讀一次。"""
    return _persona()


def system_prompt(guild_id: int) -> SystemPrompt:
    """`persona.md` 全文；該伺服器有補充說明時在後面接「本伺服器的補充說明」段落。"""
    base = shared_persona()
    supplement = get_supplement(guild_id) or None
    text = base
    if supplement:
        text = f"{base.rstrip()}\n\n{SUPPLEMENT_HEADING}\n\n{SUPPLEMENT_PREAMBLE}\n\n{supplement}\n"
    return SystemPrompt(text, supplement)
