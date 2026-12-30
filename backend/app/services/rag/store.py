import logging
from dataclasses import dataclass

import chromadb
from chromadb.api import ClientAPI
from chromadb.api.types import EmbeddingFunction

from app.core.config import settings
from app.services.rag.chunker import Chunk

logger = logging.getLogger(__name__)

BATCH = 64
# Embedding models read a few hundred words; the stored text stays complete.
EMBED_CHARS = 2000
MAX_CALLS = 200


@dataclass(frozen=True)
class StoredChunk:
    path: str
    name: str
    start: int
    end: int
    text: str

    @property
    def key(self) -> tuple[str, int]:
        return self.path, self.start


def embedding_function() -> EmbeddingFunction:
    if settings.embedding_backend == "ollama":
        from chromadb.utils.embedding_functions.ollama_embedding_function import (
            OllamaEmbeddingFunction,
        )

        return OllamaEmbeddingFunction(
            url=settings.ollama_base_url, model_name=settings.embedding_model
        )
    from chromadb.utils.embedding_functions import DefaultEmbeddingFunction

    return DefaultEmbeddingFunction()


class CodeStore:
    """One ChromaDB collection per repository, so a query cannot reach another
    repository's code. The methods block; call them from a thread."""

    def __init__(self, client: ClientAPI | None = None, embed: EmbeddingFunction | None = None):
        self.client = client or chromadb.HttpClient(
            host=settings.chroma_host, port=settings.chroma_port
        )
        self.embed = embed or embedding_function()

    def _collection(self, repo_id: int):
        # Vectors from different models cannot be compared, so the model is part
        # of the name. Embeddings are always passed in, never computed by Chroma.
        model = settings.embedding_backend + "-" + settings.embedding_model
        safe = "".join(c if c.isalnum() else "-" for c in model).strip("-")[:40].strip("-")
        return self.client.get_or_create_collection(
            f"repo-{repo_id}-{safe}", embedding_function=None
        )

    def indexed_sha(self, repo_id: int) -> str | None:
        return (self._collection(repo_id).metadata or {}).get("sha")

    def sync(self, repo_id: int, sha: str, chunks: list[Chunk]) -> dict[str, int]:
        """Make the collection match the chunks. Only new text is embedded."""
        collection = self._collection(repo_id)
        wanted: dict[str, Chunk] = {}
        for chunk in chunks:
            base = f"{chunk.path}::{chunk.name}::{chunk.kind}"
            key, number = base, 1
            while key in wanted:  # Overloads, or pieces of a plain file.
                number += 1
                key = f"{base}::{number}"
            wanted[key] = chunk

        stored = collection.get(include=["metadatas"])
        digests = {
            key: meta["digest"] for key, meta in zip(stored["ids"], stored["metadatas"])
        }
        gone = [key for key in digests if key not in wanted]
        changed = [key for key, chunk in wanted.items() if digests.get(key) != chunk.digest]
        same = [key for key in wanted if key in digests and digests[key] == wanted[key].digest]

        for part in _parts(gone):
            collection.delete(ids=part)
        for part in _parts(changed):
            texts = [wanted[key].text for key in part]
            collection.upsert(
                ids=part,
                documents=texts,
                embeddings=self.embed([
                    f"{wanted[key].path} {wanted[key].name}\n{wanted[key].text}"[:EMBED_CHARS]
                    for key in part
                ]),
                metadatas=[self._metadata(wanted[key]) for key in part],
            )
        for part in _parts(same):  # The code may have moved within its file.
            collection.update(ids=part, metadatas=[self._metadata(wanted[k]) for k in part])
        collection.modify(metadata={"sha": sha})
        return {"embedded": len(changed), "kept": len(same), "deleted": len(gone)}

    @staticmethod
    def _metadata(chunk: Chunk) -> dict:
        meta = {
            "path": chunk.path,
            "name": chunk.name,
            "symbol": chunk.symbol,
            "kind": chunk.kind,
            "start": chunk.start,
            "end": chunk.end,
            "digest": chunk.digest,
        }
        if chunk.calls:  # Chroma rejects empty lists.
            meta["calls"] = list(chunk.calls[:MAX_CALLS])
        return meta

    @staticmethod
    def _chunks(ids, documents, metadatas) -> list[StoredChunk]:
        return [
            StoredChunk(m["path"], m["name"], m["start"], m["end"], text)
            for _, text, m in zip(ids, documents, metadatas)
        ]

    def definitions(self, repo_id: int, symbol: str, limit: int) -> list[StoredChunk]:
        found = self._collection(repo_id).get(
            where={"$and": [{"symbol": symbol}, {"kind": {"$in": ["function", "class"]}}]},
            limit=limit,
        )
        return self._chunks(found["ids"], found["documents"], found["metadatas"])

    def callers(self, repo_id: int, symbol: str, limit: int) -> list[StoredChunk]:
        found = self._collection(repo_id).get(
            where={"calls": {"$contains": symbol}}, limit=limit
        )
        return self._chunks(found["ids"], found["documents"], found["metadatas"])

    def at_lines(self, repo_id: int, path: str, lines: set[int]) -> list[StoredChunk]:
        """Functions and classes of this file that contain any of the lines."""
        found = self._collection(repo_id).get(
            where={"$and": [{"path": path}, {"kind": {"$in": ["function", "class"]}}]}
        )
        return [
            chunk
            for chunk in self._chunks(found["ids"], found["documents"], found["metadatas"])
            if any(chunk.start <= line <= chunk.end for line in lines)
        ]

    def similar(self, repo_id: int, text: str, limit: int) -> list[StoredChunk]:
        collection = self._collection(repo_id)
        count = collection.count()
        if not count:
            return []
        found = collection.query(
            query_embeddings=self.embed([text[:EMBED_CHARS]]),
            n_results=min(limit, count),
        )
        return self._chunks(found["ids"][0], found["documents"][0], found["metadatas"][0])


def _parts(items: list) -> list[list]:
    return [items[i : i + BATCH] for i in range(0, len(items), BATCH)]
