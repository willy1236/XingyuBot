"""dashboard session oidc sid

Revision ID: b7d2c41a9e05
Revises: 8160055e31f6
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "b7d2c41a9e05"
down_revision: str | None = "8160055e31f6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("dashboard_session", sa.Column("oidc_sid", sa.String(), nullable=True), schema="credentials")
    op.create_index(
        op.f("ix_credentials_dashboard_session_oidc_sid"),
        "dashboard_session",
        ["oidc_sid"],
        unique=False,
        schema="credentials",
    )
    op.create_table(
        "revoked_oidc_sid",
        sa.Column("oidc_sid", sa.String(), nullable=False),
        sa.Column("expires_at", postgresql.TIMESTAMP(timezone=True, precision=0), nullable=False),
        sa.PrimaryKeyConstraint("oidc_sid"),
        schema="credentials",
    )
    # 沒有 sid 的析域 session 收不到登出事件，刪掉讓使用者重新登入。無法復原
    op.execute("DELETE FROM credentials.dashboard_session WHERE via_domalyze")


def downgrade() -> None:
    op.drop_table("revoked_oidc_sid", schema="credentials")
    op.drop_index(
        op.f("ix_credentials_dashboard_session_oidc_sid"), table_name="dashboard_session", schema="credentials"
    )
    op.drop_column("dashboard_session", "oidc_sid", schema="credentials")
