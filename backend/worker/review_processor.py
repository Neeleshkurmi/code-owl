import logging
import time
from collections import Counter

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import metrics
from app.core.config import settings
from app.core.github_app import GitHubAppAuth
from app.core.github_client import DiffTooLarge, GitHubClient
from app.core.logging import run_id_var
from app.models.review_run import ReviewRun
from app.repositories.github_installation_repository import GitHubInstallationRepository
from app.repositories.pull_request_repository import PullRequestRepository
from app.repositories.repository_repository import RepositoryRepository
from app.repositories.review_repository import ReviewRepository
from app.repositories.review_run_repository import ReviewRunRepository
from app.schemas.job import ReviewJob
from app.schemas.review import Finding, ReviewResult
from app.services.credits import charge_review, refund_review
from app.services.diff_parser import DiffParser, Hunk
from app.services.github_installation_service import GitHubInstallationService
from app.services.github_review_service import GitHubReviewService
from app.services.incremental import select_new_hunks
from app.services.llm import LLM, ChatLLM, cost_usd
from app.services.pull_request_service import PullRequestService
from app.services.review_job_service import LeaseLost
from app.services.review_graph import PipelineResult, ReviewPipeline
from app.services.review_run_service import ReviewRunService
from app.services.review_service import ReviewService

logger = logging.getLogger(__name__)

# GitHub lists at most this many files in a comparison.
MAX_COMPARE_FILES = 300
INCOMPLETE = "Incomplete: the "


def summarize(
    findings: list[Finding], mode: str, skipped: list[Hunk], failed_agents: list[str]
) -> str:
    counts = Counter(finding.severity for finding in findings)
    found = ", ".join(f"{counts[s]} {s}" for s in ("high", "medium", "low") if counts[s])
    lines = [f"Findings: {found or 'none'}."]
    if mode == "incremental":
        lines.append("Only changes since the last review were checked.")
    if skipped:
        files = sorted({hunk.path for hunk in skipped})
        more = f" and {len(files) - 10} more" if len(files) > 10 else ""
        lines.append(
            "Not fully reviewed because the change is too large: "
            + ", ".join(f"`{path}`" for path in files[:10])
            + more
            + "."
        )
    if failed_agents:
        lines.append(f"{INCOMPLETE}{', '.join(failed_agents)} check failed.")
    return "\n\n".join(lines)


async def no_lease() -> None:
    """For queues that manage ownership themselves."""


class ReviewProcessor:
    def __init__(
        self, github: GitHubClient | None = None, llm: LLM | None = None, indexer=None
    ):
        self.github = github or GitHubClient(GitHubAppAuth())
        self.llm = llm or ChatLLM()
        if indexer is None and settings.rag_enabled:
            # Imported here because ChromaDB is not installed on Vercel.
            from app.services.rag.indexer import RepositoryIndexer

            indexer = RepositoryIndexer(self.github)
        self.indexer = indexer
        self.pipeline = ReviewPipeline(self.llm)

        self.installations = GitHubInstallationService(
            GitHubInstallationRepository(), self.github.github_app_auth
        )
        self.repositories = RepositoryRepository()
        self.pull_requests = PullRequestService(PullRequestRepository())
        self.run_repository = ReviewRunRepository()
        self.runs = ReviewRunService(self.run_repository)
        self.reviews = ReviewService(ReviewRepository())
        self.publisher = GitHubReviewService(self.github)

    async def process(
        self, db: AsyncSession, job: ReviewJob, ensure_owner=no_lease
    ) -> str:
        """Review the pull request's current head. Safe to run again for the
        same job. Returns what happened."""
        github_pr = await self.github.get_pull_request(
            job.installation_id, job.owner, job.repo, job.number
        )
        if github_pr["state"] != "open":
            return self._finish("closed", "none")

        installation = await self.installations.get_or_create_installation(
            db, job.installation_id
        )
        repository = await self.repositories.get_or_create(
            db=db,
            installation_id=installation.id,
            github_repo_id=job.github_repo_id,
            name=job.repo,
            full_name=job.full_name,
            owner=job.owner,
            url=job.repo_url,
        )
        pull_request = await self.pull_requests.upsert(db, repository.id, github_pr)
        previous = await self.run_repository.get_last_completed(db, pull_request.id)

        head_sha = github_pr["head"]["sha"]
        run, _ = await self.runs.create_run(db, pull_request.id, head_sha)
        run_id_var.set(run.id)
        if run.status in ("COMPLETED", "PARTIAL", "SKIPPED"):
            return self._finish("already_reviewed", run.mode or "none")

        # Before any model call. An unpaid review never starts.
        payer = installation.account_id
        if not await charge_review(db, payer, run):
            run.status = "NO_CREDITS"
            await db.commit()
            await self._ask_for_credits(job, head_sha)
            return self._finish("no_credits", "none")

        run.base_sha = github_pr["base"]["sha"]
        run.base_branch = github_pr["base"]["ref"]
        await self.runs.mark_running(db, run)
        await db.commit()  # Gives the connection back while the model works.

        try:
            outcome = await self._review(db, job, run, previous, ensure_owner)
            # Incomplete, or nothing new that needed the model: no charge.
            if run.status == "PARTIAL" or not run.prompt_tokens:
                await refund_review(db, payer, run)
            return outcome
        except DiffTooLarge:
            await refund_review(db, payer, run)
            await self.runs.mark_skipped(db, run, "GitHub cannot show a diff this large")
            return self._finish("too_large", "none")
        except LeaseLost:
            # The run now belongs to another worker, so leave its status alone.
            raise
        except Exception as error:
            await db.rollback()
            await self.runs.mark_failed(db, run, f"{type(error).__name__}: {error}")
            await refund_review(db, payer, run)
            raise

    async def _ask_for_credits(self, job: ReviewJob, commit_sha: str) -> None:
        try:
            await self.publisher.publish_no_credits(job, commit_sha)
        except Exception:
            # The review is not coming either way, so do not retry the job.
            logger.warning("Could not post the credits notice", exc_info=True)

    async def _review(
        self,
        db: AsyncSession,
        job: ReviewJob,
        run: ReviewRun,
        previous: ReviewRun | None,
        ensure_owner,
    ) -> str:
        result = await self.reviews.load_result(db, run.id)
        await db.commit()
        changed_lines = 0

        if result is None:
            hunks, run.mode = await self._select_hunks(job, run, previous)
            changed_lines = sum(len(hunk.added) for hunk in hunks)
            comments = await self.github.get_pull_request_review_comments(
                job.installation_id, job.owner, job.repo, job.number
            )
            pipeline = self.pipeline
            if self.indexer is not None and hunks:
                context = await self.indexer.prepare(job, run.base_sha)
                if context is not None:
                    pipeline = ReviewPipeline(self.llm, context=context)
            outcome = await pipeline.run(hunks, comments)
            result = ReviewResult(
                findings=outcome.findings,
                summary=summarize(
                    outcome.findings, run.mode, outcome.skipped, outcome.failed_agents
                ),
            )
            self._record(run, outcome)
            await self.reviews.save_review(db, run.pull_request_id, run.id, result)
            await db.commit()

        published = await self.publisher.publish_review(
            job, run.id, run.commit_sha, result, ensure_owner
        )
        # A partial run is no base for an incremental review: the next push is
        # compared with the last complete one, so the failed checks catch up.
        await self.runs.mark_completed(db, run, partial=INCOMPLETE in result.summary)

        mode = run.mode or "full"
        if changed_lines:
            metrics.review_seconds.labels(mode, metrics.size_bucket(changed_lines)).observe(
                time.time() - job.received_at
            )
        return self._finish(published, mode)

    async def _select_hunks(
        self, job: ReviewJob, run: ReviewRun, previous: ReviewRun | None
    ) -> tuple[list[Hunk], str]:
        where = (job.installation_id, job.owner, job.repo)
        hunks = DiffParser.parse(
            await self.github.compare_diff(*where, run.base_sha, run.commit_sha)
        )
        if previous is None or previous.base_branch != run.base_branch:
            return hunks, "full"

        try:
            comparison = await self.github.compare(
                *where, previous.commit_sha, run.commit_sha
            )
            # Anything but "ahead" means the reviewed commit was rewritten.
            if (
                comparison["status"] != "ahead"
                or len(comparison.get("files", [])) >= MAX_COMPARE_FILES
            ):
                return hunks, "full"
            delta = await self.github.compare_diff(
                *where, previous.commit_sha, run.commit_sha
            )
        except Exception:
            # After a force-push GitHub may no longer have the old commit.
            logger.warning("Could not compare with the last review", exc_info=True)
            return hunks, "full"
        return select_new_hunks(hunks, DiffParser.parse(delta)), "incremental"

    @staticmethod
    def _record(run: ReviewRun, outcome: PipelineResult) -> None:
        run.prompt_tokens = outcome.usage.prompt_tokens
        run.completion_tokens = outcome.usage.completion_tokens
        run.llm_seconds = outcome.usage.seconds
        run.cost_usd = cost_usd(outcome.usage)
        metrics.cost_usd.observe(run.cost_usd)
        for finding in outcome.findings:
            metrics.findings.labels(finding.category, "kept").inc()
        for (category, reason), count in outcome.dropped.items():
            metrics.findings.labels(category, reason).inc(count)

    @staticmethod
    def _finish(outcome: str, mode: str) -> str:
        metrics.reviews.labels(outcome, mode).inc()
        logger.info("Review finished: %s (%s)", outcome, mode)
        return outcome
