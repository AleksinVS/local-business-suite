from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from django.test import SimpleTestCase

from apps.memory.embeddings import (
    SentenceTransformerEmbeddingProvider, _local_semantic_provider, get_embedding_provider,
)


pytestmark = pytest.mark.unit


class LocalWikiEmbeddingTests(SimpleTestCase):
    def setUp(self):
        _local_semantic_provider.cache_clear()
        self.addCleanup(_local_semantic_provider.cache_clear)

    def test_wiki_loader_uses_only_provisioned_weights_without_remote_code(self):
        constructor = Mock()
        with patch.dict("sys.modules", {"sentence_transformers": SimpleNamespace(SentenceTransformer=constructor)}):
            SentenceTransformerEmbeddingProvider(
                profile_id="wiki", model="/models/immutable-revision", dimensions=3,
                local_files_only=True,
            )
        constructor.assert_called_once_with(
            "/models/immutable-revision", local_files_only=True, trust_remote_code=False,
        )

    def test_model_cache_tracks_actual_configuration_under_the_same_profile_id(self):
        profile = {"provider": "local", "model": "/models/revision-one", "dimensions": 3, "normalization": True}
        payload = {"embedding_profiles": {"wiki": profile}}
        with patch("apps.memory.config_documents.get_memory_document_payload", return_value=payload), \
                patch("apps.memory.embeddings.SentenceTransformerEmbeddingProvider", side_effect=lambda **kw: object()) as factory:
            first = get_embedding_provider("wiki", local_files_only=True, require_semantic=True)
            self.assertIs(first, get_embedding_provider("wiki", local_files_only=True, require_semantic=True))
            profile["model"] = "/models/revision-two"
            second = get_embedding_provider("wiki", local_files_only=True, require_semantic=True)
            self.assertIsNot(first, second)
            profile["dimensions"] = 4
            third = get_embedding_provider("wiki", local_files_only=True, require_semantic=True)
            self.assertIsNot(second, third)
            profile["normalization"] = False
            self.assertIsNot(third, get_embedding_provider("wiki", local_files_only=True, require_semantic=True))
        self.assertEqual(factory.call_count, 4)
        self.assertTrue(all(call.kwargs["local_files_only"] for call in factory.call_args_list))

    def test_local_model_cannot_silently_truncate_a_fragment(self):
        model = SimpleNamespace(tokenizer=Mock(return_value={"input_ids": list(range(6))}),
                                max_seq_length=5, encode=Mock())
        constructor = Mock(return_value=model)
        with patch.dict("sys.modules", {"sentence_transformers": SimpleNamespace(SentenceTransformer=constructor)}):
            provider = SentenceTransformerEmbeddingProvider(
                profile_id="wiki", model="/models/small-context", dimensions=3, local_files_only=True,
            )
            with self.assertRaises(RuntimeError):
                provider.embed_text("long fragment")
        model.encode.assert_not_called()
        self.assertFalse(model.tokenizer.call_args.kwargs["truncation"])

    def test_semantic_profile_does_not_fall_back_to_hash_fixture_or_remote_model(self):
        with patch("apps.memory.config_documents.get_memory_document_payload", return_value={}), \
                patch("apps.memory.embeddings.SentenceTransformerEmbeddingProvider") as factory:
            with self.assertRaises(RuntimeError):
                get_embedding_provider(local_files_only=True, require_semantic=True)
            # Existing deterministic test consumers keep their original contract.
            self.assertEqual(get_embedding_provider().metadata.model, "local-hash-test-v1")
            factory.assert_not_called()
        payload = {"embedding_profiles": {"wiki": {
            "provider": "remote", "model": "not-local", "dimensions": 3, "normalization": True,
        }}}
        with patch("apps.memory.config_documents.get_memory_document_payload", return_value=payload), \
                patch("apps.memory.embeddings.SentenceTransformerEmbeddingProvider") as factory:
            with self.assertRaises(RuntimeError):
                get_embedding_provider("wiki", local_files_only=True, require_semantic=True)
            factory.assert_not_called()
