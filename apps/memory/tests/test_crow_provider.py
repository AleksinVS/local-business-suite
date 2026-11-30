import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from importlib.util import find_spec
from threading import Event
from unittest import TestCase, skipUnless
from unittest.mock import patch

import httpx
import pytest

from apps.memory.crow_provider import (
    CrowDecisionConfig,
    CrowEmbeddingUnavailable,
    CrowPage,
    CrowUnavailable,
    clear_crow_vector_cache,
    classify_crow_relation,
    classify_proposed_change,
    search_crow_pages,
)
from apps.memory.embeddings import EmbeddingModelMetadata


pytestmark = pytest.mark.unit


def page(key, body, commit="a"):
    return CrowPage(key, commit * 40, f"Статья {key}", "", body)


class FragmentEmbeddingFixture:
    """Explicit synthetic vectors test plumbing, not real semantic quality."""

    def __init__(self):
        self.metadata = EmbeddingModelMetadata("fixture", "local", "synthetic", 2, True, "v1")
        self.documents = []
        self.queries = []

    def embed_query(self, query):
        self.queries.append(query)
        return [1.0, 0.0]

    def embed_text(self, text):
        self.documents.append(text)
        if "переброска" in text:
            return [1.0, 0.0]
        if "слабое-свидетельство" in text:
            return [0.8, 0.6]
        return [0.0, 1.0]


@skipUnless(find_spec("llmw2") is not None, "optional llmwiki2 wheel is not installed")
class CrowProviderTests(TestCase):
    def test_bm25_only_ranks_the_current_authorized_versions(self):
        first = page("k1", "Ключ взаимодействия: ABC-1200.")
        linked = page("k2", "Содержание.\n\n# See also\n\n* [ABC-1200](one.md) - Соседняя статья\n")
        updated = replace(first, revision="b" * 40, body="Теперь используется ZZZ-56.")
        with patch("httpx.Client", side_effect=AssertionError("local BM25 attempted network")):
            self.assertEqual(search_crow_pages("ABC-1200", [first, linked]), ["k1"])
            self.assertEqual(search_crow_pages("ABC-1200", [linked]), [])
            self.assertEqual(search_crow_pages("ABC-1200", [updated]), [])
            self.assertEqual(search_crow_pages("ZZZ-56", [updated]), ["k1"])
            self.assertEqual(search_crow_pages("ZZZ-56", []), [])

    def test_candidate_metadata_is_searchable_but_ids_do_not_enter_the_index(self):
        first = CrowPage("hidden-canary-912", "c" * 40, "Сверка", "Проводки за квартал", "Описание")
        self.assertEqual(search_crow_pages("квартал", [first]), [first.knowledge_id])
        self.assertEqual(search_crow_pages("hidden-canary-912", [first]), [])
        with self.assertRaises(ValueError):
            search_crow_pages("квартал", [first, first])
        with self.assertRaises(ValueError):
            replace(first, revision="HEAD")

    def test_wrong_version_is_explicit(self):
        with patch("llmw2.__version__", "1.1.0"), self.assertRaises(CrowUnavailable):
            search_crow_pages("поиск", [page("k1", "поиск")])

    def test_typed_client_sends_only_the_two_documents_and_the_fixed_question(self):
        left, right = page("opaque-1", "Лимит 3."), page("opaque-2", "Лимит 5.")
        captured = []

        def reply(request):
            captured.append(request)
            data = json.loads(request.content)
            self.assertEqual(json.loads(data["state"]), [
                {"title": left.title, "body": left.body}, {"title": right.title, "body": right.body},
            ])
            options = data["questions"]["q"]["criteria"]
            probabilities = {key: float(key == "conflicts") for key in options}
            return httpx.Response(200, json={"answers": {"q": {"choice": "conflicts", "probabilities": probabilities}}})

        client = httpx.Client(transport=httpx.MockTransport(reply))
        with patch("httpx.Client", return_value=client) as factory:
            result = classify_crow_relation(left, right, config=CrowDecisionConfig("custom", base_url="http://127.0.0.1:8001/v1"))
        self.assertFalse(factory.call_args.kwargs["trust_env"])
        self.assertFalse(factory.call_args.kwargs["follow_redirects"])
        self.assertEqual(str(captured[0].url), "http://127.0.0.1:8001/v1/systemone")
        self.assertEqual(result, {"relation": "conflicts", "probability": 1.0, "model": "typed-decisions"})

    def test_proposal_is_compared_locally_in_its_own_typed_question(self):
        current = CrowPage("private-id", "e" * 40, "Регламент", "private description", "Срок 3 дня.")
        proposal = "Срок для филиалов составляет 5 дней."

        def reply(request):
            data = json.loads(request.content)
            self.assertEqual(json.loads(data["state"]), {
                "article": {"title": current.title, "body": current.body}, "proposal": proposal,
            })
            keys = set(data["questions"]["q"]["criteria"])
            self.assertEqual(keys, {"already_covered", "extends", "conflicts", "unrelated", "uncertain"})
            return httpx.Response(200, json={"answers": {"q": {
                "choice": "extends", "probabilities": {key: float(key == "extends") for key in keys},
            }}})

        client = httpx.Client(transport=httpx.MockTransport(reply))
        with patch("httpx.Client", return_value=client):
            result = classify_proposed_change(
                current, proposal, config=CrowDecisionConfig("custom", base_url="http://127.0.0.1:8001/v1"),
            )
        self.assertEqual(result, {"relation": "extends", "probability": 1.0, "model": "typed-decisions"})
        with patch("httpx.Client", side_effect=AssertionError("unexpected network")):
            for settings, text in (
                (CrowDecisionConfig("openrouter", api_key="secret"), proposal),
                (CrowDecisionConfig("custom", base_url="http://127.0.0.1:8001/v1"), "  "),
            ):
                with self.assertRaises(ValueError):
                    classify_proposed_change(current, text, config=settings)

    def test_rejections_do_not_construct_an_http_client(self):
        left, right = page("a", "one"), page("b", "two")
        with patch("httpx.Client", side_effect=AssertionError("rejected input attempted network")):
            for settings in (
                CrowDecisionConfig("openrouter", api_key="secret"),
                CrowDecisionConfig("custom", base_url="http://192.0.2.99/v1"),
                CrowDecisionConfig("custom", base_url="http://127.0.0.1@evil.invalid/v1"),
            ):
                with self.subTest(provider=settings.provider, url=settings.base_url), self.assertRaises(ValueError):
                    classify_crow_relation(left, right, config=settings)
            with self.assertRaises(CrowUnavailable):
                classify_crow_relation(left, right, config=CrowDecisionConfig(""))
            with self.assertRaises(CrowUnavailable):
                classify_crow_relation(left, right, config=CrowDecisionConfig("typesafe"), allow_external=True)
            with self.assertRaises(ValueError):
                classify_crow_relation(left, right, config=CrowDecisionConfig("typesafe", base_url="https://example.org", api_key="secret"), allow_external=True)
            with self.assertRaises(ValueError):
                classify_crow_relation(left, replace(right, body="x" * 90_000), config=CrowDecisionConfig("custom", base_url="http://127.0.0.1:8001/v1"))

    def test_malformed_provider_reply_does_not_echo_remote_content(self):
        settings = CrowDecisionConfig("custom", base_url="http://[::1]:8001/v1")
        def reply(request):
            return httpx.Response(200, json={"answers": {"q": {"choice": "SECRET", "probabilities": {"SECRET": 9}}}})
        client = httpx.Client(transport=httpx.MockTransport(reply))
        with patch("httpx.Client", return_value=client), self.assertRaises(CrowUnavailable) as error:
            classify_crow_relation(page("a", "one"), page("b", "two"), config=settings)
        self.assertNotIn("SECRET", str(error.exception))


@skipUnless(find_spec("llmw2") is not None, "optional llmwiki2 wheel is not installed")
class CrowVectorSearchTests(TestCase):
    def setUp(self):
        clear_crow_vector_cache()
        self.addCleanup(clear_crow_vector_cache)
        self.provider = FragmentEmbeddingFixture()

    def search(self, pages, query="telemetry", scope="recipient-a/bundle", limit=8):
        return search_crow_pages(query, pages, limit=limit, embedding_provider=self.provider, cache_scope=scope)

    def test_synonym_in_late_fragment_is_found_without_rewriting_or_network(self):
        late = page("late", "Введение. " * 650 + "\nПроверенная переброска игрока.")
        unrelated = page("other", "Приготовление овощей.")
        self.assertEqual(search_crow_pages("telemetry", [unrelated, late]), [])
        with patch("httpx.Client", side_effect=AssertionError("vectors attempted network")):
            self.assertEqual(self.search([unrelated, late], limit=1), ["late"])
        self.assertTrue(any("переброска" in text for text in self.provider.documents))
        self.assertEqual(self.provider.queries, ["telemetry"])
        self.assertEqual(late.body, "Введение. " * 650 + "\nПроверенная переброска игрока.")

    def test_each_parent_has_one_vote_and_generated_links_are_not_embedded(self):
        weaker = page("long", "слабое-свидетельство. " * 350)
        stronger = page("short", "Проверенная переброска.")
        linked = page("linked", "Текст.\n\n# See also\n\n* [переброска](short.md) - Соседняя статья\n")
        result = self.search([weaker, stronger, linked])
        self.assertEqual(result[0], "short")
        self.assertEqual(len(result), len(set(result)))
        self.assertEqual(set(result), {"long", "short", "linked"})
        self.assertFalse(any("short.md" in text for text in self.provider.documents))

    def test_literal_identifier_keeps_priority_over_semantic_neighbor(self):
        exact = page("exact", "Документация ошибки ABC-1200.")
        semantic = page("semantic", "Проверенная переброска.")
        self.assertEqual(self.search([semantic, exact], query="ABC-1200", limit=1), ["exact"])

    def test_cache_reuses_only_identical_inputs_and_queries_are_always_embedded(self):
        original = page("a", "Проверенная переброска.")
        other = page("b", "Приготовление овощей.")
        self.search([original, other])
        self.assertEqual(len(self.provider.documents), 2)
        self.search([replace(original, revision="b" * 40), other])
        self.assertEqual(len(self.provider.documents), 2)
        changed = replace(original, body="Обновлённая переброска.")
        self.search([changed, other])
        self.assertEqual(len(self.provider.documents), 3)
        # The old input was removed, not silently kept after a content change.
        self.search([original, other])
        self.assertEqual(len(self.provider.documents), 4)
        self.assertEqual(len(self.provider.queries), 4)

    def test_scope_model_identity_and_current_membership_control_cache_reuse(self):
        first, second = page("a", "Первая статья."), page("b", "Вторая статья.")
        self.search([first, second])
        self.search([first], scope="recipient-b/bundle")
        self.assertEqual(len(self.provider.documents), 3)
        self.search([first])  # removes the no-longer-visible second input
        self.search([first, second])
        self.assertEqual(len(self.provider.documents), 4)
        self.provider.metadata = replace(self.provider.metadata, version="v2")
        self.search([first, second])
        self.assertEqual(len(self.provider.documents), 6)
        self.provider.metadata = replace(self.provider.metadata, normalization=False)
        self.search([first, second])
        self.assertEqual(len(self.provider.documents), 8)

    def test_empty_corpus_never_calls_model_and_prunes_previous_scope(self):
        item = page("one", "Проверенная переброска.")
        self.search([item])
        with patch.object(self.provider, "embed_query", side_effect=AssertionError("empty corpus invoked model")):
            self.assertEqual(self.search([]), [])
        self.search([item])
        self.assertEqual(len(self.provider.documents), 2)
        self.assertEqual(len(self.provider.queries), 2)

    def test_invalid_vectors_fail_explicitly_without_echoing_provider_content(self):
        item = page("one", "Проверенная переброска.")
        for vector in ([float("nan"), 0.0], [1.0, float("inf")], [0.0, 0.0], [1.0]):
            with self.subTest(vector=vector), patch.object(self.provider, "embed_query", return_value=vector):
                with self.assertRaises(CrowEmbeddingUnavailable):
                    self.search([item])
        self.assertEqual(self.provider.documents, [])
        with patch.object(self.provider, "embed_text", side_effect=RuntimeError("SECRET provider text")):
            with self.assertRaises(CrowEmbeddingUnavailable) as error:
                self.search([item])
        self.assertNotIn("SECRET", str(error.exception))

    def test_nonlocal_provider_and_input_budget_fail_before_embedding(self):
        item = page("one", "Проверенная переброска.")
        self.provider.metadata = replace(self.provider.metadata, provider="cloud")
        with self.assertRaises(CrowEmbeddingUnavailable):
            self.search([item])
        self.provider.metadata = replace(self.provider.metadata, provider="local")
        with patch("apps.memory.crow_vectors.MAX_INPUT_CHARS", 20), self.assertRaises(CrowEmbeddingUnavailable):
            self.search([item])
        self.assertEqual(self.provider.queries, [])
        self.assertEqual(self.provider.documents, [])

    def test_cache_lifetime_and_size_bound_do_not_change_results(self):
        item = page("one", "Проверенная переброска.")
        self.assertEqual(self.search([item]), ["one"])
        with patch("apps.memory.crow_vectors._CACHE_TTL", 0):
            self.assertEqual(self.search([item]), ["one"])
        self.assertEqual(len(self.provider.documents), 2)
        clear_crow_vector_cache()
        with patch("apps.memory.crow_vectors._CACHE_BYTES", 1):
            self.search([item])
            self.search([item])
        self.assertEqual(len(self.provider.documents), 4)

    def test_slow_old_request_does_not_restore_pruned_vectors(self):
        item = page("one", "Проверенная переброска.")
        entered, release = Event(), Event()
        embed = self.provider.embed_text

        def delayed(text):
            result = embed(text)
            entered.set()
            if not release.wait(3):
                raise RuntimeError("Fixture wait expired.")
            return result

        with patch.object(self.provider, "embed_text", side_effect=delayed), ThreadPoolExecutor(max_workers=1) as pool:
            old = pool.submit(self.search, [item])
            try:
                self.assertTrue(entered.wait(3))
                self.assertEqual(self.search([]), [])
            finally:
                release.set()
            self.assertEqual(old.result(timeout=3), ["one"])
        self.search([item])
        self.assertEqual(len(self.provider.documents), 2)
