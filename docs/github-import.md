# Import public GitHub issues

TaskFlow can import one page of open issues from a public GitHub repository into a project you own. It only reads GitHub: it does not create, edit or close issues, and it does not use a GitHub token.

## Request and response

`POST /projects/{project_id}/imports/github` requires the same Bearer token as the [project/task routes](crud.md).

```json
{"owner": "encode", "repository": "httpx", "page": 1, "per_page": 20}
```

- `owner`: a GitHub account/organization identifier, up to 39 characters.
- `repository`: a repository identifier, up to 100 characters. URLs, slashes, dot path segments and query strings are rejected.
- `page`: default 1, range 1–10000.
- `per_page`: default 20, range 1–100. GitHub counts pull requests in this page size, so fewer tasks may be created.

Unknown fields, including tokens, owner IDs, arbitrary URLs and state filters, return 422. A missing/invalid TaskFlow token returns 401. A foreign or missing TaskFlow project returns the same 404 as the existing project routes, without contacting GitHub.

The 200 response contains:

- `created`: new tasks inserted by this request.
- `skipped`: valid issues already imported into this project.
- `pull_requests_skipped`: pull-request entries excluded from this page.
- `next_page`: the next numeric page, or null when none is indicated or the local page cap is reached.
- `created_tasks`: the existing public task representation for the newly created tasks, ordered by local ID. It excludes previously imported tasks.

Every request fetches one page, not the entire repository. Use `next_page` in a new request to continue. TaskFlow never follows the URL in GitHub's Link header; it constructs the next numeric request itself. Results are ordered by creation time ascending. Concurrent changes on GitHub can move entries between pages; pagination is not a snapshot.

## Mapping and duplicate protection

Each imported task starts as `pending`. Its title is trimmed and truncated to 200 characters. Its description starts with a server-generated GitHub issue link, followed by the issue body when present; the combined description is truncated to 5000 characters. The source link stays at the beginning.

The import does not copy authors, avatars, profiles, labels, comments or assignees. Issue titles/bodies remain untrusted text, not HTML or instructions to execute. A future frontend must render them safely.

A nullable `github_issue_id` BIGINT column stores the immutable GitHub issue ID internally. A PostgreSQL unique constraint on `(project_id, github_issue_id)` and `ON CONFLICT DO NOTHING` handle duplicate imports, including concurrent requests.

- Reimporting does not overwrite local titles, descriptions or statuses.
- The same issue can be imported into another project.
- Deleting an imported task permits importing it again.
- Locally created tasks have a null source ID and are unaffected.
- Normal task input/output schemas have not changed; clients cannot set the source ID.

This is an import, not synchronization. Closing or editing an issue on GitHub does not update its existing TaskFlow task. The endpoint does not implement general request-replay idempotency keys: it deduplicates by source issue, not by an entire request payload.

The full page is fetched and validated before any task insert. New tasks are inserted in one transaction; a malformed upstream item rejects the page rather than creating a partial result. Pull requests are recognized by the upstream `pull_request` marker and excluded.

## Network and error boundaries

The client contacts only `https://api.github.com` over verified TLS, using restricted path identifiers, fixed request parameters and GET requests. It checks repository metadata before reading issues and requires `private` to be false. Private/unavailable repositories return 404; there is no private-repository or token fallback.

Redirects and environment proxy settings are disabled. GitHub credentials from the shell, Git CLI or TaskFlow's Bearer token are not forwarded. The client uses a 3-second connection timeout and 5-second read/write/pool operation timeouts. These are operation/inactivity timeouts, not a strict end-to-end deadline.

Each response accepts at most 2 MiB of decoded JSON bytes. Streaming applies that limit after decompression. The parser validates the fields used for persistence, rejects duplicate issue IDs, invalid types, out-of-range IDs, closed issues, blank titles, NUL and invalid Unicode, and never echoes remote error bodies. Unknown unused response fields are ignored. This is not a global request-concurrency or memory-limit mechanism.

| Condition | TaskFlow response |
| --- | --- |
| Public repository not found or private metadata | 404 |
| GitHub 403 or 429 | 503 |
| Upstream operation timeout | 504 |
| Other transport/status errors, redirects, invalid JSON/data or oversized response | 502 |

GitHub's unauthenticated quota is shared by the originating IP. Each successful import uses two GET requests: repository metadata and one issues page. The client makes no automatic retries. See [GitHub's rate-limit documentation](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api).

TaskFlow limits imports before contacting GitHub: `GITHUB_IMPORTS_PER_USER_PER_HOUR` (default 10) per user and `GITHUB_IMPORTS_PER_HOUR` (default 25, i.e. 50 GitHub requests) across all users. Exceeding either returns 429 with `Retry-After`. Requests rejected by validation do not count. The ownership-check transaction is committed before GitHub is called, so no database connection waits on the network; if the project is deleted in the meantime, the import returns 404.

Imported tasks expose `github_issue_id` in every task response; tasks created by hand have `null`.

## Migration and verification

The additive migration is `4b6d2c8a190f`, after `e256c74560c6`. It adds the nullable source column and unique constraint without recreating the tasks table. Existing task data survives upgrade. Downgrade preserves task rows but removes source IDs and duplicate-tracking metadata; a later upgrade cannot recover those IDs. Do not downgrade a database as a routine retry or cleanup step.

The migration test binds Alembic to the already-verified PostgreSQL test connection and rechecks its database name before each migration. It deliberately changes the ambient application URL and blocks fallback engine creation, so a mismatched `DATABASE_URL` cannot redirect the round trip. The normal CLI path still uses application settings; it is never used for the destructive test round trip.

The standard regression runner uses real disposable PostgreSQL and a controlled HTTPX transport for GitHub responses. It does not contact GitHub by default:

```bash
.venv/bin/python -B scripts/test_with_postgres.py
```

It covers ownership, validation, pagination, pull-request filtering, safe errors, compressed responses, reimport behavior, preserved local edits, source-ID protection and concurrent inserts. Migration tests also check task-data preservation across downgrade/upgrade on the disposable database.

To opt into a real anonymous GitHub import through Uvicorn and verify persisted source IDs and a duplicate-skipping reimport:

```bash
.venv/bin/python -B scripts/test_with_postgres.py --live-github
```

This reads `encode/httpx` and stores the result only in the disposable test database. It requires network access, available anonymous quota and a public page with importable open issues. Unlike deterministic tests, it can fail when those external conditions change. Neither the live probe nor the normal suite writes to GitHub or uses development data.

The [Compose verification](containerization.md) checks the image and startup migrations against a separate database. The [README](../README.md) describes normal setup. LLM integration, a frontend, private repositories, scheduled sync, shared (multi-process) rate limiting and deployment are separate work.

## Upstream contract

The implementation follows GitHub's [list repository issues endpoint](https://docs.github.com/rest/issues/issues) and explicitly requests API version `2022-11-28`. HTTP behavior uses the existing [HTTPX client](https://www.python-httpx.org/api/); HTTPX is declared as a direct dependency rather than adding a GitHub SDK.
