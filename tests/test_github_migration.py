"""Schema checks for the additive GitHub source identifier migration."""

import importlib.util
import io
from pathlib import Path
import unittest

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import BigInteger, UniqueConstraint

from app.models import Task


ROOT = Path(__file__).resolve().parents[1]
MIGRATION_PATH = ROOT / "alembic/versions/4b6d2c8a190f_add_github_issue_id.py"


def render(direction: str) -> str:
    spec = importlib.util.spec_from_file_location("github_migration", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    output = io.StringIO()
    context = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output})
    with Operations.context(context):
        getattr(module, direction)()
    return output.getvalue()


class GitHubMigrationTests(unittest.TestCase):
    def test_model_has_nullable_bigint_source_id_and_per_project_uniqueness(self) -> None:
        column = Task.__table__.c.github_issue_id
        self.assertTrue(column.nullable)
        self.assertIsInstance(column.type, BigInteger)
        unique = [constraint for constraint in Task.__table__.constraints if isinstance(constraint, UniqueConstraint)]
        self.assertTrue(any([column.name for column in constraint.columns] == ["project_id", "github_issue_id"] for constraint in unique))

    def test_upgrade_adds_source_id_and_unique_constraint_without_recreating_tasks(self) -> None:
        sql = render("upgrade")
        self.assertIn("ADD COLUMN github_issue_id BIGINT", sql)
        self.assertIn("UNIQUE (project_id, github_issue_id)", sql)
        self.assertNotIn("DROP TABLE", sql)
        self.assertNotIn("CREATE TABLE", sql)

    def test_downgrade_removes_constraint_before_source_column(self) -> None:
        sql = render("downgrade")
        self.assertLess(sql.index("DROP CONSTRAINT uq_tasks_project_github_issue"), sql.index("DROP COLUMN github_issue_id"))
        self.assertNotIn("DROP TABLE", sql)


if __name__ == "__main__":
    unittest.main()
