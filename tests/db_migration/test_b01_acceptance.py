"""B-01 驗收測試（docs/tickets/public-ready-config.md）：維護者用 migration 追蹤 schema，正式機以 baseline 標成起點。

觀察邊界：`scripts/db_migrate.py` 的子 process、`env.py` 的 Alembic API、`schema_signature`，資料庫一律是
`<暫時庫>_mig_<隨機碼>` 的子資料庫。不連開發庫；需要「不存在的庫」時只指向名稱隨機的不存在資料庫。
"""

from __future__ import annotations

import json
import re
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from starlib.database.postgresql.models import GuildSetting
from tests.db_migration import helpers as h
from tests.helpers import seed
from tests.helpers.schema_signature import schema_signature

FAKE_GUILD_IDS = (9100000000000001, 9100000000000002)


@pytest.fixture
def empty_db():
    with h.child_database(seeded=False) as db:
        yield db


def _ok(run: h.Run) -> h.Run:
    assert run.returncode == 0, run.tail()
    return run


# ── 空庫升級後結構完整 ─────────────────────────────────────


def test_空庫_upgrade_到_head_與_create_all_結構零差異_且寫入前印出主機與庫名(empty_db):
    with h.child_database(seeded=False) as reference:
        run = _ok(h.migrate(empty_db, "upgrade"))
        h.create_all_database(reference.engine)

        upgraded, created = schema_signature(empty_db.engine), schema_signature(reference.engine)

    assert upgraded == created, h.signature_diff(upgraded, created)
    assert empty_db.name in run.output and empty_db.url.host in run.output, run.tail()


def test_schema_signature_偵測_CHECK_預設值與索引的差異_且不受版本表影響(empty_db):
    ddl = (
        "CREATE SCHEMA sig_probe; "
        "CREATE TABLE sig_probe.t (id integer PRIMARY KEY, n integer DEFAULT 1, CONSTRAINT n_ok CHECK (n >= 0))"
    )
    changes = {
        "check": "ALTER TABLE sig_probe.t DROP CONSTRAINT n_ok, ADD CONSTRAINT n_ok CHECK (n >= 1)",
        "server_default": "ALTER TABLE sig_probe.t ALTER COLUMN n SET DEFAULT 2",
        "index": "CREATE INDEX t_n_idx ON sig_probe.t (n)",
    }
    with empty_db.engine.begin() as conn:
        for stmt in ddl.split(";"):
            conn.execute(text(stmt))
    base = schema_signature(empty_db.engine)

    with empty_db.engine.begin() as conn:
        conn.execute(text("CREATE TABLE sig_probe.alembic_version (version_num varchar(32) PRIMARY KEY)"))
    assert schema_signature(empty_db.engine) == base, "版本表不該進入指紋"

    for name, stmt in changes.items():
        with empty_db.engine.begin() as conn:
            conn.execute(text(stmt))
        assert schema_signature(empty_db.engine) != base, f"改了 {name} 但指紋沒變"
        with empty_db.engine.begin() as conn:
            conn.execute(text("DROP SCHEMA sig_probe CASCADE"))
            conn.execute(text(ddl.split(";", 1)[0]))
            conn.execute(text(ddl.split(";", 1)[1]))


# ── baseline 標記不改動既有表與資料 ───────────────────────────


def test_未追蹤的正式型資料庫_stamp_baseline_後_upgrade_只跑_baseline_之後的_migration_且資料不變(empty_db):
    from migrations import BASELINE_REVISION, head_revision

    # 正式機的既有結構就是 baseline；head 之後的 migration 要由 stamp-baseline 後的 upgrade 建立
    _ok(h.migrate(empty_db, "upgrade", BASELINE_REVISION))
    seed.prepare(SimpleNamespace(engine=empty_db.engine))
    empty_db.add(*[GuildSetting(guild_id=gid, auto_timeout_enabled=True) for gid in FAKE_GUILD_IDS])

    with empty_db.engine.begin() as conn:
        for schema, table in h.version_tables(empty_db.engine):
            conn.execute(text(f'DROP TABLE "{schema}"."{table}"'))
    before = h.snapshot(empty_db.engine)
    assert any(before.values()), "測資沒有寫進任何表"

    with h.probe_migration("CREATE TABLE public.b01_probe_after_baseline (id integer)", head_revision()) as probe:
        _ok(h.migrate(empty_db, "stamp-baseline"))
        assert h.current_versions(empty_db.engine) == [BASELINE_REVISION]
        assert h.snapshot(empty_db.engine) == before, "stamp-baseline 改動了既有資料"

        _ok(h.migrate(empty_db, "upgrade"))
        assert h.current_versions(empty_db.engine) == [probe]
        assert h.table_exists(empty_db.engine, "public.b01_probe_after_baseline")

    after = h.snapshot(empty_db.engine, exclude=frozenset({"public.b01_probe_after_baseline"}))
    assert {table: rows for table, rows in after.items() if table in before} == before


def test_空資料庫_stamp_baseline_被拒絕並指向_upgrade_且不留版本表(empty_db):
    run = h.migrate(empty_db, "stamp-baseline")

    assert run.returncode != 0 and "upgrade" in run.output, run.tail()
    assert h.version_tables(empty_db.engine) == []


# ── 刪表刪欄預設被擋 ─────────────────────────────────────────


def test_revision_偵測到刪表或刪欄時中止並指出物件_加_allow_drop_才產生檔案(empty_db, tmp_path):
    from migrations import head_revision

    absent = h.missing_database_env(empty_db)
    orphan = (
        "CREATE TABLE public.b01_orphan_table (id integer);"
        "ALTER TABLE guilds.server_setting ADD COLUMN b01_orphan_column integer"
    )
    with h.probe_migration(orphan, head_revision()):
        with h.new_version_files() as created:
            refused = h.run_with_injection(absent, "", "revision", "-m", "drop probe", tmp=tmp_path)
            assert refused.returncode != 0, refused.tail()
            assert "b01_orphan_table" in refused.output and "b01_orphan_column" in refused.output, refused.tail()
            assert created() == [], "沒有 --allow-drop 卻產生了檔案"

            allowed = h.run_with_injection(absent, "", "revision", "-m", "drop probe", "--allow-drop", tmp=tmp_path)
            _ok(allowed)
            files = created()
            assert len(files) == 1, allowed.tail()
            calls = h.op_calls(files[0].read_text(encoding="utf-8"))
            assert {"drop_table", "drop_column"} <= set(calls), calls


# ── revision 只動暫時資料庫 ──────────────────────────────────


def test_model_新增欄位後_revision_只產生_ADD_COLUMN_且不連設定指向的庫(empty_db, tmp_path):
    inject = "SQLModel.metadata.tables['guilds.server_setting'].append_column(Column('b01_new_column', Integer))"
    with h.new_version_files() as created:
        run = h.run_with_injection(h.missing_database_env(empty_db), inject, "revision", "-m", "add col", tmp=tmp_path)
        _ok(run)
        files = created()
        assert len(files) == 1, run.tail()
        source = files[0].read_text(encoding="utf-8")
        assert h.op_calls(source) == ["add_column"] and "b01_new_column" in source, source


def test_開發庫已由_create_all_建好新表時_revision_仍產生完整_CREATE_TABLE_且開發庫不動(empty_db, tmp_path):
    inject = "Table('b01_new_table', SQLModel.metadata, Column('id', Integer, primary_key=True))"
    h.create_all_database(empty_db.engine)
    with empty_db.engine.begin() as conn:
        conn.execute(text("CREATE TABLE public.b01_new_table (id integer PRIMARY KEY)"))
    before = h.snapshot(empty_db.engine)

    with h.new_version_files() as created:
        run = h.run_with_injection(empty_db.env(), inject, "revision", "-m", "new table", tmp=tmp_path)
        _ok(run)
        files = created()
        assert len(files) == 1, run.tail()
        source = files[0].read_text(encoding="utf-8")
        assert h.op_calls(source) == ["create_table"] and "b01_new_table" in source, source

    assert h.version_tables(empty_db.engine) == [], "revision 在開發庫建了版本表"
    assert h.snapshot(empty_db.engine) == before


# ── 不會誤寫非測試庫 ─────────────────────────────────────────


@pytest.mark.parametrize("command", ["upgrade", "stamp-baseline"])
def test_包裝入口對名稱不含_test_的庫_沒有確認旗標就拒絕(empty_db, command):
    # 名稱不含 _test 且不存在：守衛正常時在連線前就拒絕；失效時只會得到「庫不存在」
    env = {**empty_db.env(), "DB_NAME": "b01_guard_" + empty_db.name.rsplit("_", 1)[-1]}
    run = h.migrate(None, command, **env)

    assert run.returncode != 0 and "--yes-this-database" in run.output, run.tail()


_API_RUNNER = """
import json, os, sys
sys.path.insert(0, {root!r})
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine

cfg = Config({ini!r})
url = os.environ.get("B01_CONN_URL")
try:
    if url:
        args = {{"options": "-c default_transaction_read_only=on"}} if os.environ.get("B01_READONLY") else {{}}
        with create_engine(url, connect_args=args).connect() as conn:
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "head")
            conn.commit()
    else:
        command.upgrade(cfg, "head")
    result = {{"raised": None}}
except BaseException as e:
    result = {{"raised": type(e).__name__ + ": " + str(e)}}
print("RESULT " + json.dumps(result))
"""


def _alembic_api(tmp_path, env: dict[str, str | None]) -> str | None:
    script = tmp_path / "api_runner.py"
    script.write_text(_API_RUNNER.format(root=str(h.ROOT), ini=str(h.ROOT / "alembic.ini")), encoding="utf-8")
    run = h.run_python([str(script)], h.child_env(None, **env))
    match = re.search(r"^RESULT (.*)$", run.output, re.MULTILINE)
    assert match, run.tail()
    return json.loads(match.group(1))["raised"]


def test_env_py_優先使用傳入的_connection_而不是設定裡的庫(empty_db, tmp_path):
    env = {**h.missing_database_env(empty_db), "B01_CONN_URL": empty_db.dsn}

    raised = _alembic_api(tmp_path, env)

    assert raised is None, raised
    assert h.version_tables(empty_db.engine), "升級沒有發生在傳入的連線上"


def test_env_py_對非測試庫的_connection_拒絕寫入(empty_db, tmp_path):
    # 以唯讀連線連到維護用的 postgres 庫：守衛失效時會死在唯讀錯誤，而不是留下資料
    env = {**empty_db.env(), "B01_CONN_URL": empty_db.url.set(database="postgres").render_as_string(False)}
    env["B01_READONLY"] = "1"

    raised = _alembic_api(tmp_path, env)

    assert raised and "read-only" not in raised.lower(), raised
    assert "_test" in raised or "yes-this-database" in raised, raised


def test_env_py_沒有傳入_connection_時讀設定_對非測試庫拒絕寫入(empty_db, tmp_path):
    env = {**empty_db.env(), "DB_NAME": "b01_guard_" + empty_db.name.rsplit("_", 1)[-1]}

    raised = _alembic_api(tmp_path, env)

    assert raised and "does not exist" not in raised, raised
    assert "_test" in raised or "yes-this-database" in raised, raised
