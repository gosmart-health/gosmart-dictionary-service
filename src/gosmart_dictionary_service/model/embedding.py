"""Runtime vector embedding dimensionality constants, task types, and L2 normalization helpers."""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import List, Literal, Optional

DEFAULT_EMBEDDING_VECTOR_DIMENSIONS: int = 768

EmbeddingTaskType = Literal[
    "RETRIEVAL_DOCUMENT",
    "RETRIEVAL_QUERY",
    "SEMANTIC_SIMILARITY",
    "CLASSIFICATION",
    "CLUSTERING",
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

    norm = math.sqrt(sum(v * v for v in values))
    if norm == 0.0 or not math.isfinite(norm):
        raise ValueError("Cannot L2-normalize a zero-magnitude embedding vector.")

    return [v / norm for v in values]


__all__ = [
    "DEFAULT_EMBEDDING_VECTOR_DIMENSIONS",
    "EmbeddingTaskType",
    "normalize_and_truncate_vector",
]
