"""Bounded local fragment vectors for the already-authorized CROW input.

This module stores only derived vectors in process memory. It never opens a
corpus, discovers additional pages or persists article text. The caller owns
authorization and supplies a scope for this recipient and bundle.
"""

from __future__ import annotations

import hashlib
import json
import math
import threading
import time
from array import array
from collections import OrderedDict
from dataclasses import asdict, dataclass, field
from itertools import count

from .embeddings import EmbeddingProvider


FRAGMENT_CHARS = 1200
FRAGMENT_OVERLAP = 200
FRAGMENT_VERSION = f"wiki-fragments-v1:{FRAGMENT_CHARS}:{FRAGMENT_OVERLAP}"
MAX_INPUT_CHARS = 2_000_000
MAX_FRAGMENTS = 2048
MAX_DIMENSIONS = 4096
_CACHE_TTL = 300
_CACHE_SCOPES = 8
_CACHE_BYTES = 16 * 1024 * 1024


class FragmentEmbeddingError(RuntimeError):
    """The complete vector search could not be performed safely."""


@dataclass
class _ScopeCache:
    model: str
    generation: int
    touched: float
    vectors: dict[str, array] = field(default_factory=dict)


_cache: OrderedDict[str, _ScopeCache] = OrderedDict()
_generations = count()
_lock = threading.Lock()


def clear_crow_vector_cache(cache_scope: str | None = None) -> None:
    """Discard derived vectors, optionally for one recipient/bundle only."""
    with _lock:
        if cache_scope is None:
            _cache.clear()
        else:
            _cache.pop(cache_scope, None)


def _cached(scope: str, model: str, wanted: set[str]):
    if not scope:
        return None, {}
    with _lock:
        now = time.monotonic()
        for key in list(_cache):
            if now - _cache[key].touched >= _CACHE_TTL:
                del _cache[key]
        held = _cache.get(scope)
        generation = next(_generations)
        if held is None or held.model != model:
            held = _ScopeCache(model, generation, now)
            _cache[scope] = held
        held.generation, held.touched = generation, now
        # A previous permission/source/content snapshot is never the search set.
        held.vectors = {key: value for key, value in held.vectors.items() if key in wanted}
        _cache.move_to_end(scope)
        while len(_cache) > _CACHE_SCOPES:
            _cache.popitem(last=False)
        return generation, dict(held.vectors)


def _save(scope: str, model: str, generation: int | None, vectors: dict[str, array]) -> None:
    if not scope:
        return
    with _lock:
        held = _cache.get(scope)
        # A slow older query cannot restore vectors pruned by a newer request.
        if held is None or held.model != model or held.generation != generation:
            return
        held.vectors = vectors
        held.touched = time.monotonic()
        while sum(len(v) * v.itemsize for entry in _cache.values() for v in entry.vectors.values()) > _CACHE_BYTES:
            _cache.popitem(last=False)


def _unit(values, dimensions: int) -> array:
    if isinstance(values, (str, bytes)) or len(values) != dimensions:
        raise ValueError("Invalid vector.")
    vector = [float(value) for value in values]
    if len(vector) != dimensions or not all(math.isfinite(value) for value in vector):
        raise ValueError("Invalid vector.")
    norm = math.hypot(*vector)
    if not math.isfinite(norm) or norm == 0:
        raise ValueError("Invalid vector.")
    return array("f", (value / norm for value in vector))


def rank_fragment_vectors(
    query: str,
    documents: list[tuple[str, str]],
    *,
    provider: EmbeddingProvider,
    cache_scope: str = "",
) -> list[str]:
    """Rank each parent once by its best fragment, covering the whole input.

    All failures are sanitized. A budget violation requests an explicit BM25
    fallback rather than silently dropping the tail or some authorized pages.
    No synthetic/hash provider is selected here; the configured caller owns it.
    """
    if not documents:
        if cache_scope:
            clear_crow_vector_cache(cache_scope)
        return []
    try:
        metadata = provider.metadata
        dimensions = metadata.dimensions
        if metadata.provider != "local" or type(dimensions) is not int or not 1 <= dimensions <= MAX_DIMENSIONS:
            raise ValueError("Invalid local embedding profile.")
        model = json.dumps({"provider": asdict(metadata), "fragments": FRAGMENT_VERSION}, sort_keys=True)
        if len(query) > 2000 or sum(len(text) for _, text in documents) > MAX_INPUT_CHARS:
            raise ValueError("Embedding input exceeds budget.")
        fragments = []
        for page_id, text in documents:
            if not text.strip():
                continue
            start = 0
            while start < len(text):
                piece = text[start:start + FRAGMENT_CHARS]
                key = hashlib.sha256(piece.encode("utf-8")).hexdigest()
                fragments.append((page_id, key, piece))
                if len(fragments) > MAX_FRAGMENTS:
                    raise ValueError("Embedding input exceeds budget.")
                if start + FRAGMENT_CHARS >= len(text):
                    break
                start += FRAGMENT_CHARS - FRAGMENT_OVERLAP
        generation, known = _cached(cache_scope, model, {key for _, key, _ in fragments})
        if not fragments:
            return []
        asked = _unit(provider.embed_query(query), dimensions)
        for _, key, piece in fragments:
            if key not in known:
                known[key] = _unit(provider.embed_text(piece), dimensions)
        # Save only a complete successful pass; partial model failures are not
        # reported as a successful semantic search.
        _save(cache_scope, model, generation, known)
        best: dict[str, float] = {}
        for page_id, key, _ in fragments:
            score = sum(left * right for left, right in zip(asked, known[key], strict=True))
            best[page_id] = max(score, best.get(page_id, -math.inf))
        return sorted(best, key=lambda page_id: -best[page_id])
    except Exception:
        # Provider errors can contain article text, paths or model internals.
        if cache_scope:
            clear_crow_vector_cache(cache_scope)
        raise FragmentEmbeddingError("Local fragment embeddings are unavailable.") from None
