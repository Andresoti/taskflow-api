"""Programmatic migrations must use the caller's connection, never an ambient URL."""

from contextlib import nullcontext
from pathlib import Path
import unittest
from unittest.mock import patch

from alembic import command
from alembic.config import Config


ROOT = Path(__file__).resolve().parents[1]


class MigrationConnectionTests(unittest.TestCase):
    def test_supplied_connection_never_creates_an_engine_from_application_settings(self) -> None:
        for direction, revision in (("upgrade", "head"), ("downgrade", "e256c74560c6")):
            with self.subTest(direction=direction):
                config = Config()
                config.set_main_option("script_location", str(ROOT / "alembic"))
                supplied_connection = object()
                config.attributes["connection"] = supplied_connection
                with patch("sqlalchemy.create_engine", side_effect=AssertionError("Ambient application engine must not be used")) as factory, patch("alembic.context.configure") as configure, patch("alembic.context.begin_transaction", return_value=nullcontext()), patch("alembic.context.run_migrations") as migrate:
                    getattr(command, direction)(config, revision)
                factory.assert_not_called()
                configure.assert_called_once()
                self.assertIs(configure.call_args.kwargs["connection"], supplied_connection)
                migrate.assert_called_once_with()

    def test_persistence_helper_refuses_a_non_test_migration_connection(self) -> None:
        from unittest.mock import MagicMock
        from tests.test_github_persistence import GitHubPersistenceTests

        case = GitHubPersistenceTests()
        connection = MagicMock()
        connection.dialect.name = "postgresql"
        connection.scalar.return_value = "application_database"
        case.engine = MagicMock()
        case.engine.begin.return_value.__enter__.return_value = connection
        with patch("alembic.command.downgrade") as downgrade:
            with self.assertRaisesRegex(RuntimeError, "Refusing"):
                case.migrate_test_database("downgrade", "e256c74560c6")
        downgrade.assert_not_called()


if __name__ == "__main__":
    unittest.main()
