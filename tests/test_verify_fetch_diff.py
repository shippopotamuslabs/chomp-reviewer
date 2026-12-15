#!/usr/bin/env python3
"""Tests for CHOMP-101: the verifier's one bounded fetch_diff tool.

Design: verify-on-repush stays a static-evidence pass; fetch_diff is a
pressure valve for the CHOMP-100 residue — a verdict that turns on a
changed file whose hunks fell outside the evidence set. The closed set
is enforced in the tool, not by prompt: only files the current diff
changes can be served, hunks come from that same diff, every failure is
a soft error string, and a per-finding cap bounds the round trip.

Run:  python3 -m unittest discover -s tests -v
"""
import importlib.util
import io
import json
import os
import unittest
from unittest import mock


def _load_module(name, relpath):
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(here, "..", relpath)
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


verify = _load_module("verify", os.path.join(".forge", "verify.py"))
# verify.py imports openrouter_client from its own directory; that same
# module object is registered under the plain name.
import openrouter_client as client  # noqa: E402

PROD = ("core/application/src/main/kotlin/com/browntowndev/enclave/"
        "application/usecase/download/CheckModelEligibilityUseCase.kt")
TEST = ("core/application/src/test/kotlin/com/browntowndev/enclave/"
        "application/usecase/download/CheckModelEligibilityUseCaseTest.kt")
OTHER = ".forge/verify.py"
CHANGED = [PROD, TEST, OTHER]

DIFF = "\n".join([
    f"diff --git a/{PROD} b/{PROD}",
    "@@ -1,1 +1,1 @@",
    "+PROD-HUNK",
    f"diff --git a/{TEST} b/{TEST}",
    "@@ -1,1 +1,1 @@",
    "+TEST-HUNK",
    f"diff --git a/{OTHER} b/{OTHER}",
    "@@ -1,1 +1,1 @@",
    "+VERIFY-HUNK",
])


def _tool(diff=DIFF, changed=CHANGED, **kwargs):
    return verify.FetchDiffTool(diff, changed, **kwargs)


class FetchDiffExactTest(unittest.TestCase):
    def test_exact_path_serves_that_files_hunks(self):
        tool = _tool()
        result = tool("fetch_diff", {"path": PROD})
        self.assertIn("PROD-HUNK", result)
        self.assertNotIn("TEST-HUNK", result)
        self.assertEqual(tool.served, [PROD])

    def test_partial_path_suffix_match_serves(self):
        tool = _tool()
        result = tool(
            "fetch_diff",
            {"path": "usecase/download/CheckModelEligibilityUseCaseTest.kt"})
        self.assertIn("TEST-HUNK", result)
        self.assertEqual(tool.served, [TEST])

    def test_basename_match_serves(self):
        tool = _tool()
        result = tool("fetch_diff", {"path": "verify.py"})
        self.assertIn("VERIFY-HUNK", result)
        self.assertEqual(tool.served, [OTHER])


class FetchDiffRefusalTest(unittest.TestCase):
    def test_off_list_name_refused_with_soft_error(self):
        tool = _tool()
        result = tool("fetch_diff",
                      {"path": "nonexistent/dir/ZZZQuxWidget.java"})
        self.assertTrue(result.startswith("ERROR"))
        self.assertIn("not a file changed in this PR", result)
        self.assertIn("Closest candidates:", result)
        self.assertNotIn("HUNK", result)
        self.assertEqual(tool.served, [])
        self.assertEqual(tool.misses, ["nonexistent/dir/ZZZQuxWidget.java"])

    def test_unknown_tool_name_is_soft_error(self):
        tool = _tool()
        result = tool("read_file", {"path": PROD})
        self.assertTrue(result.startswith("ERROR"))
        self.assertEqual(tool.calls, 0)

    def test_missing_path_argument_is_soft_error(self):
        tool = _tool()
        self.assertTrue(tool("fetch_diff", {}).startswith("ERROR"))
        self.assertTrue(tool("fetch_diff", {"path": "  "}).startswith("ERROR"))


class FetchDiffFallbackTest(unittest.TestCase):
    def test_fudged_prefix_returns_labeled_bm25_match(self):
        tool = _tool()
        fudged = ("app/src/main/kotlin/com/browntowndev/enclave/application/"
                  "usecase/download/CheckModelEligibilityUseCase.kt")
        result = tool("fetch_diff", {"path": fudged})
        self.assertIn("no exact match", result)
        self.assertIn(f"closest changed file is {PROD!r}", result)
        self.assertIn("PROD-HUNK", result)
        self.assertEqual(tool.served, [PROD])
        self.assertEqual(tool.fallbacks, [(fudged, PROD)])

    def test_bm25_ranks_true_file_first(self):
        ranked = verify.rank_paths_bm25(
            "usecase/download/CheckModelEligibilityUseCaseTest.kt", CHANGED)
        self.assertEqual(ranked[0][0], TEST)
        self.assertGreater(ranked[0][1], 0)

    def test_bm25_zero_overlap_scores_zero(self):
        ranked = verify.rank_paths_bm25("qqq/zzz.www", CHANGED)
        self.assertTrue(all(score == 0 for _, score in ranked))

    def test_plausibility_requires_a_distinctive_shared_token(self):
        paths = ["src/main/kotlin/A.kt", "src/main/kotlin/B.kt",
                 "src/main/kotlin/C.kt", "src/main/kotlin/D.kt"]
        # Shares only ubiquitous tokens (src/main/kotlin) with the winner.
        self.assertFalse(verify.is_plausible_path_match(
            "src/main/kotlin/Zzz.kt", paths[0], paths))
        # Shares the file's own distinctive stem token.
        self.assertTrue(verify.is_plausible_path_match(
            "elsewhere/A.kt", paths[0], paths))


class FetchDiffCapTest(unittest.TestCase):
    def test_cap_enforced_and_handler_never_raises(self):
        tool = _tool()
        for _ in range(verify.FETCH_DIFF_CALL_CAP):
            self.assertIn("HUNK", tool("fetch_diff", {"path": PROD}))
        over = tool("fetch_diff", {"path": PROD})
        self.assertTrue(over.startswith("ERROR"))
        self.assertIn("call limit", over)
        # Even past the cap, every call returns a string: the verdict
        # call always completes.
        self.assertIsInstance(tool("fetch_diff", {"path": "nope/x.java"}),
                              str)
        self.assertEqual(tool.calls, verify.FETCH_DIFF_CALL_CAP + 2)


def _content_response(text):
    payload = {"choices": [{"message": {"content": text}}]}
    return io.BytesIO(json.dumps(payload).encode())


def _tool_call_response(name, arguments, call_id="call_1"):
    payload = {"choices": [{"message": {"content": None, "tool_calls": [{
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }]}}]}
    return io.BytesIO(json.dumps(payload).encode())


class _FakeUrlopen:
    """urlopen stand-in replaying scripted responses; captures requests."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.requests = []

    def __call__(self, req, timeout=None):
        self.requests.append(req)
        return self.outcomes.pop(0)


class CallWithToolsTest(unittest.TestCase):
    def _call(self, fake, handler, **kwargs):
        with mock.patch.object(client.urllib.request, "urlopen", fake):
            return client.call_openrouter_with_tools(
                "KEY", "model", "prompt", [verify.FETCH_DIFF_TOOL], handler,
                **kwargs)

    def test_tool_round_trip_returns_final_content(self):
        seen = []

        def handler(name, arguments):
            seen.append((name, arguments))
            return "DIFF-BODY"

        fake = _FakeUrlopen([
            _tool_call_response("fetch_diff", json.dumps({"path": PROD})),
            _content_response('{"verdict": "ADDRESSED", "reason": "ok"}'),
        ])
        result = self._call(fake, handler)
        self.assertEqual(result, '{"verdict": "ADDRESSED", "reason": "ok"}')
        self.assertEqual(seen, [("fetch_diff", {"path": PROD})])
        self.assertEqual(len(fake.requests), 2)
        first = json.loads(fake.requests[0].data.decode())
        self.assertEqual(first["tools"][0]["function"]["name"], "fetch_diff")
        second = json.loads(fake.requests[1].data.decode())
        tool_msgs = [m for m in second["messages"] if m["role"] == "tool"]
        self.assertEqual(len(tool_msgs), 1)
        self.assertEqual(tool_msgs[0]["tool_call_id"], "call_1")
        self.assertEqual(tool_msgs[0]["content"], "DIFF-BODY")

    def test_no_tool_calls_returns_content_in_one_request(self):
        fake = _FakeUrlopen([_content_response("plain answer")])
        result = self._call(fake, lambda name, args: "unused")
        self.assertEqual(result, "plain answer")
        self.assertEqual(len(fake.requests), 1)

    def test_handler_exception_becomes_soft_error_result(self):
        def handler(name, arguments):
            raise RuntimeError("boom")

        fake = _FakeUrlopen([
            _tool_call_response("fetch_diff", json.dumps({"path": PROD})),
            _content_response("verdict"),
        ])
        result = self._call(fake, handler)
        self.assertEqual(result, "verdict")
        second = json.loads(fake.requests[1].data.decode())
        tool_msg = [m for m in second["messages"] if m["role"] == "tool"][0]
        self.assertIn("ERROR: tool fetch_diff failed: boom",
                      tool_msg["content"])

    def test_unparseable_arguments_become_soft_error_result(self):
        fake = _FakeUrlopen([
            _tool_call_response("fetch_diff", "not json{"),
            _content_response("verdict"),
        ])
        result = self._call(fake, lambda name, args: "unused")
        self.assertEqual(result, "verdict")
        second = json.loads(fake.requests[1].data.decode())
        tool_msg = [m for m in second["messages"] if m["role"] == "tool"][0]
        self.assertIn("not valid JSON", tool_msg["content"])

    def test_rounds_exhausted_forces_toolless_final_answer(self):
        fake = _FakeUrlopen([
            _tool_call_response("fetch_diff", json.dumps({"path": PROD})),
            _tool_call_response("fetch_diff", json.dumps({"path": PROD})),
            _tool_call_response("fetch_diff", json.dumps({"path": PROD})),
            _content_response("forced verdict"),
        ])
        result = self._call(fake, lambda name, args: "hunks",
                            max_tool_rounds=2)
        self.assertEqual(result, "forced verdict")
        self.assertEqual(len(fake.requests), 4)
        final = json.loads(fake.requests[-1].data.decode())
        self.assertNotIn("tools", final)


class RunVerdictCallTest(unittest.TestCase):
    def test_fetch_closes_evidence_gap_end_to_end(self):
        # The scoped evidence in the prompt lacks OTHER's hunks; the
        # model fetches them, then verdicts on what it fetched.
        prompt = verify.build_verify_prompt(
            "A finding about verify.py.", "scoped diff without OTHER",
            changed_files=CHANGED)
        fake = _FakeUrlopen([
            _tool_call_response("fetch_diff", json.dumps({"path": OTHER})),
            _content_response(
                '{"verdict": "ADDRESSED", "reason": "fix is in verify.py"}'),
        ])
        with mock.patch.object(client.urllib.request, "urlopen", fake):
            response = verify.run_verdict_call("KEY", "model", prompt,
                                               DIFF, CHANGED)
        verdict, reason = verify.parse_verdict_response(response)
        self.assertEqual(verdict, "ADDRESSED")
        second = json.loads(fake.requests[1].data.decode())
        tool_msg = [m for m in second["messages"] if m["role"] == "tool"][0]
        self.assertIn("VERIFY-HUNK", tool_msg["content"])


class PromptGuidanceTest(unittest.TestCase):
    def test_verify_prompt_carries_fetch_guidance(self):
        prompt = verify.build_verify_prompt("finding", "diff",
                                            changed_files=CHANGED)
        self.assertIn("fetch_diff", prompt)
        self.assertIn("verdict turns on a changed file", prompt)

    def test_conformance_prompt_carries_manifest_and_guidance(self):
        prompt = verify.build_conformance_prompt(
            "criterion", "evidence", changed_files=CHANGED)
        self.assertIn("## Files changed in this PR (names only)", prompt)
        self.assertIn("fetch_diff", prompt)


if __name__ == "__main__":
    unittest.main()
