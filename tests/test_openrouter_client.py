#!/usr/bin/env python3
"""Regression tests for .forge/openrouter_client.py failure handling.

Bug (CHOMP-95): call_openrouter caught every failure and called
sys.exit(1). verify.py wraps the call in ``except Exception`` expecting
to skip one discussion and continue with the rest, but SystemExit is not
an Exception, so a single transient OpenRouter failure (a 429 on the
free model tier mid-run) killed the whole verify process — every thread
after it in the loop silently got no verdict on that push.

Fix: raise RuntimeError instead of exiting, and retry HTTP 429 with
exponential backoff (honoring Retry-After) before raising.

Run: python3 -m unittest discover -s tests -v
"""
import email.message
import importlib.util
import io
import json
import os
import unittest
import urllib.error
from unittest import mock


def _load_client():
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(here, "..", ".forge", "openrouter_client.py")
    spec = importlib.util.spec_from_file_location("openrouter_client", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


client = _load_client()


def _http_error(code, body=b"rate limited", retry_after=None):
    headers = email.message.Message()
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
    return urllib.error.HTTPError(
        "https://openrouter.ai/api/v1/chat/completions", code, "error",
        headers, io.BytesIO(body))


def _success(content="ok"):
    payload = {"choices": [{"message": {"content": content}}]}
    return io.BytesIO(json.dumps(payload).encode())


class _FakeUrlopen:
    """urlopen stand-in replaying a scripted list of outcomes.

    Each outcome is either a response (returned) or an exception instance
    or zero-arg factory (raised). Counts calls.
    """

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    def __call__(self, req, timeout=None):
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if callable(outcome):
            outcome = outcome()
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class CallOpenrouterTest(unittest.TestCase):
    def _run_with(self, fake, sleeps):
        with mock.patch.object(client.urllib.request, "urlopen", fake), \
                mock.patch.object(client.time, "sleep", sleeps.append):
            return client.call_openrouter("KEY", "model", "prompt")

    def test_success_first_try(self):
        sleeps = []
        fake = _FakeUrlopen([_success("hello")])
        result = self._run_with(fake, sleeps)
        self.assertEqual(result, "hello")
        self.assertEqual(fake.calls, 1)
        self.assertEqual(sleeps, [])

    def test_429_retries_with_exponential_backoff_then_succeeds(self):
        sleeps = []
        fake = _FakeUrlopen([
            lambda: _http_error(429),
            lambda: _http_error(429),
            _success("after retry"),
        ])
        result = self._run_with(fake, sleeps)
        self.assertEqual(result, "after retry")
        self.assertEqual(fake.calls, 3)
        self.assertEqual(sleeps, [2.0, 4.0])

    def test_429_honors_retry_after_header(self):
        sleeps = []
        fake = _FakeUrlopen([
            lambda: _http_error(429, retry_after=10),
            _success(),
        ])
        result = self._run_with(fake, sleeps)
        self.assertEqual(result, "ok")
        self.assertEqual(fake.calls, 2)
        self.assertEqual(sleeps, [10.0])

    def test_persistent_429_raises_runtime_error_after_max_attempts(self):
        # RuntimeError, not SystemExit: verify.py's per-discussion
        # ``except Exception`` must be able to catch this and move on.
        sleeps = []
        fake = _FakeUrlopen(
            [lambda: _http_error(429)] * client.RATE_LIMIT_MAX_ATTEMPTS)
        with self.assertRaises(RuntimeError) as caught:
            self._run_with(fake, sleeps)
        self.assertIn("429", str(caught.exception))
        self.assertEqual(fake.calls, client.RATE_LIMIT_MAX_ATTEMPTS)
        self.assertEqual(len(sleeps), client.RATE_LIMIT_MAX_ATTEMPTS - 1)

    def test_non_429_http_error_raises_immediately(self):
        sleeps = []
        fake = _FakeUrlopen([lambda: _http_error(500, b"boom")])
        with self.assertRaises(RuntimeError) as caught:
            self._run_with(fake, sleeps)
        self.assertIn("500", str(caught.exception))
        self.assertEqual(fake.calls, 1)
        self.assertEqual(sleeps, [])

    def test_network_error_raises_runtime_error_not_system_exit(self):
        fake = _FakeUrlopen(
            [urllib.error.URLError("connection refused")])
        with self.assertRaises(RuntimeError):
            self._run_with(fake, [])
        self.assertEqual(fake.calls, 1)

    def test_request_payload_requests_max_reasoning(self):
        # CHOMP-97: every call must carry OpenRouter's unified
        # reasoning parameter at maximum effort; without it the
        # provider default (high for the DeepSeek default) applies.
        captured = []

        class _CapturingUrlopen(_FakeUrlopen):
            def __call__(self, req, timeout=None):
                captured.append(req)
                return super().__call__(req, timeout=timeout)

        fake = _CapturingUrlopen([_success("ok")])
        result = self._run_with(fake, [])
        self.assertEqual(result, "ok")
        self.assertEqual(len(captured), 1)
        payload = json.loads(captured[0].data.decode())
        self.assertEqual(payload["reasoning"], {"effort": "max"})
        self.assertEqual(client.REASONING_EFFORT, "max")

    def test_request_payload_uses_model_output_maximum(self):
        # CHOMP-104 (superseding the CHOMP-98 DeepSeek figure): the
        # default output cap is the default model's real output
        # maximum (Muse Ember 1.1: 524,288), not the old 16,000,
        # which a max-reasoning call could spend entirely on
        # reasoning and return empty content.
        captured = []

        class _CapturingUrlopen(_FakeUrlopen):
            def __call__(self, req, timeout=None):
                captured.append(req)
                return super().__call__(req, timeout=timeout)

        fake = _CapturingUrlopen([_success("ok")])
        result = self._run_with(fake, [])
        self.assertEqual(result, "ok")
        self.assertEqual(len(captured), 1)
        payload = json.loads(captured[0].data.decode())
        self.assertEqual(payload["max_tokens"], 524288)
        self.assertEqual(client.MAX_TOKENS, 524288)


class _CapturingUrlopen(_FakeUrlopen):
    """_FakeUrlopen that records every request it is handed."""

    def __init__(self, outcomes):
        super().__init__(outcomes)
        self.captured = []

    def __call__(self, req, timeout=None):
        self.captured.append(req)
        return super().__call__(req, timeout=timeout)


class ProviderQuantizationsTest(unittest.TestCase):
    """CHOMP-103, made model-conditional in CHOMP-105: the fp8/bf16
    provider routing filter is sent ONLY for DeepSeek slugs.

    The pin is a DeepSeek-routing fix (fp4 endpoints down-quantize
    DeepSeek's native FP8 trunk). The Ember default's endpoints
    report quantization "unknown", so a filter on an Ember payload
    would leave zero eligible endpoints and fail every request.
    """

    def test_provider_filter_resolution(self):
        self.assertEqual(
            client.provider_filter("deepseek/deepseek-v4.1-flash-1214"),
            {"quantizations": ["fp8", "bf16"]})
        self.assertEqual(
            client.provider_filter("DeepSeek/DeepSeek-V3"),
            {"quantizations": ["fp8", "bf16"]})
        self.assertIsNone(client.provider_filter("meta/muse-ember-1.1:free"))
        self.assertIsNone(client.provider_filter(""))
        self.assertEqual(client.PROVIDER_QUANTIZATIONS, ["fp8", "bf16"])

    def test_call_openrouter_payload_has_no_provider_filter(self):
        fake = _CapturingUrlopen([_success("ok")])
        with mock.patch.object(client.urllib.request, "urlopen", fake):
            result = client.call_openrouter(
                "KEY", "meta/muse-ember-1.1:free", "prompt")
        self.assertEqual(result, "ok")
        self.assertEqual(len(fake.captured), 1)
        payload = json.loads(fake.captured[0].data.decode())
        self.assertNotIn("provider", payload)

    def test_call_openrouter_deepseek_payload_carries_provider_filter(self):
        fake = _CapturingUrlopen([_success("ok")])
        with mock.patch.object(client.urllib.request, "urlopen", fake):
            result = client.call_openrouter(
                "KEY", "deepseek/deepseek-v4.1-flash-1214", "prompt")
        self.assertEqual(result, "ok")
        payload = json.loads(fake.captured[0].data.decode())
        self.assertEqual(
            payload["provider"], {"quantizations": ["fp8", "bf16"]})

    def test_call_openrouter_with_tools_deepseek_payload_carries_filter(self):
        fake = _CapturingUrlopen([_success("done")])
        with mock.patch.object(client.urllib.request, "urlopen", fake):
            result = client.call_openrouter_with_tools(
                "KEY", "deepseek/deepseek-v4.1-flash-1214", "prompt",
                tools=[{"type": "function",
                        "function": {"name": "fetch_diff"}}],
                tool_handler=lambda name, args: "unused")
        self.assertEqual(result, "done")
        payload = json.loads(fake.captured[0].data.decode())
        self.assertEqual(
            payload["provider"], {"quantizations": ["fp8", "bf16"]})

    def test_call_openrouter_with_tools_payload_has_no_provider_filter(self):
        # Both the tool-round payload and the final tool-less payload
        # are built by the same payload() builder; the no-tool-calls
        # first response exercises one round, and the captured request
        # must already carry no filter.
        fake = _CapturingUrlopen([_success("done")])
        with mock.patch.object(client.urllib.request, "urlopen", fake):
            result = client.call_openrouter_with_tools(
                "KEY", "model", "prompt",
                tools=[{"type": "function",
                        "function": {"name": "fetch_diff"}}],
                tool_handler=lambda name, args: "unused")
        self.assertEqual(result, "done")
        self.assertEqual(len(fake.captured), 1)
        payload = json.loads(fake.captured[0].data.decode())
        self.assertNotIn("provider", payload)


class ReasoningEffortOverrideTest(unittest.TestCase):
    """CHOMP-105: the reasoning effort is runtime-configurable via
    the CHOMP_REASONING_EFFORT environment variable (resolved by the
    reusable workflow from the caller's input / Actions variable);
    unset or blank falls back to the REASONING_EFFORT default."""

    def _payload(self, fake):
        self.assertEqual(len(fake.captured), 1)
        return json.loads(fake.captured[0].data.decode())

    def test_get_reasoning_effort_defaults_and_overrides(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(client.get_reasoning_effort(), "max")
        with mock.patch.dict(
                os.environ, {"CHOMP_REASONING_EFFORT": "high"}, clear=True):
            self.assertEqual(client.get_reasoning_effort(), "high")
        with mock.patch.dict(
                os.environ, {"CHOMP_REASONING_EFFORT": "  "}, clear=True):
            self.assertEqual(client.get_reasoning_effort(), "max")
        self.assertEqual(client.REASONING_EFFORT_ENV, "CHOMP_REASONING_EFFORT")
        self.assertEqual(client.REASONING_EFFORT, "max")

    def test_call_openrouter_payload_uses_env_override(self):
        fake = _CapturingUrlopen([_success("ok")])
        with mock.patch.dict(
                os.environ, {"CHOMP_REASONING_EFFORT": "high"}, clear=True), \
                mock.patch.object(client.urllib.request, "urlopen", fake):
            result = client.call_openrouter("KEY", "model", "prompt")
        self.assertEqual(result, "ok")
        self.assertEqual(self._payload(fake)["reasoning"], {"effort": "high"})

    def test_call_openrouter_with_tools_payload_uses_env_override(self):
        fake = _CapturingUrlopen([_success("done")])
        with mock.patch.dict(
                os.environ, {"CHOMP_REASONING_EFFORT": "low"}, clear=True), \
                mock.patch.object(client.urllib.request, "urlopen", fake):
            result = client.call_openrouter_with_tools(
                "KEY", "model", "prompt",
                tools=[{"type": "function",
                        "function": {"name": "fetch_diff"}}],
                tool_handler=lambda name, args: "unused")
        self.assertEqual(result, "done")
        self.assertEqual(self._payload(fake)["reasoning"], {"effort": "low"})


class GetModelTest(unittest.TestCase):
    """CHOMP-107: there is no default model. FORGE_MODEL unset or
    blank exits before any OpenRouter call; a configured value is
    returned with the openrouter/ prefix stripped."""

    def test_unset_model_exits(self):
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(client.sys, "stderr", io.StringIO()) as err:
            with self.assertRaises(SystemExit) as caught:
                client.get_model()
        self.assertEqual(caught.exception.code, 1)
        self.assertIn("no model configured", err.getvalue())

    def test_blank_model_exits(self):
        with mock.patch.dict(
                os.environ, {"FORGE_MODEL": "  "}, clear=True):
            with self.assertRaises(SystemExit):
                client.get_model()

    def test_configured_model_returned_prefix_stripped(self):
        with mock.patch.dict(os.environ, {
                "FORGE_MODEL": "openrouter/meta/muse-ember-1.1"}, clear=True):
            self.assertEqual(client.get_model(), "meta/muse-ember-1.1")
        with mock.patch.dict(os.environ, {
                "FORGE_MODEL": "meta/muse-ember-1.1"}, clear=True):
            self.assertEqual(client.get_model(), "meta/muse-ember-1.1")


class AttributionHeadersTest(unittest.TestCase):
    """CHOMP-107: OpenRouter labels activity by the HTTP-Referer
    domain. The header pointed at the retired GitLab Stratum project,
    so every Chomp call (running on GitHub Actions) showed up in the
    OpenRouter activity feed as "Gitlab". The referer must name this
    repo on GitHub."""

    def test_request_carries_github_referer_and_title(self):
        fake = _CapturingUrlopen([_success("ok")])
        with mock.patch.object(client.urllib.request, "urlopen", fake):
            result = client.call_openrouter("KEY", "model", "prompt")
        self.assertEqual(result, "ok")
        self.assertEqual(len(fake.captured), 1)
        req = fake.captured[0]
        self.assertEqual(
            req.get_header("Http-referer"),
            "https://github.com/shippopotamuslabs/chomp-reviewer")
        self.assertEqual(req.get_header("X-title"), "Chomp Code Reviewer")


if __name__ == "__main__":
    unittest.main()