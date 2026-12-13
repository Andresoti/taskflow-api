"""Public GitHub REST boundary tests; no network or credentials are used."""

import unittest

import httpx


class GitHubClientTests(unittest.TestCase):
    def test_fetches_one_public_page_and_excludes_pull_requests(self) -> None:
        from app.integrations.github import GitHubIssuesClient
        from app.schemas.github_import import GitHubImportRequest

        requests = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.path == "/repos/example/backlog":
                return httpx.Response(200, json={"private": False})
            return httpx.Response(200, json=[
                {"id": 101, "number": 7, "title": "  First issue  ", "body": "Issue details", "state": "open"},
                {"id": 102, "number": 8, "pull_request": {"url": "https://api.github.com/ignored"}},
            ], headers={"Link": '<https://api.github.com/repos/example/backlog/issues?page=2>; rel="next"'})

        with GitHubIssuesClient(transport=httpx.MockTransport(handler)) as client:
            page = client.fetch_page(GitHubImportRequest(owner="example", repository="backlog"))

        self.assertEqual([issue.id for issue in page.issues], [101])
        self.assertEqual(page.issues[0].title, "First issue")
        self.assertEqual(page.pull_requests_skipped, 1)
        self.assertEqual(page.next_page, 2)
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[1].url.params["state"], "open")
        self.assertEqual(requests[1].url.params["sort"], "created")
        self.assertEqual(requests[1].url.params["direction"], "asc")
        self.assertEqual(requests[1].url.params["per_page"], "20")
        self.assertEqual(requests[1].url.params["page"], "1")
        for request in requests:
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.host, "api.github.com")
            self.assertEqual(request.url.scheme, "https")
            self.assertNotIn("authorization", request.headers)

    def test_rejects_private_or_invalid_repository_metadata_before_listing(self) -> None:
        from app.integrations.github import GitHubImportError, GitHubIssuesClient
        from app.schemas.github_import import GitHubImportRequest

        for metadata in ({"private": True}, {}, [], {"private": 0}, {"private": "false"}):
            with self.subTest(metadata=metadata):
                requests = []
                def handler(request):
                    requests.append(request)
                    return httpx.Response(200, json=metadata)
                with GitHubIssuesClient(transport=httpx.MockTransport(handler)) as client:
                    with self.assertRaises(GitHubImportError) as error:
                        client.fetch_page(GitHubImportRequest(owner="example", repository="backlog"))
                self.assertEqual(error.exception.status_code, 404 if metadata == {"private": True} else 502)
                self.assertEqual(len(requests), 1)

    def test_translates_upstream_statuses_without_echoing_error_bodies(self) -> None:
        from app.integrations.github import GitHubImportError, GitHubIssuesClient
        from app.schemas.github_import import GitHubImportRequest

        for upstream, expected in ((404, 404), (403, 503), (429, 503), (500, 502), (422, 502), (301, 502)):
            for failing_path in ("/repos/example/backlog", "/repos/example/backlog/issues"):
                with self.subTest(upstream=upstream, path=failing_path):
                    def handler(request):
                        if request.url.path != failing_path:
                            return httpx.Response(200, json={"private": False})
                        return httpx.Response(upstream, json={"message": "do-not-echo-upstream-data"}, headers={"Location": "http://127.0.0.1/private"})
                    with GitHubIssuesClient(transport=httpx.MockTransport(handler)) as client:
                        with self.assertRaises(GitHubImportError) as error:
                            client.fetch_page(GitHubImportRequest(owner="example", repository="backlog"))
                    self.assertEqual(error.exception.status_code, expected)
                    self.assertNotIn("do-not-echo", str(error.exception))

    def test_translates_transport_and_timeout_failures(self) -> None:
        from app.integrations.github import GitHubImportError, GitHubIssuesClient
        from app.schemas.github_import import GitHubImportRequest

        for exception, expected in ((httpx.ReadTimeout("private upstream details"), 504), (httpx.ConnectError("private upstream details"), 502)):
            with self.subTest(exception=type(exception).__name__):
                def handler(_request):
                    raise exception
                with GitHubIssuesClient(transport=httpx.MockTransport(handler)) as client:
                    with self.assertRaises(GitHubImportError) as error:
                        client.fetch_page(GitHubImportRequest(owner="example", repository="backlog"))
                self.assertEqual(error.exception.status_code, expected)
                self.assertNotIn("private upstream", str(error.exception))

    def test_rejects_invalid_issue_pages_before_returning_any_issues(self) -> None:
        import json
        from app.integrations.github import GitHubImportError, GitHubIssuesClient
        from app.schemas.github_import import GitHubImportRequest

        valid = {"id": 101, "number": 7, "title": "Valid issue", "body": None, "state": "open"}
        payloads = [None, {}, "not a list", [None], [valid, valid]]
        payloads += [[{**valid, field: value}] for field, value in (
            ("id", True), ("id", "101"), ("id", 0), ("id", 2**63),
            ("number", False), ("number", -1), ("title", " "), ("title", "bad\x00title"),
            ("title", "bad\ud800title"), ("body", 123), ("body", "bad\x00body"), ("state", "closed"),
        )]
        for index, payload in enumerate(payloads):
            with self.subTest(case=index):
                def handler(request):
                    if request.url.path.endswith("/issues"):
                        return httpx.Response(200, content=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
                    return httpx.Response(200, json={"private": False})
                with GitHubIssuesClient(transport=httpx.MockTransport(handler)) as client:
                    with self.assertRaises(GitHubImportError) as error:
                        client.fetch_page(GitHubImportRequest(owner="example", repository="backlog"))
                self.assertEqual(error.exception.status_code, 502)

    def test_rejects_more_items_than_the_requested_page_size(self) -> None:
        from app.integrations.github import GitHubImportError, GitHubIssuesClient
        from app.schemas.github_import import GitHubImportRequest

        def handler(request):
            if request.url.path.endswith("/issues"):
                return httpx.Response(200, json=[{"id": n, "number": n, "title": "Valid", "state": "open"} for n in (1, 2)])
            return httpx.Response(200, json={"private": False})
        with GitHubIssuesClient(transport=httpx.MockTransport(handler)) as client:
            with self.assertRaises(GitHubImportError):
                client.fetch_page(GitHubImportRequest(owner="example", repository="backlog", per_page=1))

    def test_rejects_malformed_non_json_and_oversized_responses(self) -> None:
        from app.integrations.github import GitHubImportError, GitHubIssuesClient, MAX_RESPONSE_BYTES
        from app.schemas.github_import import GitHubImportRequest

        for content, content_type in ((b"not json", "application/json"), (b"{}", "text/html"), (b"x" * (MAX_RESPONSE_BYTES + 1), "application/json")):
            with self.subTest(size=len(content), content_type=content_type):
                with GitHubIssuesClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=content, headers={"Content-Type": content_type}))) as client:
                    with self.assertRaises(GitHubImportError) as error:
                        client.fetch_page(GitHubImportRequest(owner="example", repository="backlog"))
                self.assertEqual(error.exception.status_code, 502)

    def test_pagination_never_follows_upstream_urls(self) -> None:
        from app.integrations.github import GitHubIssuesClient
        from app.schemas.github_import import GitHubImportRequest

        requests = []
        def handler(request):
            requests.append(request)
            if request.url.path.endswith("/issues"):
                return httpx.Response(200, json=[], headers={"Link": '<http://169.254.169.254/latest>; rel="next"'})
            return httpx.Response(200, json={"private": False})
        with GitHubIssuesClient(transport=httpx.MockTransport(handler)) as client:
            page = client.fetch_page(GitHubImportRequest(owner="example", repository="backlog", page=3))
        self.assertEqual(page.next_page, 4)
        self.assertEqual(len(requests), 2)
        self.assertTrue(all(request.url.host == "api.github.com" for request in requests))

    def test_accepts_gzip_responses_without_decoding_them_twice(self) -> None:
        import gzip
        import json
        from app.integrations.github import GitHubIssuesClient
        from app.schemas.github_import import GitHubImportRequest

        def handler(request):
            payload = [] if request.url.path.endswith("/issues") else {"private": False}
            return httpx.Response(200, content=gzip.compress(json.dumps(payload).encode()), headers={"Content-Type": "application/json", "Content-Encoding": "gzip"})
        with GitHubIssuesClient(transport=httpx.MockTransport(handler)) as client:
            page = client.fetch_page(GitHubImportRequest(owner="example", repository="backlog"))
        self.assertEqual(page.issues, ())

    def test_streamed_gzip_over_decoded_limit_is_rejected_and_closed(self) -> None:
        import gzip
        from app.integrations.github import GitHubImportError, GitHubIssuesClient, MAX_RESPONSE_BYTES
        from app.schemas.github_import import GitHubImportRequest

        compressed = gzip.compress(b'{"private":false,"unused":"' + b"x" * MAX_RESPONSE_BYTES + b'"}')
        class CompressedStream(httpx.SyncByteStream):
            closed = False
            def __iter__(self):
                for offset in range(0, len(compressed), 128):
                    yield compressed[offset:offset + 128]
            def close(self):
                self.closed = True

        stream = CompressedStream()
        response = httpx.Response(200, stream=stream, headers={"Content-Type": "application/json", "Content-Encoding": "gzip"})
        with GitHubIssuesClient(transport=httpx.MockTransport(lambda _: response)) as client:
            with self.assertRaises(GitHubImportError) as error:
                client.fetch_page(GitHubImportRequest(owner="example", repository="backlog"))
        self.assertEqual(error.exception.status_code, 502)
        self.assertEqual(error.exception.detail, "GitHub response exceeds import limit")
        self.assertTrue(stream.closed)


if __name__ == "__main__":
    unittest.main()
