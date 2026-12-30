import asyncio
import io
import logging
import tarfile
import time

from app.core import metrics
from app.core.config import settings
from app.core.github_client import ArchiveTooLarge, GitHubClient
from app.schemas.job import ReviewJob
from app.services.rag.chunker import MAX_FILE_BYTES, Chunk, chunk_file, is_indexable
from app.services.rag.retriever import CodebaseContext
from app.services.rag.store import CodeStore

logger = logging.getLogger(__name__)


def read_archive(data: bytes) -> list[Chunk]:
    """Chunk a repository archive in memory. Nothing is written to disk or run."""
    chunks: list[Chunk] = []
    files = 0
    with tarfile.open(fileobj=io.BytesIO(data), mode="r|gz") as archive:
        for member in archive:
            # GitHub puts everything under one "owner-repo-sha/" folder.
            path = member.name.partition("/")[2]
            if not member.isfile() or member.size > MAX_FILE_BYTES or not is_indexable(path):
                continue
            files += 1
            if files > settings.index_max_files:
                logger.warning("Repository has too many files; indexed the first %s", files - 1)
                break
            chunks.extend(chunk_file(path, archive.extractfile(member).read()))
    return chunks


class RepositoryIndexer:
    def __init__(self, github: GitHubClient, store: CodeStore | None = None):
        self.github = github
        self._store = store
        self._locks: dict[int, asyncio.Lock] = {}

    async def _get_store(self) -> CodeStore:
        # Created on first use, so ChromaDB being down cannot stop the worker.
        if self._store is None:
            self._store = await asyncio.to_thread(CodeStore)
        return self._store

    async def prepare(self, job: ReviewJob, base_sha: str) -> CodebaseContext | None:
        """Bring the index to the PR's base commit. None when that fails: the
        review then goes ahead without codebase context."""
        started = time.perf_counter()
        try:
            store = await self._get_store()
            async with self._locks.setdefault(job.github_repo_id, asyncio.Lock()):
                current = await asyncio.to_thread(store.indexed_sha, job.github_repo_id)
                if current != base_sha:
                    data = await self.github.download_archive(
                        job.installation_id, job.owner, job.repo, base_sha
                    )
                    chunks = await asyncio.to_thread(read_archive, data)
                    counts = await asyncio.to_thread(
                        store.sync, job.github_repo_id, base_sha, chunks
                    )
                    logger.info("Indexed %s: %s", job.full_name, counts)
        except ArchiveTooLarge:
            logger.warning("%s is too large to index", job.full_name)
            metrics.rag_failures.inc()
            return None
        except Exception:
            logger.exception("Could not index %s", job.full_name)
            metrics.rag_failures.inc()
            return None
        metrics.rag_seconds.labels("index").observe(time.perf_counter() - started)
        return CodebaseContext(store, job.github_repo_id)
