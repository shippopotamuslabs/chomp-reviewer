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
    def _run(self, fake, effort="high"):
        tool = verify.FetchDiffTool(DIFF, CHANGED)
        with mock.patch.object(client.urllib.request, "urlopen", fake):
            return client.call_openrouter_with_tools(
                "KEY", "model", "prompt", [verify.FETCH_DIFF_TOOL], tool,
                reasoning_effort=effort)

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



if __name__ == "__main__":
    unittest.main()
