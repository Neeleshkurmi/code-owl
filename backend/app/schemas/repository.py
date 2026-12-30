from datetime import datetime

from pydantic import BaseModel, ConfigDict


class RepositoryResponse(BaseModel):
    id: int
    github_repo_id: int
    name: str
    full_name: str
    owner: str
    url: str
    is_active: bool

    model_config = ConfigDict(from_attributes=True)


class PullRequestResponse(BaseModel):
    id: int
    number: int
    title: str
    url: str
    base_branch: str
    head_branch: str
    last_review_status: str | None
    findings: int


class FindingResponse(BaseModel):
    id: int
    severity: str
    category: str | None
    file: str
    line: int | None
    message: str
    suggestion: str | None
    confidence: float | None

    model_config = ConfigDict(from_attributes=True)


class ReviewResponse(BaseModel):
    id: int
    pull_request: int
    commit_sha: str
    status: str
    mode: str | None
    summary: str
    created_at: datetime
    findings: list[FindingResponse]
