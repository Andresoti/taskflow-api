"""Protected GitHub imports use real PostgreSQL and a controlled HTTP transport."""

import unittest

import httpx
from sqlalchemy import select

from app.models import Task
from tests.api_test_case import PostgreSQLApiTestCase


class GitHubImportApiTests(PostgreSQLApiTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        from app.integrations.github import GitHubIssuesClient
        from app.routers.github_imports import get_github_client

        self.headers = await self.authenticate()
        response = await self.client.post("/projects", json={"name": "Imported backlog"}, headers=self.headers)
        self.assertEqual(response.status_code, 201)
        self.project_id = response.json()["id"]
        self.path = f"/projects/{self.project_id}/imports/github"
        self.requests = []
        self.upstream_items = [
            {"id": 2**40, "number": 7, "title": "  First issue  ", "body": "Details", "state": "open"},
            {"id": 2**40 + 1, "number": 8, "title": "Second issue", "body": None, "state": "open"},
            {"id": 2**40 + 2, "pull_request": {}},
        ]
        self.upstream_status = 200
        self.page_links = {}

        def handler(request):
            self.requests.append(request)
            if request.url.path.endswith("/issues"):
                return httpx.Response(self.upstream_status, json=self.upstream_items, headers=self.page_links)
            return httpx.Response(200, json={"private": False})

        self.github = self.enterContext(GitHubIssuesClient(transport=httpx.MockTransport(handler)))
        self.app.dependency_overrides[get_github_client] = lambda: self.github
        self.payload = {"owner": "example", "repository": "backlog"}

    async def test_import_creates_pending_tasks_with_source_link_and_skips_pull_requests(self) -> None:
        response = await self.client.post(self.path, json=self.payload, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(result["created"], 2)
        self.assertEqual(result["skipped"], 0)
        self.assertEqual(result["pull_requests_skipped"], 1)
        self.assertIsNone(result["next_page"])
        self.assertEqual([task["title"] for task in result["created_tasks"]], ["First issue", "Second issue"])
        self.assertTrue(all(task["status"] == "pending" and task["project_id"] == self.project_id for task in result["created_tasks"]))
        self.assertEqual(result["created_tasks"][0]["description"], "Imported from https://github.com/example/backlog/issues/7\n\nDetails")
        self.db.expire_all()
        saved = list(self.db.scalars(select(Task).where(Task.project_id == self.project_id).order_by(Task.id)))
        self.assertEqual([task.github_issue_id for task in saved], [2**40, 2**40 + 1])
        self.assertEqual(len(self.requests), 2)

    async def test_reimport_skips_existing_issues_and_preserves_local_edits(self) -> None:
        first = await self.client.post(self.path, json=self.payload, headers=self.headers)
        self.assertEqual(first.status_code, 200)
        task = first.json()["created_tasks"][0]
        changed = await self.client.patch(f"/projects/{self.project_id}/tasks/{task['id']}", json={"title": "Local title", "status": "done", "description": None}, headers=self.headers)
        self.assertEqual(changed.status_code, 200)
        self.upstream_items[0]["title"] = "Changed upstream title"
        again = await self.client.post(self.path, json=self.payload, headers=self.headers)
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json()["created"], 0)
        self.assertEqual(again.json()["skipped"], 2)
        self.assertEqual(again.json()["created_tasks"], [])
        current = await self.client.get(f"/projects/{self.project_id}/tasks/{task['id']}", headers=self.headers)
        self.assertEqual(current.json(), changed.json())

    async def test_unauthenticated_foreign_and_missing_projects_never_call_github(self) -> None:
        anonymous = await self.client.post(self.path, json=self.payload)
        self.assertEqual(anonymous.status_code, 401)
        other = await self.authenticate("other-synthetic@example.com")
        foreign = await self.client.post(self.path, json=self.payload, headers=other)
        missing = await self.client.post(f"/projects/{2**31 - 1}/imports/github", json=self.payload, headers=self.headers)
        self.assertEqual(foreign.status_code, 404)
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(foreign.json(), missing.json())
        self.assertEqual(self.requests, [])

    async def test_input_rejects_urls_path_traversal_and_out_of_bounds_pagination(self) -> None:
        payloads = [
            {}, {**self.payload, "owner": "https://evil.example"}, {**self.payload, "owner": "../example"},
            {**self.payload, "repository": "../backlog"}, {**self.payload, "repository": ".."},
            {**self.payload, "repository": "."}, {**self.payload, "repository": "backlog?url=http://127.0.0.1"},
            {**self.payload, "repository": "x" * 101}, {**self.payload, "owner": "x" * 40},
            {**self.payload, "page": 0}, {**self.payload, "page": 10001}, {**self.payload, "page": True},
            {**self.payload, "per_page": 0}, {**self.payload, "per_page": 101},
            {**self.payload, "url": "http://127.0.0.1"}, {**self.payload, "token": "not-supported"},
            {**self.payload, "owner_id": 999}, {**self.payload, "state": "closed"},
        ]
        for index, payload in enumerate(payloads):
            with self.subTest(case=index):
                response = await self.client.post(self.path, json=payload, headers=self.headers)
                self.assertEqual(response.status_code, 422)
        self.assertEqual(self.requests, [])

    async def test_pagination_and_empty_pages_preserve_counts(self) -> None:
        self.upstream_items = []
        self.page_links = {"Link": '<https://api.github.com/repos/example/backlog/issues?page=4>; rel="next"'}
        response = await self.client.post(self.path, json={**self.payload, "page": 3, "per_page": 5}, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"created": 0, "skipped": 0, "pull_requests_skipped": 0, "next_page": 4, "created_tasks": []})
        self.assertEqual(self.requests[-1].url.params["page"], "3")
        self.assertEqual(self.requests[-1].url.params["per_page"], "5")

    async def test_malformed_page_or_upstream_error_never_partially_creates_tasks(self) -> None:
        self.upstream_items.append({"id": 123, "number": 9, "title": None, "state": "open"})
        invalid = await self.client.post(self.path, json=self.payload, headers=self.headers)
        self.assertEqual(invalid.status_code, 502)
        self.assertEqual(list(self.db.scalars(select(Task).where(Task.project_id == self.project_id))), [])
        for upstream, expected in ((429, 503), (404, 404), (500, 502)):
            with self.subTest(upstream=upstream):
                self.upstream_status = upstream
                response = await self.client.post(self.path, json=self.payload, headers=self.headers)
                self.assertEqual(response.status_code, expected)
                self.assertEqual(list(self.db.scalars(select(Task).where(Task.project_id == self.project_id))), [])

    async def test_long_text_is_truncated_but_source_link_is_preserved(self) -> None:
        self.upstream_items = [{"id": 101, "number": 7, "title": "x" * 300, "body": "y" * 6000, "state": "open"}]
        response = await self.client.post(self.path, json=self.payload, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        task = response.json()["created_tasks"][0]
        self.assertEqual(len(task["title"]), 200)
        self.assertEqual(len(task["description"]), 5000)
        self.assertTrue(task["description"].startswith("Imported from https://github.com/example/backlog/issues/7"))

    async def test_same_issue_is_importable_into_another_owned_project(self) -> None:
        first = await self.client.post(self.path, json=self.payload, headers=self.headers)
        self.assertEqual(first.status_code, 200)
        second_project = await self.client.post("/projects", json={"name": "Another backlog"}, headers=self.headers)
        self.assertEqual(second_project.status_code, 201)
        response = await self.client.post(f"/projects/{second_project.json()['id']}/imports/github", json=self.payload, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["created"], 2)

    async def test_deleted_imported_task_can_be_imported_again(self) -> None:
        first = await self.client.post(self.path, json=self.payload, headers=self.headers)
        self.assertEqual(first.status_code, 200)
        task = first.json()["created_tasks"][0]
        deleted = await self.client.delete(f"/projects/{self.project_id}/tasks/{task['id']}", headers=self.headers)
        self.assertEqual(deleted.status_code, 204)
        again = await self.client.post(self.path, json=self.payload, headers=self.headers)
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json()["created"], 1)
        self.assertEqual(again.json()["skipped"], 1)

    async def test_task_inputs_cannot_forge_source_ids_and_openapi_protects_import(self) -> None:
        response = await self.client.post(f"/projects/{self.project_id}/tasks", json={"title": "Forged", "github_issue_id": 123}, headers=self.headers)
        self.assertEqual(response.status_code, 422)
        schema = (await self.client.get("/openapi.json")).json()
        operation = schema["paths"]["/projects/{project_id}/imports/github"]["post"]
        self.assertEqual(operation["security"], [{"OAuth2PasswordBearer": []}])


if __name__ == "__main__":
    unittest.main()
