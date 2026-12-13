"""Inputs for importing one result page from a public GitHub repository."""

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.task import TaskRead


class GitHubImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    owner: str = Field(min_length=1, max_length=39, pattern=r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?$")
    repository: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_.-]+$")
    page: int = Field(default=1, ge=1, le=10000)
    per_page: int = Field(default=20, ge=1, le=100)

    @field_validator("repository")
    @classmethod
    def reject_dot_segments(cls, value: str) -> str:
        if value in (".", ".."):
            raise ValueError("Repository must not be a dot path segment")
        return value


class GitHubImportResult(BaseModel):
    created: int
    skipped: int
    pull_requests_skipped: int
    next_page: int | None
    created_tasks: list[TaskRead]
