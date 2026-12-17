"""資料庫 migration 的唯一入口：`current`、`upgrade [REV]`、`stamp-baseline`、`revision -m <訊息> [--allow-drop]`。

用法與風險見 docs/db-migration.md。
"""

from __future__ import annotations

import argparse
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from alembic import command
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL
from sqlalchemy.pool import NullPool

import migrations
from migrations.models import METADATA
from migrations.safety import CONFIRM_FLAG, UnsafeDatabase, check_writable, describe, settings_url


def _config(**attrs):
    cfg = migrations.alembic_config()
    cfg.attributes.update(attrs)
    return cfg


def _project_tables(conn) -> list[str]:
    names = {f"{t.schema}.{t.name}" for md in METADATA for t in md.tables.values()}
    rows = conn.execute(text("SELECT schemaname || '.' || tablename FROM pg_tables")).scalars()
    return sorted(names.intersection(rows))


def _write_target(args) -> URL:
    url = settings_url()
    print(f"連線目標：{describe(url)}", flush=True)
    check_writable(url, confirmed=args.yes_this_database)
    return url


def cmd_current(args) -> None:
    command.current(_config(read_only=True))


def cmd_upgrade(args) -> None:
    _write_target(args)
    command.upgrade(_config(confirmed=args.yes_this_database), args.rev)


def cmd_stamp_baseline(args) -> None:
    url = _write_target(args)
    engine = create_engine(url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            if not _project_tables(conn):
                raise UnsafeDatabase(
                    "這個資料庫沒有任何本專案的資料表，不能標記 baseline；空庫請用 `upgrade` 建立完整結構"
                )
            has_version = conn.execute(text("SELECT to_regclass('alembic_version') IS NOT NULL")).scalar_one()
            if has_version and conn.execute(text("SELECT count(*) FROM alembic_version")).scalar_one():
                raise UnsafeDatabase("這個資料庫已有版本紀錄，不需要 stamp-baseline；升版請用 `upgrade`")
    finally:
        engine.dispose()
    command.stamp(_config(confirmed=args.yes_this_database), migrations.BASELINE_REVISION)
    print(f"已標記為 {migrations.BASELINE_REVISION}")


def cmd_revision(args) -> None:
    """在名稱含 _test 的暫時資料庫升到 head 後比對 model；不連設定指向的庫。"""
    base = settings_url()
    name = f"{base.database or 'db'}_revision_test_{secrets.token_hex(4)}"
    admin = create_engine(base.set(database="postgres"), isolation_level="AUTOCOMMIT", poolclass=NullPool)
    try:
        with admin.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{name}"'))
    except Exception as e:
        admin.dispose()
        raise UnsafeDatabase(f"無法建立暫時資料庫（連線帳號需要 CREATEDB 權限），不會退回去連設定指向的庫：{e}") from e
    print(f"暫時資料庫：{name}", flush=True)
    engine = create_engine(base.set(database=name), poolclass=NullPool)
    try:
        with engine.connect() as conn:
            command.upgrade(_config(connection=conn), "head")
            conn.commit()
            command.revision(
                _config(connection=conn, allow_drop=args.allow_drop), message=args.message, autogenerate=True
            )
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()
        print(f"已刪除暫時資料庫：{name}", flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("current", help="顯示目前版本").set_defaults(func=cmd_current)
    for name, func, help_ in (
        ("upgrade", cmd_upgrade, "升到指定版本（預設 head）"),
        ("stamp-baseline", cmd_stamp_baseline, "把已有資料表的庫標成 baseline，不改動任何表"),
    ):
        p = sub.add_parser(name, help=help_)
        p.add_argument(CONFIRM_FLAG, dest="yes_this_database", action="store_true", help="允許寫入名稱不含 _test 的庫")
        p.set_defaults(func=func)
        if name == "upgrade":
            p.add_argument("rev", nargs="?", default="head")
    p = sub.add_parser("revision", help="依 model 產生 migration")
    p.add_argument("-m", "--message", required=True)
    p.add_argument("--allow-drop", action="store_true", help="允許產生刪表、刪欄")
    p.set_defaults(func=cmd_revision)

    args = parser.parse_args(argv)
    try:
        args.func(args)
    except UnsafeDatabase as e:
        print(f"錯誤：{e}", file=sys.stderr)
        return 2
    except Exception as e:
        print(f"錯誤：{type(e).__name__}: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
