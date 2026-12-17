from __future__ import annotations

from alembic import context
from alembic.operations import ops
from sqlalchemy import create_engine

from migrations.models import METADATA
from migrations.safety import check_writable, settings_url

config = context.config
target_metadata = METADATA

#: `config.attributes` 由呼叫端傳入：connection（優先於設定）、confirmed、read_only、allow_drop
_attrs = config.attributes


def _name(*parts: str | None) -> str:
    return ".".join(p for p in parts if p)


def _drops(directives: list[ops.MigrationOperation]) -> list[str]:
    found: list[str] = []
    for op in directives:
        if isinstance(op, ops.DropTableOp):
            found.append(f"刪表 {_name(op.schema, op.table_name)}")
        elif isinstance(op, ops.DropColumnOp):
            found.append(f"刪欄 {_name(op.schema, op.table_name, op.column_name)}")
        elif isinstance(op, ops.ModifyTableOps):
            found += _drops(op.ops)
    return found


def process_revision_directives(context, revision, directives) -> None:
    script = directives[0]
    if script.upgrade_ops.is_empty():
        directives[:] = []
        return
    drops = _drops(script.upgrade_ops.ops)
    if drops and not _attrs.get("allow_drop"):
        raise RuntimeError("revision 會刪除下列物件，確認後加 --allow-drop 再產生：\n  " + "\n  ".join(drops))


def run() -> None:
    connection = _attrs.get("connection")
    engine = None
    if connection is None:
        url = settings_url()
        if not _attrs.get("read_only"):
            check_writable(url, confirmed=bool(_attrs.get("confirmed")))
        engine = create_engine(url)
        connection = engine.connect()
    elif not _attrs.get("read_only"):
        check_writable(connection.engine.url, confirmed=bool(_attrs.get("confirmed")))

    try:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            include_schemas=True,
            process_revision_directives=process_revision_directives,
        )
        with context.begin_transaction():
            context.run_migrations()
        if engine is not None:
            connection.commit()
    finally:
        if engine is not None:
            connection.close()
            engine.dispose()


if context.is_offline_mode():
    raise RuntimeError("不支援 offline 模式")
run()
