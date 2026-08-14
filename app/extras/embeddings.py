"""Optional local embedding providers for hybrid announcement retrieval.

The Core application never imports this module.  The default implementation is
CPU-only and loads a revision-pinned, MIT-licensed Chinese embedding model only
when the caller explicitly builds or queries a dense index.
"""

from __future__ import annotations

import importlib
import math
from collections.abc import Sequence
from typing import Any, Protocol

DEFAULT_EMBEDDING_MODEL = "BAAI/bge-small-zh-v1.5"
DEFAULT_EMBEDDING_REVISION = "7999e1d3359715c523056ef9478215996d62a620"
DEFAULT_EMBEDDING_DIMENSION = 512


class EmbeddingProvider(Protocol):
    """Small provider boundary used by the rebuildable retrieval index."""

    @property
    def model_id(self) -> str: ...

    @property
    def revision(self) -> str: ...

    @property
    def dimension(self) -> int: ...

    def encode_documents(self, texts: Sequence[str]) -> tuple[tuple[float, ...], ...]: ...

    def encode_query(self, text: str) -> tuple[float, ...]: ...


class SentenceTransformerEmbeddingProvider:
    """Revision-pinned local BGE embeddings with no remote-code execution."""

    def __init__(
        self,
        *,
        model_id: str = DEFAULT_EMBEDDING_MODEL,
        revision: str = DEFAULT_EMBEDDING_REVISION,
        dimension: int = DEFAULT_EMBEDDING_DIMENSION,
        batch_size: int = 8,
    ) -> None:
        if not model_id.strip() or not revision.strip():
            raise ValueError("embedding model and revision must be explicit")
        if dimension < 1 or batch_size < 1:
            raise ValueError("embedding dimension and batch size must be positive")
        self._model_id = model_id
        self._revision = revision
        self._dimension = dimension
        self._batch_size = batch_size
        self._model: Any | None = None

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def revision(self) -> str:
        return self._revision

    @property
    def dimension(self) -> int:
        return self._dimension

    def encode_documents(self, texts: Sequence[str]) -> tuple[tuple[float, ...], ...]:
        if not texts:
            return ()
        return self._encode(tuple(texts))

    def encode_query(self, text: str) -> tuple[float, ...]:
        if not text.strip():
            raise ValueError("embedding query must be non-empty")
        return self._encode((text,))[0]

    def _load_model(self) -> Any:
        if self._model is not None:
            return self._model
        try:
            module: Any = importlib.import_module("sentence_transformers")
        except ImportError:
            raise RuntimeError(
                "hybrid retrieval requires the optional rag extra: "
                "uv sync --extra rag"
            ) from None
        self._model = module.SentenceTransformer(
            self.model_id,
            revision=self.revision,
            device="cpu",
            trust_remote_code=False,
        )
        dimension_getter = getattr(self._model, "get_embedding_dimension", None)
        if not callable(dimension_getter):
            dimension_getter = self._model.get_sentence_embedding_dimension
        actual = int(dimension_getter())
        if actual != self.dimension:
            raise RuntimeError(
                f"embedding dimension mismatch: configured={self.dimension}, actual={actual}"
            )
        return self._model

    def _encode(self, texts: Sequence[str]) -> tuple[tuple[float, ...], ...]:
        model = self._load_model()
        values: Any = model.encode(
            list(texts),
            batch_size=self._batch_size,
            show_progress_bar=False,
            normalize_embeddings=True,
            convert_to_numpy=True,
        )
        rows: object = values.tolist()
        if not isinstance(rows, list) or len(rows) != len(texts):
            raise RuntimeError("embedding provider returned an unexpected batch shape")
        result: list[tuple[float, ...]] = []
        for row in rows:
            if not isinstance(row, list) or len(row) != self.dimension:
                raise RuntimeError("embedding provider returned an unexpected vector shape")
            vector = tuple(float(value) for value in row)
            if any(not math.isfinite(value) for value in vector):
                raise RuntimeError("embedding provider returned a non-finite value")
            result.append(vector)
        return tuple(result)
