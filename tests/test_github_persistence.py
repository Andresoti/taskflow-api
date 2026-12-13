"""Real PostgreSQL migration/data and concurrent duplicate-import checks."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import threading
import unittest
import uuid
from unittest.mock import patch

from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert

from app.models import Task, TaskStatus
from tests.api_test_case import PostgreSQLApiTestCase


class GitHubPersistenceTests(PostgreSQLApiTestCase):
    def migrate_test_database(self, direction: str, revision: str) -> None:
        config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
        with self.engine.begin() as connection:
            # Check the exact connection Alembic will receive, not an ambient URL.
            if connection.dialect.name != "postgresql" or connection.scalar(text("SELECT current_database()")) != "taskflow_auth_test":
                raise RuntimeError("Refusing migration outside the verified test database")
            config.attributes["connection"] = connection
            # Use a deliberately different application URL to prove it is ignored.
            from app.core.config import settings

            with patch.object(settings, "database_url", "postgresql+psycopg2://unused.invalid/unverified"), patch("sqlalchemy.create_engine", side_effect=AssertionError("Migration attempted an unverified engine")):
                getattr(command, direction)(config, revision)

    def seed_project(self) -> tuple[int, int]:
        with self.engine.begin() as connection:
            user_id = connection.scalar(text("INSERT INTO users (email, hashed_password) VALUES (:email, 'synthetic-unused-hash') RETURNING id"), {"email": f"persistence-{uuid.uuid4().hex}@example.com"})
            project_id = connection.scalar(text("INSERT INTO projects (name, owner_id) VALUES ('Persistence test', :owner) RETURNING id"), {"owner": user_id})
        return user_id, project_id

    def test_additive_migration_round_trip_preserves_task_data(self) -> None:
        user_id, project_id = self.seed_project()
        try:
            with self.engine.begin() as connection:
                task_id = connection.scalar(text("INSERT INTO tasks (title, description, status, project_id, github_issue_id) VALUES ('Existing task', 'Keep this text', 'pending', :project, :source) RETURNING id"), {"project": project_id, "source": 2**40})
                before = connection.execute(text("SELECT id, title, description, status, project_id, created_at FROM tasks WHERE id = :id"), {"id": task_id}).one()
            self.migrate_test_database("downgrade", "e256c74560c6")
            with self.engine.connect() as connection:
                self.assertEqual(connection.execute(text("SELECT id, title, description, status, project_id, created_at FROM tasks WHERE id = :id"), {"id": task_id}).one(), before)
            self.migrate_test_database("upgrade", "head")
            with self.engine.connect() as connection:
                self.assertEqual(connection.execute(text("SELECT id, title, description, status, project_id, created_at FROM tasks WHERE id = :id"), {"id": task_id}).one(), before)
                self.assertIsNone(connection.scalar(text("SELECT github_issue_id FROM tasks WHERE id = :id"), {"id": task_id}))
                # Multiple local tasks with a null source remain valid after upgrade.
            with self.engine.begin() as connection:
                connection.execute(text("INSERT INTO tasks (title, status, project_id) VALUES ('Local one', 'pending', :project), ('Local two', 'pending', :project)"), {"project": project_id})
        finally:
            self.migrate_test_database("upgrade", "head")
            with self.engine.begin() as connection:
                connection.execute(text("DELETE FROM users WHERE id = :id"), {"id": user_id})

    def test_concurrent_import_inserts_one_task_without_duplicate_errors(self) -> None:
        user_id, project_id = self.seed_project()
        barrier = threading.Barrier(2)

        def insert_once() -> int:
            with self.engine.begin() as connection:
                connection.execute(text("SET LOCAL statement_timeout = '10s'"))
                barrier.wait(timeout=5)
                result = connection.execute(insert(Task).values(
                    title="Concurrent issue", project_id=project_id,
                    github_issue_id=2**40, status=TaskStatus.pending,
                ).on_conflict_do_nothing(constraint="uq_tasks_project_github_issue").returning(Task.id))
                return len(result.all())

        try:
            with ThreadPoolExecutor(max_workers=2) as executor:
                futures = [executor.submit(insert_once) for _ in range(2)]
                results = [future.result(timeout=15) for future in futures]
            self.assertEqual(sorted(results), [0, 1])
            with self.engine.connect() as connection:
                self.assertEqual(connection.scalar(text("SELECT count(*) FROM tasks WHERE project_id = :project AND github_issue_id = :source"), {"project": project_id, "source": 2**40}), 1)
        finally:
            with self.engine.begin() as connection:
                connection.execute(text("DELETE FROM users WHERE id = :id"), {"id": user_id})


if __name__ == "__main__":
    unittest.main()
