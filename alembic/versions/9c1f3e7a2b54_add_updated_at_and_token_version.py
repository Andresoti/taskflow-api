"""Add updated_at timestamps and a per-user access-token version.

Revision ID: 9c1f3e7a2b54
Revises: 4b6d2c8a190f
"""

from alembic import op
import sqlalchemy as sa


revision = "9c1f3e7a2b54"
down_revision = "4b6d2c8a190f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("projects", "tasks"):
        op.add_column(
            table,
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=True),
        )
        # Existing rows were last changed no later than their creation as far as we know.
        op.execute(sa.text(f"UPDATE {table} SET updated_at = created_at"))
        op.alter_column(table, "updated_at", nullable=False)
    op.add_column("users", sa.Column("token_version", sa.Integer(), server_default="0", nullable=False))


def downgrade() -> None:
    op.drop_column("users", "token_version")
    for table in ("tasks", "projects"):
        op.drop_column(table, "updated_at")
