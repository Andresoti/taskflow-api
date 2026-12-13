"""Import a public GitHub issue page into an authenticated owner's project."""

from collections.abc import Generator
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.ownership import get_owned_project
from app.core.rate_limit import RateLimiters, enforce_github_import_limit, get_rate_limiters
from app.db.session import get_db
from app.integrations.github import GitHubImportError, GitHubIssuesClient
from app.models import Project, Task, TaskStatus
from app.schemas.github_import import GitHubImportRequest, GitHubImportResult
from app.schemas.task import TaskRead


router = APIRouter(prefix="/projects/{project_id}/imports", tags=["Imports"])


def get_github_client() -> Generator[GitHubIssuesClient]:
    with GitHubIssuesClient() as client:
        yield client


@router.post("/github", response_model=GitHubImportResult)
def import_github_issues(
    payload: GitHubImportRequest,
    project: Annotated[Project, Depends(get_owned_project)],
    db: Annotated[Session, Depends(get_db)],
    github: Annotated[GitHubIssuesClient, Depends(get_github_client)],
    limiters: Annotated[RateLimiters, Depends(get_rate_limiters)],
) -> GitHubImportResult:
    enforce_github_import_limit(limiters, project.owner_id)
    project_id = project.id
    # End the ownership-check transaction so no pooled connection waits on GitHub.
    db.commit()
    try:
        page = github.fetch_page(payload)
    except GitHubImportError as error:
        raise HTTPException(status_code=error.status_code, detail=error.detail) from None

    values = []
    for issue in page.issues:
        source = f"https://github.com/{payload.owner}/{payload.repository}/issues/{issue.number}"
        description = f"Imported from {source}"
        if issue.body:
            description += "\n\n" + issue.body
        values.append({
            "title": issue.title[:200], "description": description[:5000],
            "status": TaskStatus.pending, "project_id": project_id, "github_issue_id": issue.id,
        })
    created = []
    if values:
        # The database constraint handles duplicate imports, including concurrent calls.
        statement = insert(Task).values(values).on_conflict_do_nothing(
            constraint="uq_tasks_project_github_issue"
        ).returning(Task)
        try:
            created = sorted(db.scalars(statement).all(), key=lambda task: task.id)
            db.commit()
        except IntegrityError as error:
            db.rollback()
            # The project may have been deleted while GitHub was being read.
            if getattr(error.orig, "pgcode", None) == "23503":
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found") from None
            raise
    return GitHubImportResult(
        created=len(created), skipped=len(values) - len(created),
        pull_requests_skipped=page.pull_requests_skipped, next_page=page.next_page,
        created_tasks=[TaskRead.model_validate(task) for task in created],
    )
