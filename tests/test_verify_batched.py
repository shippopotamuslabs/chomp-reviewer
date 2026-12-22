#!/usr/bin/env python3
"""Tests for CHOMP-116: batched verification with a bounded fetch tool.

One model call per push verdicts every open finding plus open
conformance criteria. fetch_diff gains a content mode (full file at
head, cached per run); the verification reasoning effort fails closed
with no hard-coded fallback.

Run:  python3 -m unittest discover -s tests -v
"""
import importlib.util
import io
import json
import os
import tempfile
import unittest
from unittest import mock


def _load(name, relpath):
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(here, "..", relpath)
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


verify = _load("verify", os.path.join(".forge", "verify.py"))
import openrouter_client as client  # noqa: E402

CITED = "src/Widget.kt"
OTHER = "src/Fix.kt"
CHANGED = [CITED, OTHER]
DIFF = "\n".join([
    f"diff --git a/{CITED} b/{CITED}", "@@ -1,0 +1,3 @@",
    "+class Widget { /* sidecar only; bad code netted out */ }",
    f"diff --git a/{OTHER} b/{OTHER}", "@@ -1,0 +1,1 @@", "+FIX-HUNK",
])
SHA = "a" * 40


def _content(text):
    return io.BytesIO(json.dumps(
        {"choices": [{"message": {"content": text}}]}).encode())


def _tool_call(arguments, call_id="c1"):
    return io.BytesIO(json.dumps({"choices": [{"message": {
        "content": None, "tool_calls": [{
            "id": call_id, "type": "function",
            "function": {"name": "fetch_diff",
                         "arguments": json.dumps(arguments)}}]}}]}).encode())


class _FakeUrlopen:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.requests = []

    def __call__(self, req, timeout=None):
        self.requests.append(req)
        return self.outcomes.pop(0)

    def tool_content(self, index=1):
        payload = json.loads(self.requests[index].data.decode())
        return [m["content"] for m in payload["messages"]
                if m["role"] == "tool"][0]


VERDICT_OK = '{"verdicts": [{"id": "d1", "verdict": "ADDRESSED", "reason": "done"}]}'

class BatchedCallTest(unittest.TestCase):
    def _run(self, fake, fetcher=None, effort="high"):
        tool = verify.FetchDiffTool(DIFF, CHANGED,
                                    content_fetcher=fetcher)
        with mock.patch.object(client.urllib.request, "urlopen", fake):
            return client.call_openrouter_with_tools(
                "KEY", "model", "prompt", [verify.FETCH_DIFF_TOOL], tool,
                reasoning_effort=effort)

    def test_t1_added_then_removed_via_content_fetch(self):
        calls = []

        def fetcher(path):
            calls.append(path)
            return ("present", "class Widget { void ok() {} } // CLEAN-FINAL")

        fake = _FakeUrlopen([
            _tool_call({"path": CITED, "mode": "content"}),
            _content(VERDICT_OK)])
        response = self._run(fake, fetcher)
        self.assertEqual(calls, [CITED])
        self.assertIn("CLEAN-FINAL", fake.tool_content())
        self.assertEqual(response, VERDICT_OK)

    def test_t2_fix_outside_cited_file_via_diff_fetch(self):
        fake = _FakeUrlopen([
            _tool_call({"path": OTHER, "mode": "diff"}),
            _content(VERDICT_OK)])
        response = self._run(fake)
        self.assertIn("FIX-HUNK", fake.tool_content())
        self.assertEqual(response, VERDICT_OK)

    def test_t6_payload_carries_verify_effort_not_default(self):
        fake = _FakeUrlopen([_content(VERDICT_OK)])
        env = {"CHOMP_REASONING_EFFORT": "low",
               "CHOMP_VERIFY_REASONING_EFFORT": "high"}
        with mock.patch.dict(os.environ, env, clear=True):
            self._run(fake, effort=client.get_verify_reasoning_effort())
        payload = json.loads(fake.requests[0].data.decode())
        self.assertEqual(payload["reasoning"]["effort"], "high")

    def test_call_openrouter_payload_carries_verify_effort(self):
        fake = _FakeUrlopen([_content(VERDICT_OK)])
        env = {"CHOMP_REASONING_EFFORT": "low",
               "CHOMP_VERIFY_REASONING_EFFORT": "high"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(client.urllib.request, "urlopen", fake):
            result = client.call_openrouter(
                "KEY", "model", "prompt",
                reasoning_effort=client.get_verify_reasoning_effort())
        self.assertEqual(result, VERDICT_OK)
        payload = json.loads(fake.requests[0].data.decode())
        self.assertEqual(payload["reasoning"]["effort"], "high")


class FetchContentToolTest(unittest.TestCase):
    def test_t4_cap_stops_fetches_and_cache_dedupes(self):
        calls = []

        def fetcher(path):
            calls.append(path)
            return ("present", f"content of {path}")

        tool = verify.FetchDiffTool(DIFF, CHANGED, cap=2,
                                    content_fetcher=fetcher)
        self.assertIn("content of a.kt",
                      tool("fetch_diff", {"path": "a.kt", "mode": "content"}))
        self.assertIn("content of b.kt",
                      tool("fetch_diff", {"path": "b.kt", "mode": "content"}))
        over = tool("fetch_diff", {"path": "c.kt", "mode": "content"})
        self.assertTrue(over.startswith("ERROR"))
        self.assertIn("call limit", over)
        self.assertEqual(calls, ["a.kt", "b.kt"])

        tool = verify.FetchDiffTool(DIFF, CHANGED, cap=12,
                                    content_fetcher=fetcher)
        first = tool("fetch_diff", {"path": "a.kt", "mode": "content"})
        second = tool("fetch_diff", {"path": "a.kt", "mode": "content"})
        self.assertEqual(first, second)
        self.assertEqual(calls.count("a.kt"), 2)  # once per tool instance
        self.assertEqual(tool.calls, 2)

    def test_content_absent_unknown_and_bad_paths_are_soft(self):
        states = {"gone.kt": ("absent", ""), "shaky.kt": ("unknown", "")}
        tool = verify.FetchDiffTool(
            DIFF, CHANGED, content_fetcher=lambda p: states[p])
        self.assertEqual(tool("fetch_diff", {"path": "gone.kt",
                                             "mode": "content"}),
                         "[file absent at head]")
        unknown = tool("fetch_diff", {"path": "shaky.kt", "mode": "content"})
        self.assertIn("unavailable", unknown)
        self.assertNotIn("absent", unknown)
        for bad in ("/etc/passwd", "../secret.kt", "a/../../b.kt"):
            self.assertTrue(tool("fetch_diff", {"path": bad,
                                                "mode": "content"}).startswith("ERROR"))
        bare = verify.FetchDiffTool(DIFF, CHANGED)
        self.assertTrue(bare("fetch_diff", {"path": CITED,
                                            "mode": "content"}).startswith("ERROR"))


class EffortTest(unittest.TestCase):
    def test_t6_unset_fails_closed_set_returns_value(self):
        self.assertEqual(client.VERIFY_REASONING_EFFORT_ENV,
                         "CHOMP_VERIFY_REASONING_EFFORT")
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(SystemExit):
                client.get_verify_reasoning_effort()
        with mock.patch.dict(
                os.environ, {"CHOMP_VERIFY_REASONING_EFFORT": "  high "},
                clear=True):
            self.assertEqual(client.get_verify_reasoning_effort(), "high")


def _fake_gitlab(method, url, token, data=None, form_data=None, fatal=True):
    if "/notes" in url:
        return [{"body": "no conformance section"}]
    return {"sha": SHA}


class MainBatchedTest(unittest.TestCase):
    def _run_main(self, discussions, response, verify_effort="high"):
        env = {
            "FORGE_PLATFORM": "gitlab",
            "OPENROUTER_API_KEY": "key",
            "PR_AGENT_GITLAB_TOKEN": "tok",
            "CI_API_V4_URL": "https://gitlab.example/api/v4",
            "CI_PROJECT_ID": "1",
            "FORGE_MODEL": "model",
        }
        if verify_effort is not None:
            env["CHOMP_VERIFY_REASONING_EFFORT"] = verify_effort
        replies, resolves = [], []
        with tempfile.TemporaryDirectory() as td:
            diff_path = os.path.join(td, "mr.diff")
            with open(diff_path, "w") as f:
                f.write(DIFF)
            argv = ["verify.py", "--iid", "7", "--sha", SHA,
                    "--diff", diff_path]
            with mock.patch.dict(os.environ, env, clear=True), \
                 mock.patch("sys.argv", argv), \
                 mock.patch.object(verify, "gitlab_request",
                                   side_effect=_fake_gitlab), \
                 mock.patch.object(verify, "get_forge_discussions",
                                   return_value=discussions), \
                 mock.patch.object(verify, "post_discussion_reply",
                                   side_effect=lambda *a: replies.append(a[3])), \
                 mock.patch.object(verify, "resolve_discussion",
                                   side_effect=lambda *a: resolves.append(a[3])), \
                 mock.patch.object(verify, "call_openrouter_with_tools",
                                   return_value=response) as llm:
                verify.main()
        return llm, replies, resolves

    def test_t5_zero_open_items_makes_zero_model_calls(self):
        llm, replies, resolves = self._run_main([], "", verify_effort=None)
        self.assertEqual(llm.call_count, 0)
        self.assertEqual((replies, resolves), ([], []))


if __name__ == "__main__":
    unittest.main()
