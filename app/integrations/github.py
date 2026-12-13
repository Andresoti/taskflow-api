"""Anonymous, public-only GitHub reads with fixed-origin requests."""

from dataclasses import dataclass
import json
from typing import Annotated, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from app.schemas.github_import import GitHubImportRequest


MAX_RESPONSE_BYTES = 2 * 1024 * 1024


class GitHubIssue(BaseModel):
    model_config = ConfigDict(strict=True)

    id: int = Field(gt=0, le=2**63 - 1)
    number: int = Field(gt=0)
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    body: str | None = None
    state: Literal["open"]

    @field_validator("title", "body")
    @classmethod
    def validate_storable_text(cls, value: str | None) -> str | None:
        if value is not None:
            value.encode("utf-8")
            if "\x00" in value:
                raise ValueError("NUL is not supported")
        return value


@dataclass(frozen=True)
class GitHubIssuePage:
    issues: tuple[GitHubIssue, ...]
    pull_requests_skipped: int
    next_page: int | None


class GitHubImportError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class GitHubIssuesClient:
    def __init__(self, *, transport: httpx.BaseTransport | None = None) -> None:
        self._http = httpx.Client(
            base_url="https://api.github.com", transport=transport,
            timeout=httpx.Timeout(5.0, connect=3.0), follow_redirects=False, trust_env=False,
            headers={
                "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "TaskFlow-API",
            },
        )

    def __enter__(self) -> "GitHubIssuesClient":
        return self

    def __exit__(self, *_args: object) -> None:
        self._http.close()

    def _request(self, path: str, *, params: dict | None = None) -> httpx.Response:
        try:
            with self._http.stream("GET", path, params=params) as response:
                if response.status_code == 404:
                    raise GitHubImportError(404, "Public GitHub repository not found")
                if response.status_code in (403, 429):
                    raise GitHubImportError(503, "GitHub request unavailable; try again later")
                if response.status_code != 200:
                    raise GitHubImportError(502, "Unexpected GitHub response")
                media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if media_type != "application/json":
                    raise GitHubImportError(502, "Invalid GitHub response format")
                content = bytearray()
                for chunk in response.iter_bytes(chunk_size=65536):
                    if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
                        raise GitHubImportError(502, "GitHub response exceeds import limit")
                    content.extend(chunk)
                # iter_bytes already decompresses; do not apply Content-Encoding twice.
                headers = response.headers.copy()
                headers.pop("content-encoding", None)
                headers.pop("content-length", None)
                return httpx.Response(200, headers=headers, content=bytes(content), request=response.request)
        except httpx.TimeoutException:
            raise GitHubImportError(504, "GitHub request timed out") from None
        except httpx.RequestError:
            raise GitHubImportError(502, "GitHub is unavailable") from None

    def fetch_page(self, request: GitHubImportRequest) -> GitHubIssuePage:
        path = f"/repos/{request.owner}/{request.repository}"
        try:
            metadata = json.loads(self._request(path).content.decode("utf-8"))
            if not isinstance(metadata, dict) or type(metadata.get("private")) is not bool:
                raise GitHubImportError(502, "Invalid GitHub repository response")
            if metadata["private"]:
                raise GitHubImportError(404, "Public GitHub repository not found")
            response = self._request(path + "/issues", params={
                "state": "open", "sort": "created", "direction": "asc",
                "page": request.page, "per_page": request.per_page,
            })
            items = json.loads(response.content.decode("utf-8"))
            if not isinstance(items, list) or len(items) > request.per_page or any(not isinstance(item, dict) for item in items):
                raise GitHubImportError(502, "Invalid GitHub issue page")
            issues = tuple(GitHubIssue.model_validate(item) for item in items if "pull_request" not in item)
            if len({issue.id for issue in issues}) != len(issues):
                raise GitHubImportError(502, "Invalid GitHub issue page")
        except ValueError:
            # Validation errors can include upstream text: expose none of it.
            raise GitHubImportError(502, "Invalid GitHub response data") from None
        return GitHubIssuePage(
            issues=issues, pull_requests_skipped=len(items) - len(issues),
            # Never follow a URL from Link. Only expose the next numeric page.
            next_page=request.page + 1 if "next" in response.links and request.page < 10000 else None,
        )
