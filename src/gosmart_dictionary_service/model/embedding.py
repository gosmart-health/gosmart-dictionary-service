"""Runtime vector embedding dimensionality constants, task types, L2 normalization, and ephemeral LRU/TTL cache."""

from __future__ import annotations

import math
import threading
import time
from collections import OrderedDict
from collections.abc import Sequence
from typing import Dict, List, Literal, Optional, Tuple

DEFAULT_EMBEDDING_VECTOR_DIMENSIONS: int = 768

EmbeddingTaskType = Literal[
    "RETRIEVAL_DOCUMENT",
    "RETRIEVAL_QUERY",
    "SEMANTIC_SIMILARITY",
    "CLASSIFICATION",
    "CLUSTERING",
]

EmbeddingCacheKey = Tuple[
    str,
    str,
    str,
    Optional[int],
    Optional[int],
    str,
    str,
    EmbeddingTaskType,
    str,
    str,
]


def normalize_and_truncate_vector(
    vector: Sequence[float],
    *,
    dimensions_truncated: Optional[int] = None,
    expected_dimensions: Optional[int] = None,
) -> List[float]:
    """Validate finiteness, optionally apply Matryoshka truncation, and L2-normalize a vector."""
    values: List[float] = []
    for idx, elem in enumerate(vector):
        if isinstance(elem, bool):
            raise ValueError(f"Embedding vector element at index {idx} cannot be bool.")
        fval = float(elem)
        if not math.isfinite(fval):
            raise ValueError(f"Embedding vector element at index {idx} is not finite: {elem!r}")
        values.append(fval)

    if not values:
        raise ValueError("Embedding vector must not be empty.")

    if dimensions_truncated is not None:
        if dimensions_truncated > len(values):
            raise ValueError(
                f"dimensions_truncated ({dimensions_truncated}) exceeds returned vector length ({len(values)})."
            )
        values = values[:dimensions_truncated]

    if expected_dimensions is not None and len(values) != expected_dimensions:
        raise ValueError(f"Embedding vector length ({len(values)}) does not match expected ({expected_dimensions}).")

    norm = math.sqrt(math.sumprod(values, values))
    if norm == 0.0 or not math.isfinite(norm):
        raise ValueError("Cannot L2-normalize a zero-magnitude embedding vector.")

    return [v / norm for v in values]


class EmbeddingCache:
    """Thread-safe bounded LRU + TTL in-memory cache for normalized runtime embedding vectors."""

    def __init__(self, *, max_size: int = 4096, ttl_sec: float = 300.0) -> None:
        self._max_size = max(0, int(max_size))
        self._ttl_sec = max(0.0, float(ttl_sec))
        self._lock = threading.Lock()
        self._entries: OrderedDict[EmbeddingCacheKey, Tuple[float, List[float]]] = OrderedDict()

    @property
    def enabled(self) -> bool:
        return self._max_size > 0 and self._ttl_sec > 0.0

    @property
    def max_size(self) -> int:
        return self._max_size

    @property
    def ttl_sec(self) -> float:
        return self._ttl_sec

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def get(self, key: EmbeddingCacheKey) -> Optional[List[float]]:
        if not self.enabled:
            return None
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            stored_at, vec = entry
            if (now - stored_at) >= self._ttl_sec:
                self._entries.pop(key, None)
                return None
            self._entries.move_to_end(key)
            return list(vec)

    def get_many(self, keys: Sequence[EmbeddingCacheKey]) -> Dict[int, List[float]]:
        if not self.enabled or not keys:
            return {}
        now = time.monotonic()
        hits: Dict[int, List[float]] = {}
        with self._lock:
            for idx, key in enumerate(keys):
                entry = self._entries.get(key)
                if entry is None:
                    continue
                stored_at, vec = entry
                if (now - stored_at) >= self._ttl_sec:
                    self._entries.pop(key, None)
                    continue
                self._entries.move_to_end(key)
                hits[idx] = list(vec)
        return hits

    def set(self, key: EmbeddingCacheKey, vector: Sequence[float]) -> None:
        if not self.enabled:
            return
        now = time.monotonic()
        copied = list(vector)
        with self._lock:
            self._entries[key] = (now, copied)
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_size:
                self._entries.popitem(last=False)

    def set_many(self, items: Sequence[Tuple[EmbeddingCacheKey, Sequence[float]]]) -> None:
        if not self.enabled or not items:
            return
        now = time.monotonic()
        with self._lock:
            for key, vector in items:
                self._entries[key] = (now, list(vector))
                self._entries.move_to_end(key)
            while len(self._entries) > self._max_size:
                self._entries.popitem(last=False)


__all__ = [
    "DEFAULT_EMBEDDING_VECTOR_DIMENSIONS",
    "EmbeddingCache",
    "EmbeddingCacheKey",
    "EmbeddingTaskType",
    "normalize_and_truncate_vector",
]
