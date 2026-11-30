from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from functools import lru_cache
from threading import Lock
from typing import Protocol, Sequence, runtime_checkable

DEFAULT_TEST_EMBEDDING_PROFILE = "local_hash_test_v1"


@dataclass(frozen=True)
class EmbeddingModelMetadata:
    profile_id: str
    provider: str
    model: str
    dimensions: int
    normalization: bool
    version: str


@runtime_checkable
class EmbeddingProvider(Protocol):
    @property
    def metadata(self) -> EmbeddingModelMetadata:
        """Return stable metadata for trace and index invalidation."""

    def embed_text(self, text: str) -> list[float]:
        """Embed indexable document text locally."""

    def embed_query(self, query: str) -> list[float]:
        """Embed search query locally."""


class DeterministicLocalEmbeddingProvider:
    """Small local provider for tests and smoke checks.

    It is not a semantic model. It keeps the vector path executable without
    network downloads or cloud embeddings.
    """

    def __init__(self, *, profile_id: str, model: str = "local-hash-test-v1", dimensions: int = 64, normalization: bool = True):
        self._metadata = EmbeddingModelMetadata(
            profile_id=profile_id,
            provider="local",
            model=model,
            dimensions=dimensions,
            normalization=normalization,
            version=f"{model}:{dimensions}:v1",
        )

    @property
    def metadata(self) -> EmbeddingModelMetadata:
        return self._metadata

    def embed_text(self, text: str) -> list[float]:
        return self._embed(text)

    def embed_query(self, query: str) -> list[float]:
        return self._embed(query)

    def _embed(self, value: str) -> list[float]:
        dims = self._metadata.dimensions
        vector = [0.0] * dims
        tokens = _tokens(value)
        if not tokens:
            return vector
        for token in tokens:
            digest = hashlib.sha256(token.encode("utf-8")).digest()
            index = int.from_bytes(digest[:4], "big") % dims
            sign = -1.0 if digest[4] % 2 else 1.0
            vector[index] += sign
        return _normalise(vector) if self._metadata.normalization else vector


class SentenceTransformerEmbeddingProvider:
    def __init__(self, *, profile_id: str, model: str, dimensions: int, normalization: bool = True,
                 local_files_only: bool = False):
        self._metadata = EmbeddingModelMetadata(
            profile_id=profile_id,
            provider="local",
            model=model,
            dimensions=dimensions,
            normalization=normalization,
            version=f"{model}:sentence-transformers",
        )
        try:
            from sentence_transformers import SentenceTransformer
        except ImportError as exc:
            raise RuntimeError("sentence-transformers is required for this local embedding profile.") from exc
        self._model = SentenceTransformer(model, local_files_only=local_files_only, trust_remote_code=False)
        self._check_input_length = local_files_only

    @property
    def metadata(self) -> EmbeddingModelMetadata:
        return self._metadata

    def embed_text(self, text: str) -> list[float]:
        return self._encode(text)

    def embed_query(self, query: str) -> list[float]:
        return self._encode(query)

    def _encode(self, value: str) -> list[float]:
        if self._check_input_length:
            tokens = self._model.tokenizer(
                str(value or ""), truncation=False, add_special_tokens=True, return_attention_mask=False,
            )["input_ids"]
            if len(tokens) > self._model.max_seq_length:
                raise RuntimeError("The embedding input exceeds the local model context.")
        embedding = self._model.encode(
            str(value or ""),
            normalize_embeddings=self._metadata.normalization,
            show_progress_bar=False,
        )
        return [float(item) for item in embedding.tolist()]


_local_model_lock = Lock()


@lru_cache(maxsize=2)
def _local_semantic_provider(profile_id: str, model: str, dimensions: int, normalization: bool):
    # Keyed by the actual profile values, not just its mutable registry ID.
    # Model files are provisioned before serving requests; changing weights in
    # place requires a worker restart (or a new immutable model path/profile).
    return SentenceTransformerEmbeddingProvider(
        profile_id=profile_id, model=model, dimensions=dimensions,
        normalization=normalization, local_files_only=True,
    )


def get_embedding_provider(profile_id: str | None = None, *, snapshots=None,
                           local_files_only: bool = False, require_semantic: bool = False) -> EmbeddingProvider:
    selected_profile = profile_id or DEFAULT_TEST_EMBEDDING_PROFILE
    from .config_documents import get_memory_document_payload

    profiles = dict(
        (
            get_memory_document_payload(
                "memory.contract.profiles", snapshots=snapshots
            )
            or {}
        ).get("embedding_profiles", {})
        or {}
    )
    profile = profiles.get(selected_profile)
    if profile is None and selected_profile == DEFAULT_TEST_EMBEDDING_PROFILE:
        profile = {
            "provider": "local",
            "model": "local-hash-test-v1",
            "dimensions": 64,
            "normalization": True,
        }
    if profile is None:
        raise RuntimeError(f"Unknown memory embedding profile '{selected_profile}'.")
    model = str(profile.get("model") or "").strip()
    dimensions = int(profile.get("dimensions") or 0)
    normalization = bool(profile.get("normalization", True))
    if local_files_only or require_semantic:
        if profile.get("provider") != "local" or not model or dimensions < 1:
            raise RuntimeError("A configured local embedding model is required.")
    if require_semantic and model.startswith("local-hash"):
        raise RuntimeError("The local hash fixture is not a semantic embedding model.")
    if model.startswith("local-hash"):
        return DeterministicLocalEmbeddingProvider(
            profile_id=selected_profile,
            model=model,
            dimensions=dimensions or 64,
            normalization=normalization,
        )
    if local_files_only:
        # Serialize first loads so simultaneous requests do not allocate the
        # same large model twice. Only two actual model configurations are kept.
        with _local_model_lock:
            return _local_semantic_provider(selected_profile, model, dimensions, normalization)
    return SentenceTransformerEmbeddingProvider(
        profile_id=selected_profile,
        model=model,
        dimensions=dimensions,
        normalization=normalization,
    )


def _tokens(value: str) -> tuple[str, ...]:
    return tuple(token.lower() for token in str(value or "").split() if token.strip())


def _normalise(vector: Sequence[float]) -> list[float]:
    norm = math.sqrt(sum(item * item for item in vector))
    if norm == 0:
        return [0.0 for _item in vector]
    return [float(item / norm) for item in vector]


__all__ = [
    "DEFAULT_TEST_EMBEDDING_PROFILE",
    "DeterministicLocalEmbeddingProvider",
    "EmbeddingModelMetadata",
    "EmbeddingProvider",
    "SentenceTransformerEmbeddingProvider",
    "get_embedding_provider",
]
