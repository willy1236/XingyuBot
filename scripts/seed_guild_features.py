"""
把伺服器功能設定從 repo 外的 TOML 檔寫進資料庫（任務卡 A-02），讀取端見 `starlib/guild_features.py`。

    python scripts/seed_guild_features.py --config <repo 外的 TOML 路徑> [--dry-run]

- 檔案格式見 `scripts/guild_features.example.toml`：每個伺服器一個 `[[guild]]`，有出現的功能區段才會寫入。
- 同一個交易內，對檔案內出現的功能先刪除該伺服器該功能的列再插入，可重複執行；沒出現的功能與其他伺服器完全不動。
  要移除某個功能的設定列，用手動 SQL，這支腳本不提供刪除。
- 真實值放在 repo 外：路徑解析後落在 repo 內就拒絕，避免被 commit。
- 寫入前印出目標資料庫與各表會寫入的列數（不印內容），要求輸入庫名才繼續；沒有終端機時拒絕，沒有略過確認的旗標。
- `APP_ENV=production` 時資料庫版本必須剛好等於 head：較新的未知 revision 可能少了要寫的表，啟動檢查只警告放行，寫入不行。
- 改設定後要重啟 bot 才會生效。
"""

from __future__ import annotations

import argparse
import calendar
import re
import sys
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from sqlalchemy import delete, text
from sqlmodel import Session

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import migrations
from starlib import runtime
from starlib.database.postgresql.models import (
    BirthdayMessageRow,
    InfoVpnRow,
    JailConfigRow,
    KeywordGuardRoleRow,
    KeywordGuardRow,
    NicknameRoleRow,
    RoleCountDefaultUserRow,
    RoleDividerRow,
)
from starlib.settings import is_production

ROOT = Path(__file__).resolve().parent.parent

Text = Annotated[str, Field(min_length=1)]
RoleId = Annotated[int, Field(gt=0)]


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class _Pattern(_Section):
    @staticmethod
    def check_regex(value: str) -> str:
        try:
            re.compile(value)
        except re.error as exc:
            raise ValueError(f"不是合法的正規表示式：{exc}") from None
        return value


class KeywordGuardConfig(_Pattern):
    pattern: Text
    strict_pattern: Text
    warning_text: Text
    timeout_reason: Text
    exempt_role_ids: list[RoleId] = Field(default_factory=list)
    strict_role_ids: list[RoleId] = Field(default_factory=list)

    @field_validator("pattern", "strict_pattern")
    @classmethod
    def _regex(cls, value: str) -> str:
        return cls.check_regex(value)

    @model_validator(mode="after")
    def _roles_do_not_overlap(self) -> KeywordGuardConfig:
        if set(self.exempt_role_ids) & set(self.strict_role_ids):
            raise ValueError("同一個身分組不能同時是豁免與嚴格")
        return self


class NicknameRoleConfig(_Pattern):
    role_id: RoleId
    pattern: Text

    @field_validator("pattern")
    @classmethod
    def _regex(cls, value: str) -> str:
        return cls.check_regex(value)


class RoleDividerConfig(_Section):
    role_id: RoleId


class JailConfigSection(_Section):
    role_id: RoleId
    log_channel_id: RoleId
    jail_channel_id: RoleId


class RoleCountDefaultConfig(_Section):
    user_ids: Annotated[list[RoleId], Field(min_length=1)]


class BirthdayConfig(_Section):
    channel_id: RoleId
    month: Annotated[int, Field(ge=1, le=12)]
    day: Annotated[int, Field(ge=1, le=31)]
    hour: Annotated[int, Field(ge=0, le=23)]
    minute: Annotated[int, Field(ge=0, le=59)]
    message: Text

    @model_validator(mode="after")
    def _date_exists(self) -> BirthdayConfig:
        # 以閏年檢查：2 月 29 日是存在的日期
        if self.day > calendar.monthrange(2000, self.month)[1]:
            raise ValueError(f"{self.month} 月沒有 {self.day} 日")
        return self


class InfoVpnConfig(_Section):
    content: Text


class GuildConfig(_Section):
    guild_id: RoleId
    keyword_guard: KeywordGuardConfig | None = None
    nickname_role: NicknameRoleConfig | None = None
    role_divider: RoleDividerConfig | None = None
    jail_config: JailConfigSection | None = None
    role_count_default: RoleCountDefaultConfig | None = None
    birthday_message: BirthdayConfig | None = None
    info_vpn: InfoVpnConfig | None = None


class SeedFile(_Section):
    guild: Annotated[list[GuildConfig], Field(min_length=1)]

    @field_validator("guild")
    @classmethod
    def _unique_guilds(cls, guilds: list[GuildConfig]) -> list[GuildConfig]:
        ids = [g.guild_id for g in guilds]
        if len(ids) != len(set(ids)):
            raise ValueError("同一個伺服器出現多次")
        return guilds


class SeedError(Exception):
    """寫入前就該中止的問題；訊息可直接給維護者看，不含設定內容。"""


def parse_config(path: Path) -> list[GuildConfig]:
    """讀取並驗證 TOML；路徑在 repo 內、檔案格式或內容有誤都拋 `SeedError`，錯誤訊息只含欄位位置與原因。"""
    resolved = path.resolve()
    if resolved.is_relative_to(ROOT):
        raise SeedError("設定檔不能放在 repo 內，避免真實值被 commit；請放到 repo 外")
    try:
        data = tomllib.loads(resolved.read_text(encoding="utf-8"))
    except OSError as exc:
        raise SeedError(f"讀不到設定檔：{exc.strerror}") from None
    except tomllib.TOMLDecodeError as exc:
        raise SeedError(f"TOML 格式錯誤：{exc}") from None
    try:
        return SeedFile.model_validate(data).guild
    except ValidationError as exc:
        details = "\n".join(f"  {'.'.join(str(p) for p in e['loc'])}：{e['msg']}" for e in exc.errors())
        raise SeedError(f"設定檔內容有誤：\n{details}") from None


def _rows(guild: GuildConfig) -> dict[str, list[Any]]:
    """各資料表要寫入的列，鍵是資料表名稱；只含檔案內有出現的功能。"""
    gid = guild.guild_id
    rows: dict[str, list[Any]] = {}
    if (k := guild.keyword_guard) is not None:
        rows["keyword_guard"] = [
            KeywordGuardRow(
                guild_id=gid,
                pattern=k.pattern,
                strict_pattern=k.strict_pattern,
                warning_text=k.warning_text,
                timeout_reason=k.timeout_reason,
            )
        ]
        rows["keyword_guard_role"] = [
            *(KeywordGuardRoleRow(guild_id=gid, role_id=r, mode="exempt") for r in k.exempt_role_ids),
            *(KeywordGuardRoleRow(guild_id=gid, role_id=r, mode="strict") for r in k.strict_role_ids),
        ]
    if (n := guild.nickname_role) is not None:
        rows["nickname_role"] = [NicknameRoleRow(guild_id=gid, role_id=n.role_id, pattern=n.pattern)]
    if (d := guild.role_divider) is not None:
        rows["role_divider"] = [RoleDividerRow(guild_id=gid, role_id=d.role_id)]
    if (j := guild.jail_config) is not None:
        rows["jail_config"] = [
            JailConfigRow(
                guild_id=gid, role_id=j.role_id, log_channel_id=j.log_channel_id, jail_channel_id=j.jail_channel_id
            )
        ]
    if (c := guild.role_count_default) is not None:
        rows["role_count_default_user"] = [RoleCountDefaultUserRow(guild_id=gid, user_id=u) for u in c.user_ids]
    if (b := guild.birthday_message) is not None:
        rows["birthday_message"] = [
            BirthdayMessageRow(
                guild_id=gid,
                channel_id=b.channel_id,
                month=b.month,
                day=b.day,
                hour=b.hour,
                minute=b.minute,
                message=b.message,
            )
        ]
    if (v := guild.info_vpn) is not None:
        rows["info_vpn"] = [InfoVpnRow(guild_id=gid, content=v.content)]
    return rows


# 先刪父表會連帶刪除 keyword_guard_role（外鍵 CASCADE），所以只列父表
_REPLACED_TABLES = {
    "keyword_guard": KeywordGuardRow,
    "nickname_role": NicknameRoleRow,
    "role_divider": RoleDividerRow,
    "jail_config": JailConfigRow,
    "role_count_default_user": RoleCountDefaultUserRow,
    "birthday_message": BirthdayMessageRow,
    "info_vpn": InfoVpnRow,
}


def planned_counts(configs: list[GuildConfig]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for guild in configs:
        for table, rows in _rows(guild).items():
            counts[table] = counts.get(table, 0) + len(rows)
    return counts


def write(session: Session, configs: list[GuildConfig]) -> None:
    """同一個交易內先刪後插；呼叫端負責 commit。"""
    for guild in configs:
        rows = _rows(guild)
        for table, model in _REPLACED_TABLES.items():
            if table in rows:
                session.execute(delete(model).where(model.guild_id == guild.guild_id))
        # 父表先於子表：keyword_guard 先 flush，keyword_guard_role 才有外鍵可指
        for table in ("keyword_guard", *(t for t in rows if t != "keyword_guard")):
            session.add_all(rows.get(table, []))
            session.flush()


def check_database_version(db: Any) -> None:
    """正式環境的資料庫版本必須剛好等於 head（落後、程式不認得的 revision、沒有版本表都中止）。"""
    if not is_production():
        return
    with db.engine.connect() as conn:
        if conn.execute(text("SELECT to_regclass('public.alembic_version') IS NOT NULL")).scalar_one():
            versions = set(conn.execute(text("SELECT version_num FROM public.alembic_version")).scalars())
        else:
            versions = set()
    head = migrations.head_revision()
    if versions != {head}:
        shown = "、".join(sorted(versions)) or "沒有版本表"
        raise SeedError(
            f"正式環境的資料庫版本必須等於 head（{head}），目前是 {shown}；請先執行 `scripts/db_migrate.py upgrade`"
        )


def confirm_by_database_name(target: str, name: str, ask: Callable[[str], str] = input) -> bool:
    return ask(f"輸入資料庫名稱 {name} 確認寫入 {target}：").strip() == name


def run(args: argparse.Namespace) -> None:
    configs = parse_config(args.config)
    counts = planned_counts(configs)

    db = runtime.init(runtime.Entry.SCRIPT).db
    url = db.engine.url
    target = f"{url.host}:{url.port}/{url.database}"
    check_database_version(db)

    print(f"目標資料庫：{target}")
    print(f"伺服器數：{len(configs)}")
    for table, count in counts.items():
        print(f"{table}  {count} 列")
    if args.dry_run:
        print("--dry-run：未寫入")
        return

    if not sys.stdin.isatty():
        raise SeedError("沒有終端機可以確認目標資料庫，拒絕寫入")
    if not confirm_by_database_name(target, url.database):
        raise SeedError("輸入的資料庫名稱不符，未寫入")

    with Session(db.engine) as session:
        write(session, configs)
        session.commit()
    print("已寫入；重啟 bot 後生效")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="把伺服器功能設定寫進資料庫（任務卡 A-02）")
    parser.add_argument("--config", type=Path, required=True, help="repo 外的 TOML 設定檔")
    parser.add_argument("--dry-run", action="store_true", help="只印出各表會寫入的列數")
    args = parser.parse_args(argv)
    try:
        run(args)
    except SeedError as exc:
        print(f"錯誤：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
