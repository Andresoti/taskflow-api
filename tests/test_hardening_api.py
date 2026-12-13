"""Logout, health, rate limits and GitHub import connection handling over real PostgreSQL."""

import unittest

import httpx
from sqlalchemy import delete

from app.core.rate_limit import FixedWindowRateLimiter, RateLimiters
from app.models import Project
from tests.api_test_case import PostgreSQLApiTestCase


def small_limiters(*, login: int = 100, per_user: int = 100, global_imports: int = 100) -> RateLimiters:
    return RateLimiters(
        login=FixedWindowRateLimiter(login, 60),
        github_import_per_user=FixedWindowRateLimiter(per_user, 3600),
        github_import_global=FixedWindowRateLimiter(global_imports, 3600),
    )


class LogoutAndHealthTests(PostgreSQLApiTestCase):
    async def test_logout_revokes_all_existing_tokens_but_allows_new_login(self) -> None:
        password = "synthetic-password-for-logout"
        credentials = {"username": "logout@example.com", "password": password}
        registered = await self.client.post("/auth/register", json={"email": "logout@example.com", "password": password})
        self.assertEqual(registered.status_code, 201)
        tokens = []
        for _ in range(2):
            login = await self.client.post("/auth/login", data=credentials)
            self.assertEqual(login.status_code, 200)
            tokens.append({"Authorization": "Bearer " + login.json()["access_token"]})

        logout = await self.client.post("/auth/logout", headers=tokens[0])
        self.assertEqual(logout.status_code, 204)
        self.assertEqual(logout.content, b"")
        for headers in tokens:
            self.assertEqual((await self.client.get("/users/me", headers=headers)).status_code, 401)
        self.assertEqual((await self.client.post("/auth/logout", headers=tokens[1])).status_code, 401)

        fresh = await self.client.post("/auth/login", data=credentials)
        self.assertEqual(fresh.status_code, 200)
        me = await self.client.get("/users/me", headers={"Authorization": "Bearer " + fresh.json()["access_token"]})
        self.assertEqual(me.status_code, 200)

    async def test_logout_requires_authentication(self) -> None:
        self.assertEqual((await self.client.post("/auth/logout")).status_code, 401)

    async def test_health_reports_database_reachable_without_authentication(self) -> None:
        response = await self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})


class LoginRateLimitTests(PostgreSQLApiTestCase):
    async def test_login_attempts_are_limited_per_client(self) -> None:
        self.app.state.rate_limiters = small_limiters(login=2)
        credentials = {"username": "nobody@example.com", "password": "wrong-password"}
        for _ in range(2):
            self.assertEqual((await self.client.post("/auth/login", data=credentials)).status_code, 401)
        limited = await self.client.post("/auth/login", data=credentials)
        self.assertEqual(limited.status_code, 429)
        self.assertGreaterEqual(int(limited.headers["retry-after"]), 1)


class GitHubImportLimitsTests(PostgreSQLApiTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        from app.integrations.github import GitHubIssuesClient
        from app.routers.github_imports import get_github_client

        self.headers = await self.authenticate()
        created = await self.client.post("/projects", json={"name": "Limited backlog"}, headers=self.headers)
        self.project_id = created.json()["id"]
        self.path = f"/projects/{self.project_id}/imports/github"
        self.payload = {"owner": "example", "repository": "backlog"}
        self.transaction_open_during_request = []
        self.on_issues_request = None

        def handler(request: httpx.Request) -> httpx.Response:
            self.transaction_open_during_request.append(self.db.in_transaction())
            if request.url.path.endswith("/issues"):
                if self.on_issues_request is not None:
                    self.on_issues_request()
                return httpx.Response(200, json=[{"id": 99, "number": 1, "title": "Issue", "state": "open"}])
            return httpx.Response(200, json={"private": False})

        self.github = self.enterContext(GitHubIssuesClient(transport=httpx.MockTransport(handler)))
        self.app.dependency_overrides[get_github_client] = lambda: self.github

    async def test_database_transaction_is_closed_while_github_is_read(self) -> None:
        response = await self.client.post(self.path, json=self.payload, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.transaction_open_during_request, [False, False])
        self.assertEqual(response.json()["created_tasks"][0]["github_issue_id"], 99)

    async def test_project_deleted_while_github_is_read_returns_not_found(self) -> None:
        def delete_project() -> None:
            self.db.execute(delete(Project).where(Project.id == self.project_id))
            self.db.commit()

        self.on_issues_request = delete_project
        response = await self.client.post(self.path, json=self.payload, headers=self.headers)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {"detail": "Project not found"})

    async def test_imports_are_limited_per_user(self) -> None:
        self.app.state.rate_limiters = small_limiters(per_user=1)
        self.assertEqual((await self.client.post(self.path, json=self.payload, headers=self.headers)).status_code, 200)
        limited = await self.client.post(self.path, json=self.payload, headers=self.headers)
        self.assertEqual(limited.status_code, 429)
        self.assertIn("retry-after", limited.headers)

    async def test_global_import_limit_protects_shared_github_quota(self) -> None:
        self.app.state.rate_limiters = small_limiters(global_imports=1)
        self.assertEqual((await self.client.post(self.path, json=self.payload, headers=self.headers)).status_code, 200)
        other = await self.authenticate("other@example.com")
        created = await self.client.post("/projects", json={"name": "Other"}, headers=other)
        other_path = f"/projects/{created.json()['id']}/imports/github"
        self.assertEqual((await self.client.post(other_path, json=self.payload, headers=other)).status_code, 429)

    async def test_invalid_input_does_not_consume_import_quota(self) -> None:
        self.app.state.rate_limiters = small_limiters(per_user=1)
        invalid = await self.client.post(self.path, json={"owner": "../x", "repository": "y"}, headers=self.headers)
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual((await self.client.post(self.path, json=self.payload, headers=self.headers)).status_code, 200)


if __name__ == "__main__":
    unittest.main()
