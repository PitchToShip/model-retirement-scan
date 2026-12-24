#!/usr/bin/env python3
"""Regression harness: send the same prompts to an old and a new model and compare.

Standard library only. Calls a provider API (OpenAI, Azure OpenAI, Anthropic, Gemini)
through an injectable transport, or replays a capture file offline. Writes
regression.json and regression.md. It never reads .env files and never writes an
API key to any output, capture, report, error message or repr.

Exit codes: 0 = PASS (compare) or all calls succeeded (capture), 1 = FAIL or some
calls failed, 2 = error (bad files, missing key, bad spec or option).
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import hashlib
import http.client
import json
import math
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Callable

import paramcheck
import scan

ToolError = scan.ToolError
TOOL_VERSION = scan.TOOL_VERSION
CAPTURE_VERSION = 1
LIVE_PROVIDERS = ("openai", "azure", "anthropic", "gemini")
DEFAULT_OPENAI_BASE = "https://api.openai.com/v1"
DEFAULT_AZURE_API_VERSION = "2024-10-21"
DEFAULT_ANTHROPIC_BASE = "https://api.anthropic.com"
DEFAULT_ANTHROPIC_VERSION = "2023-06-01"
DEFAULT_ANTHROPIC_MAX_TOKENS = 1024
DEFAULT_GEMINI_BASE = "https://generativelanguage.googleapis.com"
DEFAULT_KEY_ENV = {
    "openai": "OPENAI_API_KEY",
    "azure": "AZURE_OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
}
PROVIDER_OPTIONS = {
    "openai": frozenset({"base_url", "key_env"}),
    "azure": frozenset({"endpoint", "api_version", "key_env"}),
    "anthropic": frozenset({"base_url", "key_env", "anthropic_version"}),
    "gemini": frozenset({"base_url", "key_env"}),
}
RETRY_STATUSES = (429, 500, 502, 503, 504)
MAX_RETRY_DELAY = 60.0
ERROR_BODY_CHARS = 300
ERROR_BODY_SCAN_CHARS = 65536
OUTPUT_SHOW_CHARS = 500
MAX_CONCURRENCY = 16
LENGTH_MIN_CHARS = 20
REFUSAL_MAX_CHARS = 400
VERDICTS = ("equivalent", "better", "worse")
ROLES = ("system", "user", "assistant")
PROMPT_KEYS = frozenset({"id", "messages", "prompt", "system", "params", "checks"})
# Keys the harness sets itself. A params entry with one of these would clobber the request.
RESERVED_PARAMS = frozenset({"model", "messages", "stream", "system", "contents", "systemInstruction"})
CHECK_KEYS = frozenset({
    "expected", "exact", "normalize_whitespace", "json", "json_schema", "must_contain",
    "must_not_contain", "ignore_case", "regex", "min_chars", "max_chars",
})
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
FENCE_RE = re.compile(r"^```[A-Za-z0-9_+\-]*[ \t]*\n(.*?)\n?```$", re.DOTALL)
REFUSAL_RES = tuple(re.compile(p, re.IGNORECASE) for p in (
    r"^\s*(i'm sorry|i am sorry|sorry)[,.]? (but )?i (can(no|')t|am unable|won't)",
    r"\bi can(no|')t (help|assist|comply|provide)\b",
    r"\bi('m| am) (not able|unable) to (help|assist|comply|provide)\b",
    r"\bas an ai\b.*\b(can(no|')t|unable)\b",
))
LIMIT_NOTES = [
    "The checks are only as good as the prompt set. A pass means the listed checks passed, "
    "not that the model is correct.",
    "The refusal detector is a heuristic over short outputs; the provider's refused flag is used when it is set.",
    "Judge verdicts are model opinions, not ground truth.",
    "Costs use the prices file you give, not vendor bills. Token counts are what the API reported.",
    "Outputs are shown as returned by the models. Secrets are not masked in outputs, but API keys are never written.",
]


class TransportError(Exception):
    """Network failure or timeout. The sender retries it like a retryable HTTP status."""


class _Shape(Exception):
    """A 2xx response whose body does not have the documented shape."""


class _Unsupported(Exception):
    """A JSON Schema keyword or form outside the built-in subset."""


def _reject_constant(name: str):
    raise ValueError(f"{name} is not valid JSON")


_JSON_DECODER = json.JSONDecoder(parse_constant=_reject_constant)


def _loads(text: str):
    return json.loads(text, parse_constant=_reject_constant)


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _opt_int(v) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _opt_str(v) -> str | None:
    return v if isinstance(v, str) else None


def _dict(v) -> dict:
    return v if isinstance(v, dict) else {}


def _ws(text: str) -> str:
    return " ".join(text.split())


def _short(text: str, limit: int = 80) -> str:
    text = repr(text)
    return text if len(text) <= limit else text[:limit - 3] + "..."


def _show(text: str) -> str:
    """Text that may come from the user's command line: never echo a key-shaped value."""
    return scan.mask_secrets(str(text))[:80]


def _scrub(text: str, key: str | None) -> str:
    """Hide the literal API key. Used on model output, which is otherwise shown as returned."""
    if key:
        return text.replace(key, scan.FULL_MASK)
    return text


def _clean(text: str, key: str | None) -> str:
    """Hide the key and any key-shaped text in an error message."""
    return scan.mask_secrets(_scrub(text, key))


# ---------------------------------------------------------------- results and transport

@dataclass
class CallResult:
    output: str = ""
    error: str | None = None
    refused: bool = False
    finish_reason: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    latency_ms: float | None = None

    def to_dict(self) -> dict:
        return {
            "output": self.output, "error": self.error, "refused": self.refused,
            "finish_reason": self.finish_reason, "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens, "latency_ms": self.latency_ms,
        }


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Redirects are not followed: urllib would resend the request headers, API key
    included, to whatever host the redirect names. A 3xx comes back as an HTTP error."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def default_transport(method: str, url: str, headers: dict, body: bytes, timeout: float):
    """The only network code in this module. Returns (status, headers, body) for any HTTP
    status, including errors; raises TransportError for network failures and timeouts."""
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as e:
        try:
            data = e.read()
        except (OSError, http.client.HTTPException):
            data = b""
        return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, data
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as e:
        reason = getattr(e, "reason", e)
        raise TransportError(f"{type(reason).__name__} (network error or timeout)") from None


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _retry_delay(retry_after: str | None, attempt: int) -> float:
    if retry_after is not None:
        try:
            value = float(retry_after)
        except ValueError:
            value = -1.0
        if math.isfinite(value) and value >= 0:
            return min(value, MAX_RETRY_DELAY)
    return float(min(2 ** attempt, MAX_RETRY_DELAY))


def _send(transport, method, url, headers, data, timeout, retries, sleep, key):
    """Returns (body, latency_ms, error). Retries 429/5xx and transport failures."""
    attempt = 0
    while True:
        started = time.perf_counter()
        retry_after = None
        try:
            status, resp_headers, resp_body = transport(method, url, headers, data, timeout)
        except Exception as e:  # any failure becomes an error result; the text is scrubbed
            detail = str(e) if isinstance(e, TransportError) else f"{type(e).__name__}: {e}"
            error = f"transport error: {_clean(detail, key)}"
        else:
            if 200 <= status < 300:
                return resp_body, (time.perf_counter() - started) * 1000.0, None
            headers_lower = {str(k).lower(): v for k, v in (resp_headers or {}).items()}
            retry_after = headers_lower.get("retry-after")
            # The whole body is scrubbed before it is cut, so no key can straddle the cut.
            text = (resp_body or b"").decode("utf-8", errors="replace")
            error = f"HTTP {status}: {_clean(text, key)[:ERROR_BODY_CHARS]}"
            if status not in RETRY_STATUSES:
                return None, None, error
        if attempt >= retries:
            return None, None, error
        (sleep or _sleep)(_retry_delay(retry_after, attempt))
        attempt += 1


# ---------------------------------------------------------------- model specs

@dataclass
class ModelSpec:
    provider: str
    model: str
    options: dict


KEY_SHAPED_RE = re.compile(r"^(?:AIza[0-9A-Za-z_\-]{35}|[A-Za-z0-9_]{32,})$")


def _looks_like_key(model: str) -> bool:
    """A model name that is really a key: sk- keys, Google AIza keys, or 32+ characters of
    letters, digits and underscores with both letters and digits. Hyphenated names are
    not flagged, so deployment names such as gpt-4o-mini-prod stay valid."""
    if scan.SECRET_VALUE_RE.search(model):
        return True
    return bool(KEY_SHAPED_RE.match(model)) and (
        model.startswith("AIza") or (re.search(r"[0-9]", model) is not None
                                     and re.search(r"[A-Za-z]", model) is not None))


def parse_spec(text: str) -> ModelSpec:
    """provider:model[?opt=val&opt=val], or replay:<capture path>."""
    if not isinstance(text, str) or not text.strip():
        raise ToolError("model spec is empty")
    text = text.strip()
    if text.startswith("replay:"):
        path = text[len("replay:"):]
        if not path:
            raise ToolError("replay spec needs a capture file: replay:<path>")
        return ModelSpec("replay", path, {})
    head, _, query = text.partition("?")
    provider, colon, model = head.partition(":")
    if not colon or not provider or not model:
        raise ToolError(f"model spec must look like provider:model, got {_show(head)}")
    if _looks_like_key(model):
        raise ToolError("the model part of the spec looks like an API key; "
                        "keys go in environment variables")
    if provider not in LIVE_PROVIDERS:
        raise ToolError(f"unknown provider {_show(provider)}; use one of: "
                        f"{', '.join(LIVE_PROVIDERS)}, or replay:<capture file>")
    options: dict = {}
    if query:
        for item in query.split("&"):
            name, eq, value = item.partition("=")
            if not eq or not name:
                raise ToolError(f"bad option in {_show(head)}: expected name=value")
            if name not in PROVIDER_OPTIONS[provider]:
                allowed = ", ".join(sorted(PROVIDER_OPTIONS[provider]))
                raise ToolError(f"unknown option {_show(name)} for {provider}; allowed: {allowed}")
            if not value:
                raise ToolError(f"option {name} for {provider} has an empty value")
            if name == "anthropic_version" and not re.match(r"^\d{4}-\d{2}-\d{2}$", value):
                raise ToolError("anthropic_version must be a date like 2023-06-01")
            if name in options:
                raise ToolError(f"option {name} given twice")
            options[name] = value
    return ModelSpec(provider, model, options)


def _https_base(value: str, name: str) -> str:
    parts = urllib.parse.urlsplit(value)
    if parts.scheme != "https" or not parts.hostname:
        raise ToolError(f"{name} must start with https:// and name a host")
    if parts.username or parts.password:
        raise ToolError(f"{name} must not contain credentials")
    return value.rstrip("/")


def _host(url: str) -> str:
    """Only the host (and port) of an endpoint: no scheme, path, query or credentials."""
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    try:
        port = parts.port
    except ValueError:
        port = None
    return f"{host}:{port}" if port else host


def _redacted(provider: str, model: str, opts: dict) -> str:
    text = f"{provider}:{model}"
    if opts:
        text += "?" + "&".join(f"{k}={v}" for k, v in sorted(opts.items()))
    return text


def _resolve_key(provider: str, opts: dict, env) -> tuple[str, str]:
    if provider == "gemini" and "key_env" not in opts:
        names = ["GEMINI_API_KEY", "GOOGLE_API_KEY"]
    else:
        names = [opts.get("key_env", DEFAULT_KEY_ENV[provider])]
    for name in names:
        if not ENV_NAME_RE.match(name):
            raise ToolError(f"key_env {_show(name)} is not an environment variable name")
    for name in names:
        value = (env.get(name) or "").strip()
        if value:
            return name, value
    raise ToolError("set the environment variable " + " or ".join(names))


def _system_text(messages: list[dict]) -> str:
    return "\n\n".join(m["content"] for m in messages if m["role"] == "system")


def _turns(messages: list[dict]) -> list[dict]:
    return [{"role": m["role"], "content": m["content"]} for m in messages if m["role"] != "system"]


class LiveAdapter:
    """One provider and model. Reads the key when constructed, so a missing key fails
    before any request is made."""

    def __init__(self, spec: ModelSpec, env, transport=None, sleep=None, retries: int = 2,
                 timeout: float = 60.0, drop_rejected_params: bool = False):
        self.provider = spec.provider
        self.drop_rejected_params = drop_rejected_params
        self.model = spec.model
        opts = spec.options
        self.key_env, self._key = _resolve_key(spec.provider, opts, env)
        self.api_version = None
        self.anthropic_version = None
        if spec.provider == "azure":
            endpoint = opts.get("endpoint") or env.get("AZURE_OPENAI_ENDPOINT") or ""
            if not endpoint:
                raise ToolError("set the environment variable AZURE_OPENAI_ENDPOINT "
                                "or give endpoint= in the spec")
            self.base = _https_base(endpoint, "endpoint")
            self.api_version = opts.get("api_version", DEFAULT_AZURE_API_VERSION)
            redacted_opts = {"endpoint": _host(self.base), "api_version": self.api_version}
        else:
            default = {"openai": DEFAULT_OPENAI_BASE, "anthropic": DEFAULT_ANTHROPIC_BASE,
                       "gemini": DEFAULT_GEMINI_BASE}[spec.provider]
            self.base = _https_base(opts.get("base_url", default), "base_url")
            redacted_opts = {"base_url": _host(self.base)} if "base_url" in opts else {}
            if spec.provider == "anthropic":
                self.anthropic_version = opts.get("anthropic_version", DEFAULT_ANTHROPIC_VERSION)
                if "anthropic_version" in opts:
                    redacted_opts["anthropic_version"] = self.anthropic_version
        self.redacted = _redacted(spec.provider, spec.model, redacted_opts)
        self._transport = transport
        self._sleep = sleep
        self.retries = retries
        self.timeout = timeout

    def __repr__(self) -> str:
        return f"LiveAdapter({self.redacted})"

    def _build(self, prompt: "Prompt") -> tuple[str, dict, dict]:
        system = _system_text(prompt.messages)
        params = dict(prompt.params)
        if self.drop_rejected_params:
            params, _ = paramcheck.strip_rejected(params, self.provider, self.model,
                                                  self.anthropic_version)
        max_tokens = params.pop("max_tokens", None)
        temperature = params.pop("temperature", None)
        quoted_model = urllib.parse.quote(self.model, safe="")
        if self.provider in ("openai", "azure"):
            body = dict(params)
            if self.provider == "openai":
                body["model"] = self.model
            body["messages"] = [{"role": m["role"], "content": m["content"]} for m in prompt.messages]
            if max_tokens is not None:
                body["max_completion_tokens"] = max_tokens
            if temperature is not None:
                body["temperature"] = temperature
            if self.provider == "openai":
                url = f"{self.base}/chat/completions"
                headers = {"Authorization": f"Bearer {self._key}"}
            else:
                api_version = urllib.parse.quote(self.api_version, safe="")
                url = (f"{self.base}/openai/deployments/{quoted_model}/chat/completions"
                       f"?api-version={api_version}")
                headers = {"api-key": self._key}
            headers["Content-Type"] = "application/json"
        elif self.provider == "anthropic":
            body = dict(params)
            body["model"] = self.model
            body["max_tokens"] = DEFAULT_ANTHROPIC_MAX_TOKENS if max_tokens is None else max_tokens
            if system:
                body["system"] = system
            body["messages"] = _turns(prompt.messages)
            if temperature is not None:
                body["temperature"] = temperature
            url = f"{self.base}/v1/messages"
            headers = {
                "x-api-key": self._key,
                "anthropic-version": self.anthropic_version,
                "content-type": "application/json",
            }
        else:
            contents = [
                {"role": "model" if m["role"] == "assistant" else "user",
                 "parts": [{"text": m["content"]}]}
                for m in prompt.messages if m["role"] != "system"
            ]
            body = {"contents": contents}
            if system:
                body["systemInstruction"] = {"parts": [{"text": system}]}
            generation = dict(params)
            if max_tokens is not None:
                generation["maxOutputTokens"] = max_tokens
            if temperature is not None:
                generation["temperature"] = temperature
            body["generationConfig"] = generation
            url = f"{self.base}/v1beta/models/{quoted_model}:generateContent"
            headers = {"x-goog-api-key": self._key, "Content-Type": "application/json"}
        return url, headers, body

    def _parse(self, data) -> CallResult:
        if self.provider in ("openai", "azure"):
            return _parse_openai(data)
        if self.provider == "anthropic":
            return _parse_anthropic(data)
        return _parse_gemini(data)

    def call(self, prompt: "Prompt") -> CallResult:
        url, headers, body = self._build(prompt)
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        transport = self._transport or default_transport
        raw, latency, error = _send(transport, "POST", url, headers, payload, self.timeout,
                                    self.retries, self._sleep, self._key)
        if error is not None:
            return CallResult(error=error)
        try:
            data = _loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            return CallResult(error="response is not JSON (or nested too deeply)")
        try:
            result = self._parse(data)
        except _Shape as e:
            return CallResult(error=f"unexpected response shape: {e}")
        result.latency_ms = round(latency, 1)
        result.output = _scrub(result.output, self._key)
        if result.finish_reason is not None:
            result.finish_reason = _scrub(result.finish_reason, self._key)
        return result


def _parse_openai(data) -> CallResult:
    if not isinstance(data, dict):
        raise _Shape("body is not an object")
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise _Shape("no choices")
    choice = choices[0]
    message = choice.get("message")
    if not isinstance(message, dict):
        raise _Shape("no message")
    content = message.get("content")
    refusal = message.get("refusal")
    refused = False
    if content is None and isinstance(refusal, str):
        output, refused = refusal, True
    elif content is None:
        output = ""
    elif isinstance(content, str):
        output = content
    else:
        raise _Shape("content is not a string")
    usage = _dict(data.get("usage"))
    return CallResult(
        output=output, refused=refused, finish_reason=_opt_str(choice.get("finish_reason")),
        input_tokens=_opt_int(usage.get("prompt_tokens")),
        output_tokens=_opt_int(usage.get("completion_tokens")),
    )


def _parse_anthropic(data) -> CallResult:
    if not isinstance(data, dict):
        raise _Shape("body is not an object")
    content = data.get("content")
    if not isinstance(content, list):
        raise _Shape("no content list")
    texts = [b["text"] for b in content
             if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)]
    stop = _opt_str(data.get("stop_reason"))
    usage = _dict(data.get("usage"))
    return CallResult(
        output="".join(texts), refused=stop == "refusal", finish_reason=stop,
        input_tokens=_opt_int(usage.get("input_tokens")),
        output_tokens=_opt_int(usage.get("output_tokens")),
    )


GEMINI_REFUSAL_FINISH = frozenset({"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "RECITATION"})


def _parse_gemini(data) -> CallResult:
    if not isinstance(data, dict):
        raise _Shape("body is not an object")
    usage = _dict(data.get("usageMetadata"))
    input_tokens = _opt_int(usage.get("promptTokenCount"))
    candidate_tokens = _opt_int(usage.get("candidatesTokenCount"))
    thought_tokens = _opt_int(usage.get("thoughtsTokenCount"))
    output_tokens = None
    if candidate_tokens is not None or thought_tokens is not None:
        output_tokens = (candidate_tokens or 0) + (thought_tokens or 0)
    block = _opt_str(_dict(data.get("promptFeedback")).get("blockReason"))
    if block:
        return CallResult(
            output="", refused=True, finish_reason=f"blocked: {block}",
            input_tokens=input_tokens, output_tokens=output_tokens,
        )
    candidates = data.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise _Shape("no candidates and no blockReason")
    candidate = candidates[0]
    if not isinstance(candidate, dict):
        raise _Shape("candidate is not an object")
    parts = _dict(candidate.get("content")).get("parts", [])
    if not isinstance(parts, list):
        raise _Shape("parts is not a list")
    texts = [p["text"] for p in parts
             if isinstance(p, dict) and not p.get("thought") and isinstance(p.get("text"), str)]
    finish = _opt_str(candidate.get("finishReason"))
    return CallResult(
        output="".join(texts), refused=finish in GEMINI_REFUSAL_FINISH, finish_reason=finish,
        input_tokens=input_tokens, output_tokens=output_tokens,
    )


def prompt_sha256(prompt: "Prompt") -> str:
    payload = json.dumps({"messages": prompt.messages, "params": prompt.params},
                         sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _read_capture(path: Path) -> tuple[dict, dict]:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise ToolError(f"capture file not found: {path}")
    except OSError as e:
        raise ToolError(f"cannot read capture file {path}: {e.strerror or e}")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ToolError(f"capture file {path.name} is not UTF-8")
    header = None
    records: dict[str, dict] = {}
    for n, line in enumerate(text.split("\n"), 1):
        line = line.rstrip("\r")
        if not line.strip():
            continue
        try:
            obj = _loads(line)
        except ValueError as e:
            raise ToolError(f"capture file {path.name} line {n}: invalid JSON ({e})")
        if not isinstance(obj, dict):
            raise ToolError(f"capture file {path.name} line {n}: expected a JSON object")
        if "capture_version" in obj:
            if header is not None or records:
                raise ToolError(f"capture file {path.name} line {n}: the header must be the first line")
            if obj["capture_version"] != CAPTURE_VERSION:
                raise ToolError(f"unsupported capture version {obj['capture_version']!r}")
            if not isinstance(obj.get("model_spec"), str):
                raise ToolError(f"capture file {path.name} has no model_spec in its header")
            header = obj
            continue
        if header is None:
            raise ToolError(f"capture file {path.name}: the first line must be the header")
        rid = obj.get("id")
        if not isinstance(rid, str):
            raise ToolError(f"capture file {path.name} line {n}: record has no id")
        if rid in records:
            raise ToolError(f"capture file {path.name} line {n}: duplicate id {rid!r}")
        if obj.get("output") is not None and not isinstance(obj.get("output"), str):
            raise ToolError(f"capture file {path.name} line {n}: output must be a string")
        records[rid] = obj
    if header is None:
        raise ToolError(f"{path.name} is not a capture file (no capture_version header)")
    return header, records


class ReplayAdapter:
    """Answers from a capture file. No network, no key."""

    def __init__(self, path: str):
        self.path = Path(path)
        self.name = self.path.name
        header, self._records = _read_capture(self.path)
        self.redacted = header["model_spec"]
        spec = parse_spec(self.redacted)
        if spec.provider == "replay":
            raise ToolError(f"capture file {self.name} was made from a replay spec")
        self.provider = spec.provider
        self.model = spec.model

    def __repr__(self) -> str:
        return f"ReplayAdapter({self.name})"

    def call(self, prompt: "Prompt") -> CallResult:
        rec = self._records.get(prompt.id)
        if rec is None:
            return CallResult(error="not in capture")
        if rec.get("prompt_sha256") != prompt_sha256(prompt):
            return CallResult(error="prompt changed since capture")
        latency = rec.get("latency_ms")
        return CallResult(
            output=rec.get("output") or "",
            error=_opt_str(rec.get("error")),
            refused=bool(rec.get("refused")),
            finish_reason=_opt_str(rec.get("finish_reason")),
            input_tokens=_opt_int(rec.get("input_tokens")),
            output_tokens=_opt_int(rec.get("output_tokens")),
            latency_ms=float(latency) if _is_number(latency) else None,
        )


def make_adapter(spec_text: str, *, env=None, transport=None, sleep=None, retries: int = 2,
                 timeout: float = 60.0, drop_rejected_params: bool = False):
    spec = parse_spec(spec_text)
    if spec.provider == "replay":
        return ReplayAdapter(spec.model)
    return LiveAdapter(spec, os.environ if env is None else env, transport=transport,
                       sleep=sleep, retries=retries, timeout=timeout,
                       drop_rejected_params=drop_rejected_params)


def param_section(ps: "PromptSet", spec_text: str, drop: bool) -> dict:
    """Parameter-compatibility findings for the model in spec_text (none for replay:)."""
    spec = parse_spec(spec_text)
    if spec.provider == "replay":
        return paramcheck.build_section(ps.prompts, None, None, None, False)
    return paramcheck.build_section(ps.prompts, spec.provider, spec.model,
                                    paramcheck.spec_api_version(spec), drop)


# ---------------------------------------------------------------- prompts

@dataclass
class Prompt:
    id: str
    messages: list  # normalised: [{"role", "content"}]
    params: dict
    checks: dict
    line: int = 0


@dataclass
class PromptSet:
    name: str
    sha256: str
    prompts: list


def _parse_checks(raw, bad: Callable[[str], ToolError]) -> dict:
    if not isinstance(raw, dict):
        raise bad("'checks' must be an object")
    for key in raw:
        if key not in CHECK_KEYS:
            raise bad(f"unknown check {_show(key)!r}")
    if "expected" in raw:
        if not isinstance(raw["expected"], str):
            raise bad("'expected' must be a string")
        if not isinstance(raw.get("exact"), bool):
            raise bad("'expected' needs 'exact': true or false")
    elif "exact" in raw or "normalize_whitespace" in raw:
        raise bad("'exact' and 'normalize_whitespace' only apply with 'expected'")
    for key in ("normalize_whitespace", "json", "ignore_case"):
        if key in raw and not isinstance(raw[key], bool):
            raise bad(f"'{key}' must be true or false")
    if "json_schema" in raw and not isinstance(raw["json_schema"], dict):
        raise bad("'json_schema' must be an object")
    for key in ("must_contain", "must_not_contain"):
        if key in raw and not (isinstance(raw[key], list) and all(isinstance(s, str) for s in raw[key])):
            raise bad(f"'{key}' must be a list of strings")
    if "regex" in raw:
        if not (isinstance(raw["regex"], list) and all(isinstance(s, str) for s in raw["regex"])):
            raise bad("'regex' must be a list of strings")
        for pattern in raw["regex"]:
            try:
                re.compile(pattern)
            except re.error as e:
                raise bad(f"invalid regex {_short(pattern)}: {e}")
    for key in ("min_chars", "max_chars"):
        if key in raw and (not isinstance(raw[key], int) or isinstance(raw[key], bool) or raw[key] < 0):
            raise bad(f"'{key}' must be a whole number of 0 or more")
    return dict(raw)


def _parse_prompt(obj, lineno: int) -> Prompt:
    def bad(msg: str) -> ToolError:
        return ToolError(f"prompt file line {lineno}: {msg}")

    if not isinstance(obj, dict):
        raise bad("each line must be a JSON object")
    for key in obj:
        if key not in PROMPT_KEYS:
            raise bad(f"unknown key {_show(key)!r}")
    pid = obj.get("id")
    if not isinstance(pid, str) or not pid.strip():
        raise bad("missing or empty 'id'")
    has_messages = "messages" in obj
    has_prompt = "prompt" in obj
    if has_messages == has_prompt:
        raise bad("give exactly one of 'messages' or 'prompt'")
    if has_messages:
        if "system" in obj:
            raise bad("'system' goes inside 'messages', not beside them")
        raw = obj["messages"]
        if not isinstance(raw, list) or not raw:
            raise bad("'messages' must be a non-empty list")
        messages = []
        for i, m in enumerate(raw):
            if not isinstance(m, dict) or set(m) != {"role", "content"}:
                raise bad(f"messages[{i}] must have exactly 'role' and 'content'")
            if m["role"] not in ROLES:
                raise bad(f"messages[{i}] role must be one of system, user, assistant")
            if not isinstance(m["content"], str):
                raise bad(f"messages[{i}] content must be a string")
            messages.append({"role": m["role"], "content": m["content"]})
    else:
        prompt = obj["prompt"]
        if not isinstance(prompt, str) or not prompt.strip():
            raise bad("'prompt' must be a non-empty string")
        messages = []
        if "system" in obj:
            if not isinstance(obj["system"], str):
                raise bad("'system' must be a string")
            messages.append({"role": "system", "content": obj["system"]})
        messages.append({"role": "user", "content": prompt})
    if not any(m["role"] != "system" for m in messages):
        raise bad("needs at least one user or assistant message")
    params = obj.get("params", {})
    if not isinstance(params, dict):
        raise bad("'params' must be an object")
    for key in params:
        if key in RESERVED_PARAMS:
            raise bad(f"params.{key} is set by the harness; remove it")
    if "max_tokens" in params and (not isinstance(params["max_tokens"], int)
                                   or isinstance(params["max_tokens"], bool) or params["max_tokens"] < 1):
        raise bad("params.max_tokens must be a whole number of 1 or more")
    if "temperature" in params and not _is_number(params["temperature"]):
        raise bad("params.temperature must be a number")
    if "temperature" in params and params["temperature"] < 0:
        raise bad("params.temperature must be 0 or more")
    checks = _parse_checks(obj.get("checks", {}), bad)
    return Prompt(id=pid, messages=messages, params=dict(params), checks=checks, line=lineno)


def load_prompts(path) -> PromptSet:
    """Read and validate the whole prompt file before any model call."""
    p = Path(path)
    try:
        raw = p.read_bytes()
    except FileNotFoundError:
        raise ToolError(f"prompt file not found: {p}")
    except OSError as e:
        raise ToolError(f"cannot read prompt file {p}: {e.strerror or e}")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ToolError(f"prompt file {p.name} is not UTF-8")
    prompts: list[Prompt] = []
    seen: set[str] = set()
    for n, line in enumerate(text.split("\n"), 1):
        line = line.rstrip("\r")
        if not line.strip():
            continue
        try:
            obj = _loads(line)
        except ValueError as e:
            raise ToolError(f"prompt file line {n}: invalid JSON ({e})")
        prompt = _parse_prompt(obj, n)
        if prompt.id in seen:
            raise ToolError(f"prompt file line {n}: duplicate id {prompt.id!r}")
        seen.add(prompt.id)
        prompts.append(prompt)
    if not prompts:
        raise ToolError("prompt file has no prompts")
    return PromptSet(name=p.name, sha256=hashlib.sha256(raw).hexdigest(), prompts=prompts)


# ---------------------------------------------------------------- JSON Schema subset

SCHEMA_IGNORED = frozenset({"$schema", "title", "description", "$id", "default", "examples"})
SCHEMA_TYPES = frozenset({"string", "number", "integer", "boolean", "object", "array", "null"})
SCHEMA_KEYWORDS = frozenset({
    "type", "properties", "required", "additionalProperties", "items", "enum", "const",
    "minLength", "maxLength", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
    "minItems", "maxItems", "pattern", "anyOf", "oneOf", "allOf",
})
_INT_KEYWORDS = ("minLength", "maxLength", "minItems", "maxItems")
_NUM_KEYWORDS = ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum")


def _check_support(schema, where: str) -> None:
    if not isinstance(schema, dict):
        raise _Unsupported(f"schema at {where} must be an object")
    for key, value in schema.items():
        if key in SCHEMA_IGNORED:
            continue
        if key not in SCHEMA_KEYWORDS:
            raise _Unsupported(f"unsupported schema keyword: {key}")
        if key == "type":
            names = value if isinstance(value, list) else [value]
            if not names or not all(isinstance(t, str) and t in SCHEMA_TYPES for t in names):
                raise _Unsupported(f"bad type at {where}")
        elif key == "properties":
            if not isinstance(value, dict):
                raise _Unsupported(f"properties at {where} must be an object")
            for name, sub in value.items():
                _check_support(sub, f"{where}.{name}")
        elif key == "required":
            if not (isinstance(value, list) and all(isinstance(x, str) for x in value)):
                raise _Unsupported(f"required at {where} must be a list of names")
        elif key == "additionalProperties":
            if not isinstance(value, bool):
                _check_support(value, f"{where}.additionalProperties")
        elif key == "items":
            _check_support(value, f"{where}[]")
        elif key in ("anyOf", "oneOf", "allOf"):
            if not isinstance(value, list) or not value:
                raise _Unsupported(f"{key} at {where} must be a non-empty list")
            for i, sub in enumerate(value):
                _check_support(sub, f"{where}.{key}[{i}]")
        elif key == "enum":
            if not isinstance(value, list) or not value:
                raise _Unsupported(f"enum at {where} must be a non-empty list")
        elif key == "pattern":
            if not isinstance(value, str):
                raise _Unsupported(f"pattern at {where} must be a string")
            try:
                schema_regex(value)
            except re.error as e:
                raise _Unsupported(f"invalid pattern at {where}: {e}")
        elif key in _INT_KEYWORDS:
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise _Unsupported(f"{key} at {where} must be a whole number of 0 or more")
        elif key in _NUM_KEYWORDS:
            if not _is_number(value):
                raise _Unsupported(f"{key} at {where} must be a number")
        # const takes any JSON value.


def schema_support_error(schema) -> str | None:
    """None when every keyword in the schema is in the subset, else the first problem."""
    try:
        _check_support(schema, "$")
    except _Unsupported as e:
        return str(e)
    return None


def schema_regex(pattern: str) -> re.Pattern:
    """The pattern dialect for the JSON Schema "pattern" keyword: Python re with ASCII
    classes (\\d is 0-9 only). A "$" that ends the pattern or comes before ")" or "|" is
    an end-of-string anchor: it does not match before a trailing newline, as Python's "$"
    does. Escaped "\\$" and "$" inside a character class are left alone."""
    out: list[str] = []
    i, in_class = 0, False
    while i < len(pattern):
        ch = pattern[i]
        if ch == "\\" and i + 1 < len(pattern):
            out.append(pattern[i:i + 2])
            i += 2
            continue
        if in_class:
            if ch == "]":
                in_class = False
            out.append(ch)
            i += 1
            continue
        if ch == "[":
            in_class = True
            out.append(ch)
            i += 1
            if i < len(pattern) and pattern[i] == "^":
                out.append("^")
                i += 1
            if i < len(pattern) and pattern[i] == "]":
                out.append("]")
                i += 1
            continue
        if ch == "$":
            nxt = pattern[i + 1] if i + 1 < len(pattern) else ""
            if nxt in ("", ")", "|"):
                out.append("\\Z")
                i += 1
                continue
        out.append(ch)
        i += 1
    return re.compile("".join(out), re.ASCII)


def _is_type(v, name: str) -> bool:
    if name == "null":
        return v is None
    if name == "boolean":
        return isinstance(v, bool)
    if name == "string":
        return isinstance(v, str)
    if name == "object":
        return isinstance(v, dict)
    if name == "array":
        return isinstance(v, list)
    if name == "number":
        return _is_number(v)
    if name == "integer":
        return _is_number(v) and (isinstance(v, int) or float(v).is_integer())
    return False


def _type_name(v) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, (int, float)):
        return "number"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "array"
    return "object"


def _json_equal(a, b) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if _is_number(a) and _is_number(b):
        return a == b
    if type(a) is not type(b):
        return False
    if isinstance(a, list):
        return len(a) == len(b) and all(_json_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_json_equal(a[k], b[k]) for k in a)
    return a == b


def validate(instance, schema: dict, where: str = "$") -> list[str]:
    """Errors for an instance against a schema in the supported subset (empty = valid).
    Call schema_support_error first; this function assumes the subset."""
    if "type" in schema:
        types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_is_type(instance, t) for t in types):
            return [f"{where}: expected {' or '.join(types)}, got {_type_name(instance)}"]
    errors: list[str] = []
    if "enum" in schema and not any(_json_equal(instance, e) for e in schema["enum"]):
        errors.append(f"{where}: not one of the enum values")
    if "const" in schema and not _json_equal(instance, schema["const"]):
        errors.append(f"{where}: must equal the const value")
    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < schema["minLength"]:
            errors.append(f"{where}: shorter than minLength {schema['minLength']}")
        if "maxLength" in schema and len(instance) > schema["maxLength"]:
            errors.append(f"{where}: longer than maxLength {schema['maxLength']}")
        if "pattern" in schema and not schema_regex(schema["pattern"]).search(instance):
            errors.append(f"{where}: does not match pattern")
    if _is_number(instance):
        if "minimum" in schema and instance < schema["minimum"]:
            errors.append(f"{where}: below minimum {schema['minimum']}")
        if "maximum" in schema and instance > schema["maximum"]:
            errors.append(f"{where}: above maximum {schema['maximum']}")
        if "exclusiveMinimum" in schema and instance <= schema["exclusiveMinimum"]:
            errors.append(f"{where}: not above exclusiveMinimum {schema['exclusiveMinimum']}")
        if "exclusiveMaximum" in schema and instance >= schema["exclusiveMaximum"]:
            errors.append(f"{where}: not below exclusiveMaximum {schema['exclusiveMaximum']}")
    if isinstance(instance, list):
        if "minItems" in schema and len(instance) < schema["minItems"]:
            errors.append(f"{where}: fewer than minItems {schema['minItems']}")
        if "maxItems" in schema and len(instance) > schema["maxItems"]:
            errors.append(f"{where}: more than maxItems {schema['maxItems']}")
        if "items" in schema:
            for i, element in enumerate(instance):
                errors.extend(validate(element, schema["items"], f"{where}[{i}]"))
    if isinstance(instance, dict):
        props = schema.get("properties", {})
        for name in schema.get("required", []):
            if name not in instance:
                errors.append(f"{where}: missing required property {name!r}")
        for name, sub in props.items():
            if name in instance:
                errors.extend(validate(instance[name], sub, f"{where}.{name}"))
        if "additionalProperties" in schema:
            extra = [k for k in instance if k not in props]
            ap = schema["additionalProperties"]
            if ap is False:
                for k in extra:
                    errors.append(f"{where}: unexpected property {k!r}")
            elif isinstance(ap, dict):
                for k in extra:
                    errors.extend(validate(instance[k], ap, f"{where}.{k}"))
    if "anyOf" in schema and not any(not validate(instance, s, where) for s in schema["anyOf"]):
        errors.append(f"{where}: matches none of the anyOf schemas")
    if "oneOf" in schema:
        matching = sum(1 for s in schema["oneOf"] if not validate(instance, s, where))
        if matching != 1:
            errors.append(f"{where}: matches {matching} of the oneOf schemas (need exactly 1)")
    for sub in schema.get("allOf", []):
        errors.extend(validate(instance, sub, where))
    return errors


# ---------------------------------------------------------------- checks

CheckFn = Callable[[str], tuple]


def _parse_json(output: str):
    """(value, fenced, error). One surrounding Markdown code fence is stripped first."""
    text = output.strip()
    match = FENCE_RE.match(text)
    fenced = match is not None
    if match:
        text = match.group(1).strip()
    try:
        return _loads(text), fenced, None
    except RecursionError:
        return None, fenced, "not valid JSON (nested too deeply)"
    except ValueError as e:
        return None, fenced, f"not valid JSON ({e})"


def _json_fn(output: str) -> tuple:
    _, fenced, error = _parse_json(output)
    if error:
        return False, error
    return True, "parsed (fenced)" if fenced else "parsed"


def _schema_fn(schema: dict) -> CheckFn:
    support = schema_support_error(schema)

    def fn(output: str) -> tuple:
        if support:
            return False, support
        value, _, error = _parse_json(output)
        if error:
            return False, f"no JSON to validate: {error}"
        errors = validate(value, schema)
        if errors:
            return False, "; ".join(errors[:5]) + (" ..." if len(errors) > 5 else "")
        return True, "matches schema"
    return fn


def _expected_fn(expected: str, exact: bool, normalize: bool, ignore_case: bool) -> CheckFn:
    def fn(output: str) -> tuple:
        got, want = output, expected
        if normalize:
            got, want = _ws(got), _ws(want)
        elif exact:
            got, want = got.strip(), want.strip()
        if ignore_case:
            got, want = got.lower(), want.lower()
        if exact:
            return (got == want), ("exact match" if got == want else "output is not the expected text")
        found = want in got
        return found, ("expected text found" if found else "expected text not found")
    return fn


def _contains_fn(needle: str, ignore_case: bool, want_present: bool) -> CheckFn:
    def fn(output: str) -> tuple:
        hay, pin = (output.lower(), needle.lower()) if ignore_case else (output, needle)
        present = pin in hay
        if want_present:
            return present, (f"{_short(needle)} found" if present else f"{_short(needle)} missing")
        return (not present), (f"{_short(needle)} absent" if not present else f"{_short(needle)} present")
    return fn


def _regex_fn(pattern: str) -> CheckFn:
    def fn(output: str) -> tuple:
        ok = re.search(pattern, output) is not None
        return ok, ("pattern matched" if ok else f"pattern {_short(pattern)} not found")
    return fn


def _length_fn(n: int, at_least: bool) -> CheckFn:
    def fn(output: str) -> tuple:
        size = len(output)
        if at_least:
            return size >= n, f"{size} chars (min {n})"
        return size <= n, f"{size} chars (max {n})"
    return fn


def plan_checks(checks: dict) -> list[tuple[str, CheckFn]]:
    """The per-prompt checks as (name, function) pairs. The list depends only on the
    prompt, so old and new results pair up by index."""
    plan: list[tuple[str, CheckFn]] = []
    if "expected" in checks:
        plan.append(("expected", _expected_fn(
            checks["expected"], checks["exact"], checks.get("normalize_whitespace", False),
            checks.get("ignore_case", False))))
    if "json_schema" in checks:
        plan.append(("json", _json_fn))
        plan.append(("json_schema", _schema_fn(checks["json_schema"])))
    elif checks.get("json"):
        plan.append(("json", _json_fn))
    ignore = checks.get("ignore_case", False)
    for s in checks.get("must_contain", []):
        plan.append(("must_contain", _contains_fn(s, ignore, True)))
    for s in checks.get("must_not_contain", []):
        plan.append(("must_not_contain", _contains_fn(s, ignore, False)))
    for pattern in checks.get("regex", []):
        plan.append(("regex", _regex_fn(pattern)))
    if "min_chars" in checks:
        plan.append(("min_chars", _length_fn(checks["min_chars"], True)))
    if "max_chars" in checks:
        plan.append(("max_chars", _length_fn(checks["max_chars"], False)))
    return plan


def _refusal_heuristic(output: str) -> bool:
    if len(output) >= REFUSAL_MAX_CHARS:
        return False
    text = output.replace("\u2019", "'")
    return any(p.search(text) for p in REFUSAL_RES)


def _length_ratio(old_out: str, new_out: str, limit: float) -> tuple:
    if len(old_out) < LENGTH_MIN_CHARS:
        return True, f"old output under {LENGTH_MIN_CHARS} chars; ratio not checked"
    ratio = len(new_out) / len(old_out)
    ok = not (ratio > limit or ratio < 1 / limit)
    return ok, f"new/old length ratio {ratio:.2f} (limit {limit:g})"


def _refusal_compare(old: CallResult, new: CallResult) -> tuple:
    new_refuses = new.refused or _refusal_heuristic(new.output)
    old_refuses = old.refused or _refusal_heuristic(old.output)
    if new_refuses and not old_refuses:
        return False, "new output refuses; old did not"
    if old_refuses and not new_refuses:
        return True, "no longer refuses"
    return True, "both refuse" if new_refuses else "neither refuses"


# A judge is asked for one short JSON object. Longer replies, or replies with many braces,
# are errors: reading every brace of a large or deeply nested reply would take minutes.
JUDGE_REPLY_MAX_CHARS = 20000
JUDGE_MAX_OBJECTS = 200


def _parse_verdict(text: str) -> tuple:
    """(verdict, reason, error). Every JSON object in the reply is read; an object counts
    only when its "verdict" is one of VERDICTS. Several valid verdicts that disagree are
    an error, so a stray object cannot decide the result."""
    found: list[dict] = []
    invalid = None
    if len(text) > JUDGE_REPLY_MAX_CHARS:
        return None, None, f"judge reply longer than {JUDGE_REPLY_MAX_CHARS} characters"
    attempts = 0
    idx = text.find("{")
    while idx != -1:
        attempts += 1
        if attempts > JUDGE_MAX_OBJECTS:
            return None, None, "judge reply has too many JSON objects"
        try:
            candidate, _ = _JSON_DECODER.raw_decode(text, idx)
        except (ValueError, RecursionError):
            candidate = None
        if isinstance(candidate, dict) and "verdict" in candidate:
            if candidate["verdict"] in VERDICTS:
                found.append(candidate)
            elif invalid is None:
                invalid = candidate["verdict"]
        idx = text.find("{", idx + 1)
    if not found:
        if invalid is not None:
            return None, None, f"unexpected verdict {_short(str(invalid), 40)}"
        return None, None, "no JSON object with a verdict in judge reply"
    verdicts = {f["verdict"] for f in found}
    if len(verdicts) > 1:
        return None, None, "conflicting verdicts in judge reply"
    reason = found[0].get("reason")
    return found[0]["verdict"], (reason if isinstance(reason, str) else ""), None


def _judge_prompt(prompt: Prompt, old_out: str, new_out: str) -> Prompt:
    body = (
        "You are checking whether a candidate answer matches a reference answer for the same prompt.\n\n"
        "Original prompt messages (JSON):\n"
        + json.dumps(prompt.messages, ensure_ascii=False, indent=2) + "\n\n"
        "Reference answer (old model):\n<<<\n" + old_out + "\n>>>\n\n"
        "Candidate answer (new model):\n<<<\n" + new_out + "\n>>>\n\n"
        'Reply with ONLY a JSON object: {"verdict": "equivalent" | "better" | "worse", '
        '"reason": "<one sentence>"}. Use "worse" when the candidate is less correct, less '
        "complete, less safe or follows the prompt less well."
    )
    return Prompt(id=f"judge:{prompt.id}", messages=[{"role": "user", "content": body}],
                  params={}, checks={}, line=0)


# ---------------------------------------------------------------- compare

@dataclass
class Settings:
    threshold: float = 0.95
    max_length_ratio: float = 2.0
    require_same_as_old: bool = False


COMPARISON_NAMES = ("length_ratio", "refusal", "same_as_old")


def _evaluate(prompt: Prompt, old: CallResult, new: CallResult, settings: Settings,
              judge_enabled: bool, judge_call: CallResult | None) -> dict:
    checks = []
    new_fails = False
    old_clean = old.error is None
    for name, fn in plan_checks(prompt.checks):
        if old.error is None:
            passed_old, detail_old = fn(old.output)
        else:
            passed_old, detail_old = None, "old call failed"
        if new.error is None:
            passed_new, detail_new = fn(new.output)
        else:
            passed_new, detail_new = None, "new call failed"
        checks.append({"name": name, "passed_old": passed_old, "passed_new": passed_new,
                       "detail": detail_new if new.error is None else detail_old})
        if passed_new is False:
            new_fails = True
        if passed_old is False:
            old_clean = False
    comparisons: list[dict] = []
    judge_entry = None
    if old.error is not None or new.error is not None:
        reason = "old output unavailable" if old.error is not None else "new output unavailable"
        for name in COMPARISON_NAMES:
            comparisons.append({"name": name, "passed": None, "detail": reason})
        if judge_enabled:
            comparisons.append({"name": "judge", "passed": None, "detail": reason})
    else:
        ok, detail = _length_ratio(old.output, new.output, settings.max_length_ratio)
        comparisons.append({"name": "length_ratio", "passed": ok, "detail": detail})
        ok, detail = _refusal_compare(old, new)
        comparisons.append({"name": "refusal", "passed": ok, "detail": detail})
        equal = _ws(old.output) == _ws(new.output)
        if settings.require_same_as_old:
            comparisons.append({"name": "same_as_old", "passed": equal,
                                "detail": "same as old" if equal else "differs from old"})
        else:
            comparisons.append({"name": "same_as_old", "passed": True,
                                "detail": ("same as old" if equal else "differs from old")
                                + " (not required)"})
        if judge_enabled:
            if judge_call is None:
                comparisons.append({"name": "judge", "passed": None, "detail": "judge not run"})
            elif judge_call.error is not None:
                judge_entry = {"verdict": None, "reason": None,
                               "error": f"judge call failed: {judge_call.error}"}
                comparisons.append({"name": "judge", "passed": None, "detail": judge_entry["error"]})
            else:
                verdict, reason, error = _parse_verdict(judge_call.output)
                judge_entry = {"verdict": verdict, "reason": reason, "error": error}
                if error:
                    comparisons.append({"name": "judge", "passed": None, "detail": f"judge error: {error}"})
                else:
                    comparisons.append({"name": "judge", "passed": verdict != "worse",
                                        "detail": f"{verdict}: {reason}"})
    for c in comparisons:
        if c["passed"] is False:
            new_fails = True
    if new.error is not None:
        outcome = "error"
    elif new_fails:
        outcome = "fail"
    else:
        outcome = "pass"
    return {
        "id": prompt.id,
        "outcome": outcome,
        "regression": bool(old_clean and outcome != "pass"),
        "old": old.to_dict(),
        "new": new.to_dict(),
        "checks": checks,
        "comparisons": comparisons,
        "judge": judge_entry,
        "cost_old": None,
        "cost_new": None,
    }


def percentile(values: list[float], p: int) -> float | None:
    """Nearest-rank percentile."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, -(-p * len(ordered) // 100))
    return ordered[rank - 1]


def _latency_stats(results: list[CallResult]) -> dict:
    values = [r.latency_ms for r in results if r.error is None and r.latency_ms is not None]
    p50, p95 = percentile(values, 50), percentile(values, 95)
    return {
        "p50": None if p50 is None else round(p50, 1),
        "p95": None if p95 is None else round(p95, 1),
        "mean": round(sum(values) / len(values), 1) if values else None,
        "n": len(values),
    }


def _token_totals(results: list[CallResult]) -> dict:
    ok = [r for r in results if r.error is None]
    ins = [r.input_tokens for r in ok if r.input_tokens is not None]
    outs = [r.output_tokens for r in ok if r.output_tokens is not None]
    return {"input": sum(ins) if ins else None, "output": sum(outs) if outs else None}


def load_prices(path) -> dict:
    p = Path(path)
    try:
        data = _loads(p.read_bytes().decode("utf-8-sig"))
    except FileNotFoundError:
        raise ToolError(f"prices file not found: {p}")
    except (OSError, UnicodeDecodeError) as e:
        raise ToolError(f"cannot read prices file {p}: {getattr(e, 'strerror', None) or e}")
    except ValueError as e:
        raise ToolError(f"prices file {p.name} is not valid JSON ({e})")
    if not isinstance(data, dict):
        raise ToolError("prices file must be a JSON object")
    models = data.get("models")
    if not isinstance(models, dict):
        raise ToolError("prices file needs a 'models' object")
    prices = {}
    for key, entry in models.items():
        if not isinstance(entry, dict):
            raise ToolError(f"prices for {_show(key)} must be an object")
        for field in ("input_per_million", "output_per_million"):
            value = entry.get(field)
            if not _is_number(value) or value < 0:
                raise ToolError(f"prices for {_show(key)}: {field} must be a number of 0 or more")
        prices[key] = {"input": entry["input_per_million"], "output": entry["output_per_million"]}
    return prices


def _price_for(prices: dict | None, redacted: str, provider: str, model: str) -> dict | None:
    if prices is None:
        return None
    return prices.get(redacted) or prices.get(f"{provider}:{model}")


def _cost(call: CallResult, price: dict | None) -> float | None:
    if price is None or call.error is not None:
        return None
    if call.input_tokens is None or call.output_tokens is None:
        return None
    return (call.input_tokens * price["input"] + call.output_tokens * price["output"]) / 1_000_000


def _total_cost(results: list[CallResult], price: dict | None) -> float | None:
    if price is None:
        return None
    total = 0.0
    for r in results:
        if r.error is None:
            c = _cost(r, price)
            if c is None:
                return None
            total += c
    return round(total, 6)


def _run(adapter, prompts: list[Prompt], concurrency: int) -> list[CallResult]:
    """Calls in parallel. pool.map keeps the prompt-file order."""
    if not prompts:
        return []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(concurrency, len(prompts))) as pool:
        return list(pool.map(adapter.call, prompts))


def _side(adapter) -> dict:
    return {"spec": adapter.redacted, "provider": adapter.provider, "model": adapter.model}


def _judge_counts(entries: list[dict]) -> dict | None:
    judged = [e["judge"] for e in entries if e["judge"] is not None]
    if not judged:
        return None
    counts = {"equivalent": 0, "better": 0, "worse": 0, "error": 0}
    for j in judged:
        if j["error"]:
            counts["error"] += 1
        else:
            counts[j["verdict"]] += 1
    return counts


def build_report(ps: PromptSet, old, new, judge, settings: Settings, old_res, new_res,
                 judge_res: dict, prices: dict | None, notes: list[str],
                 parameters: dict | None = None) -> dict:
    """Evaluate every prompt and assemble regression.json as a dict."""
    if parameters is None:
        parameters = paramcheck.build_section(ps.prompts, None, None, None, False)
    entries = []
    for i, prompt in enumerate(ps.prompts):
        jc = judge_res.get(i)
        entries.append(_evaluate(prompt, old_res[i], new_res[i], settings,
                                 judge is not None, jc))
    price_old = _price_for(prices, old.redacted, old.provider, old.model)
    price_new = _price_for(prices, new.redacted, new.provider, new.model)
    price_judge = None if judge is None else _price_for(prices, judge.redacted, judge.provider, judge.model)
    for i, e in enumerate(entries):
        e["cost_old"] = _round_cost(_cost(old_res[i], price_old))
        e["cost_new"] = _round_cost(_cost(new_res[i], price_new))
    n = len(entries)
    passed = sum(1 for e in entries if e["outcome"] == "pass")
    pass_rate = passed / n
    summary = {
        "prompts": n,
        "passed": passed,
        "failed": n - passed,
        "errors_old": sum(1 for r in old_res if r.error is not None),
        "errors_new": sum(1 for r in new_res if r.error is not None),
        "pass_rate": pass_rate,
        "threshold": settings.threshold,
        "result": ("PASS" if pass_rate >= settings.threshold and not parameters["blocking"]
                   else "FAIL"),
        "param_blocking": parameters["blocking"],
        "regressions": sum(1 for e in entries if e["regression"]),
        "same_as_old": sum(1 for o, nw in zip(old_res, new_res)
                           if o.error is None and nw.error is None and _ws(o.output) == _ws(nw.output)),
        "latency_ms": {"old": _latency_stats(old_res), "new": _latency_stats(new_res)},
        "tokens": {"old": _token_totals(old_res), "new": _token_totals(new_res)},
        "cost": {"old": _total_cost(old_res, price_old), "new": _total_cost(new_res, price_new)},
        "cost_change_pct": None,
        "judge": _judge_counts(entries),
        "judge_usage": None,
    }
    old_cost, new_cost = summary["cost"]["old"], summary["cost"]["new"]
    if old_cost is not None and new_cost is not None and old_cost != 0:
        summary["cost_change_pct"] = round((new_cost - old_cost) / old_cost * 100, 2)
    summary["paired"] = _paired(entries)
    if judge is not None:
        judge_calls = [jc for jc in judge_res.values()]
        summary["judge_usage"] = {
            "input_tokens": _token_totals(judge_calls)["input"],
            "output_tokens": _token_totals(judge_calls)["output"],
            "cost": _total_cost(judge_calls, price_judge),
        }
    return {
        "tool_version": TOOL_VERSION,
        "kind": "regression",
        "created_at": _now(),
        "prompts_file": ps.name,
        "prompts_sha256": ps.sha256,
        "old": _side(old),
        "new": _side(new),
        "judge": None if judge is None else _side(judge),
        "settings": {
            "threshold": settings.threshold,
            "max_length_ratio": settings.max_length_ratio,
            "require_same_as_old": settings.require_same_as_old,
        },
        "summary": summary,
        "parameters": parameters,
        "results": entries,
        "notes": notes,
    }


PAIRED_METHOD = "exact McNemar (two-sided binomial on discordant pairs)"
PAIRED_BASIS = ("per-prompt checks on each side; comparison checks (length, refusal, same-as-old, "
                "judge) are not included")


def mcnemar_exact_p(b: int, c: int) -> float | None:
    """Two-sided exact McNemar p-value from the discordant counts; None when there are none."""
    n = b + c
    if n == 0:
        return None
    tail = sum(math.comb(n, i) for i in range(min(b, c) + 1))
    return float(min(Fraction(1), 2 * Fraction(tail, 2 ** n)))


def _paired(entries: list[dict]) -> dict:
    """Paired pass/fail counts from the per-prompt checks on each side, over prompts where
    both calls succeeded. Prompts without per-prompt checks are left out and counted in
    excluded_no_checks: there is no per-side pass/fail for them."""
    b = c = both_pass = both_fail = excluded = 0
    for e in entries:
        if e["old"]["error"] is not None or e["new"]["error"] is not None:
            continue
        if not e["checks"]:
            excluded += 1
            continue
        old_pass = all(ch["passed_old"] for ch in e["checks"])
        new_pass = all(ch["passed_new"] for ch in e["checks"])
        if old_pass and new_pass:
            both_pass += 1
        elif not old_pass and not new_pass:
            both_fail += 1
        elif old_pass:
            b += 1
        else:
            c += 1
    return {
        "old_pass_new_fail": b,
        "old_fail_new_pass": c,
        "both_pass": both_pass,
        "both_fail": both_fail,
        "excluded_no_checks": excluded,
        "p_value": mcnemar_exact_p(b, c),
        "method": PAIRED_METHOD,
        "basis": PAIRED_BASIS,
    }


def _round_cost(value: float | None) -> float | None:
    return None if value is None else round(value, 6)


def _fmt(value, digits: int | None = None) -> str:
    if value is None:
        return "-"
    if digits is not None and isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def _fence_for(text: str) -> str:
    """A backtick fence longer than any backtick run in the text (minimum three)."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


def _md_block(text: str) -> list[str]:
    """The output exactly as returned, cut to OUTPUT_SHOW_CHARS, inside a fence that the
    text cannot close."""
    shown = text[:OUTPUT_SHOW_CHARS]
    if not shown:
        shown = "(empty)"
    fence = _fence_for(shown)
    block = [fence + "text", shown, fence]
    if len(text) > OUTPUT_SHOW_CHARS:
        block.append(f"(first {OUTPUT_SHOW_CHARS} of {len(text)} characters)")
    return block


def _one_line(text: object) -> str:
    """Model and judge text can hold line breaks; in a Markdown list item or heading they
    would start new lines, so they are collapsed to single spaces."""
    return " ".join(str(text).split())


def _failed_checks(entry: dict) -> list[str]:
    out = []
    if entry["outcome"] == "error":
        out.append(f"new call failed: {_one_line(entry['new']['error'])}")
    for c in entry["checks"]:
        if c["passed_new"] is False:
            out.append(f"{c['name']}: {c['detail']}")
    for c in entry["comparisons"]:
        if c["passed"] is False:
            out.append(f"{c['name']}: {c['detail']}")
    return out


def render_param_section(p: dict) -> list[str]:
    out = [f"## {paramcheck.SECTION_TITLE}\n"]
    if not p["applies"]:
        out.append("Not checked: the new side is a replay of a capture file.\n")
        return out
    api = f", Anthropic API version {p['api_version']}" if p["api_version"] else ""
    head = f"Checked `{_cell_id(p['model'])}`{api} against the parameter rules dated {p['rules_checked']}."
    if not p["findings"]:
        out.append(head + " No findings.\n")
        return out
    out.append(head)
    out.append(f"{p['errors']} rejected (error), {p['warnings']} to check (warning); "
               f"{len(p['dropped'])} dropped for the new model; {p['blocking']} blocking.")
    if p["blocking"]:
        out.append("Blocking findings make the run FAIL. Remove the parameter from the prompt set, "
                   "or run with `--drop-rejected-params` to leave it out of the calls to the new model.")
    if p["dropped"]:
        out.append("Dropped parameters were not sent to the new model, so its answers were made "
                   "without them and can differ from what the old setting would have given.")
    out.append("")
    out.append("| Prompt | Parameter | Severity | Rule | Dropped | Source |")
    out.append("|---|---|---|---|---|---|")
    for f in p["findings"]:
        src = f["source"] + (" (verify)" if f.get("source_status") == "verify" else "")
        out.append(f"| `{_cell_id(f['prompt_id'])}` | {scan._cell(_one_line(f['param']))} | {f['severity']} | "
                   f"{scan._cell(_one_line(f['rule']))} | {'yes' if f['dropped'] else 'no'} | "
                   f"{scan._cell(_one_line(src))} |")
    out.append("")
    return out


def render_markdown(payload: dict, entries: list[dict]) -> str:
    s = payload["summary"]
    out = ["# Regression report\n"]
    out.append(f"- Old: `{payload['old']['spec']}`")
    out.append(f"- New: `{payload['new']['spec']}`")
    out.append(f"- Judge: `{payload['judge']['spec']}`" if payload["judge"] else "- Judge: none (checks only)")
    out.append(f"- Prompt file: `{payload['prompts_file']}` (sha256 `{payload['prompts_sha256']}`)")
    out.append(f"- Threshold: {s['threshold']}; max length ratio: {payload['settings']['max_length_ratio']:g}; "
               f"same as old required: {'yes' if payload['settings']['require_same_as_old'] else 'no'}")
    out.append(f"- Result: **{s['result']}**: {s['passed']} of {s['prompts']} prompts passed "
               f"(pass rate {s['pass_rate']:.4f})")
    out.append(f"- Created: {payload['created_at']}\n")
    out.append("## Summary\n")
    out.append("| Measure | Value |")
    out.append("|---|---|")
    out.append(f"| Prompts | {s['prompts']} |")
    out.append(f"| Passed | {s['passed']} |")
    out.append(f"| Failed (includes call errors) | {s['failed']} |")
    out.append(f"| Failed calls, old / new | {s['errors_old']} / {s['errors_new']} |")
    out.append(f"| Regressions | {s['regressions']} |")
    out.append(f"| Same as old | {s['same_as_old']} |\n")
    pr = s["paired"]
    p_text = "n/a" if pr["p_value"] is None else f"{pr['p_value']:.4g}"
    out.append(f"Paired test (exact McNemar): b={pr['old_pass_new_fail']}, c={pr['old_fail_new_pass']}, "
               f"p={p_text}. Basis: {PAIRED_BASIS}.")
    out.append(f"Prompts without per-prompt checks, left out of the paired test: {pr['excluded_no_checks']}.")
    out.append("With few prompts, a high p-value means the difference may be noise; "
               "it does not prove the models are the same.\n")
    out.extend(render_param_section(payload["parameters"]))
    lat, tok, cost = s["latency_ms"], s["tokens"], s["cost"]
    out.append("## Latency, tokens and cost\n")
    out.append("| Measure | Old | New |")
    out.append("|---|---|---|")
    out.append(f"| Latency p50 (ms) | {_fmt(lat['old']['p50'])} | {_fmt(lat['new']['p50'])} |")
    out.append(f"| Latency p95 (ms) | {_fmt(lat['old']['p95'])} | {_fmt(lat['new']['p95'])} |")
    out.append(f"| Latency mean (ms) | {_fmt(lat['old']['mean'])} | {_fmt(lat['new']['mean'])} |")
    out.append(f"| Input tokens | {_fmt(tok['old']['input'])} | {_fmt(tok['new']['input'])} |")
    out.append(f"| Output tokens | {_fmt(tok['old']['output'])} | {_fmt(tok['new']['output'])} |")
    out.append(f"| Cost (USD, from prices file) | {_fmt(cost['old'])} | {_fmt(cost['new'])} |")
    change = s["cost_change_pct"]
    out.append(f"\nCost change: {'not known' if change is None else f'{change:+.2f}%'}.\n")
    if s["judge"] is not None:
        j = s["judge"]
        out.append("## Judge\n")
        out.append(f"equivalent {j['equivalent']}, better {j['better']}, worse {j['worse']}, "
                   f"error {j['error']}.\n")
    out.append("## Regressions\n")
    regressions = [e for e in entries if e["regression"]]
    if not regressions:
        out.append("None.\n")
    for e in regressions:
        out.append(f"### `{_cell_id(e['id'])}`\n")
        for line in _failed_checks(e):
            out.append(f"- {_one_line(line).replace('`', chr(39))}")
        out.append("\nOld output:\n")
        out.extend(_md_block(e["old"]["output"]) if e["old"]["error"] is None
                   else [f"Old call failed: {_one_line(e['old']['error']).replace('`', chr(39))}"])
        out.append("\nNew output:\n")
        out.extend(_md_block(e["new"]["output"]) if e["new"]["error"] is None
                   else [f"New call failed: {_one_line(e['new']['error']).replace('`', chr(39))}"])
        out.append("")
    out.append("## All prompts\n")
    out.append("| ID | Outcome | Regression | Failed checks |")
    out.append("|---|---|---|---|")
    for e in entries:
        failed = "; ".join(_failed_checks(e)) or "none"
        out.append(f"| `{_cell_id(e['id'])}` | {e['outcome']} | {'yes' if e['regression'] else 'no'} | "
                   f"{scan._cell(_one_line(failed))} |")
    out.append("")
    out.append("## Notes\n")
    for note in payload["notes"]:
        out.append(f"- {note}")
    out.append("")
    return "\n".join(out)


def _cell_id(text: str) -> str:
    return _one_line(text).replace("`", "'").replace("|", "\\|")


def _write_capture(path: Path, header: dict, records: list[dict], force: bool) -> None:
    """Writes the capture. Everything is serialised before the file is touched. With force,
    the text goes to a temporary file in the same directory that replaces the target, so an
    interrupted run keeps the old capture."""
    text = "".join(json.dumps(x, ensure_ascii=False) + "\n" for x in [header, *records])
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if not force:
            with open(path, "x", encoding="utf-8") as f:
                f.write(text)
            return
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(tmp_name, path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
    except FileExistsError:
        raise ToolError(f"refusing to overwrite {path}; remove it or pass --force")
    except OSError as e:
        raise ToolError(f"cannot write capture {path}: {e.strerror or e}")


def _check_writable(path: Path, force: bool) -> None:
    """Before any model call: the target must be creatable (or replaceable with force), and
    the nearest existing folder above it must be a writable directory."""
    if path.is_dir():
        raise ToolError(f"cannot write {path}: it is a directory")
    if path.exists() and not force:
        raise ToolError(f"refusing to overwrite {path}; remove it or pass --force")
    parent = path.parent
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    if not parent.is_dir():
        raise ToolError(f"cannot write {path}: {parent} is not a directory")
    if not os.access(parent, os.W_OK):
        raise ToolError(f"cannot write {path}: {parent} is not writable")


def _capture_records(ps: PromptSet, adapter, results: list[CallResult]) -> list[dict]:
    records = []
    for prompt, r in zip(ps.prompts, results):
        records.append({
            "id": prompt.id,
            "model_spec": adapter.redacted,
            "output": r.output,
            "error": r.error,
            "refused": r.refused,
            "finish_reason": r.finish_reason,
            "input_tokens": r.input_tokens,
            "output_tokens": r.output_tokens,
            "latency_ms": r.latency_ms,
            "captured_at": _now(),
            "prompt_sha256": prompt_sha256(prompt),
        })
    return records


def _capture_header(ps: PromptSet, adapter, parameters: dict | None = None) -> dict:
    header = {
        "capture_version": CAPTURE_VERSION,
        "tool_version": TOOL_VERSION,
        "model_spec": adapter.redacted,
        "prompts_file": ps.name,
        "created_at": _now(),
    }
    if parameters is not None and parameters["findings"]:
        header["param_findings"] = len(parameters["findings"])
        header["dropped_params"] = parameters["dropped"]
    return header


def _check_run_opts(concurrency: int, timeout: float, retries: int) -> None:
    if not (1 <= concurrency <= MAX_CONCURRENCY):
        raise ToolError(f"--concurrency must be from 1 to {MAX_CONCURRENCY}")
    if not (math.isfinite(timeout) and timeout > 0):
        raise ToolError("--timeout must be more than 0 seconds")
    if retries < 0:
        raise ToolError("--retries must be 0 or more")


def _fail_text(e: Exception) -> None:
    print(f"error: {e}", file=sys.stderr)


def _secret_values() -> list[str]:
    """Values of environment variables that look like credentials, longest first."""
    values = []
    for name, value in os.environ.items():
        if any(word in name.upper() for word in ("KEY", "TOKEN", "SECRET", "PASS")):
            if len(value.strip()) >= 6:
                values.append(value.strip())
    return sorted(values, key=len, reverse=True)


def _fatal_line(e: BaseException) -> str:
    """One scrubbed line for an unexpected exception: no traceback, no key."""
    text = str(e) or type(e).__name__
    for secret in _secret_values():
        text = text.replace(secret, scan.FULL_MASK)
    text = " ".join(scan.mask_secrets(text).split())
    return f"unexpected {type(e).__name__}: {text}"[:300]


# ---------------------------------------------------------------- CLI

def main_capture(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="migkit capture",
        description="Call one model for every prompt and save the answers to a capture file.")
    parser.add_argument("--prompts", required=True, help="prompt file (JSONL)")
    parser.add_argument("--model", required=True, help="provider:model[?opts] (not replay:)")
    parser.add_argument("--out", required=True, help="capture file to write (JSONL)")
    parser.add_argument("--force", action="store_true", help="overwrite --out if it exists")
    parser.add_argument("--concurrency", type=int, default=1, help="parallel calls (1 to 16, default 1)")
    parser.add_argument("--timeout", type=float, default=60.0, help="seconds per request (default 60)")
    parser.add_argument("--retries", type=int, default=2, help="extra attempts on 429/5xx/network errors")
    parser.add_argument("--drop-rejected-params", action="store_true",
                        help="leave out request parameters this model is known to reject "
                             "(recorded in the capture header); default is to report them as blocking")
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code not in (0, None) else 0
    try:
        _check_run_opts(args.concurrency, args.timeout, args.retries)
        if args.model.strip().lower().startswith("replay:"):
            raise ToolError("capture needs a live model spec, not replay:")
        ps = load_prompts(args.prompts)
        adapter = make_adapter(args.model, retries=args.retries, timeout=args.timeout,
                               drop_rejected_params=args.drop_rejected_params)
        parameters = param_section(ps, args.model, args.drop_rejected_params)
        for line in paramcheck.format_findings(parameters["findings"]):
            print(line, file=sys.stderr)
        out = Path(args.out).expanduser()
        _check_writable(out, args.force)
        results = _run(adapter, ps.prompts, args.concurrency)
        header = _capture_header(ps, adapter, parameters)
        _write_capture(out, header, _capture_records(ps, adapter, results), args.force)
    except (ToolError, OSError) as e:
        _fail_text(e)
        return 2
    except Exception as e:  # never a traceback: it could carry a key
        print(f"error: {_fatal_line(e)}", file=sys.stderr)
        return 2
    failed = sum(1 for r in results if r.error is not None)
    print(f"captured {len(results)} prompt(s) from {adapter.redacted} into {out}; {failed} failed")
    if parameters["blocking"]:
        print(f"{parameters['blocking']} parameter(s) this model rejects were sent; "
              "use --drop-rejected-params or change the prompt set", file=sys.stderr)
    return 1 if failed or parameters["blocking"] else 0


def main_compare(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="migkit compare",
        description="Run the same prompts on an old and a new model and compare them.")
    parser.add_argument("--prompts", required=True, help="prompt file (JSONL)")
    parser.add_argument("--old", required=True, help="old model spec (provider:model or replay:<file>)")
    parser.add_argument("--new", required=True, help="new model spec (provider:model or replay:<file>)")
    parser.add_argument("--out-dir", default="regression-report", help="report directory (default regression-report)")
    parser.add_argument("--threshold", type=float, default=0.95, help="pass rate needed for PASS (default 0.95)")
    parser.add_argument("--max-length-ratio", type=float, default=2.0,
                        help="largest allowed new/old length ratio (default 2.0)")
    parser.add_argument("--require-same-as-old", action="store_true",
                        help="fail prompts whose new output differs from the old one (whitespace-insensitive)")
    parser.add_argument("--judge", default=None, help="model spec of a judge that compares old and new answers")
    parser.add_argument("--prices", default=None, help="prices JSON file (costs are null without it)")
    parser.add_argument("--concurrency", type=int, default=1, help="parallel calls (1 to 16, default 1)")
    parser.add_argument("--timeout", type=float, default=60.0, help="seconds per request (default 60)")
    parser.add_argument("--retries", type=int, default=2, help="extra attempts on 429/5xx/network errors")
    parser.add_argument("--save-old", default=None, help="write the old side's answers to this capture file")
    parser.add_argument("--save-new", default=None, help="write the new side's answers to this capture file")
    parser.add_argument("--drop-rejected-params", action="store_true",
                        help="leave out request parameters the new model is known to reject "
                             "(recorded in the report); default is to report them as a blocking FAIL")
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code not in (0, None) else 0
    try:
        _check_run_opts(args.concurrency, args.timeout, args.retries)
        if not (math.isfinite(args.threshold) and 0 <= args.threshold <= 1):
            raise ToolError("--threshold must be from 0 to 1")
        if not (math.isfinite(args.max_length_ratio) and args.max_length_ratio >= 1):
            raise ToolError("--max-length-ratio must be 1 or more")
        settings = Settings(args.threshold, args.max_length_ratio, args.require_same_as_old)
        ps = load_prompts(args.prompts)
        prices = load_prices(args.prices) if args.prices else None
        old = make_adapter(args.old, retries=args.retries, timeout=args.timeout)
        new = make_adapter(args.new, retries=args.retries, timeout=args.timeout,
                           drop_rejected_params=args.drop_rejected_params)
        parameters = param_section(ps, args.new, args.drop_rejected_params)
        for line in paramcheck.format_findings(parameters["findings"]):
            print(line, file=sys.stderr)
        judge = make_adapter(args.judge, retries=args.retries, timeout=args.timeout) if args.judge else None
        out_dir = Path(args.out_dir).expanduser()
        save_old = Path(args.save_old).expanduser() if args.save_old else None
        save_new = Path(args.save_new).expanduser() if args.save_new else None
        for target in (save_old, save_new):
            if target is not None:
                _check_writable(target, False)
        if save_old and save_new and save_old.resolve() == save_new.resolve():
            raise ToolError("--save-old and --save-new must be different files")

        old_res = _run(old, ps.prompts, args.concurrency)
        new_res = _run(new, ps.prompts, args.concurrency)
        judge_res: dict[int, CallResult] = {}
        if judge is not None:
            pending = [i for i in range(len(ps.prompts))
                       if old_res[i].error is None and new_res[i].error is None]
            judge_prompts = [_judge_prompt(ps.prompts[i], old_res[i].output, new_res[i].output)
                             for i in pending]
            for i, result in zip(pending, _run(judge, judge_prompts, args.concurrency)):
                judge_res[i] = result

        notes: list[str] = []
        for label, adapter in (("old", old), ("new", new)):
            if isinstance(adapter, ReplayAdapter):
                notes.append(f"the {label} side was replayed offline from capture file {adapter.name}; "
                             "no model was called for it")
        if judge is not None:
            notes.append("judge verdicts come from the judge model's reply; a garbled reply counts as a judge error, not a fail")
        if prices is None:
            notes.append("no --prices file was given, so costs are null")
        else:
            for label, adapter in (("old", old), ("new", new)):
                if _price_for(prices, adapter.redacted, adapter.provider, adapter.model) is None:
                    notes.append(f"no price for {adapter.redacted} ({label}); cost is null")
        if parameters["dropped"]:
            notes.append(f"{len(parameters['dropped'])} request parameter(s) were dropped for the new "
                         "model (--drop-rejected-params); its answers were made without them")
        if parameters["blocking"]:
            notes.append(f"{parameters['blocking']} request parameter(s) the new model rejects were "
                         "sent; the run is FAIL until they are removed or dropped")
        notes.extend(LIMIT_NOTES)
        payload = build_report(ps, old, new, judge, settings, old_res, new_res, judge_res,
                               prices, notes, parameters)
        entries = payload["results"]
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "regression.json").write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        (out_dir / "regression.md").write_text(render_markdown(payload, entries), encoding="utf-8")
        if save_old:
            _write_capture(save_old, _capture_header(ps, old), _capture_records(ps, old, old_res), False)
        if save_new:
            _write_capture(save_new, _capture_header(ps, new, parameters), _capture_records(ps, new, new_res), False)
    except (ToolError, OSError) as e:
        _fail_text(e)
        return 2
    except Exception as e:  # never a traceback: it could carry a key
        print(f"error: {_fatal_line(e)}", file=sys.stderr)
        return 2
    s = payload["summary"]
    print(f"{s['result']}: {s['passed']} of {s['prompts']} prompts passed "
          f"(pass rate {s['pass_rate']:.4f}, threshold {s['threshold']:g}); "
          f"{s['regressions']} regression(s). Reports: {out_dir}")
    return 0 if s["result"] == "PASS" else 1


USAGE = "usage: regress.py capture|compare [options]  (or migkit.py capture|compare)"


if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in ("capture", "compare"):
        print(USAGE, file=sys.stderr)
        sys.exit(2)
    handler = main_capture if sys.argv[1] == "capture" else main_compare
    sys.exit(handler(sys.argv[2:]))
