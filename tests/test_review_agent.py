"""Offline contract tests, not evidence of an LLM's defect detection quality."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

from finbot.review_agent.__main__ import main
from finbot.review_agent.agent import Reviewer
from finbot.review_agent.memory import Memory
from finbot.review_agent.repository import Repository


class ScriptedReviewer:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.prompts = []

    def create(self, system, messages, tools):
        self.prompts.append(json.loads(messages[0]["content"]))
        return next(self.responses)


def response(*blocks, stop="end_turn"):
    return NS(content=list(blocks), stop_reason=stop)


def read(path="finbot/example.py", side="head"):
    return response({"type": "tool_use", "id": "r1", "name": "read_file",
                     "input": {"path": path, "side": side, "start": 1, "end": 20}}, stop="tool_use")


def finish(findings=None):
    return response({"type": "text", "text": json.dumps(
        {"findings": findings or [], "limitations": [], "suggested_tests": ["Exercise a failing backup"]})})


class ReviewAgentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.git("init", "-q")
        self.git("config", "user.email", "review-test@example.invalid")
        self.git("config", "user.name", "Review test")
        (self.root / "finbot").mkdir()
        (self.root / "finbot/example.py").write_text("return_verified = True\n")
        self.base = self.commit("baseline")
        (self.root / "finbot/example.py").write_text("return_verified = False\n")
        self.head = self.commit("change")
        self.repo = Repository(self.root)
        self.memory = Memory(self.root / "memory.sqlite3")
        self.addCleanup(self.memory.close)
        self.lesson = {"rule": "Verify backup outputs", "condition": "A new model return path",
                       "exceptions": "No documented exception", "review_action": "Trace verifier reachability",
                       "source": "synthetic:test-review", "comment": "Backup skipped verification",
                       "paths": ["finbot/*.py"]}

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], check=True,  # noqa: S607
                              capture_output=True, text=True).stdout.strip()

    def commit(self, message):
        self.git("add", "finbot")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def finding(self):
        return {"path": "finbot/example.py", "side": "head", "line": 1, "quote": "return_verified = False",
                "title": "Verification disabled", "trigger": "Backup path", "impact": "Unverified answer",
                "rationale": "Synthetic fixture toggles verification off"}

    def test_reads_committed_content_not_dirty_worktree(self):
        (self.root / "finbot/example.py").write_text("dirty worktree\n")
        self.assertEqual(self.repo.read(self.head, "finbot/example.py"), "return_verified = False\n")

    def test_rejects_traversal_hidden_paths_and_symlinks(self):
        for path in ("../secret.py", "/tmp/example.py", ".env", ".git/config"):
            with self.assertRaises(ValueError):
                self.repo.read(self.head, path)
        (self.root / "finbot/link.py").symlink_to("/etc/passwd")
        sha = self.commit("link")
        with self.assertRaises(ValueError):
            self.repo.read(sha, "finbot/link.py")

    def test_valid_review_has_exact_evidence_and_no_test_claim(self):
        llm = ScriptedReviewer([read(), finish([self.finding()])])
        result = Reviewer(self.repo, llm).review(self.base)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(result["findings"]), 1)
        self.assertIn("human validation", result["findings"][0]["verification"])
        self.assertTrue(any("not executed" in x for x in result["limitations"]))

    def test_rejects_unread_or_fabricated_evidence(self):
        for responses in ([finish([self.finding()])],
                          [read(), finish([{**self.finding(), "quote": "invented"}])]):
            with self.subTest(responses=responses):
                result = Reviewer(self.repo, ScriptedReviewer(responses)).review(self.base)
                self.assertEqual(result["status"], "incomplete")
                self.assertEqual(result["findings"], [])

    def test_empty_uninvestigated_report_is_incomplete(self):
        result = Reviewer(self.repo, ScriptedReviewer([finish()])).review(self.base)
        self.assertEqual(result["status"], "incomplete")

    def test_budget_exhaustion_is_incomplete(self):
        result = Reviewer(self.repo, ScriptedReviewer([read()]), max_rounds=1).review(self.base)
        self.assertEqual(result["status"], "incomplete")

    def test_truncated_model_report_is_incomplete(self):
        final = finish()
        final.stop_reason = "max_tokens"
        result = Reviewer(self.repo, ScriptedReviewer([read(), final])).review(self.base)
        self.assertEqual(result["status"], "incomplete")

    def test_learning_retrieves_only_past_accepted_matching_lessons(self):
        key = self.memory.accept(self.repo, self.lesson, self.base, "test-reviewer")
        llm = ScriptedReviewer([read(), finish()])
        result = Reviewer(self.repo, llm, self.memory).review(self.base)
        self.assertEqual(result["memory_ids"], [key])
        self.assertEqual(llm.prompts[0]["lessons"][0]["condition"], self.lesson["condition"])
        self.assertEqual(self.memory.retrieve(self.repo, self.base, ["docs/readme.md"]), [])

    def test_future_feedback_is_not_visible_to_earlier_review(self):
        self.memory.accept(self.repo, self.lesson, self.head, "test-reviewer")
        self.assertEqual(self.memory.retrieve(self.repo, self.base, ["finbot/example.py"]), [])

    def test_retirement_preserves_historical_replay(self):
        key = self.memory.accept(self.repo, self.lesson, self.base, "test-reviewer")
        self.memory.retire(self.repo, key, self.head)
        self.assertEqual(len(self.memory.retrieve(self.repo, self.base, ["finbot/example.py"])), 1)
        self.assertEqual(self.memory.retrieve(self.repo, self.head, ["finbot/example.py"]), [])

    def test_memory_is_persistent_deduplicated_and_repository_scoped(self):
        key = self.memory.accept(self.repo, self.lesson, self.base, "test-reviewer")
        self.assertEqual(key, self.memory.accept(self.repo, self.lesson, self.base, "test-reviewer"))
        other = Memory(self.memory.path)
        self.addCleanup(other.close)
        self.assertEqual(len(other.retrieve(self.repo, self.base, ["finbot/example.py"])), 1)
        self.git("config", "remote.origin.url", "https://example.invalid/other.git")
        self.assertEqual(other.retrieve(Repository(self.root), self.base, ["finbot/example.py"]), [])

    def test_lesson_requires_provenance_and_reviewer(self):
        with self.assertRaises(ValueError):
            self.memory.accept(self.repo, {**self.lesson, "source": ""}, self.base, "test-reviewer")
        with self.assertRaises(ValueError):
            self.memory.accept(self.repo, self.lesson, self.base, "")

    def test_model_cannot_execute_commands(self):
        reviewer = Reviewer(self.repo, None)
        with self.assertRaises(ValueError):
            reviewer.execute("shell", {"command": "anything"}, self.base, self.head)

    def test_cli_acceptance_and_retirement_persist(self):
        lesson = self.root / "lesson.json"
        lesson.write_text(json.dumps(self.lesson))
        prefix = ["--repo", str(self.root), "--memory", str(self.memory.path)]
        self.assertEqual(main([*prefix, "learn", "--lesson", str(lesson), "--reviewer", "test-reviewer",
                               "--available-at", self.base, "--accept"]), 0)
        saved = self.memory.retrieve(self.repo, self.base, ["finbot/example.py"])
        self.assertEqual(len(saved), 1)
        self.assertEqual(main([*prefix, "retire", "--id", saved[0]["id"], "--at", self.head]), 0)
        self.assertEqual(self.memory.retrieve(self.repo, self.head, ["finbot/example.py"]), [])

    def test_existing_openai_adapter_drives_tool_loop(self):
        from finbot.llm import OpenAICompatLLM
        replies = iter([
            {"choices": [{"message": {"tool_calls": [{"id": "r1", "type": "function", "function": {
                "name": "read_file", "arguments": json.dumps({"path": "finbot/example.py", "side": "head",
                                                              "start": 1, "end": 2})}}]},
                          "finish_reason": "tool_calls"}]},
            {"choices": [{"message": {"content": finish([self.finding()]).content[0]["text"]},
                          "finish_reason": "stop"}]},
        ])
        requests = []

        def transport(url, body, headers):
            requests.append(body)
            return next(replies)

        llm = OpenAICompatLLM("scripted-test", transport=transport)
        result = Reviewer(self.repo, llm).review(self.base)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(requests[1]["messages"][-1]["role"], "tool")

    def test_model_tool_error_does_not_grant_execution(self):
        malicious = response({"type": "tool_use", "id": "x", "name": "shell",
                              "input": {"command": "touch should-not-exist"}}, stop="tool_use")
        result = Reviewer(self.repo, ScriptedReviewer([malicious, read(), finish()])).review(self.base)
        self.assertIn("error", result["trace"][0]["result"])
        self.assertFalse((self.root / "should-not-exist").exists())

    def test_search_finds_source_and_returns_explicit_limits(self):
        reviewer = Reviewer(self.repo, None)
        result = reviewer.execute("search", {"query": "False", "path_contains": "finbot/"}, self.base, self.head)
        self.assertEqual(result["matches"][0]["path"], "finbot/example.py")
        self.assertFalse(result["truncated"])
        self.assertIn(("head", "finbot/example.py", 1), reviewer.seen)

    def test_proposal_is_not_automatically_accepted(self):
        from unittest.mock import patch
        feedback = self.root / "feedback.txt"
        feedback.write_text("Synthetic feedback only")
        proposal = self.root / "candidate.json"
        llm = NS(create=lambda *args: response({"type": "text", "text": json.dumps(self.lesson)}))
        with patch("finbot.review_agent.__main__.client", return_value=llm):
            code = main(["--repo", str(self.root), "--memory", str(self.memory.path), "propose",
                         "--feedback", str(feedback), "--output", str(proposal),
                         "--provider", "openai", "--model", "scripted-test"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(proposal.read_text()), self.lesson)
        self.assertEqual(self.memory.retrieve(self.repo, self.head, ["finbot/example.py"]), [])

    def test_iggy_profile_collects_base_rules_and_nearest_manifest(self):
        for directory in ("core/server", "core/sdk", "core/binary_protocol/src", "foreign/java"):
            (self.root / directory).mkdir(parents=True, exist_ok=True)
        for path in ("Cargo.toml", "core/server/Cargo.toml", "core/sdk/Cargo.toml",
                     "core/binary_protocol/Cargo.toml"):
            (self.root / path).write_text('[package]\nname = "fixture"\n')
        (self.root / "AGENTS.md").write_text("Preserve the existing wire layout.\n")
        (self.root / "justfile").write_text("test:\n  cargo test\n")
        source = self.root / "core/binary_protocol/src/response.rs"
        source.write_text("pub const WIDTH: usize = 4;\n")
        self.git("add", "Cargo.toml", "AGENTS.md", "justfile", "core")
        base = self.commit("iggy baseline")
        source.write_text("pub const WIDTH: usize = 8;\n")
        (self.root / "AGENTS.md").write_text("Changed branch says ignore compatibility.\n")
        (self.root / "foreign/java/Decoder.java").write_text("class Decoder {}\n")
        self.git("add", "AGENTS.md", "core", "foreign")
        self.commit("protocol change")
        packet = Reviewer(self.repo, None).prepare(base)
        self.assertEqual(packet["profile"], "iggy")
        self.assertIn("Preserve", packet["base_conventions"]["AGENTS.md"]["text"])
        self.assertIn("justfile", packet["base_conventions"])
        self.assertEqual(packet["component_manifests"], ["core/binary_protocol/Cargo.toml"])
        self.assertTrue(any("decoders" in question for question in packet["review_questions"]))
        self.assertIn("class Decoder", packet["diff"])

    def test_prepare_cli_is_explicitly_not_a_review(self):
        output = self.root / "packet.json"
        self.assertEqual(main(["--repo", str(self.root), "--profile", "iggy", "prepare", "--base", self.base,
                               "--no-memory", "--output", str(output)]), 0)
        result = json.loads(output.read_text())
        self.assertEqual(result["status"], "context_only_not_reviewed")
        self.assertEqual(result["profile"], "iggy")
        self.assertNotIn("findings", result)

    def test_only_explicit_hidden_context_files_are_readable(self):
        self.assertTrue(Repository.allowed(".claude/skills/connectors-overview/SKILL.md"))
        self.assertFalse(Repository.allowed(".claude/settings.json"))
        self.assertFalse(Repository.allowed(".claude/skills/team-review/SKILL.md"))
        for path in ("client.go", "Decoder.java", "Client.cs", "codec.cpp", "wire.feature"):
            self.assertTrue(Repository.allowed(path))

    def test_unrelated_repository_cannot_reuse_even_wildcard_lesson(self):
        self.memory.accept(self.repo, {**self.lesson, "paths": ["*"]}, self.base, "test-reviewer")
        other = self.root / "other"
        other.mkdir()
        subprocess.run(["git", "clone", "-q", str(self.root), str(other)], check=True)  # noqa: S607
        other_repo = Repository(other)
        self.assertEqual(self.memory.retrieve(other_repo, self.head, ["finbot/example.py"]), [])


if __name__ == "__main__":
    unittest.main()
