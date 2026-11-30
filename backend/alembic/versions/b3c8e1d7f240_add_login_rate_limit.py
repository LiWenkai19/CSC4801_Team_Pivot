"""Persist login IP quotas without changing existing accounts or sessions."""

from alembic import op
import sqlalchemy as sa

revision = "b3c8e1d7f240"
down_revision = "9d6e1a4b2c30"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "login_rate_limit",
        sa.Column("client_hash", sa.String(length=64), primary_key=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("attempts > 0", name="ck_login_rate_limit_attempts"),
    )
    op.create_index("ix_login_rate_limit_expires_at", "login_rate_limit", ["expires_at"])


def downgrade():
    op.drop_index("ix_login_rate_limit_expires_at", table_name="login_rate_limit")
    op.drop_table("login_rate_limit")
