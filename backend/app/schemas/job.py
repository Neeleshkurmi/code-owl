from pydantic import BaseModel


class ReviewJob(BaseModel):
    """"This pull request changed." The worker reads the current commit from
    GitHub, so jobs that arrive late or out of order still review the head."""

    delivery_id: str
    received_at: float
    installation_id: int
    github_repo_id: int
    owner: str
    repo: str
    full_name: str
    repo_url: str
    number: int
