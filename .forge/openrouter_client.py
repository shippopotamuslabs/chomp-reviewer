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
    """Get the model ID, stripping the openrouter/ provider prefix if present."""
    model = os.environ.get("FORGE_MODEL") or "openrouter/deepseek/deepseek-v4.1-flash-1214"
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
# unified reasoning.effort parameter, at its maximum level. The
# default model (deepseek-v4.1-flash-1214) lists "max" among its
# supported efforts in OpenRouter's model metadata; without the
# parameter the provider default ("high" for that model) applies.
# Mirrors REASONING_EFFORT in agent/src/transport.rs.
REASONING_EFFORT = "max"

# Default output cap for every request (CHOMP-98): the default
# model's real output maximum (DeepSeek V4.1 Flash 1214: 384,000
# tokens), probe-verified as accepted by OpenRouter. At the old
# 16,000 a max-reasoning call could spend the whole budget on
# reasoning and return empty content. Mirrors MAX_TOKENS in
# agent/src/transport.rs.
MAX_TOKENS = 384000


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


def call_openrouter(api_key, model, prompt, max_tokens=MAX_TOKENS):
    """Call OpenRouter chat completions API. Returns the response content.

    Raises RuntimeError on failure. HTTP 429 responses are retried with
    exponential backoff (honoring Retry-After) up to
    RATE_LIMIT_MAX_ATTEMPTS total attempts before raising.
    """
    url = "https://openrouter.ai/api/v1/chat/completions"
    data = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": 0.1,
        "reasoning": {"effort": REASONING_EFFORT},
    }
    for attempt in range(RATE_LIMIT_MAX_ATTEMPTS):
        req = urllib.request.Request(
            url,
            data=json.dumps(data).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
                "HTTP-Referer": "https://gitlab.com/browntown.development-group/stratum",
                "X-Title": "Chomp Code Reviewer",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                result = json.load(resp)
                return result["choices"][0]["message"]["content"]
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
