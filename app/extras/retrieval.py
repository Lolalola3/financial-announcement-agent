"""Optional page-level SQLite FTS5 retrieval and citation-only QA.

The index is deliberately separate from the Alembic-managed Core schema.  It can
be deleted and rebuilt from immutable Core page records at any time.  Chinese
text uses an installed ``jieba`` package when explicitly available, otherwise a
deterministic character-bigram tokenizer is used without adding a Core
dependency.
"""

from __future__ import annotations

import importlib
import json
import math
import re
import sqlite3
import struct
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal

from app.extras.embeddings import EmbeddingProvider

_HASH_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_CJK_RUN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+")
_WORD_OR_CJK_RUN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+|[A-Za-z0-9]+")
_EXPECTATION_LANGUAGE = re.compile(
    r"超预期|不及预期|高于预期|低于预期|超出预期|未达预期|好于预期|差于预期"
)
_NUMERIC_ANCHOR = re.compile(
    r"\d|[零一二三四五六七八九十百千万亿点两〇○]+(?:元|股|万|亿|%|年|月|日|角|分)"
)
_MIN_LEXICAL_TOKEN_COVERAGE = 0.10
_MIN_SHORT_QUERY_TOKEN_COVERAGE = 0.60
_HYBRID_LEXICAL_AGREEMENT_RANK = 2
_HYBRID_DENSE_AGREEMENT_RANK = 4
_DENSE_ONLY_CONFIDENCE = 0.80
_FILTER_COLUMNS = {
    "source": "p.source",
    "source_id": "p.source_id",
    "version_id": "p.version_id",
    "content_sha256": "p.content_sha256",
    "issuer_code": "p.issuer_code",
    "category": "p.category",
    "published_at": "p.published_at",
    "revision_relation": "p.revision_relation",
}

TokenizerMode = Literal["auto", "jieba", "bigram"]
SearchStrategy = Literal["lexical", "hybrid"]


class FTS5UnavailableError(RuntimeError):
    """Raised only by this optional module when the SQLite build lacks FTS5."""


@dataclass(frozen=True)
class RetrievalPage:
    """One immutable, page-addressable retrieval record."""

    source: str
    source_id: str
    version_id: str
    content_sha256: str
    page_number: int
    text_hash: str
    text: str
    is_latest: bool = True
    issuer_code: str | None = None
    category: str | None = None
    published_at: str | None = None
    revision_relation: str = "none"
    metadata: Mapping[str, str | int | bool | None] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.source.strip() or not self.source_id.strip() or not self.version_id.strip():
            raise ValueError("source, source_id and version_id must be non-empty")
        if not _HASH_PATTERN.fullmatch(self.content_sha256):
            raise ValueError("content_sha256 must be a lowercase SHA-256")
        if not _HASH_PATTERN.fullmatch(self.text_hash):
            raise ValueError("text_hash must be a lowercase SHA-256")
        if self.page_number < 1:
            raise ValueError("page_number must be one-based")

    @property
    def identity(self) -> str:
        return f"{self.source}:{self.source_id}@{self.version_id}#page={self.page_number}"


@dataclass(frozen=True)
class SearchHit:
    source: str
    source_id: str
    version_id: str
    content_sha256: str
    page_number: int
    text_hash: str
    snippet: str
    citation: str
    rank: float
    issuer_code: str | None
    category: str | None
    published_at: str | None
    revision_relation: str
    metadata: Mapping[str, Any]
    lexical_rank: int | None = None
    dense_rank: int | None = None
    lexical_score: float | None = None
    dense_score: float | None = None
    fusion_score: float | None = None

    @property
    def identity(self) -> str:
        return f"{self.source}:{self.source_id}@{self.version_id}#page={self.page_number}"


@dataclass(frozen=True)
class Benchmark:
    """A time-stamped external comparison source supplied by the caller."""

    source: str
    as_of: date | datetime | str
    text: str

    @property
    def complete(self) -> bool:
        return bool(self.source.strip() and str(self.as_of).strip() and self.text.strip())


@dataclass(frozen=True)
class GroundedFact:
    statement: str
    snippet: str
    citations: tuple[str, ...]
    supported: bool = True
    refusal_code: str | None = None


@dataclass(frozen=True)
class QAResult:
    answer: str
    citations: tuple[str, ...]
    refused: bool
    refusal_code: str | None = None
    facts: tuple[GroundedFact, ...] = ()


@dataclass(frozen=True)
class RetrievalQueryCase:
    """One frozen retrieval judgment for a 10--40 query optional evaluation.

    ``relevant_identities`` are pages that must appear in the top-k results.
    ``excluded_identities`` (revision-isolation cases) must NOT appear unless
    ``include_history`` is explicitly enabled.
    """

    query_id: str
    query: str
    relevant_identities: frozenset[str]
    filters: Mapping[str, str | int | bool | None] = field(default_factory=dict)
    include_history: bool = False
    excluded_identities: frozenset[str] = frozenset()
    expect_no_answer: bool = False


@dataclass(frozen=True)
class RetrievalMetrics:
    query_count: int
    recall_at_5: float
    mrr: float
    metadata_filter_accuracy: float
    citation_precision: float
    returned_hits: int
    cited_hits: int
    no_answer_accuracy: float = 1.0
    history_isolation_accuracy: float = 1.0


def retrieval_policy() -> dict[str, str | float | bool]:
    """Return the exact confidence contract recorded in evaluation reports."""

    return {
        "minimum_lexical_token_coverage": _MIN_LEXICAL_TOKEN_COVERAGE,
        "minimum_short_query_token_coverage": _MIN_SHORT_QUERY_TOKEN_COVERAGE,
        "hybrid_agreement": (
            f"lexical_rank<={_HYBRID_LEXICAL_AGREEMENT_RANK} and "
            f"dense_rank<={_HYBRID_DENSE_AGREEMENT_RANK}"
        ),
        "dense_only_minimum_cosine": _DENSE_ONLY_CONFIDENCE,
        "numeric_anchor_citation_rerank": True,
        "latest_view_default": True,
    }


def fts5_available(connection: sqlite3.Connection | None = None) -> bool:
    """Probe FTS5 without mutating a caller's database."""

    if connection is None:
        probe = sqlite3.connect(":memory:")
        try:
            probe.execute("CREATE VIRTUAL TABLE probe_fts5 USING fts5(text)")
            return True
        except sqlite3.OperationalError:
            return False
        finally:
            probe.close()
    try:
        connection.execute("SAVEPOINT retrieval_fts_probe")
        connection.execute("CREATE VIRTUAL TABLE temp.probe_retrieval_fts5 USING fts5(text)")
        connection.execute("DROP TABLE temp.probe_retrieval_fts5")
        connection.execute("RELEASE retrieval_fts_probe")
        return True
    except sqlite3.OperationalError:
        try:
            connection.execute("ROLLBACK TO retrieval_fts_probe")
            connection.execute("RELEASE retrieval_fts_probe")
        except sqlite3.OperationalError:
            pass
        return False


def tokenize_chinese(text: str, *, mode: TokenizerMode = "auto") -> tuple[str, ...]:
    """Tokenize Chinese deterministically, with optional jieba pre-segmentation."""

    resolved, segment = _resolve_tokenizer(mode)
    if resolved == "jieba" and segment is not None:
        return tuple(
            token.casefold()
            for token in segment(text)
            if token.strip() and _WORD_OR_CJK_RUN.fullmatch(token.strip())
        )
    tokens: list[str] = []
    for match in _WORD_OR_CJK_RUN.finditer(text):
        value = match.group(0).casefold()
        if _CJK_RUN.fullmatch(value):
            if len(value) == 1:
                tokens.append(value)
            else:
                tokens.extend(value[index : index + 2] for index in range(len(value) - 1))
        else:
            tokens.append(value)
    return tuple(tokens)


def initialize_index(connection: sqlite3.Connection) -> None:
    """Create optional, rebuildable FTS tables outside the Core migrations."""

    if not fts5_available(connection):
        raise FTS5UnavailableError(
            "SQLite FTS5 is unavailable; retrieval is an optional extra and Core remains usable"
        )
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS retrieval_config (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS retrieval_page (
            rowid INTEGER PRIMARY KEY,
            source TEXT NOT NULL,
            source_id TEXT NOT NULL,
            version_id TEXT NOT NULL,
            content_sha256 TEXT NOT NULL,
            page_number INTEGER NOT NULL CHECK (page_number >= 1),
            text_hash TEXT NOT NULL,
            text TEXT NOT NULL,
            issuer_code TEXT,
            category TEXT,
            published_at TEXT,
            revision_relation TEXT NOT NULL,
            is_latest INTEGER NOT NULL CHECK (is_latest IN (0, 1)),
            metadata_json TEXT NOT NULL,
            UNIQUE (source, source_id, version_id, page_number)
        );
        CREATE INDEX IF NOT EXISTS ix_retrieval_page_latest
            ON retrieval_page (is_latest, source, category, issuer_code);
        CREATE VIRTUAL TABLE IF NOT EXISTS retrieval_page_fts
            USING fts5(tokens, tokenize='unicode61');
        CREATE TABLE IF NOT EXISTS retrieval_embedding (
            rowid INTEGER PRIMARY KEY,
            dimension INTEGER NOT NULL CHECK (dimension > 0),
            vector BLOB NOT NULL,
            FOREIGN KEY (rowid) REFERENCES retrieval_page(rowid) ON DELETE CASCADE
        );
        """
    )


def build_index(
    connection: sqlite3.Connection,
    pages: Iterable[RetrievalPage],
    *,
    include_history: bool = False,
    tokenizer: TokenizerMode = "auto",
    embedding_provider: EmbeddingProvider | None = None,
) -> int:
    """Atomically replace the optional index; latest view is the safe default."""

    initialize_index(connection)
    resolved, _ = _resolve_tokenizer(tokenizer)
    selected = [page for page in pages if include_history or page.is_latest]
    try:
        connection.execute("BEGIN")
        connection.execute("DELETE FROM retrieval_embedding")
        connection.execute("DELETE FROM retrieval_page_fts")
        connection.execute("DELETE FROM retrieval_page")
        connection.execute("DELETE FROM retrieval_config")
        connection.execute(
            "INSERT INTO retrieval_config(key, value) VALUES ('tokenizer', ?)", (resolved,)
        )
        connection.execute(
            "INSERT INTO retrieval_config(key, value) VALUES ('includes_history', ?)",
            ("1" if include_history else "0",),
        )
        if embedding_provider is not None:
            for key, value in (
                ("embedding_model", embedding_provider.model_id),
                ("embedding_revision", embedding_provider.revision),
                ("embedding_dimension", str(embedding_provider.dimension)),
            ):
                connection.execute(
                    "INSERT INTO retrieval_config(key, value) VALUES (?, ?)", (key, value)
                )
        inserted = 0
        embedded_rows: list[tuple[int, str]] = []
        for page in selected:
            if not page.text.strip():
                continue
            cursor = connection.execute(
                """
                INSERT INTO retrieval_page(
                    source, source_id, version_id, content_sha256, page_number, text_hash,
                    text, issuer_code, category, published_at, revision_relation, is_latest,
                    metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    page.source,
                    page.source_id,
                    page.version_id,
                    page.content_sha256,
                    page.page_number,
                    page.text_hash,
                    page.text,
                    page.issuer_code,
                    page.category,
                    page.published_at,
                    page.revision_relation,
                    int(page.is_latest),
                    json.dumps(dict(page.metadata), ensure_ascii=False, sort_keys=True),
                ),
            )
            rowid = cursor.lastrowid
            tokens = " ".join(tokenize_chinese(page.text, mode=resolved))
            if not tokens or rowid is None:
                connection.execute("DELETE FROM retrieval_page WHERE rowid = ?", (rowid,))
                continue
            connection.execute(
                "INSERT INTO retrieval_page_fts(rowid, tokens) VALUES (?, ?)", (rowid, tokens)
            )
            embedded_rows.append((rowid, page.text))
            inserted += 1
        if embedding_provider is not None and embedded_rows:
            vectors = embedding_provider.encode_documents(
                tuple(text for _, text in embedded_rows)
            )
            if len(vectors) != len(embedded_rows):
                raise RuntimeError("embedding provider returned an incomplete document batch")
            for (rowid, _), vector in zip(embedded_rows, vectors, strict=True):
                connection.execute(
                    "INSERT INTO retrieval_embedding(rowid, dimension, vector) VALUES (?, ?, ?)",
                    (rowid, embedding_provider.dimension, _pack_vector(vector)),
                )
        connection.commit()
        return inserted
    except Exception:
        connection.rollback()
        raise


def build_index_from_core(
    core_database_path: Path,
    index_database_path: Path,
    *,
    include_history: bool = False,
    tokenizer: TokenizerMode = "auto",
    embedding_provider: EmbeddingProvider | None = None,
) -> int:
    """Read Core immutably and rebuild a separate optional retrieval database."""

    if not core_database_path.is_file():
        raise FileNotFoundError(core_database_path)
    core_uri = f"{core_database_path.resolve().as_uri()}?mode=ro"
    with sqlite3.connect(core_uri, uri=True) as core_connection:
        pages = tuple(_load_core_pages(core_connection, include_history=include_history))
    index_database_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(index_database_path) as index_connection:
        return build_index(
            index_connection,
            pages,
            include_history=include_history,
            tokenizer=tokenizer,
            embedding_provider=embedding_provider,
        )


def _lexical_search(
    connection: sqlite3.Connection,
    query: str,
    *,
    limit: int = 5,
    filters: Mapping[str, str | int | bool | None] | None = None,
    include_history: bool = False,
) -> tuple[SearchHit, ...]:
    """Return FTS5/BM25 page hits with stable, hash-bound citations."""

    if not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100")
    mode = _configured_tokenizer(connection)
    tokens = tuple(dict.fromkeys(tokenize_chinese(query, mode=mode)))
    if not tokens:
        return ()
    match_expression = " OR ".join(f'"{token}"' for token in tokens)
    clauses = ["retrieval_page_fts MATCH ?"]
    parameters: list[Any] = [match_expression]
    if not include_history:
        clauses.append("p.is_latest = 1")
    for key, value in sorted((filters or {}).items()):
        column = _FILTER_COLUMNS.get(key)
        if column is None:
            raise ValueError(f"unsupported metadata filter: {key}")
        if value is None:
            clauses.append(f"{column} IS NULL")
        else:
            clauses.append(f"{column} = ?")
            parameters.append(value)
    candidate_limit = min(1000, max(100, limit * 20))
    parameters.append(candidate_limit)
    rows = connection.execute(
        f"""
        SELECT p.*, bm25(retrieval_page_fts) AS rank
        FROM retrieval_page_fts
        JOIN retrieval_page AS p ON p.rowid = retrieval_page_fts.rowid
        WHERE {' AND '.join(clauses)}
        ORDER BY rank, p.source, p.source_id, p.version_id, p.page_number
        LIMIT ?
        """,
        parameters,
    ).fetchall()
    column_names = [
        "rowid",
        "source",
        "source_id",
        "version_id",
        "content_sha256",
        "page_number",
        "text_hash",
        "text",
        "issuer_code",
        "category",
        "published_at",
        "revision_relation",
        "is_latest",
        "metadata_json",
        "rank",
    ]
    hits: list[SearchHit] = []
    query_token_set = set(tokens)
    minimum_coverage = (
        _MIN_SHORT_QUERY_TOKEN_COVERAGE
        if len(query_token_set) <= 4
        else _MIN_LEXICAL_TOKEN_COVERAGE
    )
    query_terms = _surface_terms(query)
    for raw_row in rows:
        row = dict(zip(column_names, raw_row, strict=False))
        page_tokens = set(tokenize_chinese(str(row["text"]), mode=mode))
        token_coverage = len(query_token_set.intersection(page_tokens)) / len(query_token_set)
        if token_coverage < minimum_coverage:
            continue
        citation = _citation(row)
        hits.append(
            SearchHit(
                source=str(row["source"]),
                source_id=str(row["source_id"]),
                version_id=str(row["version_id"]),
                content_sha256=str(row["content_sha256"]),
                page_number=int(row["page_number"]),
                text_hash=str(row["text_hash"]),
                snippet=_short_snippet(str(row["text"]), query_terms),
                citation=citation,
                rank=float(row["rank"]),
                issuer_code=_optional_string(row["issuer_code"]),
                category=_optional_string(row["category"]),
                published_at=_optional_string(row["published_at"]),
                revision_relation=str(row["revision_relation"]),
                metadata=json.loads(str(row["metadata_json"])),
                lexical_score=token_coverage,
            )
        )
    return tuple(hits[:limit])


def search(
    connection: sqlite3.Connection,
    query: str,
    *,
    limit: int = 5,
    filters: Mapping[str, str | int | bool | None] | None = None,
    include_history: bool = False,
    strategy: SearchStrategy = "lexical",
    embedding_provider: EmbeddingProvider | None = None,
    minimum_dense_score: float = 0.45,
) -> tuple[SearchHit, ...]:
    """Search latest pages using BM25 or revision-pinned dense/BM25 RRF.

    Hybrid mode fails closed when the index and provider model contracts differ; it never
    silently falls back to lexical search while claiming semantic retrieval.
    """

    if strategy not in {"lexical", "hybrid"}:
        raise ValueError(f"unsupported retrieval strategy: {strategy}")
    if not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100")
    if strategy == "lexical":
        return _lexical_search(
            connection,
            query,
            limit=limit,
            filters=filters,
            include_history=include_history,
        )
    if embedding_provider is None:
        raise ValueError("hybrid retrieval requires an explicit embedding provider")
    if not 0.0 <= minimum_dense_score <= 1.0:
        raise ValueError("minimum_dense_score must be between 0 and 1")
    candidate_limit = min(100, max(20, limit * 10))
    lexical = _lexical_search(
        connection,
        query,
        limit=candidate_limit,
        filters=filters,
        include_history=include_history,
    )
    dense = _dense_search(
        connection,
        query,
        limit=candidate_limit,
        filters=filters,
        include_history=include_history,
        embedding_provider=embedding_provider,
        minimum_score=minimum_dense_score,
    )
    fused = _reciprocal_rank_fusion(lexical, dense, limit=limit)
    has_agreement = any(
        hit.lexical_rank is not None
        and hit.lexical_rank <= _HYBRID_LEXICAL_AGREEMENT_RANK
        and hit.dense_rank is not None
        and hit.dense_rank <= _HYBRID_DENSE_AGREEMENT_RANK
        for hit in fused
    )
    has_high_confidence_dense = any(
        hit.dense_score is not None and hit.dense_score >= _DENSE_ONLY_CONFIDENCE
        for hit in fused
    )
    return fused if has_agreement or has_high_confidence_dense else ()


def _dense_search(
    connection: sqlite3.Connection,
    query: str,
    *,
    limit: int,
    filters: Mapping[str, str | int | bool | None] | None,
    include_history: bool,
    embedding_provider: EmbeddingProvider,
    minimum_score: float,
) -> tuple[SearchHit, ...]:
    _validate_embedding_contract(connection, embedding_provider)
    query_vector = _normalized_vector(embedding_provider.encode_query(query))
    clauses: list[str] = []
    parameters: list[Any] = []
    if not include_history:
        clauses.append("p.is_latest = 1")
    for key, value in sorted((filters or {}).items()):
        column = _FILTER_COLUMNS.get(key)
        if column is None:
            raise ValueError(f"unsupported metadata filter: {key}")
        if value is None:
            clauses.append(f"{column} IS NULL")
        else:
            clauses.append(f"{column} = ?")
            parameters.append(value)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = connection.execute(
        f"""
        SELECT p.*, e.dimension, e.vector
        FROM retrieval_embedding AS e
        JOIN retrieval_page AS p ON p.rowid = e.rowid
        {where}
        ORDER BY p.source, p.source_id, p.version_id, p.page_number
        """,
        parameters,
    ).fetchall()
    column_names = [
        "rowid",
        "source",
        "source_id",
        "version_id",
        "content_sha256",
        "page_number",
        "text_hash",
        "text",
        "issuer_code",
        "category",
        "published_at",
        "revision_relation",
        "is_latest",
        "metadata_json",
        "dimension",
        "vector",
    ]
    scored: list[tuple[float, Mapping[str, Any]]] = []
    for raw_row in rows:
        row = dict(zip(column_names, raw_row, strict=True))
        vector = _unpack_vector(bytes(row["vector"]), int(row["dimension"]))
        score = sum(left * right for left, right in zip(query_vector, vector, strict=True))
        if score >= minimum_score:
            scored.append((score, row))
    scored.sort(
        key=lambda item: (
            -item[0],
            str(item[1]["source"]),
            str(item[1]["source_id"]),
            str(item[1]["version_id"]),
            int(item[1]["page_number"]),
        )
    )
    query_terms = _surface_terms(query)
    hits: list[SearchHit] = []
    for score, item_row in scored[:limit]:
        hits.append(
            SearchHit(
                source=str(item_row["source"]),
                source_id=str(item_row["source_id"]),
                version_id=str(item_row["version_id"]),
                content_sha256=str(item_row["content_sha256"]),
                page_number=int(item_row["page_number"]),
                text_hash=str(item_row["text_hash"]),
                snippet=_short_snippet(str(item_row["text"]), query_terms),
                citation=_citation(item_row),
                rank=-score,
                issuer_code=_optional_string(item_row["issuer_code"]),
                category=_optional_string(item_row["category"]),
                published_at=_optional_string(item_row["published_at"]),
                revision_relation=str(item_row["revision_relation"]),
                metadata=json.loads(str(item_row["metadata_json"])),
                dense_score=score,
            )
        )
    return tuple(hits)


def _reciprocal_rank_fusion(
    lexical: Sequence[SearchHit], dense: Sequence[SearchHit], *, limit: int, rrf_k: int = 60
) -> tuple[SearchHit, ...]:
    if rrf_k < 1:
        raise ValueError("rrf_k must be positive")
    hits = {hit.identity: hit for hit in (*lexical, *dense)}
    lexical_ranks = {hit.identity: rank for rank, hit in enumerate(lexical, start=1)}
    dense_ranks = {hit.identity: rank for rank, hit in enumerate(dense, start=1)}
    lexical_hits = {hit.identity: hit for hit in lexical}
    dense_hits = {hit.identity: hit for hit in dense}
    scored: list[tuple[float, str]] = []
    for identity in hits:
        score = 0.0
        if identity in lexical_ranks:
            score += 1.0 / (rrf_k + lexical_ranks[identity])
        if identity in dense_ranks:
            score += 1.0 / (rrf_k + dense_ranks[identity])
        scored.append((score, identity))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return tuple(
        replace(
            hits[identity],
            rank=-score,
            lexical_rank=lexical_ranks.get(identity),
            dense_rank=dense_ranks.get(identity),
            lexical_score=(
                lexical_hits[identity].lexical_score if identity in lexical_hits else None
            ),
            dense_score=dense_hits[identity].dense_score if identity in dense_hits else None,
            fusion_score=score,
        )
        for score, identity in scored[:limit]
    )


def answer_question(
    connection: sqlite3.Connection,
    question: str,
    *,
    filters: Mapping[str, str | int | bool | None] | None = None,
    benchmark: Benchmark | None = None,
    limit: int = 3,
    citation_limit: int = 1,
    include_history: bool = False,
    strategy: SearchStrategy = "lexical",
    embedding_provider: EmbeddingProvider | None = None,
) -> QAResult:
    """Answer only from conservatively selected snippets.

    ``limit`` controls retrieval recall.  ``citation_limit`` is deliberately separate so
    low-ranked candidates are not presented as supporting citations merely because they were
    useful to the retrieval stage.
    """

    if _EXPECTATION_LANGUAGE.search(question) and (benchmark is None or not benchmark.complete):
        return QAResult(
            answer=(
                "拒绝判断超预期或不及预期: 缺少同时带 source 和 as_of 的外部基准。"
                "可改问公告披露的同比增长、扭亏或减亏事实。"
            ),
            citations=(),
            refused=True,
            refusal_code="benchmark_required",
        )
    if not 1 <= citation_limit <= limit:
        raise ValueError("citation_limit must be between 1 and retrieval limit")
    retrieved = search(
        connection,
        question,
        limit=limit,
        filters=filters,
        include_history=include_history,
        strategy=strategy,
        embedding_provider=embedding_provider,
    )
    hits = select_citation_hits(retrieved, limit=citation_limit, query=question)
    if not retrieved:
        return QAResult(
            answer="未在当前 latest-view 页级索引中找到可引用内容。",
            citations=(),
            refused=True,
            refusal_code="no_evidence",
        )
    facts = tuple(
        GroundedFact(
            statement=hit.snippet,
            snippet=hit.snippet,
            citations=(hit.citation,),
        )
        for hit in hits
    )
    statements = [f"{fact.statement} {fact.citations[0]}" for fact in facts]
    prefix = "仅依据已检索公告页: "
    if benchmark is not None and benchmark.complete:
        prefix += f"外部基准来源={benchmark.source}, as_of={benchmark.as_of}; "
    return QAResult(
        answer=prefix + "; ".join(statements),
        citations=tuple(hit.citation for hit in hits),
        refused=False,
        facts=facts,
    )


def select_citation_hits(
    hits: Sequence[SearchHit], *, limit: int = 1, query: str | None = None
) -> tuple[SearchHit, ...]:
    """Select a small, source-diverse citation set from ranked retrieval candidates.

    The first pass keeps at most one page per immutable announcement version.  A second pass
    fills any explicitly requested remaining slots.  The default of one citation matches the
    current single-fact query contract and avoids citation dumping.
    """

    if not 1 <= limit <= 20:
        raise ValueError("citation limit must be between 1 and 20")
    candidates = list(hits)
    if query is not None and _NUMERIC_ANCHOR.search(query):
        candidates.sort(
            key=lambda hit: (
                hit.lexical_rank is None,
                hit.lexical_rank if hit.lexical_rank is not None else 10**9,
                -float(hit.lexical_score or 0.0),
                hit.identity,
            )
        )
    selected: list[SearchHit] = []
    seen_versions: set[tuple[str, str, str]] = set()
    for hit in candidates:
        version = (hit.source, hit.source_id, hit.version_id)
        if version in seen_versions:
            continue
        selected.append(hit)
        seen_versions.add(version)
        if len(selected) == limit:
            return tuple(selected)
    for hit in candidates:
        if hit in selected:
            continue
        selected.append(hit)
        if len(selected) == limit:
            break
    return tuple(selected)


def evaluate_query_set(
    connection: sqlite3.Connection,
    cases: Sequence[RetrievalQueryCase],
    *,
    k: int = 5,
    strategy: SearchStrategy = "lexical",
    embedding_provider: EmbeddingProvider | None = None,
) -> RetrievalMetrics:
    """Evaluate a frozen 10--40 Chinese query set with transparent definitions."""

    if not 10 <= len(cases) <= 40:
        raise ValueError("the optional retrieval query set must contain 10 to 40 cases")
    recall_sum = 0.0
    reciprocal_rank_sum = 0.0
    answerable_count = 0
    relevant_returned = 0
    returned_hits = 0
    cited_hits = 0
    filter_case_scores: list[float] = []
    no_answer_scores: list[float] = []
    history_isolation_scores: list[float] = []
    for case in cases:
        hits = search(
            connection,
            case.query,
            limit=k,
            filters=case.filters,
            include_history=case.include_history,
            strategy=strategy,
            embedding_provider=embedding_provider,
        )
        identities = [hit.identity for hit in hits]
        if case.expect_no_answer:
            no_answer_scores.append(float(not hits))
        if case.excluded_identities:
            history_isolation_scores.append(
                float(not case.excluded_identities.intersection(identities))
            )
        matched = case.relevant_identities.intersection(identities)
        if case.relevant_identities:
            answerable_count += 1
            recall_sum += len(matched) / len(case.relevant_identities)
        first_rank = next(
            (rank for rank, identity in enumerate(identities, start=1) if identity in matched),
            None,
        )
        reciprocal_rank_sum += 1 / first_rank if first_rank is not None else 0.0
        returned_hits += len(hits)
        citations = select_citation_hits(hits, limit=1, query=case.query) if hits else ()
        cited_identities = {hit.identity for hit in citations}
        relevant_returned += len(case.relevant_identities.intersection(cited_identities))
        cited_hits += len(citations)
        if case.filters:
            if not hits:
                filter_case_scores.append(1.0 if case.expect_no_answer else 0.0)
            else:
                correct = sum(_hit_matches_filters(hit, case.filters) for hit in hits)
                filter_case_scores.append(correct / len(hits))
    query_count = len(cases)
    return RetrievalMetrics(
        query_count=query_count,
        recall_at_5=recall_sum / answerable_count if answerable_count else 0.0,
        mrr=reciprocal_rank_sum / answerable_count if answerable_count else 0.0,
        metadata_filter_accuracy=(
            sum(filter_case_scores) / len(filter_case_scores) if filter_case_scores else 1.0
        ),
        citation_precision=(relevant_returned / cited_hits if cited_hits else 0.0),
        returned_hits=returned_hits,
        cited_hits=cited_hits,
        no_answer_accuracy=(
            sum(no_answer_scores) / len(no_answer_scores) if no_answer_scores else 1.0
        ),
        history_isolation_accuracy=(
            sum(history_isolation_scores) / len(history_isolation_scores)
            if history_isolation_scores
            else 1.0
        ),
    )


def _resolve_tokenizer(
    mode: TokenizerMode,
) -> tuple[Literal["jieba", "bigram"], Callable[[str], Sequence[str]] | None]:
    if mode not in {"auto", "jieba", "bigram"}:
        raise ValueError(f"unsupported tokenizer: {mode}")
    if mode != "bigram":
        try:
            module: Any = importlib.import_module("jieba")
            return "jieba", module.lcut
        except ImportError:
            if mode == "jieba":
                raise RuntimeError(
                    "jieba tokenizer requested but optional jieba package is not installed"
                ) from None
    return "bigram", None


def _configured_tokenizer(connection: sqlite3.Connection) -> Literal["jieba", "bigram"]:
    try:
        value = connection.execute(
            "SELECT value FROM retrieval_config WHERE key = 'tokenizer'"
        ).fetchone()
    except sqlite3.OperationalError as exc:
        raise RuntimeError("retrieval index is not initialized") from exc
    if value is None or value[0] not in {"jieba", "bigram"}:
        raise RuntimeError("retrieval index has no valid tokenizer configuration")
    return "jieba" if value[0] == "jieba" else "bigram"


def _validate_embedding_contract(
    connection: sqlite3.Connection, provider: EmbeddingProvider
) -> None:
    try:
        rows = connection.execute(
            """
            SELECT key, value FROM retrieval_config
            WHERE key IN ('embedding_model', 'embedding_revision', 'embedding_dimension')
            """
        ).fetchall()
    except sqlite3.OperationalError as exc:
        raise RuntimeError("retrieval index is not initialized") from exc
    configured = {str(key): str(value) for key, value in rows}
    expected = {
        "embedding_model": provider.model_id,
        "embedding_revision": provider.revision,
        "embedding_dimension": str(provider.dimension),
    }
    if configured != expected:
        raise RuntimeError(
            "dense index/provider contract mismatch; rebuild the optional retrieval index"
        )


def _normalized_vector(values: Sequence[float]) -> tuple[float, ...]:
    vector = tuple(float(value) for value in values)
    if not vector or any(not math.isfinite(value) for value in vector):
        raise ValueError("embedding vectors must be finite and non-empty")
    norm = math.sqrt(sum(value * value for value in vector))
    if norm <= 0:
        raise ValueError("embedding vectors must have a non-zero norm")
    return tuple(value / norm for value in vector)


def _pack_vector(values: Sequence[float]) -> bytes:
    vector = _normalized_vector(values)
    return struct.pack(f"<{len(vector)}f", *vector)


def _unpack_vector(payload: bytes, dimension: int) -> tuple[float, ...]:
    if dimension < 1 or len(payload) != dimension * 4:
        raise RuntimeError("dense index contains an invalid vector payload")
    return _normalized_vector(struct.unpack(f"<{dimension}f", payload))


def _load_core_pages(
    connection: sqlite3.Connection, *, include_history: bool
) -> Iterable[RetrievalPage]:
    history_clause = "" if include_history else "AND av.id = a.latest_version_id"
    try:
        rows = connection.execute(
            f"""
            SELECT
                a.source, a.source_announcement_id, av.id, av.content_sha256,
                p.page_number, p.normalized_text_hash, p.blocks_json,
                (av.id = a.latest_version_id) AS is_latest,
                a.issuer_code, av.published_at, av.revision_relation,
                (
                    SELECT e.category FROM extraction AS e
                    WHERE e.announcement_version_id = av.id
                    ORDER BY e.created_at DESC, e.id DESC LIMIT 1
                ) AS category
            FROM announcement AS a
            JOIN announcement_version AS av ON av.announcement_id = a.id
            JOIN document AS d ON d.announcement_version_id = av.id
            JOIN page AS p ON p.document_id = d.id
            WHERE p.is_usable = 1 {history_clause}
            ORDER BY a.source, a.source_announcement_id, av.created_at, p.page_number
            """
        ).fetchall()
    except sqlite3.OperationalError as exc:
        raise ValueError(f"Core database does not expose the expected page schema: {exc}") from exc
    for row in rows:
        text = _text_from_blocks(str(row[6]))
        yield RetrievalPage(
            source=str(row[0]),
            source_id=str(row[1]),
            version_id=str(row[2]),
            content_sha256=str(row[3]),
            page_number=int(row[4]),
            text_hash=str(row[5]),
            text=text,
            is_latest=bool(row[7]),
            issuer_code=_optional_string(row[8]),
            published_at=_optional_string(row[9]),
            revision_relation=str(row[10]),
            category=_optional_string(row[11]),
            metadata={"is_usable": True},
        )


def _text_from_blocks(serialized: str) -> str:
    try:
        blocks = json.loads(serialized)
    except json.JSONDecodeError as exc:
        raise ValueError("invalid Core blocks_json") from exc
    if not isinstance(blocks, list):
        raise ValueError("Core blocks_json must be a list")
    text_parts = [
        str(block[4]).strip()
        for block in blocks
        if isinstance(block, list) and len(block) >= 5 and str(block[4]).strip()
    ]
    return "\n".join(text_parts)


def _surface_terms(query: str) -> tuple[str, ...]:
    return tuple(match.group(0) for match in _WORD_OR_CJK_RUN.finditer(query))


def _short_snippet(text: str, terms: Sequence[str], *, max_length: int = 180) -> str:
    visible = "".join(
        character
        for character in text
        if unicodedata.category(character) not in {"Cc", "Cf", "Co", "Cs"}
    )
    normalized = re.sub(r"\s+", " ", visible).strip()
    positions = [normalized.casefold().find(term.casefold()) for term in terms]
    positions = [position for position in positions if position >= 0]
    center = min(positions) if positions else 0
    start = max(0, center - max_length // 3)
    end = min(len(normalized), start + max_length)
    snippet = normalized[start:end]
    if start:
        snippet = "…" + snippet
    if end < len(normalized):
        snippet += "…"
    return snippet


def _citation(row: Mapping[str, Any]) -> str:
    return (
        f"[{row['source']}:{row['source_id']}@{row['version_id']}"
        f"#page={row['page_number']};text_sha256={row['text_hash']}]"
    )


def _optional_string(value: Any) -> str | None:
    return None if value is None else str(value)


def _hit_matches_filters(
    hit: SearchHit, filters: Mapping[str, str | int | bool | None]
) -> bool:
    for key, expected in filters.items():
        if key not in _FILTER_COLUMNS:
            return False
        if getattr(hit, key) != expected:
            return False
    return True
