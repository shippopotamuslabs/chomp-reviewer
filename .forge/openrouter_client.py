#!/usr/bin/env python3
"""
Shared OpenRouter API client for Forge CI jobs.

thermos.py, master.py, and verify.py use this to call the OpenRouter
chat completions API. Failures raise RuntimeError (429s after retries);
callers decide whether that is fatal (producers) or per-item (verify).
"""
import json
import os
import sys
import time
import urllib.request
import urllib.error


def get_model():
    """Get the configured model ID, stripping the openrouter/ prefix.

    There is no default model (CHOMP-107): FORGE_MODEL must be set
    (the reusable workflow resolves it from the caller's model input
    or the CHOMP_MODEL Actions variable). Unset or blank exits with a
    clear error before any OpenRouter call is made — Chomp never
    substitutes a model the operator did not configure. (The previous
    fallback to a hard-coded slug is what let an unconfigured caller
    silently burn credit on the wrong model.)
    """
    model = (os.environ.get("FORGE_MODEL") or "").strip()
    if not model:
        print("ERROR: no model configured: FORGE_MODEL is unset or "
              "blank. Set the caller's model input or the CHOMP_MODEL "
              "Actions variable. Chomp has no default model and will "
              "not substitute one.", file=sys.stderr)
        sys.exit(1)
    if model.startswith("openrouter/"):
        model = model[len("openrouter/"):]
    return model


# 429s are routine on the free model tier (sequential verify calls hit
# the per-minute cap mid-run). Retry with exponential backoff instead of
# failing the call — and never sys.exit: callers that loop per item
# (verify.py) catch Exception to skip one item and continue, which a
# process exit bypasses, silently dropping every remaining thread
# (CHOMP-95).
RATE_LIMIT_MAX_ATTEMPTS = 5
RATE_LIMIT_BASE_DELAY_SECONDS = 2.0
RATE_LIMIT_MAX_DELAY_SECONDS = 60.0

# Reasoning effort sent on every request (CHOMP-97): OpenRouter's
# unified reasoning.effort parameter, at its maximum level. Muse
# Ember 1.1 (the model the org variable currently names) lists
# reasoning and reasoning_effort among its supported parameters in
# OpenRouter's model metadata. Mirrors REASONING_EFFORT in
# agent/src/transport.rs.
REASONING_EFFORT = "max"

# Runtime override for the reasoning effort (CHOMP-105): the
# reusable workflow resolves the caller's reasoning_effort input,
# else the CHOMP_REASONING_EFFORT GitHub Actions variable, and
# passes the result in this environment variable, so the effort is
# changeable in GitHub settings with no code change. Unset or
# blank falls back to REASONING_EFFORT. Mirrors
# REASONING_EFFORT_ENV in agent/src/transport.rs.
REASONING_EFFORT_ENV = "CHOMP_REASONING_EFFORT"


def get_reasoning_effort():
    """Effective reasoning effort: env override, else REASONING_EFFORT."""
    effort = (os.environ.get(REASONING_EFFORT_ENV) or "").strip()
    return effort or REASONING_EFFORT


# Verification effort (CHOMP-116): fails closed when unset; unlike
# the producer effort above, there is no hard-coded fallback.
VERIFY_REASONING_EFFORT_ENV = "CHOMP_VERIFY_REASONING_EFFORT"


def get_verify_reasoning_effort():
    """Configured verification effort, or exit(1) when unset/blank."""
    effort = (os.environ.get(VERIFY_REASONING_EFFORT_ENV) or "").strip()
    if not effort:
        print("ERROR: no verification reasoning effort configured: "
              "CHOMP_VERIFY_REASONING_EFFORT is unset or blank. Set the "
              "verify_reasoning_effort input or the "
              "CHOMP_VERIFY_REASONING_EFFORT Actions variable. "
              "Verification has no default effort and will not "
              "substitute one (CHOMP-116).", file=sys.stderr)
        sys.exit(1)
    return effort

# Default output cap for every request (CHOMP-104, superseding the
# CHOMP-98 DeepSeek figure): Muse Ember 1.1's real output
# maximum (524,288 tokens on its Google endpoint; the Meta endpoint
# lists a higher cap, so 524,288 is the value both endpoints
# accept). At the old 16,000 a max-reasoning call could spend the
# whole budget on reasoning and return empty content. The cap is
# Ember's, so a model swap to a model with a different output
# maximum needs a code check here. Mirrors MAX_TOKENS in
# agent/src/transport.rs.
MAX_TOKENS = 524288

# Provider routing filter (CHOMP-103, made model-conditional in
# CHOMP-105): DeepSeek models are pinned to fp8/bf16 endpoints -
# fp4 endpoints down-quantize DeepSeek's native FP8 dense trunk
# and degrade reviews. The filter applies ONLY to DeepSeek slugs:
# Ember's endpoints report quantization "unknown", so an
# unconditional filter would leave zero eligible endpoints and
# fail every request. Making it model-conditional means a runtime
# model flip (CHOMP-105 variables) back to a DeepSeek slug
# restores the fp4 protection automatically.
PROVIDER_QUANTIZATIONS = ["fp8", "bf16"]


def provider_filter(model):
    """OpenRouter `provider` routing object for `model`, or None.

    Present only for DeepSeek slugs (see the note above); every
    other model routes unfiltered.
    """
    if model and "deepseek" in model.lower():
        return {"quantizations": list(PROVIDER_QUANTIZATIONS)}
    return None


def _retry_after_seconds(error):
    """Retry-After header as seconds, or None when absent/unparseable."""
    try:
        value = error.headers.get("Retry-After") if error.headers else None
    except Exception:
        return None
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _rate_limit_delay(attempt, error):
    """Backoff for retry `attempt` (0-based), honoring Retry-After."""
    delay = min(RATE_LIMIT_BASE_DELAY_SECONDS * (2 ** attempt),
                RATE_LIMIT_MAX_DELAY_SECONDS)
    retry_after = _retry_after_seconds(error)
    if retry_after is not None:
        delay = max(delay, min(retry_after, RATE_LIMIT_MAX_DELAY_SECONDS))
    return delay


def usage_token_count(value):
    """Int token count, or 0 for missing/null/non-numeric values."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return int(value)


def _resolve_reasoning_effort(reasoning_effort):
    """Resolve the reasoning-effort override: verbatim, else producer default."""
    if reasoning_effort is not None:
        return reasoning_effort
    return get_reasoning_effort()


def _record_usage(usage_sink, response):
    """Append one usage entry for a successful response (CHOMP-116).

    Extraction never raises: a missing or malformed usage block still
    appends the request with zeros, so verification cost stays counted.
    """
    if usage_sink is None:
        return
    entry = {"prompt_tokens": 0, "completion_tokens": 0,
             "total_tokens": 0, "cached_tokens": 0}
    try:
        usage = response.get("usage") if isinstance(response, dict) else None
        if isinstance(usage, dict):
            entry["prompt_tokens"] = usage_token_count(
                usage.get("prompt_tokens"))
            entry["completion_tokens"] = usage_token_count(
                usage.get("completion_tokens"))
            total = usage.get("total_tokens")
            entry["total_tokens"] = (
                usage_token_count(total)
                if isinstance(total, (int, float))
                and not isinstance(total, bool)
                else entry["prompt_tokens"] + entry["completion_tokens"])
            details = usage.get("prompt_tokens_details")
            if isinstance(details, dict):
                entry["cached_tokens"] = usage_token_count(
                    details.get("cached_tokens"))
    except Exception:
        pass
    try:
        usage_sink.append(entry)
    except Exception:
        pass


def _post_chat_completion(api_key, data, usage_sink=None):
    """POST one chat-completions payload; return the parsed response.

    Raises RuntimeError on failure. HTTP 429 responses are retried with
    exponential backoff (honoring Retry-After) up to
    RATE_LIMIT_MAX_ATTEMPTS total attempts before raising. On each
    successful response, one usage entry goes to usage_sink when given
    (CHOMP-116); 429 retries record nothing.
    """
    url = "https://openrouter.ai/api/v1/chat/completions"
    for attempt in range(RATE_LIMIT_MAX_ATTEMPTS):
        req = urllib.request.Request(
            url,
            data=json.dumps(data).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
                "HTTP-Referer": "https://github.com/shippopotamuslabs/chomp-reviewer",
                "X-Title": "Chomp Code Reviewer",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                result = json.load(resp)
            _record_usage(usage_sink, result)
            return result
        except urllib.error.HTTPError as e:
            try:
                body = e.read().decode()[:2000]
            except Exception:
                body = ""
            if e.code == 429 and attempt + 1 < RATE_LIMIT_MAX_ATTEMPTS:
                delay = _rate_limit_delay(attempt, e)
                print(f"WARNING: OpenRouter rate limited (HTTP 429), "
                      f"retrying in {delay:g}s "
                      f"(attempt {attempt + 2}/{RATE_LIMIT_MAX_ATTEMPTS}): "
                      f"{body}", file=sys.stderr)
                time.sleep(delay)
                continue
            raise RuntimeError(
                f"OpenRouter API call failed: HTTP {e.code}: {body}") from e
        except Exception as e:
            raise RuntimeError(f"OpenRouter API call failed: {e}") from e


def call_openrouter(api_key, model, prompt, max_tokens=MAX_TOKENS,
                    reasoning_effort=None, usage_sink=None):
    """Call OpenRouter chat completions API. Returns the response content.

    reasoning_effort=None keeps the producer/synthesis behavior
    (get_reasoning_effort()); a provided value is sent verbatim.
    Raises RuntimeError on failure (429s retried inside
    _post_chat_completion).
    """
    data = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": 0.1,
        "reasoning": {"effort": _resolve_reasoning_effort(reasoning_effort)},
    }
    provider = provider_filter(model)
    if provider is not None:
        data["provider"] = provider
    result = _post_chat_completion(api_key, data, usage_sink=usage_sink)
    return result["choices"][0]["message"]["content"]


def _run_tool_call(tool_handler, call):
    """Execute one model tool call; always returns a result string.

    Soft errors by convention: unparseable arguments and handler
    exceptions become error text the model can retry from, never an
    exception that kills the caller's run.
    """
    function = call.get("function") or {}
    name = function.get("name") or ""
    raw_args = function.get("arguments")
    if raw_args is None:
        raw_args = "{}"
    try:
        arguments = (json.loads(raw_args) if isinstance(raw_args, str)
                     else raw_args)
    except ValueError:
        return ("ERROR: tool arguments were not valid JSON: "
                + str(raw_args)[:200])
    if not isinstance(arguments, dict):
        return "ERROR: tool arguments must be a JSON object."
    try:
        result = tool_handler(name, arguments)
    except Exception as e:
        return f"ERROR: tool {name} failed: {e}"
    return result if isinstance(result, str) else json.dumps(result)


def call_openrouter_with_tools(api_key, model, prompt, tools, tool_handler,
                               max_tokens=MAX_TOKENS, max_tool_rounds=8,
                               reasoning_effort=None, usage_sink=None):
    """Call OpenRouter with function tools; run the tool-call round trip.

    tools is the OpenAI-style tool schema list; tool_handler(name,
    arguments) -> str executes one call. The model may call tools for up
    to max_tool_rounds rounds; after that, one final tool-less request
    forces a text answer, so the caller always gets content back.
    reasoning_effort=None keeps get_reasoning_effort(); a provided
    value is sent verbatim (verification passes its fail-closed
    effort explicitly, CHOMP-116).
    Returns the final message content. Raises RuntimeError on transport
    failure, like call_openrouter.
    """
    messages = [{"role": "user", "content": prompt}]
    effort = _resolve_reasoning_effort(reasoning_effort)

    def payload(with_tools):
        data = {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": 0.1,
            "reasoning": {"effort": effort},
        }
        provider = provider_filter(model)
        if provider is not None:
            data["provider"] = provider
        if with_tools:
            data["tools"] = tools
        return data

    for _ in range(max_tool_rounds + 1):
        result = _post_chat_completion(api_key, payload(True),
                                       usage_sink=usage_sink)
        message = result["choices"][0]["message"]
        tool_calls = message.get("tool_calls") or []
        if not tool_calls:
            return message.get("content") or ""
        messages.append({
            "role": "assistant",
            "content": message.get("content"),
            "tool_calls": tool_calls,
        })
        for call in tool_calls:
            messages.append({
                "role": "tool",
                "tool_call_id": call.get("id", ""),
                "content": _run_tool_call(tool_handler, call),
            })
    messages.append({
        "role": "user",
        "content": "Tool budget exhausted. Answer now, with text only.",
    })
    result = _post_chat_completion(api_key, payload(False),
                                   usage_sink=usage_sink)
    return result["choices"][0]["message"].get("content") or ""
