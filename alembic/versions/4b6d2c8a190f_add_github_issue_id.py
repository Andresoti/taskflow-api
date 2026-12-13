"""Add an optional GitHub source id with per-project duplicate protection.

Revision ID: 4b6d2c8a190f
Revises: e256c74560c6
"""

from alembic import op
import sqlalchemy as sa


revision = "4b6d2c8a190f"
down_revision = "e256c74560c6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("github_issue_id", sa.BigInteger(), nullable=True))
    op.create_unique_constraint("uq_tasks_project_github_issue", "tasks", ["project_id", "github_issue_id"])


def downgrade() -> None:
    op.drop_constraint("uq_tasks_project_github_issue", "tasks", type_="unique")
    op.drop_column("tasks", "github_issue_id")
