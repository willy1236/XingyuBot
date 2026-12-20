"""baseline：空庫建出完整 schema；由 `db_migrate.py revision` 對空的暫時資料庫產生

Revision ID: 0001_baseline
Revises:
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001_baseline"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    for schema in (
        "ai_chat",
        "credentials",
        "discord_users",
        "guilds",
        "happycamp",
        "lookups",
        "stardb_backup",
        "stardb_basic",
        "stardb_cache",
        "stardb_idbase",
        "stardb_rpg",
        "users",
    ):
        op.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
    op.create_table(
        "ai_blocked_user",
        sa.Column("user_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("blocked_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=False),
        sa.Column("note", sa.String(length=200), nullable=True),
        sa.PrimaryKeyConstraint("user_id"),
        schema="ai_chat",
    )
    op.create_table(
        "ai_channel_disabled",
        sa.Column("channel_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("guild_id", sa.BigInteger(), nullable=False),
        sa.Column("disabled_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=False),
        sa.PrimaryKeyConstraint("channel_id"),
        schema="ai_chat",
    )
    op.create_table(
        "ai_config_version",
        sa.Column("version", sa.String(length=12), nullable=False),
        sa.Column("base_version", sa.String(length=12), nullable=False),
        sa.Column("first_seen_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=False),
        sa.Column("snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.PrimaryKeyConstraint("version"),
        schema="ai_chat",
    )
    op.create_table(
        "ai_guild",
        sa.Column("guild_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("updated_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=False),
        sa.PrimaryKeyConstraint("guild_id"),
        schema="ai_chat",
    )
    op.create_table(
        "ai_guild_persona",
        sa.Column("guild_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("supplement", sa.Text(), nullable=False),
        sa.Column("updated_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=False),
        sa.PrimaryKeyConstraint("guild_id"),
        schema="ai_chat",
    )
    op.create_table(
        "ai_key_usage_daily",
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("calls", sa.Integer(), server_default="0", nullable=False),
        sa.PrimaryKeyConstraint("day"),
        schema="ai_chat",
    )
    op.create_table(
        "ai_member_notice",
        sa.Column("user_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("shown_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=False),
        sa.PrimaryKeyConstraint("user_id", "kind"),
        schema="ai_chat",
    )
    op.create_table(
        "ai_memory",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("content", sa.String(length=200), nullable=False),
        sa.Column("source_guild_id", sa.BigInteger(), nullable=False),
        sa.Column("created_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        schema="ai_chat",
    )
    op.create_index("ix_ai_memory_user_id", "ai_memory", ["user_id"], unique=False, schema="ai_chat")
    op.create_table(
        "ai_memory_pref",
        sa.Column("user_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("disabled", sa.Boolean(), nullable=False),
        sa.Column("updated_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=False),
        sa.PrimaryKeyConstraint("user_id"),
        schema="ai_chat",
    )
    op.create_table(
        "ai_message_log",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=False),
        sa.Column("guild_id", sa.BigInteger(), nullable=False),
        sa.Column("channel_id", sa.BigInteger(), nullable=False),
        sa.Column("kind", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("trigger_message_id", sa.BigInteger(), nullable=False),
        sa.Column("trigger_author_id", sa.BigInteger(), nullable=False),
        sa.Column("trigger_content", sa.Text(), nullable=False),
        sa.Column("reply_message_id", sa.BigInteger(), nullable=True),
        sa.Column("reply_content", sa.Text(), nullable=True),
        sa.Column("outcome", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("reply_deleted_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.Column("failure_kind", sa.String(), nullable=True),
        sa.Column("sent_requests", sa.Integer(), nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("config_version", sa.String(length=12), nullable=True),
        sa.Column("tool_calls", postgresql.JSONB(none_as_null=True, astext_type=sa.Text()), nullable=True),
        sa.Column("topic_id", sa.BigInteger(), nullable=True),
        sa.Column("analysis_excluded", sa.Boolean(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        schema="ai_chat",
    )
    op.create_index("ix_ai_message_log_at", "ai_message_log", ["at"], unique=False, schema="ai_chat")
    op.create_index(
        "ix_ai_message_log_guild_id_at", "ai_message_log", ["guild_id", "at"], unique=False, schema="ai_chat"
    )
    op.create_index(
        "ix_ai_message_log_unassigned",
        "ai_message_log",
        ["channel_id", "at"],
        unique=False,
        schema="ai_chat",
        postgresql_where=sa.text("topic_id IS NULL"),
    )
    op.create_table(
        "ai_proposal",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("created_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=False),
        sa.Column("guild_id", sa.BigInteger(), nullable=False),
        sa.Column("channel_id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("message_id", sa.BigInteger(), nullable=False),
        sa.Column("items", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("status", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("decided_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        schema="ai_chat",
    )
    op.create_index("ix_ai_proposal_message_id", "ai_proposal", ["message_id"], unique=False, schema="ai_chat")
    op.create_table(
        "ai_runtime_config",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("daily_token_limit", sa.Integer(), nullable=False),
        sa.Column("per_minute_limit", sa.Integer(), nullable=False),
        sa.Column("proactive_cooldown_seconds", sa.Integer(), nullable=False),
        sa.Column("daily_call_limit", sa.Integer(), nullable=False),
        sa.Column("updated_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_ai_runtime_config_single_row"),
        sa.PrimaryKeyConstraint("id"),
        schema="ai_chat",
    )
    op.create_table(
        "ai_safety_event",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=False),
        sa.Column("guild_id", sa.BigInteger(), nullable=False),
        sa.Column("channel_id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=True),
        sa.Column("kind", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("trigger_message_id", sa.BigInteger(), nullable=False),
        sa.Column("context", sa.Text(), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        schema="ai_chat",
    )
    op.create_index("ix_ai_safety_event_at", "ai_safety_event", ["at"], unique=False, schema="ai_chat")
    op.create_table(
        "ai_topic",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("guild_id", sa.BigInteger(), nullable=False),
        sa.Column("channel_id", sa.BigInteger(), nullable=False),
        sa.Column("started_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=False),
        sa.Column("ended_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=False),
        sa.Column("row_count", sa.Integer(), nullable=False),
        sa.Column("exchange_count", sa.Integer(), nullable=True),
        sa.Column("config_version", sa.String(length=12), nullable=True),
        sa.Column("mixed_version", sa.Boolean(), nullable=False),
        sa.Column("analyzer_version", sa.String(), nullable=True),
        sa.Column("status", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("next_attempt_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.Column("resolved", sa.String(), nullable=True),
        sa.Column("corrected", sa.Boolean(), nullable=True),
        sa.Column("dissatisfied", sa.Boolean(), nullable=True),
        sa.Column("category", sa.String(), nullable=True),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("analyzed_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        schema="ai_chat",
    )
    op.create_index("ix_ai_topic_ended_at", "ai_topic", ["ended_at"], unique=False, schema="ai_chat")
    op.create_index(
        "ix_ai_topic_guild_id_ended_at", "ai_topic", ["guild_id", "ended_at"], unique=False, schema="ai_chat"
    )
    op.create_table(
        "ai_usage_daily",
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("guild_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("user_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("calls", sa.Integer(), server_default="0", nullable=False),
        sa.Column("tokens", sa.Integer(), server_default="0", nullable=False),
        sa.Column("limited", sa.Integer(), server_default="0", nullable=False),
        sa.PrimaryKeyConstraint("day", "guild_id", "user_id"),
        schema="ai_chat",
    )
    op.create_table(
        "credential",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("type", sa.SmallInteger(), nullable=False),
        sa.Column("source", sa.SmallInteger(), nullable=False),
        sa.Column("source_seq", sa.Integer(), nullable=False),
        sa.Column("client_name", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        schema="credentials",
    )
    op.create_table(
        "dashboard_session",
        sa.Column("session_id", sa.String(), nullable=False),
        sa.Column("discord_user_id", sa.String(), nullable=True),
        sa.Column("twitch_user_id", sa.String(), nullable=True),
        sa.Column("twitch_login", sa.String(), nullable=True),
        sa.Column("twitch_name", sa.String(), nullable=True),
        sa.Column("twitch_avatar", sa.String(), nullable=True),
        sa.Column("login_method", sa.String(), server_default=sa.text("'discord'"), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("avatar", sa.String(), nullable=True),
        sa.Column("created_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=False),
        sa.Column("last_used_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=False),
        sa.Column("account_id", sa.UUID(), nullable=True),
        sa.Column("via_domalyze", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.CheckConstraint(
            "discord_user_id IS NOT NULL OR twitch_user_id IS NOT NULL OR (login_method = 'domalyze' AND account_id IS NOT NULL)",
            name="ck_dashboard_session_identity",
        ),
        sa.PrimaryKeyConstraint("session_id"),
        schema="credentials",
    )
    op.create_index(
        op.f("ix_credentials_dashboard_session_discord_user_id"),
        "dashboard_session",
        ["discord_user_id"],
        unique=False,
        schema="credentials",
    )
    op.create_index(
        "ix_dashboard_session_twitch_user_id",
        "dashboard_session",
        ["twitch_user_id"],
        unique=False,
        schema="credentials",
    )
    op.create_table(
        "role_save",
        sa.Column("role_id", sa.BigInteger(), nullable=False),
        sa.Column("role_name", sa.String(), nullable=True),
        sa.Column("created_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.PrimaryKeyConstraint("role_id"),
        schema="discord_users",
    )
    op.create_table(
        "role_save_member",
        sa.Column("discord_id", sa.BigInteger(), nullable=False),
        sa.Column("role_id", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("discord_id", "role_id"),
        schema="discord_users",
    )
    op.create_table(
        "twitch_point",
        sa.Column("twitch_id", sa.Integer(), nullable=False),
        sa.Column("broadcaster_id", sa.Integer(), nullable=False),
        sa.Column("point", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("twitch_id", "broadcaster_id"),
        schema="discord_users",
    )
    op.create_table(
        "user_account",
        sa.Column("main_account", sa.BigInteger(), nullable=False),
        sa.Column("alternate_account", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("main_account", "alternate_account"),
        schema="discord_users",
    )
    op.create_table(
        "user_bet",
        sa.Column("bet_id", sa.BigInteger(), nullable=False),
        sa.Column("discord_id", sa.BigInteger(), nullable=False),
        sa.Column("bet_option", sa.SmallInteger(), nullable=True),
        sa.Column("bet_amount", sa.Integer(), nullable=True),
        sa.Column("bet_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.PrimaryKeyConstraint("bet_id", "discord_id"),
        schema="discord_users",
    )
    op.create_table(
        "user_giveaway",
        sa.Column("giveaway_id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("user_weight", sa.Integer(), nullable=True),
        sa.Column("join_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.Column("is_winner", sa.Boolean(), nullable=True),
        sa.PrimaryKeyConstraint("giveaway_id", "user_id"),
        schema="discord_users",
    )
    op.create_table(
        "user_moderate",
        sa.Column("warning_id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("discord_id", sa.BigInteger(), nullable=True),
        sa.Column("moderate_type", sa.Integer(), nullable=True),
        sa.Column("moderate_user", sa.BigInteger(), nullable=True),
        sa.Column("create_guild", sa.BigInteger(), nullable=True),
        sa.Column("create_time", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.Column("reason", sa.String(), nullable=True),
        sa.Column("last_time", sa.Interval(), nullable=True),
        sa.Column("guild_only", sa.Boolean(), nullable=True),
        sa.Column("officially_given", sa.Boolean(), nullable=True),
        sa.PrimaryKeyConstraint("warning_id"),
        schema="discord_users",
    )
    op.create_table(
        "user_pet",
        sa.Column("discord_id", sa.BigInteger(), nullable=False),
        sa.Column("pet_species", sa.String(), nullable=True),
        sa.Column("pet_name", sa.String(), nullable=True),
        sa.Column("food", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("discord_id"),
        schema="discord_users",
    )
    op.create_table(
        "user_point",
        sa.Column("discord_id", sa.BigInteger(), nullable=False),
        sa.Column("stardust", sa.Integer(), nullable=True),
        sa.Column("point", sa.Integer(), nullable=True),
        sa.Column("rcoin", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("discord_id"),
        schema="discord_users",
    )
    op.create_table(
        "user_poll",
        sa.Column("poll_id", sa.Integer(), nullable=False),
        sa.Column("discord_id", sa.BigInteger(), nullable=False),
        sa.Column("vote_option", sa.Integer(), nullable=False),
        sa.Column("vote_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.Column("vote_magnification", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("poll_id", "discord_id", "vote_option"),
        schema="discord_users",
    )
    op.create_table(
        "guild_internal_configs",
        sa.Column("guild_id", sa.BigInteger(), nullable=False),
        sa.Column("enable_drive_share", sa.Boolean(), nullable=True),
        sa.Column("enable_mcserver", sa.Boolean(), nullable=True),
        sa.PrimaryKeyConstraint("guild_id"),
        schema="guilds",
    )
    op.create_table(
        "server_setting",
        sa.Column("guild_id", sa.BigInteger(), nullable=False),
        sa.Column("timeout_after_warning_times", sa.Integer(), nullable=True),
        sa.Column("voice_time_counter", sa.Boolean(), nullable=True),
        sa.Column("auto_timeout_enabled", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("auto_timeout_seconds", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("guild_id"),
        schema="guilds",
    )
    op.create_table(
        "application_form",
        sa.Column("form_id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("discord_id", sa.BigInteger(), nullable=True),
        sa.Column("content", sa.Text(), nullable=True),
        sa.Column("status", sa.SmallInteger(), nullable=True),
        sa.Column("submitted_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.Column("reviewed_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.Column("reviewer_id", sa.BigInteger(), nullable=True),
        sa.Column("review_comment", sa.Text(), nullable=True),
        sa.Column("change_vip_level", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("form_id"),
        schema="happycamp",
    )
    op.create_table(
        "quiz_record",
        sa.Column("record_id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("discord_id", sa.BigInteger(), nullable=True),
        sa.Column("quiz_id", sa.Integer(), nullable=True),
        sa.Column("score", sa.Integer(), nullable=True),
        sa.Column("taken_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.PrimaryKeyConstraint("record_id"),
        schema="happycamp",
    )
    op.create_table(
        "vip_channel",
        sa.Column("channel_id", sa.BigInteger(), nullable=False),
        sa.Column("vip_level", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("channel_id", "vip_level"),
        schema="happycamp",
    )
    op.create_table(
        "vip_info",
        sa.Column("discord_id", sa.BigInteger(), nullable=False),
        sa.Column("vip_level", sa.Integer(), nullable=True),
        sa.Column("vip_admin", sa.Boolean(), nullable=False),
        sa.Column("created_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.Column("updated_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.PrimaryKeyConstraint("discord_id"),
        schema="happycamp",
    )
    op.create_table(
        "apex_crafting_item",
        sa.Column("name_en", sa.String(), nullable=False),
        sa.Column("name_tw", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("name_en"),
        schema="lookups",
    )
    op.create_table(
        "apex_event",
        sa.Column("name_en", sa.String(), nullable=False),
        sa.Column("name_tw", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("name_en"),
        schema="lookups",
    )
    op.create_table(
        "apex_map",
        sa.Column("name_en", sa.String(), nullable=False),
        sa.Column("name_tw", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("name_en"),
        schema="lookups",
    )
    op.create_table(
        "discord_permission",
        sa.Column("name_en", sa.String(), nullable=False),
        sa.Column("name_tw", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("name_en"),
        schema="lookups",
    )
    op.create_table(
        "lol_champion",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name_tw", sa.String(), nullable=True),
        sa.Column("name_en", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        schema="lookups",
    )
    op.create_table(
        "lol_map",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name_tw", sa.String(), nullable=True),
        sa.Column("name_en", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        schema="lookups",
    )
    op.create_table(
        "lol_mod",
        sa.Column("name_en", sa.String(), nullable=False),
        sa.Column("name_tw", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("name_en"),
        schema="lookups",
    )
    op.create_table(
        "lol_road",
        sa.Column("name_en", sa.String(), nullable=False),
        sa.Column("name_tw", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("name_en"),
        schema="lookups",
    )
    op.create_table(
        "lol_rune",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name_tw", sa.String(), nullable=True),
        sa.Column("name_en", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        schema="lookups",
    )
    op.create_table(
        "lol_summoner_spell",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name_tw", sa.String(), nullable=True),
        sa.Column("name_en", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        schema="lookups",
    )
    op.create_table(
        "lol_type",
        sa.Column("name_en", sa.String(), nullable=False),
        sa.Column("name_tw", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("name_en"),
        schema="lookups",
    )
    op.create_table(
        "category_backup",
        sa.Column("category_id", sa.BigInteger(), nullable=False),
        sa.Column("name", sa.String(), nullable=True),
        sa.Column("created_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.Column("guild_id", sa.BigInteger(), nullable=True),
        sa.Column("description", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("category_id"),
        schema="stardb_backup",
    )
    op.create_table(
        "channel_backup",
        sa.Column("channel_id", sa.BigInteger(), nullable=False),
        sa.Column("name", sa.String(), nullable=True),
        sa.Column("created_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.Column("guild_id", sa.BigInteger(), nullable=True),
        sa.Column("category_id", sa.BigInteger(), nullable=True),
        sa.Column("description", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("channel_id"),
        schema="stardb_backup",
    )
    op.create_table(
        "guild_membership_events",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("guild_id", sa.BigInteger(), nullable=False),
        sa.Column("guild_name", sa.String(), nullable=True),
        sa.Column("event", sa.String(), nullable=False),
        sa.Column("member_count", sa.Integer(), nullable=True),
        sa.Column("at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=False),
        sa.Column("source", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        schema="stardb_backup",
    )
    op.create_index(
        "ix_guild_membership_events_guild_at",
        "guild_membership_events",
        ["guild_id", "at"],
        unique=False,
        schema="stardb_backup",
    )
    op.create_table(
        "message_backup",
        sa.Column("message_id", sa.BigInteger(), nullable=False),
        sa.Column("channel_id", sa.BigInteger(), nullable=False),
        sa.Column("content", sa.Text(), nullable=True),
        sa.Column("created_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.Column("author_id", sa.BigInteger(), nullable=True),
        sa.Column("description", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("message_id", "channel_id"),
        schema="stardb_backup",
    )
    op.create_table(
        "roles_backup",
        sa.Column("role_id", sa.BigInteger(), nullable=False),
        sa.Column("role_name", sa.String(), nullable=True),
        sa.Column("created_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.Column("guild_id", sa.BigInteger(), nullable=True),
        sa.Column("colour_r", sa.Integer(), nullable=True),
        sa.Column("colour_g", sa.Integer(), nullable=True),
        sa.Column("colour_b", sa.Integer(), nullable=True),
        sa.Column("description", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("role_id"),
        schema="stardb_backup",
    )
    op.create_table(
        "users_count_backup",
        sa.Column("record_date", sa.Date(), nullable=False),
        sa.Column("shard_id", sa.SmallInteger(), nullable=True),
        sa.Column("users_count", sa.Integer(), nullable=True),
        sa.Column("servers_count", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("record_date"),
        schema="stardb_backup",
    )
    op.create_table(
        "bet_data",
        sa.Column("bet_id", sa.BigInteger(), nullable=False),
        sa.Column("title", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("blue_title", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("pink_title", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("is_on", sa.Boolean(), nullable=False),
        sa.Column("created_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.PrimaryKeyConstraint("bet_id"),
        schema="stardb_basic",
    )
    op.create_table(
        "bot_runtime_config",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("activity", sa.String(), nullable=False),
        sa.Column(
            "updated_at",
            postgresql.TIMESTAMP(timezone=True, precision=0),
            server_default=sa.text("now()"),
            nullable=True,
        ),
        sa.PrimaryKeyConstraint("id"),
        schema="stardb_basic",
    )
    op.create_table(
        "community_info",
        sa.Column("id", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("type", sa.Integer(), nullable=False),
        sa.Column("username", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("display_name", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.PrimaryKeyConstraint("id", "type"),
        schema="stardb_basic",
    )
    op.create_table(
        "dynamic_channel",
        sa.Column("channel_id", sa.BigInteger(), nullable=False),
        sa.Column("creator_id", sa.BigInteger(), nullable=True),
        sa.Column("guild_id", sa.BigInteger(), nullable=True),
        sa.Column("password", sa.String(length=255), nullable=True),
        sa.PrimaryKeyConstraint("channel_id"),
        schema="stardb_basic",
    )
    op.create_table(
        "dynamic_voice_lobby",
        sa.Column("guild_id", sa.BigInteger(), nullable=False),
        sa.Column("channel_id", sa.BigInteger(), nullable=True),
        sa.Column("default_room_name", sa.String(length=255), nullable=True),
        sa.PrimaryKeyConstraint("guild_id"),
        schema="stardb_basic",
    )
    op.create_table(
        "giveaway_data",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("guild_id", sa.BigInteger(), nullable=True),
        sa.Column("channel_id", sa.BigInteger(), nullable=True),
        sa.Column("message_id", sa.BigInteger(), nullable=True),
        sa.Column("creator_id", sa.BigInteger(), nullable=True),
        sa.Column("prize_name", sa.String(), nullable=True),
        sa.Column("winner_count", sa.Integer(), nullable=True),
        sa.Column("created_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.Column("end_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.Column("is_on", sa.Boolean(), nullable=True),
        sa.Column("description", sa.String(length=255), nullable=True),
        sa.Column("redraw_count", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        schema="stardb_basic",
    )
    op.create_table(
        "memorial_days",
        sa.Column("day_id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("discord_id", sa.BigInteger(), nullable=True),
        sa.Column("target_date", sa.Date(), nullable=False),
        sa.Column("name", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.PrimaryKeyConstraint("day_id"),
        schema="stardb_basic",
    )
    op.create_table(
        "notify_channel",
        sa.Column("guild_id", sa.BigInteger(), nullable=False),
        sa.Column("notify_type", sa.Integer(), nullable=False),
        sa.Column("channel_id", sa.BigInteger(), nullable=True),
        sa.Column("role_id", sa.BigInteger(), nullable=True),
        sa.Column("message", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.PrimaryKeyConstraint("guild_id", "notify_type"),
        schema="stardb_basic",
    )
    op.create_table(
        "notify_community",
        sa.Column("notify_type", sa.Integer(), nullable=False),
        sa.Column("community_id", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("community_type", sa.Integer(), nullable=False),
        sa.Column("guild_id", sa.BigInteger(), nullable=False),
        sa.Column("channel_id", sa.BigInteger(), nullable=True),
        sa.Column("role_id", sa.BigInteger(), nullable=True),
        sa.Column("message", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.PrimaryKeyConstraint("notify_type", "community_id", "community_type", "guild_id"),
        schema="stardb_basic",
    )
    op.create_table(
        "poll_data",
        sa.Column("poll_id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("title", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("creator_id", sa.BigInteger(), nullable=True),
        sa.Column("created_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.Column("guild_id", sa.BigInteger(), nullable=True),
        sa.Column("message_id", sa.BigInteger(), nullable=True),
        sa.Column("end_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.Column("number_of_user_votes", sa.Integer(), nullable=True),
        sa.Column("ban_alternate_account_voting", sa.Boolean(), nullable=True),
        sa.Column("show_name", sa.Boolean(), nullable=True),
        sa.Column("check_results_in_advance", sa.Boolean(), nullable=True),
        sa.Column("results_only_initiator", sa.Boolean(), nullable=True),
        sa.Column("can_change_vote", sa.Boolean(), nullable=True),
        sa.Column("channel_id", sa.BigInteger(), nullable=True),
        sa.Column("deadline", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.Column("message_failure", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.PrimaryKeyConstraint("poll_id"),
        schema="stardb_basic",
    )
    op.create_table(
        "poll_options",
        sa.Column("poll_id", sa.Integer(), nullable=False),
        sa.Column("option_id", sa.Integer(), nullable=False),
        sa.Column("option_name", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.PrimaryKeyConstraint("poll_id", "option_id"),
        schema="stardb_basic",
    )
    op.create_table(
        "poll_role",
        sa.Column("poll_id", sa.Integer(), nullable=False),
        sa.Column("role_id", sa.BigInteger(), nullable=False),
        sa.Column("is_only_role", sa.Boolean(), nullable=False),
        sa.Column("role_magnification", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("poll_id", "role_id"),
        schema="stardb_basic",
    )
    op.create_table(
        "push_record",
        sa.Column("channel_id", sa.String(length=255), nullable=False),
        sa.Column("push_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.Column("expire_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.Column("secret", sa.String(length=255), nullable=True),
        sa.PrimaryKeyConstraint("channel_id"),
        schema="stardb_basic",
    )
    op.create_table(
        "ticket_channel",
        sa.Column("channel_id", sa.BigInteger(), nullable=False),
        sa.Column("guild_id", sa.BigInteger(), nullable=True),
        sa.Column("creator_id", sa.BigInteger(), nullable=True),
        sa.Column("created_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.Column("closed_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.Column("closer_id", sa.BigInteger(), nullable=True),
        sa.Column("view_message_id", sa.BigInteger(), nullable=True),
        sa.Column("lobby_channel_id", sa.BigInteger(), nullable=True),
        sa.Column("number", sa.Integer(), nullable=True),
        sa.Column("locked_overwrites_json", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("channel_id"),
        schema="stardb_basic",
    )
    op.create_table(
        "ticket_channel_lobby",
        sa.Column("channel_id", sa.BigInteger(), nullable=False),
        sa.Column("category_id", sa.BigInteger(), nullable=True),
        sa.Column("guild_id", sa.BigInteger(), nullable=True),
        sa.Column("message_id", sa.BigInteger(), nullable=True),
        sa.Column("ticket_category_id", sa.BigInteger(), nullable=True),
        sa.Column("name_prefix", sa.String(length=20), server_default="ticket", nullable=False),
        sa.Column("one_per_user", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("max_open", sa.Integer(), nullable=True),
        sa.Column("next_number", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("content_json", sa.Text(), nullable=True),
        sa.Column("button_label", sa.String(length=80), nullable=True),
        sa.Column("button_emoji", sa.String(length=100), nullable=True),
        sa.Column("removed_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.PrimaryKeyConstraint("channel_id"),
        schema="stardb_basic",
    )
    op.create_table(
        "ticket_lobby_manager_role",
        sa.Column("lobby_channel_id", sa.BigInteger(), nullable=False),
        sa.Column("role_id", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("lobby_channel_id", "role_id"),
        schema="stardb_basic",
    )
    op.create_table(
        "twitch_automod_block",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("twitch_id", sa.BigInteger(), nullable=False),
        sa.Column("at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=False),
        sa.Column("source_kind", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("source_key", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("text", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("reason", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        schema="stardb_basic",
    )
    op.create_index(
        "ix_twitch_automod_block_twitch_id_at",
        "twitch_automod_block",
        ["twitch_id", "at"],
        unique=False,
        schema="stardb_basic",
    )
    op.create_table(
        "twitch_bot_join_channel",
        sa.Column("twitch_id", sa.Integer(), nullable=False),
        sa.Column("action_channel_id", sa.BigInteger(), nullable=True),
        sa.Column("point_name", sa.String(length=255), nullable=True),
        sa.Column("state", sa.String(), server_default=sa.text("'inactive'"), nullable=False),
        sa.Column("login", sa.String(), nullable=True),
        sa.Column("display_name", sa.String(), nullable=True),
        sa.Column("avatar_url", sa.String(), nullable=True),
        sa.Column("first_seen_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.Column("action_guild_id", sa.BigInteger(), nullable=True),
        sa.Column("banned_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.Column("banned_reason", sa.String(), nullable=True),
        sa.Column("mod_collab_enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.PrimaryKeyConstraint("twitch_id"),
        schema="stardb_basic",
    )
    op.create_table(
        "twitch_channel_audit",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("twitch_id", sa.BigInteger(), nullable=False),
        sa.Column("at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=False),
        sa.Column("actor_platform", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("actor_id", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("actor_name", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("source", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("target_kind", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("target_key", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("action", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("before", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("after", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        schema="stardb_basic",
    )
    op.create_index(
        "ix_twitch_channel_audit_twitch_id_at",
        "twitch_channel_audit",
        ["twitch_id", "at"],
        unique=False,
        schema="stardb_basic",
    )
    op.create_table(
        "twitch_chat_command",
        sa.Column("twitch_id", sa.Integer(), nullable=False),
        sa.Column("name", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("response", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("aliases", postgresql.ARRAY(sa.String()), server_default=sa.text("'{}'"), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("global_cooldown", sa.Integer(), server_default=sa.text("30"), nullable=False),
        sa.Column("user_cooldown", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("permission", sa.String(), server_default=sa.text("'everyone'"), nullable=False),
        sa.Column("use_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "updated_at",
            postgresql.TIMESTAMP(timezone=True, precision=0),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("builtin_conflict", sa.JSON(none_as_null=True), nullable=True),
        sa.PrimaryKeyConstraint("twitch_id", "name"),
        schema="stardb_basic",
    )
    op.create_table(
        "twitch_enforcement_log",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("twitch_id", sa.BigInteger(), nullable=False),
        sa.Column("at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("user_login", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("user_name", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("filter", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("strike", sa.Integer(), nullable=False),
        sa.Column("action", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("duration", sa.Integer(), nullable=True),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("status", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("lifted_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        schema="stardb_basic",
    )
    op.create_index(
        "ix_twitch_enforcement_log_twitch_id_at",
        "twitch_enforcement_log",
        ["twitch_id", "at"],
        unique=False,
        schema="stardb_basic",
    )
    op.create_table(
        "twitch_event_response",
        sa.Column("twitch_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("event_kind", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("template", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column(
            "updated_at",
            postgresql.TIMESTAMP(timezone=True, precision=0),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("twitch_id", "event_kind"),
        schema="stardb_basic",
    )
    op.create_table(
        "twitch_moderation_filter",
        sa.Column("twitch_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("kind", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("exempt_level", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("params", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("stages", postgresql.JSONB(none_as_null=True, astext_type=sa.Text()), nullable=True),
        sa.Column("notice", sa.Text(), nullable=True),
        sa.Column("silent", sa.Boolean(), nullable=False),
        sa.Column(
            "updated_at",
            postgresql.TIMESTAMP(timezone=True, precision=0),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("twitch_id", "kind"),
        schema="stardb_basic",
    )
    op.create_table(
        "twitch_moderation_setting",
        sa.Column("twitch_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("stages", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("strike_reset_minutes", sa.Integer(), nullable=False),
        sa.Column("raid_pause_seconds", sa.Integer(), nullable=False),
        sa.Column("permit_seconds", sa.Integer(), nullable=False),
        sa.Column(
            "updated_at",
            postgresql.TIMESTAMP(timezone=True, precision=0),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("twitch_id"),
        schema="stardb_basic",
    )
    op.create_table(
        "twitch_regular",
        sa.Column("twitch_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("user_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("user_login", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("user_name", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True, precision=0),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("twitch_id", "user_id"),
        schema="stardb_basic",
    )
    op.create_table(
        "twitch_timer",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("twitch_id", sa.BigInteger(), nullable=False),
        sa.Column("message", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("interval_minutes", sa.Integer(), nullable=False),
        sa.Column("min_chat_lines", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column(
            "updated_at",
            postgresql.TIMESTAMP(timezone=True, precision=0),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        schema="stardb_basic",
    )
    op.create_index(
        op.f("ix_stardb_basic_twitch_timer_twitch_id"),
        "twitch_timer",
        ["twitch_id"],
        unique=False,
        schema="stardb_basic",
    )
    op.create_table(
        "user_ip_details",
        sa.Column("ip", postgresql.CIDR(), nullable=False),
        sa.Column("last_seen", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.Column("discord_id", sa.BigInteger(), nullable=True),
        sa.Column("address", sa.String(), nullable=True),
        sa.Column("mac", postgresql.MACADDR(), nullable=True),
        sa.Column("name", sa.String(), nullable=True),
        sa.Column("registration_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.PrimaryKeyConstraint("ip"),
        schema="stardb_basic",
    )
    op.create_table(
        "voice_time",
        sa.Column("discord_id", sa.BigInteger(), nullable=False),
        sa.Column("guild_id", sa.BigInteger(), nullable=False),
        sa.Column("total_minute", sa.Interval(), nullable=True),
        sa.PrimaryKeyConstraint("discord_id", "guild_id"),
        schema="stardb_basic",
    )
    op.create_table(
        "website_link_click",
        sa.Column("week_start", sa.Date(), nullable=False),
        sa.Column("count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.PrimaryKeyConstraint("week_start"),
        schema="stardb_basic",
    )
    op.create_table(
        "website_weekly_activity",
        sa.Column("week_start", sa.Date(), nullable=False),
        sa.Column("discord_id", sa.BigInteger(), nullable=False),
        sa.Column("linked", sa.Boolean(), nullable=True),
        sa.PrimaryKeyConstraint("week_start", "discord_id"),
        schema="stardb_basic",
    )
    op.create_table(
        "community_cache",
        sa.Column("notify_type", sa.Integer(), nullable=False),
        sa.Column("community_id", sa.String(), nullable=False),
        sa.Column("value", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.PrimaryKeyConstraint("notify_type", "community_id"),
        schema="stardb_cache",
    )
    op.create_table(
        "lol_game_cache",
        sa.Column("puuid", sa.String(), nullable=False),
        sa.Column("newest_game_time", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.PrimaryKeyConstraint("puuid"),
        schema="stardb_cache",
    )
    op.create_table(
        "notify_cache",
        sa.Column("notify_type", sa.Integer(), nullable=False),
        sa.Column("value", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.PrimaryKeyConstraint("notify_type"),
        schema="stardb_cache",
    )
    op.create_table(
        "youtube_cache",
        sa.Column("video_id", sa.String(), nullable=False),
        sa.Column("scheduled_live_start", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.PrimaryKeyConstraint("video_id"),
        schema="stardb_cache",
    )
    op.create_table(
        "discord_registrations",
        sa.Column("registrations_id", sa.Integer(), nullable=False),
        sa.Column("guild_id", sa.BigInteger(), nullable=True),
        sa.Column("role_id", sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint("registrations_id"),
        schema="stardb_idbase",
    )
    op.create_table(
        "party_datas",
        sa.Column("party_id", sa.Integer(), nullable=False),
        sa.Column("party_name", sa.String(), nullable=True),
        sa.Column("role_id", sa.BigInteger(), nullable=True),
        sa.Column("creator_id", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.Date(), nullable=True),
        sa.PrimaryKeyConstraint("party_id"),
        schema="stardb_idbase",
    )
    op.create_table(
        "trpg_abilities",
        sa.Column("ability_id", sa.Integer(), nullable=False),
        sa.Column("ability_name", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("ability_id"),
        schema="stardb_idbase",
    )
    op.create_table(
        "trpg_characters",
        sa.Column("discord_id", sa.BigInteger(), nullable=False),
        sa.Column("character_name", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("discord_id"),
        schema="stardb_idbase",
    )
    op.create_table(
        "trpg_storyplots",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(), nullable=True),
        sa.Column("content", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        schema="stardb_idbase",
    )
    op.create_table(
        "warning_type",
        sa.Column("id", sa.SmallInteger(), nullable=False),
        sa.Column("name", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        schema="stardb_idbase",
    )
    op.create_table(
        "rpg_player",
        sa.Column("discord_id", sa.BigInteger(), nullable=False),
        sa.Column("name", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("money", sa.Integer(), nullable=False),
        sa.Column("health", sa.Integer(), nullable=False),
        sa.Column("stress", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("discord_id"),
        schema="stardb_rpg",
    )
    op.create_table(
        "discord_identity",
        sa.Column("discord_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("is_formal", sa.Boolean(), nullable=False),
        sa.Column("username", sa.String(), nullable=True),
        sa.Column("roles", postgresql.ARRAY(sa.String()), server_default="{}", nullable=False),
        sa.Column("suspended", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("checked_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=False),
        sa.PrimaryKeyConstraint("discord_id"),
        schema="users",
    )
    op.create_index(
        op.f("ix_users_discord_identity_user_id"), "discord_identity", ["user_id"], unique=False, schema="users"
    )
    op.create_table(
        "drive_share",
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("gmail", sa.String(), nullable=False),
        sa.Column("share_id", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("user_id"),
        schema="users",
    )
    op.create_table(
        "linked_account",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("platform", sa.SmallInteger(), nullable=False),
        sa.Column("external_id", sa.String(), nullable=False),
        sa.Column("display_name", sa.String(), nullable=True),
        sa.Column("platform_data", sa.JSON(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("platform", "external_id", name="unique_linked_platform_account"),
        sa.UniqueConstraint("user_id", "platform", name="unique_linked_user_platform"),
        schema="users",
    )
    op.create_index(
        op.f("ix_users_linked_account_external_id"), "linked_account", ["external_id"], unique=False, schema="users"
    )
    op.create_index(
        op.f("ix_users_linked_account_platform"), "linked_account", ["platform"], unique=False, schema="users"
    )
    op.create_index(
        op.f("ix_users_linked_account_user_id"), "linked_account", ["user_id"], unique=False, schema="users"
    )
    op.create_table(
        "music_playlist",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True, precision=0),
            server_default=sa.text("now()"),
            nullable=True,
        ),
        sa.Column("version", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "name", name="unique_user_playlist_name"),
        schema="users",
    )
    op.create_index(
        op.f("ix_users_music_playlist_user_id"), "music_playlist", ["user_id"], unique=False, schema="users"
    )
    op.create_table(
        "netbird_binding",
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("group_id", sa.String(), nullable=True),
        sa.Column("group_name", sa.String(), nullable=True),
        sa.Column("last_setup_key_id", sa.String(), nullable=True),
        sa.Column("created_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.Column("updated_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.PrimaryKeyConstraint("user_id"),
        schema="users",
    )
    op.create_table(
        "public_profile",
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("sections", postgresql.ARRAY(sa.String()), server_default=sa.text("'{}'"), nullable=False),
        sa.PrimaryKeyConstraint("user_id"),
        schema="users",
    )
    op.create_table(
        "access_token",
        sa.Column("credential_id", sa.Integer(), nullable=False),
        sa.Column("access_token", sa.String(), nullable=False),
        sa.Column("expires_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.ForeignKeyConstraint(
            ["credential_id"],
            ["credentials.credential.id"],
        ),
        sa.PrimaryKeyConstraint("credential_id"),
        schema="credentials",
    )
    op.create_table(
        "id_secret",
        sa.Column("credential_id", sa.Integer(), nullable=False),
        sa.Column("client_id", sa.String(), nullable=False),
        sa.Column("client_secret", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(
            ["credential_id"],
            ["credentials.credential.id"],
        ),
        sa.PrimaryKeyConstraint("credential_id"),
        sa.UniqueConstraint("client_id"),
        schema="credentials",
    )
    op.create_table(
        "oauth_client",
        sa.Column("credential_id", sa.Integer(), nullable=False),
        sa.Column("client_id", sa.String(), nullable=False),
        sa.Column("client_secret", sa.String(), nullable=False),
        sa.Column("redirect_uri", sa.String(), nullable=False),
        sa.Column("callback_uri", sa.String(), nullable=True),
        sa.Column("grant_types", sa.String(), nullable=True),
        sa.Column("default_scopes", postgresql.ARRAY(sa.String()), nullable=True),
        sa.ForeignKeyConstraint(
            ["credential_id"],
            ["credentials.credential.id"],
        ),
        sa.PrimaryKeyConstraint("credential_id"),
        schema="credentials",
    )
    op.create_table(
        "websub_config",
        sa.Column("credential_id", sa.Integer(), nullable=False),
        sa.Column("callback_uri", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("hub_secret", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.ForeignKeyConstraint(
            ["credential_id"],
            ["credentials.credential.id"],
        ),
        sa.PrimaryKeyConstraint("credential_id"),
        schema="credentials",
    )
    op.create_table(
        "user_discord",
        sa.Column("discord_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("max_sign_consecutive_days", sa.Integer(), nullable=True),
        sa.Column("meatball_times", sa.Integer(), nullable=True),
        sa.Column("guaranteed", sa.Integer(), nullable=True),
        sa.Column("registrations_id", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(
            ["registrations_id"],
            ["stardb_idbase.discord_registrations.registrations_id"],
        ),
        sa.PrimaryKeyConstraint("discord_id"),
        schema="discord_users",
    )
    op.create_table(
        "user_party",
        sa.Column("discord_id", sa.BigInteger(), nullable=False),
        sa.Column("party_id", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["party_id"],
            ["stardb_idbase.party_datas.party_id"],
        ),
        sa.PrimaryKeyConstraint("discord_id", "party_id"),
        schema="discord_users",
    )
    op.create_table(
        "role_user_backup",
        sa.Column("role_id", sa.BigInteger(), nullable=False),
        sa.Column("discord_id", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(
            ["role_id"],
            ["stardb_backup.roles_backup.role_id"],
        ),
        sa.PrimaryKeyConstraint("role_id", "discord_id"),
        schema="stardb_backup",
    )
    op.create_table(
        "trpg_character_abilities",
        sa.Column("discord_id", sa.BigInteger(), nullable=False),
        sa.Column("ability_id", sa.Integer(), nullable=False),
        sa.Column("san_lower_limit", sa.Integer(), nullable=True),
        sa.Column("value", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(
            ["ability_id"],
            ["stardb_idbase.trpg_abilities.ability_id"],
        ),
        sa.ForeignKeyConstraint(
            ["discord_id"],
            ["stardb_idbase.trpg_characters.discord_id"],
        ),
        sa.PrimaryKeyConstraint("discord_id", "ability_id"),
        schema="stardb_idbase",
    )
    op.create_table(
        "trpg_plot_options",
        sa.Column("plot_id", sa.Integer(), nullable=False),
        sa.Column("option_id", sa.Integer(), nullable=False),
        sa.Column("option_title", sa.String(), nullable=True),
        sa.Column("lead_to_plot", sa.Integer(), nullable=True),
        sa.Column("check_ability", sa.Integer(), nullable=True),
        sa.Column("san_check_fall_dice", sa.String(), nullable=True),
        sa.Column("success_plot", sa.Integer(), nullable=True),
        sa.Column("fail_plot", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(
            ["plot_id"],
            ["stardb_idbase.trpg_storyplots.id"],
        ),
        sa.PrimaryKeyConstraint("plot_id", "option_id"),
        schema="stardb_idbase",
    )
    op.create_table(
        "music_playlist_source",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("playlist_id", sa.Integer(), nullable=False),
        sa.Column("url", sa.String(), nullable=False),
        sa.Column("title", sa.String(), nullable=True),
        sa.Column(
            "synced_at",
            postgresql.TIMESTAMP(timezone=True, precision=0),
            server_default=sa.text("now()"),
            nullable=True,
        ),
        sa.ForeignKeyConstraint(["playlist_id"], ["users.music_playlist.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("playlist_id", "url", name="unique_playlist_source_url"),
        schema="users",
    )
    op.create_index(
        op.f("ix_users_music_playlist_source_playlist_id"),
        "music_playlist_source",
        ["playlist_id"],
        unique=False,
        schema="users",
    )
    op.create_table(
        "oauth_token",
        sa.Column("user_id", sa.String(), nullable=False),
        sa.Column("client_credential_id", sa.Integer(), nullable=False),
        sa.Column("access_token", sa.String(), nullable=True),
        sa.Column("refresh_token", sa.String(), nullable=True),
        sa.Column("scope", postgresql.ARRAY(sa.String()), nullable=True),
        sa.Column("expires_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.Column("refresh_failed_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.ForeignKeyConstraint(
            ["client_credential_id"],
            ["credentials.oauth_client.credential_id"],
        ),
        sa.PrimaryKeyConstraint("user_id", "client_credential_id"),
        schema="credentials",
    )
    op.create_table(
        "websub_instance",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("config_id", sa.Integer(), nullable=False),
        sa.Column("topic", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("lease_seconds", sa.Integer(), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("hub_mode", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("status", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("hub_challenge", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.ForeignKeyConstraint(
            ["config_id"],
            ["credentials.websub_config.credential_id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        schema="credentials",
    )
    op.create_table(
        "music_playlist_song",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("playlist_id", sa.Integer(), nullable=False),
        sa.Column("source_id", sa.Integer(), nullable=True),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("url", sa.String(), nullable=False),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("duration", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(["playlist_id"], ["users.music_playlist.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["source_id"], ["users.music_playlist_source.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        schema="users",
    )
    op.create_index(
        op.f("ix_users_music_playlist_song_playlist_id"),
        "music_playlist_song",
        ["playlist_id"],
        unique=False,
        schema="users",
    )
    op.create_index(
        op.f("ix_users_music_playlist_song_source_id"),
        "music_playlist_song",
        ["source_id"],
        unique=False,
        schema="users",
    )
    op.create_table(
        "invite_record",
        sa.Column("invited_user", sa.BigInteger(), nullable=False),
        sa.Column("invite_guild", sa.BigInteger(), nullable=False),
        sa.Column("inviter_user", sa.BigInteger(), nullable=False),
        sa.Column("invite_time", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=True),
        sa.Column("invite_code", sa.String(length=255), nullable=True),
        sa.PrimaryKeyConstraint("invited_user", "invite_guild", "inviter_user"),
        schema="stardb_basic",
    )
    op.create_table(
        "reaction_role",
        sa.Column("message_id", sa.BigInteger(), nullable=False),
        sa.Column("role_id", sa.BigInteger(), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=True),
        sa.Column("description", sa.String(length=255), nullable=True),
        sa.Column("emoji", sa.String(length=255), nullable=True),
        sa.Column("style", sa.SmallInteger(), nullable=True),
        sa.Column("position", sa.SmallInteger(), nullable=False),
        sa.PrimaryKeyConstraint("message_id", "role_id"),
        schema="stardb_basic",
    )
    op.create_table(
        "reaction_role_message",
        sa.Column("guild_id", sa.BigInteger(), nullable=False),
        sa.Column("channel_id", sa.BigInteger(), nullable=False),
        sa.Column("message_id", sa.BigInteger(), nullable=False),
        sa.Column("content_json", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("guild_id", "channel_id", "message_id"),
        schema="stardb_basic",
    )
    op.create_table(
        "users",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("age", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        schema="stardb_basic",
    )
    op.create_table(
        "posts",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("content", sa.String(), nullable=False),
        sa.Column("created_at", postgresql.TIMESTAMP(precision=0), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["stardb_basic.users.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        schema="stardb_basic",
    )


def downgrade() -> None:
    raise NotImplementedError("baseline 不提供降版：會刪掉所有資料表")
