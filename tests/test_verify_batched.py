#!/usr/bin/env python3
"""Tests for CHOMP-116: batched verification with a bounded fetch tool.

One model call per push verdicts every open finding plus open
conformance criteria. fetch_diff gains a content mode (full file at
head, cached per run); the verification reasoning effort fails closed
with no hard-coded fallback.

Run:  python3 -m unittest discover -s tests -v
"""
import contextlib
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
        prompt = verify.build_batched_verify_prompt(
            [{"id": "d1", "body": "finding"}], CHANGED)
        with mock.patch.object(client.urllib.request, "urlopen", fake):
            return verify.run_batched_verdict_call(
                "KEY", "model", prompt, DIFF, CHANGED, fetcher, effort)

    def test_t1_added_then_removed_via_content_fetch(self):
        calls = []

        def fetcher(path):
            calls.append(path)
            return ("present", "class Widget { void ok() {} } // CLEAN-FINAL")

        fake = _FakeUrlopen([
            _tool_call({"path": CITED, "mode": "content"}),
            _content(VERDICT_OK)])
        found, missing = verify.parse_batched_verdicts(
            self._run(fake, fetcher), ["d1"])
        self.assertEqual(calls, [CITED])
        self.assertIn("CLEAN-FINAL", fake.tool_content())
        self.assertEqual(found["d1"][0], "ADDRESSED")
        self.assertEqual(missing, [])

    def test_t2_fix_outside_cited_file_via_diff_fetch(self):
        fake = _FakeUrlopen([
            _tool_call({"path": OTHER, "mode": "diff"}),
            _content(VERDICT_OK)])
        found, _ = verify.parse_batched_verdicts(self._run(fake), ["d1"])
        self.assertIn("FIX-HUNK", fake.tool_content())
        self.assertEqual(found["d1"][0], "ADDRESSED")

    def test_t6_payload_carries_verify_effort_not_default(self):
        fake = _FakeUrlopen([_content(VERDICT_OK)])
        env = {"CHOMP_REASONING_EFFORT": "low",
               "CHOMP_VERIFY_REASONING_EFFORT": "high"}
        with mock.patch.dict(os.environ, env, clear=True):
            self._run(fake, effort=client.get_verify_reasoning_effort())
        payload = json.loads(fake.requests[0].data.decode())
        self.assertEqual(payload["reasoning"]["effort"], "high")


class FetchContentToolTest(unittest.TestCase):
    def test_t4_cap_stops_fetches_and_cache_dedupes(self):
        calls = []

        def fetcher(path):
            calls.append(path)
            return ("present", f"content of {path}")

        tool = verify.FetchDiffTool(DIFF, CHANGED, cap=2,
                                    content_fetcher=fetcher,
                                    content_paths=["a.kt", "b.kt"])
        self.assertIn("content of a.kt",
                      tool("fetch_diff", {"path": "a.kt", "mode": "content"}))
        self.assertIn("content of b.kt",
                      tool("fetch_diff", {"path": "b.kt", "mode": "content"}))
        over = tool("fetch_diff", {"path": "c.kt", "mode": "content"})
        self.assertTrue(over.startswith("ERROR"))
        self.assertIn("call limit", over)
        self.assertEqual(calls, ["a.kt", "b.kt"])

        tool = verify.FetchDiffTool(DIFF, CHANGED, cap=12,
                                    content_fetcher=fetcher,
                                    content_paths=["a.kt"])
        first = tool("fetch_diff", {"path": "a.kt", "mode": "content"})
        second = tool("fetch_diff", {"path": "a.kt", "mode": "content"})
        self.assertEqual(first, second)
        self.assertEqual(calls.count("a.kt"), 2)  # once per tool instance
        self.assertEqual(tool.calls, 2)

    def test_content_absent_unknown_and_bad_paths_are_soft(self):
        states = {"gone.kt": ("absent", ""), "shaky.kt": ("unknown", "")}
        tool = verify.FetchDiffTool(
            DIFF, CHANGED, content_fetcher=lambda p: states[p],
            content_paths=["gone.kt", "shaky.kt"])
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

    def _counting_fetcher(self, calls, result=("present", "BODY")):
        def fetcher(path):
            calls.append(path)
            return result
        return fetcher

    def test_outside_cited_and_changed_errors_without_fetching(self):
        calls = []
        tool = verify.FetchDiffTool(DIFF, CHANGED,
                                    content_fetcher=self._counting_fetcher(calls))
        result = tool("fetch_diff", {"path": "src/Secret.kt",
                                     "mode": "content"})
        self.assertTrue(result.startswith("ERROR"))
        self.assertIn("not a cited or changed file", result)
        self.assertEqual(calls, [])

    def test_cited_non_changed_path_allowed_via_content_paths(self):
        calls = []
        tool = verify.FetchDiffTool(
            DIFF, CHANGED,
            content_fetcher=self._counting_fetcher(calls),
            content_paths=["src/Unchanged.kt"])
        result = tool("fetch_diff", {"path": "src/Unchanged.kt",
                                     "mode": "content"})
        self.assertIn("BODY", result)
        self.assertEqual(calls, ["src/Unchanged.kt"])

    def test_bare_filename_suffix_resolves_with_note(self):
        calls = []
        tool = verify.FetchDiffTool(DIFF, CHANGED,
                                    content_fetcher=self._counting_fetcher(calls))
        result = tool("fetch_diff", {"path": "Widget.kt",
                                     "mode": "content"})
        self.assertIn("resolved", result)
        self.assertIn(CITED, result)
        self.assertEqual(calls, [CITED])

    def test_plausible_path_bm25_resolves_with_notice(self):
        calls = []
        tool = verify.FetchDiffTool(
            DIFF, ["src/main/Widget.kt", OTHER],
            content_fetcher=self._counting_fetcher(calls))
        result = tool("fetch_diff", {"path": "src/Widget.kt",
                                     "mode": "content"})
        self.assertIn("closest cited or changed file is", result)
        self.assertIn("BODY", result)
        self.assertEqual(calls, ["src/main/Widget.kt"])

    def test_garbage_path_errors_with_candidates_not_absence(self):
        calls = []
        tool = verify.FetchDiffTool(DIFF, CHANGED,
                                    content_fetcher=self._counting_fetcher(calls))
        result = tool("fetch_diff", {"path": "totally/BogusPath.zzz",
                                     "mode": "content"})
        self.assertTrue(result.startswith("ERROR"))
        self.assertIn("Closest candidates:", result)
        self.assertNotIn("[file absent at head]", result)
        self.assertEqual(calls, [])

    def test_resolved_but_deleted_cited_file_is_absence(self):
        calls = []
        tool = verify.FetchDiffTool(
            DIFF, CHANGED,
            content_fetcher=self._counting_fetcher(calls, ("absent", "")),
            content_paths=["src/Gone.kt"])
        result = tool("fetch_diff", {"path": "src/Gone.kt",
                                     "mode": "content"})
        self.assertEqual(result, "[file absent at head]")
        self.assertEqual(calls, ["src/Gone.kt"])


class DiffCacheNoticeTest(unittest.TestCase):
    def test_fallback_notice_not_cached_and_exact_stays_clean(self):
        fudged = "app/src/Widget.kt"
        tool = verify.FetchDiffTool(DIFF, CHANGED, cap=12)
        fallback = tool("fetch_diff", {"path": fudged})
        self.assertIn("no exact match", fallback)
        self.assertIn("FIX-HUNK", tool("fetch_diff", {"path": OTHER}))
        exact = tool("fetch_diff", {"path": CITED})
        self.assertNotIn("no exact match", exact)
        again = tool("fetch_diff", {"path": fudged})
        self.assertIn("no exact match", again)
        self.assertIn(fudged, again)


class ParserTest(unittest.TestCase):
    def test_t3_missing_entry_reported_in_expected_order(self):
        found, missing = verify.parse_batched_verdicts(
            '{"verdicts": [{"id": "a", "verdict": "ADDRESSED", "reason": "ok"}]}',
            ["a", "b"])
        self.assertEqual(found["a"], ("ADDRESSED", "ok"))
        self.assertEqual(missing, ["b"])

    def test_garbage_duplicates_unknown_and_normalization(self):
        found, missing = verify.parse_batched_verdicts("not json", ["a", "b"])
        self.assertEqual((found, missing), ({}, ["a", "b"]))
        resp = ('```json\n{"verdicts": ['
                '{"id": "a", "verdict": "MAYBE", "reason": "unsure"}, '
                '{"id": "a", "verdict": "ADDRESSED", "reason": "dup"}, '
                '{"id": "zzz", "verdict": "ADDRESSED", "reason": "x"}, '
                '{"id": "b", "verdict": "ADDRESSED", "reason": "yes"}]}\n```')
        found, missing = verify.parse_batched_verdicts(resp, ["a", "b"])
        self.assertEqual(found["a"], ("NOT_ADDRESSED", "unsure"))
        self.assertEqual(found["b"][0], "ADDRESSED")
        self.assertEqual(missing, [])

    def test_non_string_reasons_become_empty(self):
        resp = json.dumps({"verdicts": [
            {"id": "a", "verdict": "ADDRESSED", "reason": 42},
            {"id": "b", "verdict": "ADDRESSED", "reason": {"x": 1}},
            {"id": "c", "verdict": "ADDRESSED", "reason": True},
        ]})
        found, missing = verify.parse_batched_verdicts(resp, ["a", "b", "c"])
        self.assertEqual(found["a"], ("ADDRESSED", ""))
        self.assertEqual(found["b"], ("ADDRESSED", ""))
        self.assertEqual(found["c"], ("ADDRESSED", ""))
        self.assertEqual(missing, [])


class PromptShapeTest(unittest.TestCase):
    def test_t7_rules_first_full_body_and_schema(self):
        body = "x" * 5000 + "TAIL-MARKER"
        prompt = verify.build_batched_verify_prompt(
            [{"id": "d1", "body": body},
             {"id": "conformance:0", "body": "criterion text"}], CHANGED)
        self.assertLess(prompt.index("## Task"), prompt.index("### Finding d1"))
        self.assertLess(prompt.index("## Output"), prompt.index("### Finding d1"))
        self.assertLess(prompt.index(f"- {CITED}"), prompt.index("### Finding d1"))
        self.assertIn(body, prompt)
        self.assertIn("mode=content", prompt)
        self.assertIn("mode=diff", prompt)
        self.assertIn("No diff hunks or file contents are shown initially",
                      prompt)
        self.assertIn("names in prose", prompt)
        self.assertIn("conventional companion of a cited file", prompt)
        self.assertIn("cited or changed files", prompt)
        self.assertNotIn("evidence shows the finding's cited files", prompt)
        self.assertIn('"verdicts"', prompt)
        self.assertIn("### Finding conformance:0", prompt)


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

    def test_t3_one_batched_call_missing_entry_stays_open(self):
        discussions = [{"id": "d1", "body": "finding one", "notes": []},
                       {"id": "d2", "body": "finding two", "notes": []}]
        resp = '{"verdicts": [{"id": "d1", "verdict": "ADDRESSED", "reason": "fixed"}]}'
        llm, replies, resolves = self._run_main(discussions, resp)
        self.assertEqual(llm.call_count, 1)
        self.assertEqual(replies, ["d1"])
        self.assertEqual(resolves, ["d1"])

    def test_fetch_cap_scales_and_cited_paths_passed(self):
        discussions = [
            {"id": f"d{i}",
             "body": "finding Fix Focus Areas - src/Unchanged.kt[1-2]",
             "notes": []} for i in range(10)]
        env = {
            "FORGE_PLATFORM": "gitlab",
            "OPENROUTER_API_KEY": "key",
            "PR_AGENT_GITLAB_TOKEN": "tok",
            "CI_API_V4_URL": "https://gitlab.example/api/v4",
            "CI_PROJECT_ID": "1",
            "FORGE_MODEL": "model",
            "CHOMP_VERIFY_REASONING_EFFORT": "high",
        }
        captured = {}

        def fake_batched(*args, **kwargs):
            captured.update(kwargs)
            return '{"verdicts": []}'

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
                 mock.patch.object(verify, "run_batched_verdict_call",
                                   side_effect=fake_batched):
                verify.main()
        self.assertEqual(captured.get("fetch_cap"), 20)
        self.assertIn("src/Unchanged.kt", captured.get("content_paths") or [])

    def test_t5_zero_open_items_makes_zero_model_calls(self):
        llm, replies, resolves = self._run_main([], "", verify_effort=None)
        self.assertEqual(llm.call_count, 0)
        self.assertEqual((replies, resolves), ([], []))


def _payload(message, usage=None):
    body = {"choices": [{"message": message}]}
    if usage is not None:
        body["usage"] = usage
    return io.BytesIO(json.dumps(body).encode())


def _usage(prompt, completion, cached, total=None):
    usage = {"prompt_tokens": prompt, "completion_tokens": completion,
             "prompt_tokens_details": {"cached_tokens": cached}}
    if total is not None:
        usage["total_tokens"] = total
    return usage


def _entry(prompt, completion, cached, total):
    return {"prompt_tokens": prompt, "completion_tokens": completion,
            "total_tokens": total, "cached_tokens": cached}


class VerificationUsageSinkTest(unittest.TestCase):
    def test_sink_accumulates_over_tool_round_trip(self):
        tool_msg = {"content": None, "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "fetch_diff",
                         "arguments": json.dumps(
                             {"path": CITED, "mode": "content"})}}]}
        fake = _FakeUrlopen([
            _payload(tool_msg, _usage(1000, 100, 600, total=1100)),
            _payload({"content": VERDICT_OK}, _usage(2000, 200, 1500))])
        sink = []
        prompt = verify.build_batched_verify_prompt(
            [{"id": "d1", "body": "finding"}], CHANGED)
        with mock.patch.object(client.urllib.request, "urlopen", fake):
            verify.run_batched_verdict_call(
                "KEY", "model", prompt, DIFF, CHANGED,
                lambda p: ("present", "CLEAN"), "high", usage_sink=sink)
        self.assertEqual(sink, [_entry(1000, 100, 600, 1100),
                                _entry(2000, 200, 1500, 2200)])
        self.assertEqual(
            verify.summarize_verification_usage(sink),
            {"requests": 2, "prompt_tokens": 3000,
             "completion_tokens": 300, "total_tokens": 3300,
             "cached_tokens": 2100, "cache_hit_percent": 70.0})

    def test_missing_malformed_usage_counts_request_with_zeros(self):
        cases = [
            (None, _entry(0, 0, 0, 0)),
            ({"prompt_tokens": 10, "completion_tokens": 5},
             _entry(10, 5, 0, 15)),
            ({"prompt_tokens": None, "completion_tokens": None,
              "total_tokens": None, "prompt_tokens_details": None},
             _entry(0, 0, 0, 0)),
            ({"prompt_tokens": "bad", "completion_tokens": 7,
              "total_tokens": "bad",
              "prompt_tokens_details": {"cached_tokens": "bad"}},
             _entry(0, 7, 0, 7)),
            ({"prompt_tokens": 3, "completion_tokens": 2,
              "prompt_tokens_details": "nope"},
             _entry(3, 2, 0, 5)),
        ]
        for usage, expected in cases:
            sink = []
            fake = _FakeUrlopen([
                _payload({"content": "ok"}, usage)])
            with mock.patch.object(client.urllib.request, "urlopen", fake):
                self.assertEqual(
                    client.call_openrouter("KEY", "model", "p",
                                           usage_sink=sink), "ok")
            self.assertEqual(sink, [expected])

    def test_no_sink_keeps_existing_behavior(self):
        fake = _FakeUrlopen([_payload({"content": "ok"},
                                      _usage(1, 1, 1, total=2))])
        with mock.patch.object(client.urllib.request, "urlopen", fake):
            self.assertEqual(client.call_openrouter("KEY", "model", "p"), "ok")

    def test_format_line_carries_labels_and_all_six_values(self):
        totals = {"requests": 3, "prompt_tokens": 12000,
                  "completion_tokens": 900, "total_tokens": 12900,
                  "cached_tokens": 8000, "cache_hit_percent": 66.7}
        line = verify.format_verification_usage(totals)
        for label in ("requests", "prompt_tokens", "completion_tokens",
                      "total_tokens", "cached_tokens", "cache_hit"):
            self.assertIn(label, line)
        for value in ("3", "12000", "900", "12900", "8000", "66.7%"):
            self.assertIn(value, line)

    def test_summarize_zero_prompt_percent_is_zero(self):
        totals = verify.summarize_verification_usage([_entry(0, 5, 0, 5)])
        self.assertEqual(totals["cache_hit_percent"], 0.0)


class VerificationUsageMainTest(unittest.TestCase):
    def _run_main(self, discussions, entries, response=None, error=None,
                  summary_is_dir=False):
        env = {
            "FORGE_PLATFORM": "gitlab",
            "OPENROUTER_API_KEY": "key",
            "PR_AGENT_GITLAB_TOKEN": "tok",
            "CI_API_V4_URL": "https://gitlab.example/api/v4",
            "CI_PROJECT_ID": "1",
            "FORGE_MODEL": "model",
            "CHOMP_VERIFY_REASONING_EFFORT": "high",
        }
        replies, resolves = [], []

        def fake_llm(*args, **kwargs):
            sink = kwargs.get("usage_sink")
            self.assertIsNotNone(sink)
            sink.extend(entries)
            if error is not None:
                raise error
            return response

        with tempfile.TemporaryDirectory() as td:
            diff_path = os.path.join(td, "mr.diff")
            with open(diff_path, "w") as f:
                f.write(DIFF)
            summary_path = os.path.join(td, "summary.md")
            if summary_is_dir:
                os.mkdir(summary_path)
            else:
                with open(summary_path, "w") as f:
                    f.write("")
            env["GITHUB_STEP_SUMMARY"] = summary_path
            argv = ["verify.py", "--iid", "7", "--sha", SHA,
                    "--diff", diff_path]
            stderr = io.StringIO()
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
                                   side_effect=fake_llm) as llm, \
                 contextlib.redirect_stderr(stderr):
                verify.main()
            summary = ""
            if not summary_is_dir:
                with open(summary_path) as f:
                    summary = f.read()
        return llm, replies, resolves, stderr.getvalue(), summary

    def test_main_logs_usage_line_and_summary_section(self):
        discussions = [{"id": "d1", "body": "finding", "notes": []}]
        entries = [_entry(1000, 100, 600, 1100), _entry(2000, 200, 1500, 2200)]
        resp = ('{"verdicts": [{"id": "d1", "verdict": "ADDRESSED",'
                ' "reason": "fixed"}]}')
        llm, replies, resolves, stderr, summary = self._run_main(
            discussions, entries, response=resp)
        self.assertEqual(llm.call_count, 1)
        self.assertEqual((replies, resolves), (["d1"], ["d1"]))
        self.assertIn(
            "Verification usage (CHOMP-116): requests=2 prompt_tokens=3000 "
            "completion_tokens=300 total_tokens=3300 cached_tokens=2100 "
            "cache_hit=70.0%", stderr)
        self.assertIn("### Verification usage (CHOMP-116)", summary)
        for text in ("- Requests: 2", "- Prompt tokens: 3000",
                     "- Completion tokens: 300", "- Total tokens: 3300",
                     "- Cached tokens (cache hits): 2100 (70.0%"):
            self.assertIn(text, summary)

    def test_main_logs_partial_usage_when_call_raises(self):
        discussions = [{"id": "d1", "body": "finding", "notes": []}]
        llm, replies, resolves, stderr, summary = self._run_main(
            discussions, [_entry(500, 50, 500, 550)],
            error=RuntimeError("boom"))
        self.assertEqual((replies, resolves), ([], []))
        self.assertIn("requests=1 prompt_tokens=500", stderr)
        self.assertIn("- Requests: 1", summary)
        self.assertIn("- Prompt tokens: 500", summary)

    def test_main_summary_write_failure_warns_and_continues(self):
        discussions = [{"id": "d1", "body": "finding", "notes": []}]
        resp = ('{"verdicts": [{"id": "d1", "verdict": "ADDRESSED",'
                ' "reason": "fixed"}]}')
        _, replies, resolves, stderr, _ = self._run_main(
            discussions, [_entry(10, 5, 0, 15)], response=resp,
            summary_is_dir=True)
        self.assertEqual((replies, resolves), (["d1"], ["d1"]))
        self.assertIn("WARNING: could not append verification usage",
                      stderr)
        self.assertIn("requests=1", stderr)

    def test_zero_items_writes_no_usage_section(self):
        llm, replies, resolves, stderr, summary = self._run_main([], [])
        self.assertEqual(llm.call_count, 0)
        self.assertEqual((replies, resolves), ([], []))
        self.assertNotIn("Verification usage", stderr)
        self.assertNotIn("Verification usage", summary)


if __name__ == "__main__":
    unittest.main()
