"""Long-term vector memory (RAG) over past assessments, report summaries and news.

    PostgreSQL (Amazon RDS) -> pgvector cosine distance (`<=>`) in SQL
    SQLite (local dev)      -> brute-force cosine similarity in Python

Embeddings come from Amazon Titan Text Embeddings V2 (256 dims, normalized), or
from a deterministic hashing embedder offline. Each row records which model
produced it, so a search never compares vectors from different models.

Memory is best-effort: a failure here is logged and never breaks the pipeline.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from typing import Protocol

from sqlalchemy import Float, select
from sqlalchemy.orm import Session, sessionmaker

from ..config import Settings
from .db import EMBED_DIM, MemoryChunk

log = logging.getLogger(__name__)


class Embedder(Protocol):
    name: str
    min_relevance: float  # cosine score below which a hit is treated as noise (scale differs per model)

    def embed(self, text: str) -> list[float]: ...


STOPWORDS = frozenset(
    "a an the and or of in on at to for from by with about what which who whom did do does we our you your i me my "
    "is are was were be been it its this that these those there any find found before earlier previous previously "
    "tell show give please can could would should".split()
)


class HashingEmbedder:
    """Offline feature-hashing embedder over unigrams and bigrams.

    It only captures word overlap, not meaning, but it's deterministic and free,
    which is right for tests and local demos.
    """

    name = f"hashing-{EMBED_DIM}"
    min_relevance = 0.15
    _token = re.compile(r"[a-z0-9]+")

    def embed(self, text: str) -> list[float]:
        words = [
            w[:-1] if len(w) > 3 and w.endswith("s") else w
            for w in self._token.findall(text.lower())
            if w not in STOPWORDS
        ]
        features = words + [f"{a}_{b}" for a, b in zip(words, words[1:])]
        vec = [0.0] * EMBED_DIM
        for f in features:
            h = int.from_bytes(hashlib.blake2b(f.encode(), digest_size=8).digest(), "little")
            vec[h % EMBED_DIM] += 1.0 if (h >> 32) & 1 else -1.0
        norm = math.sqrt(sum(x * x for x in vec)) or 1.0
        return [x / norm for x in vec]


class TitanEmbedder:
    min_relevance = 0.35

    def __init__(self, model_id: str, region: str) -> None:
        import boto3

        self._client = boto3.client("bedrock-runtime", region_name=region)
        self._model_id = model_id
        self.name = f"{model_id}-{EMBED_DIM}"

    def embed(self, text: str) -> list[float]:
        body = json.dumps({"inputText": text[:8000], "dimensions": EMBED_DIM, "normalize": True})
        resp = self._client.invoke_model(modelId=self._model_id, body=body, contentType="application/json")
        return json.loads(resp["body"].read())["embedding"]


def make_embedder(settings: Settings) -> Embedder:
    if settings.embeddings_provider == "bedrock":
        return TitanEmbedder(settings.embedding_model_id, settings.aws_region)
    return HashingEmbedder()


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot / (na * nb)


def _row(chunk: MemoryChunk, score: float | None = None) -> dict:
    out = {
        "id": chunk.id,
        "kind": chunk.kind,
        "ref": chunk.ref,
        "country": chunk.country,
        "content": chunk.content,
        "meta": chunk.meta or {},
        "created_at": chunk.created_at.isoformat() if chunk.created_at else None,
    }
    if score is not None:
        out["score"] = round(score, 4)
    return out


class MemoryStore:
    SQLITE_SCAN_LIMIT = 5000

    def __init__(self, session_factory: sessionmaker[Session], embedder: Embedder) -> None:
        self._sf = session_factory
        self._embedder = embedder

    @property
    def min_relevance(self) -> float:
        return self._embedder.min_relevance

    def add(self, kind: str, content: str, *, ref: str | None = None, country: str | None = None, meta: dict | None = None) -> bool:
        return self.add_many([{"kind": kind, "content": content, "ref": ref, "country": country, "meta": meta}]) == 1

    def add_many(self, entries: list[dict]) -> int:
        """Insert entries, skipping any whose (kind, ref) already exists. Returns rows added."""
        if not entries:
            return 0
        try:
            with self._sf() as s:
                refs = {e["ref"] for e in entries if e.get("ref")}
                existing = set()
                if refs:
                    existing = {
                        (k, r)
                        for k, r in s.execute(
                            select(MemoryChunk.kind, MemoryChunk.ref).where(
                                MemoryChunk.ref.in_(refs), MemoryChunk.model == self._embedder.name
                            )
                        )
                    }
                added = 0
                for e in entries:
                    if e.get("ref") and (e["kind"], e["ref"]) in existing:
                        continue
                    s.add(
                        MemoryChunk(
                            kind=e["kind"],
                            ref=e.get("ref"),
                            country=e.get("country"),
                            model=self._embedder.name,
                            content=e["content"],
                            meta=e.get("meta") or {},
                            embedding=self._embedder.embed(e["content"]),
                        )
                    )
                    if e.get("ref"):
                        existing.add((e["kind"], e["ref"]))
                    added += 1
                s.commit()
                return added
        except Exception as exc:
            log.warning("memory write failed: %s", exc)
            return 0

    def search(self, query: str, k: int = 5, *, kind: str | None = None, country: str | None = None) -> list[dict]:
        try:
            qvec = self._embedder.embed(query)
            with self._sf() as s:
                stmt = select(MemoryChunk).where(MemoryChunk.model == self._embedder.name)
                if kind:
                    stmt = stmt.where(MemoryChunk.kind == kind)
                if country:
                    stmt = stmt.where(MemoryChunk.country == country)

                if s.get_bind().dialect.name == "postgresql":
                    distance = MemoryChunk.embedding.op("<=>", return_type=Float)(qvec)
                    rows = s.execute(stmt.add_columns(distance.label("d")).order_by(distance).limit(k)).all()
                    return [_row(c, 1.0 - d) for c, d in rows]

                chunks = s.scalars(stmt.order_by(MemoryChunk.id.desc()).limit(self.SQLITE_SCAN_LIMIT)).all()
                scored = sorted(((_cosine(qvec, c.embedding), c) for c in chunks), key=lambda t: -t[0])[:k]
                return [_row(c, sc) for sc, c in scored]
        except Exception as exc:
            log.warning("memory search failed: %s", exc)
            return []

    def latest(self, kind: str, *, country: str | None = None) -> dict | None:
        try:
            with self._sf() as s:
                stmt = select(MemoryChunk).where(MemoryChunk.kind == kind)
                if country:
                    stmt = stmt.where(MemoryChunk.country == country)
                chunk = s.scalars(stmt.order_by(MemoryChunk.created_at.desc(), MemoryChunk.id.desc()).limit(1)).first()
                return _row(chunk) if chunk else None
        except Exception as exc:
            log.warning("memory lookup failed: %s", exc)
            return None
