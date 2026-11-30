import os
import subprocess
from hashlib import sha256
from io import StringIO
import json
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch

import pytest
import yaml
from django.contrib.auth import get_user_model
from django.core.management import call_command, CommandError
from django.db import DatabaseError
from django.test import TestCase, override_settings

from apps.ai.models import AgentActionLog, ChatMessage
from apps.ai.skills_service import discover_skills
from apps.ai.tooling import execute_tool
from apps.memory.models import MemorySearchDocument, MemorySource, MemorySourceObject
from apps.memory.embeddings import EmbeddingModelMetadata
from apps.memory.crow_provider import clear_crow_vector_cache
from apps.memory.wiki_gateway import search_wiki_memory
from apps.memory.wiki_reconcile import wiki_head
from services.agent_runtime.tools import build_tools

from .test_contract_gateway import ai_policy_snapshot


@pytest.mark.integration
class WikiAgentFlowTests(TestCase):
    search_engine = "basic"

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"LOCAL_BUSINESS_KNOWLEDGE_REPO_DIR": str(self.root)}))
        self.author = get_user_model().objects.create_user("wiki-maintainer")
        self.other = get_user_model().objects.create_superuser("other-user")
        token = f"user:{self.author.pk}"
        self.bundle = dict(path="org/crow/manuals", projection_user_id=self.author.pk,
                           read_tokens=[token], write_tokens=[token], model_context=True)
        self.enterContext(override_settings(LOCAL_BUSINESS_WIKI_BUNDLES={"manuals": self.bundle},
                                           LOCAL_BUSINESS_MEMORY_TEST_SOURCE_ALLOWLIST=("wiki-reference",),
                                           LOCAL_BUSINESS_WIKI_SEARCH=self.search_engine))
        self.dir = self.root / self.bundle["path"]
        self.dir.mkdir(parents=True)
        (self.dir / "index.md").write_text('---\nokf_version: "0.2"\n---\n\n# Notes\n')
        self.git("init", "-q")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@localhost")
        self.commit()
        call_command("memory_reconcile", wiki_bundle="manuals")
        src = MemorySource.objects.create(code="wiki-reference", title="Approved reference", source_kind="file_share",
                                          sensitivity="internal", trust_status="trusted", trusted_for_context=True,
                                          authority_class="approved_corpus", trusted_context_kinds=["retrieved_chunk","citation"])
        text = "The maintenance interval for a pressure valve is five weeks."
        h = sha256(text.encode()).hexdigest()
        self.obj = MemorySourceObject.objects.create(source=src, object_id="valve-schedule", content_hash=h,
                      ingestion_status="ingested", discovery_status="seen",
                      metadata={"scope_tokens":["org:default"], "safe_text":text})
        MemorySearchDocument.objects.create(document_id="valve-doc", corpus_type="source_data",
                   object_kind="source_object", index_status="ready", source_object=self.obj, body_hash=h,
                   metadata={"content_hash":h,"sensitivity":"internal","safe_text_hash":h})
        self.snapshot = ai_policy_snapshot()

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root)

    def commit(self):
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")

    def run_tool(self, action, actor=None, **payload):
        return execute_tool(tool_code="knowledge."+action, actor_context={"user_id": (actor or self.author).pk},
                            payload=payload, contract_snapshot=self.snapshot)

    def ok(self, action, **payload):
        result = self.run_tool(action, **payload)
        self.assertTrue(result["ok"], result["errors"])
        return result["result"]

    def test_author_skill_reads_sources_and_publishes_one_searchable_commit(self):
        self.assertIn("wiki-author", [v["id"] for v in discover_skills(use_cache=False)])
        runtime = build_tools(actor={}, session_id="", gateway_client=None, contract_snapshot=self.snapshot)
        self.assertIn("knowledge.edit", {tool.name for tool in runtime})
        self.assertEqual(self.ok("search"), {"bundles":["manuals"]})
        self.assertEqual(self.run_tool("search", self.other)["result"], {"bundles":[]})
        source = self.ok("source", bundle_id="manuals", source_code="wiki-reference", source_object_id="valve-schedule")
        base = self.ok("search", bundle_id="manuals")["revision"]
        docs = {}
        for key, body in (("schedule", "Needlevalve interval. See [Guide](guide.md)."),
                          ("guide", "Read the [schedule](schedule.md).")):
            meta = dict(type="Note", knowledge_id=key, title=key.title(), description="Maintenance",
                        source_refs=[source["source_ref"]])
            docs[f"{key}.md"] = "---\n"+yaml.safe_dump(meta,sort_keys=False)+"---\n\n"+body+"\n"
        args = dict(bundle_id="manuals", expected_revision=base, files=docs)
        with patch("apps.memory.wiki_gateway.reconcile_wiki_bundle", side_effect=DatabaseError("unavailable")):
            result = self.ok("edit", **args)
        self.assertEqual(result["index_status"], "index_pending")
        self.assertEqual(self.git("rev-parse", "HEAD^").decode().strip(), base)
        retry = self.ok("edit", **args)
        self.assertFalse(retry["committed"])
        self.assertEqual(retry["index_status"], "ready")
        self.assertEqual(result["revision"], retry["revision"])
        self.assertEqual(self.ok("search", bundle_id="manuals", query="needlevalve")["items"][0]["knowledge_id"], "schedule")
        self.assertEqual(self.ok("get", bundle_id="manuals", knowledge_id="schedule")["markdown"],docs["schedule.md"])
        self.assertEqual(self.ok("get", bundle_id="manuals", path="guide.md")["knowledge_id"], "guide")
        self.assertFalse(self.run_tool("get", self.other, bundle_id="manuals", knowledge_id="schedule")["ok"])
        self.assertNotIn("Needlevalve", str(list(AgentActionLog.objects.values("request_payload","response_payload"))))
        self.assertNotIn("Needlevalve", str(list(ChatMessage.objects.values("metadata"))))
        with patch("apps.memory.wiki_gateway.classify_proposed_change",
                   return_value={"relation": "extends", "probability": 0.9, "model": "fixture"}) as classifier:
            change = self.ok("compare", bundle_id="manuals", left_id="schedule",
                             proposed_text="Inspect the second valve too.", source_ref=source["source_ref"])
            self.assertEqual(change["relation"], "extends")
            self.assertEqual(classifier.call_args.args[0].knowledge_id, "schedule")
            self.assertEqual(wiki_head(self.root), result["revision"])
        self.obj.source.status = "disabled"
        self.obj.source.save()
        self.assertEqual(self.ok("search", bundle_id="manuals", query="needlevalve")["items"],[])
        self.assertFalse(self.run_tool("get", bundle_id="manuals", knowledge_id="schedule")["ok"])

    def test_stale_revision_independent_edit_and_explicit_read_basis(self):
        base = wiki_head(self.root)
        ref = self.ok("source", bundle_id="manuals", source_code="wiki-reference",
                      source_object_id="valve-schedule")["source_ref"]

        def note(key, body):
            meta = dict(type="Note", knowledge_id=key, title=key, description="Reference", source_refs=[ref])
            return "---\n" + yaml.safe_dump(meta) + "---\n\n" + body + "\n"

        first = self.ok("edit", bundle_id="manuals", expected_revision=base,
                        files={"alpha.md": note("alpha", "Original")})["revision"]
        second = self.ok("edit", bundle_id="manuals", expected_revision=base,
                         files={"beta.md": note("beta", "Independent")})["revision"]
        latest = self.ok("edit", bundle_id="manuals", expected_revision=first,
                         files={"alpha.md": note("alpha", "Changed")})["revision"]
        self.assertNotEqual(first, second)
        result = self.run_tool("edit", bundle_id="manuals", expected_revision=latest,
                               files={"beta.md": note("beta", "Based on old alpha")},
                               read_revisions={"alpha.md": first})
        self.assertFalse(result["ok"])
        self.assertEqual(wiki_head(self.root), latest)
        self.assertTrue(self.ok("edit", bundle_id="manuals", expected_revision=second,
                                files={"beta.md": note("beta", "Independent correction")},
                                read_revisions={"alpha.md": latest})["committed"])

    def test_background_audit_checks_changed_visible_notes_without_writing(self):
        ref = self.ok("source", bundle_id="manuals", source_code="wiki-reference",
                      source_object_id="valve-schedule")["source_ref"]

        def note(key, body):
            meta = dict(type="Note", knowledge_id=key, title=key, description="Valve schedule", source_refs=[ref])
            return "---\n" + yaml.safe_dump(meta) + "---\n\n" + body + "\n"

        base = wiki_head(self.root)
        first = self.ok("edit", bundle_id="manuals", expected_revision=base, files={
            "alpha.md": note("alpha", "Valve schedule: five weeks."),
            "beta.md": note("beta", "Valve schedule: six weeks."),
            "private.md": note("private", "Valve schedule: secret."),
        })["revision"]
        head = self.ok("edit", bundle_id="manuals", expected_revision=first,
                       files={"alpha.md": note("alpha", "Valve schedule: four weeks.")})["revision"]
        self.bundle["note_read_tokens"] = {"private": []}
        call_command("memory_reconcile", wiki_bundle="manuals")
        before = self.git("ls-files", "--stage", "-z")
        self.dir.joinpath("alpha.md").write_text("Uncommitted author draft")
        with patch("apps.memory.wiki_gateway.classify_crow_relation",
                   return_value={"relation": "conflicts", "probability": 0.9, "model": "fixture"}) as classifier:
            stream = StringIO()
            call_command("memory_wiki_audit", wiki_bundle="manuals", actor_id=self.author.pk,
                         since=first, max_pairs=1, stdout=stream)
            report = json.loads(stream.getvalue())
            self.assertEqual(report["revision"], head)
            self.assertEqual(report["checked_pairs"], 1)
            self.assertEqual(report["changed_articles"], 1)
            self.assertEqual(report["findings"][0]["left_id"], "alpha")
            self.assertEqual(report["findings"][0]["right_id"], "beta")
            self.assertEqual(classifier.call_count, 1)
            self.assertNotIn("secret", repr(classifier.call_args))
            self.assertIsNone(report["next_offset"])
            with self.assertRaises(CommandError):
                call_command("memory_wiki_audit", wiki_bundle="manuals", actor_id=self.other.pk,
                             stdout=StringIO())
            self.assertEqual(classifier.call_count, 1)
        self.assertEqual(wiki_head(self.root), head)
        self.assertEqual(self.git("ls-files", "--stage", "-z"), before)
        self.assertEqual(self.dir.joinpath("alpha.md").read_text(), "Uncommitted author draft")

    def test_external_commit_visibility_and_mixed_acl_before_rank(self):
        def note(key, body):
            return f"---\ntype: Note\nknowledge_id: {key}\ntitle: {key}\ndescription: Reference\n---\n\n{body}\n"
        (self.dir / "public.md").write_text(note("public", "term"))
        (self.dir / "closed.md").write_text(note("closed", "term term term"))
        (self.dir / "linked.md").write_text(note("linked", "term [secret topic](closed.md)"))
        (self.dir / "indirect.md").write_text(note("indirect", "term [see neighbor](linked.md)"))
        self.assertEqual(self.ok("search", bundle_id="manuals", query="term")["items"], [])
        self.commit()
        self.bundle["note_read_tokens"] = {"closed":[]}
        self.assertFalse(self.run_tool("search", bundle_id="manuals", query="term")["ok"])
        call_command("memory_reconcile", wiki_bundle="manuals")
        seen = self.ok("search", bundle_id="manuals", query="term", limit=1)
        self.assertEqual([i["knowledge_id"] for i in seen["items"]],["public"])
        for hidden in ("closed", "linked", "indirect"):
            self.assertFalse(self.run_tool("get", bundle_id="manuals", knowledge_id=hidden)["ok"])
        self.assertFalse(self.run_tool("get", bundle_id="manuals", path="closed.md")["ok"])
        with patch("apps.memory.wiki_gateway.classify_crow_relation") as classifier:
            self.assertFalse(self.run_tool("compare", bundle_id="manuals", left_id="public", right_id="closed")["ok"])
            classifier.assert_not_called()
        self.assertFalse(self.run_tool("edit", bundle_id="manuals", expected_revision=wiki_head(self.root),
                                       files={"closed.md": None})["ok"])

    def test_wrong_source_version_does_not_create_git_commit(self):
        sha = wiki_head(self.root)
        ref = self.ok("source", bundle_id="manuals", source_code="wiki-reference", source_object_id="valve-schedule")["source_ref"]
        ref["text_hash"] = "a"*64
        meta = dict(type="Note", knowledge_id="article", title="Manual", description="Inspection", source_refs=[ref])
        md = "---\n"+yaml.safe_dump(meta)+"---\n\nInspect the valve.\n"
        result = self.run_tool("edit", bundle_id="manuals", expected_revision=sha, files={"article.md":md})
        self.assertFalse(result["ok"])
        self.assertEqual(wiki_head(self.root), sha)


@skipUnless(find_spec("llmw2") is not None, "optional llmwiki2 wheel is not installed")
class CrowWikiAgentFlowTests(WikiAgentFlowTests):
    """Exercise the same author and access flows with the installed CROW search."""

    search_engine = "crow"

    def setUp(self):
        super().setUp()
        # Existing author flows do not depend on host model weights. Dedicated
        # tests below inject a semantic spy through this same production seam.
        self.enterContext(patch("apps.memory.wiki_gateway.get_embedding_provider",
                                side_effect=RuntimeError("fixture: weights absent")))
        clear_crow_vector_cache()
        self.addCleanup(clear_crow_vector_cache)

    def _publish_vector_articles(self):
        ref = self.ok("source", bundle_id="manuals", source_code="wiki-reference",
                      source_object_id="valve-schedule")["source_ref"]
        body = "Обычное техническое описание. " * 300 + "\nПереброска устраняет разрыв соединения.\n"
        files = {}
        for key, text in (("late", body), ("other", "Обычная инструкция по оформлению."),
                          ("hidden", "private-vector-canary: переброска.")):
            meta = dict(type="Note", knowledge_id=key, title=key, description="Manual", source_refs=[ref])
            files[key + ".md"] = "---\n" + yaml.safe_dump(meta) + "---\n\n" + text
        result = self.ok("edit", bundle_id="manuals", expected_revision=wiki_head(self.root), files=files)
        self.bundle["note_read_tokens"] = {"hidden": []}
        call_command("memory_reconcile", wiki_bundle="manuals")
        return result["revision"], files

    def test_hybrid_tool_finds_late_evidence_and_never_embeds_closed_articles(self):
        revision, files = self._publish_vector_articles()
        model = SemanticSpy()
        with patch("apps.memory.wiki_gateway.get_embedding_provider", return_value=model) as factory:
            result = self.ok("search", bundle_id="manuals", query="teleport", limit=1)
            self.assertEqual(result["retrieval_mode"], "hybrid")
            self.assertFalse(result["degraded"])
            self.assertEqual([item["knowledge_id"] for item in result["items"]], ["late"])
            self.assertEqual(self.ok("get", bundle_id="manuals", path="late.md")["markdown"], files["late.md"])
            factory.assert_called_with("local_multilingual_v1", local_files_only=True, require_semantic=True)
            self.assertTrue(any("Переброска" in text for text in model.documents))
            self.assertNotIn("private-vector-canary", repr(model.documents))
            count = len(model.documents)
            self.ok("search", bundle_id="manuals", query="teleport", limit=1)
            self.assertEqual(len(model.documents), count)
            self.assertEqual(len(model.queries), 2)
            memory = search_wiki_memory(self.author, bundle_id="manuals", corpus="knowledge",
                                        query="teleport", sensitivity="internal", limit=1)
            self.assertEqual(memory["meta"]["retrieval_mode"], "hybrid")
            self.assertTrue(memory["items"][0]["metadata"]["truncated"])
            self.assertEqual(memory["items"][0]["metadata"]["path"], "late.md")
            self.assertEqual(memory["items"][0]["metadata"]["read_tool"], "knowledge.get")
            self.obj.source.status = "disabled"
            self.obj.source.save()
            model.documents.clear()
            model.queries.clear()
            factory.reset_mock()
            self.assertEqual(self.ok("search", bundle_id="manuals", query="teleport")["items"], [])
            factory.assert_not_called()
            self.assertEqual(model.documents, [])
            self.assertEqual(model.queries, [])
        self.assertEqual(wiki_head(self.root), revision)

    def test_vector_failure_is_explicit_through_search_and_memory_entry_points(self):
        self._publish_vector_articles()
        with patch("apps.memory.wiki_gateway.get_embedding_provider", side_effect=RuntimeError("private failure detail")):
            result = self.ok("search", bundle_id="manuals", query="Переброска", limit=1)
            self.assertEqual(result["retrieval_mode"], "bm25")
            self.assertTrue(result["degraded"])
            self.assertEqual(result["degradation_reason"], "embedding_unavailable")
            self.assertNotIn("private failure detail", repr(result))
            memory = search_wiki_memory(self.author, bundle_id="manuals", corpus="knowledge",
                                        query="Переброска", sensitivity="internal", limit=1)
            self.assertEqual(memory["meta"]["retrieval_mode"], "bm25")
            self.assertTrue(memory["meta"]["degraded"])
            self.assertEqual(memory["meta"]["degradation_reason"], "embedding_unavailable")

    def test_basic_and_explicit_bm25_do_not_load_a_vector_model(self):
        self._publish_vector_articles()
        with patch("apps.memory.wiki_gateway.get_embedding_provider", side_effect=AssertionError("model called")) as factory:
            with override_settings(LOCAL_BUSINESS_WIKI_SEARCH="basic"):
                result = self.ok("search", bundle_id="manuals", query="Переброска", limit=1)
                self.assertEqual(result["retrieval_mode"], "basic")
                self.assertFalse(result["degraded"])
            with override_settings(LOCAL_BUSINESS_WIKI_EMBEDDING_PROFILE=""):
                result = self.ok("search", bundle_id="manuals", query="Переброска", limit=1)
                self.assertEqual(result["retrieval_mode"], "bm25")
                self.assertFalse(result["degraded"])
            factory.assert_not_called()


class SemanticSpy:
    """Synthetic mapping tests plumbing; it is not a live model quality test."""

    metadata = EmbeddingModelMetadata("semantic-spy", "local", "synthetic", 2, True, "v1")

    def __init__(self):
        self.documents, self.queries = [], []

    def embed_text(self, text):
        self.documents.append(text)
        return [1.0, 0.0] if "переброска" in text.casefold() else [0.0, 1.0]

    def embed_query(self, query):
        self.queries.append(query)
        return [1.0, 0.0]
