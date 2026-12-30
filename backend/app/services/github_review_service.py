import hashlib

from app.core.config import settings
from app.core.github_client import GitHubClient
from app.schemas.job import ReviewJob
from app.schemas.review import Finding, ReviewResult
from app.services.findings import AI_REVIEW_MARKER

NO_CREDITS_MARKER = "<!-- code-owl no-credits -->"


def run_marker(review_run_id: int, commit_sha: str, findings: list[Finding]) -> str:
    """Names one saved review. Run IDs alone repeat between databases, such as
    a local one and production, so the findings are part of the name."""
    text = "\n".join(sorted(f"{f.file}:{f.line}:{f.message}" for f in findings))
    digest = hashlib.sha256(text.encode()).hexdigest()[:12]
    return f"<!-- code-owl run={review_run_id}-{digest} commit={commit_sha} -->"


def comment_body(finding: Finding) -> str:
    body = (
        f"{AI_REVIEW_MARKER}\n\n"
        f"**{finding.severity.upper()} · {finding.category}**\n\n"
        f"{finding.message}"
    )
    if finding.suggestion:
        body += f"\n\n**Suggestion:** {finding.suggestion}"
    return body


class GitHubReviewService:

    def __init__(self, github_client: GitHubClient):
        self.github_client = github_client

    async def publish_no_credits(self, job: ReviewJob, commit_sha: str) -> None:
        """Say once per pull request why there is no review."""
        where = (job.installation_id, job.owner, job.repo, job.number)
        reviews = await self.github_client.get_pull_request_reviews(*where)
        if any(NO_CREDITS_MARKER in (review.get("body") or "") for review in reviews):
            return
        await self.github_client.create_pull_request_review(
            *where,
            commit_sha=commit_sha,
            body=(
                f"{NO_CREDITS_MARKER}\n**Code Owl did not review this pull request**\n\n"
                "This account has no credits. Add credits in the "
                f"[Code Owl dashboard]({settings.frontend_prod_url}), then push a commit "
                "or reopen the pull request."
            ),
            comments=[],
        )

    async def publish_review(
        self,
        job: ReviewJob,
        review_run_id: int,
        commit_sha: str,
        result: ReviewResult,
        ensure_owner,
    ) -> str:
        """Post the review once. Returns "posted", "already_posted" or "empty"."""
        if not result.findings:
            return "empty"

        # An earlier attempt may have posted and then died, or timed out waiting
        # for GitHub's answer. The marker on the PR is the record that counts.
        marker = run_marker(review_run_id, commit_sha, result.findings)
        reviews = await self.github_client.get_pull_request_reviews(
            job.installation_id, job.owner, job.repo, job.number
        )
        if any(marker in (review.get("body") or "") for review in reviews):
            return "already_posted"

        await ensure_owner()

        await self.github_client.create_pull_request_review(
            job.installation_id,
            job.owner,
            job.repo,
            job.number,
            commit_sha=commit_sha,
            body=f"{marker}\n**Code Owl review**\n\n{result.summary}",
            comments=[
                {
                    "path": finding.file,
                    "line": finding.line,
                    "side": "RIGHT",
                    "body": comment_body(finding),
                }
                for finding in result.findings
            ],
        )
        return "posted"
