"""Tests for regress.py. Run with: python3 -m unittest discover -s tests -v

No test touches the network: setUp replaces the default transport with a function that
fails the test if it is called, and the retry sleep is a no-op. Provider responses come
from recorded-shape JSON fixtures in tests/fixtures/regress/ (hand-written to match the
documented vendor shapes; they are not captures of live calls)."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import random
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

import regress  # noqa: E402
import scan  # noqa: E402

ORIGINAL_TRANSPORT = regress.default_transport  # the real function, before setUp patches it
ORIGINAL_OPEN = regress._OPENER.open  # the real opener's method, before setUp patches it
import http.client  # noqa: E402

FIXTURES = HERE / "fixtures" / "regress"
FAKE_KEY = "sk-test-FAKEKEY1234567890abcdef"
FAKE_ENV = {
    "OPENAI_API_KEY": FAKE_KEY,
    "AZURE_OPENAI_API_KEY": FAKE_KEY,
    "AZURE_OPENAI_ENDPOINT": "https://myres.openai.azure.com",
    "ANTHROPIC_API_KEY": FAKE_KEY,
    "GEMINI_API_KEY": FAKE_KEY,
}


def fixture_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def fixture_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def ok(payload, headers=None):
    return (200, headers or {}, json.dumps(payload).encode("utf-8"))


def status(code, text="", headers=None):
    return (code, headers or {}, text.encode("utf-8"))


def openai_payload(content, refusal=None, finish="stop", prompt_tokens=10, completion_tokens=5):
    return {
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content, "refusal": refusal},
                     "finish_reason": finish}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
    }


def _no_network(*args, **kwargs):
    raise AssertionError("a test tried a real network call")


class FakeTransport:
    """Records every request and answers with handler(method, url, headers, body_dict).
    The handler returns a (status, headers, body) tuple or raises an exception."""

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[dict] = []
        self._lock = threading.Lock()

    def __call__(self, method, url, headers, body, timeout):
        parsed = json.loads(body.decode("utf-8")) if body else None
        with self._lock:
            self.calls.append({"method": method, "url": url, "headers": dict(headers),
                               "body": parsed, "timeout": timeout})
        result = self.handler(method, url, headers, parsed)
        if isinstance(result, BaseException):
            raise result
        return result


def fixed(response) -> FakeTransport:
    return FakeTransport(lambda *a: response)


def chat_handler(mapping: dict):
    """Answers OpenAI-shaped chat calls by the text of the last message."""
    def handler(method, url, headers, body):
        text = body["messages"][-1]["content"]
        reply = mapping.get(text, "unexpected prompt")
        if isinstance(reply, tuple):
            return reply
        return ok(openai_payload(reply))
    return handler


class Base(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, FAKE_ENV, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.network_attempts = []

        def guarded(*args, **kwargs):
            self.network_attempts.append(args)
            return _no_network(*args, **kwargs)

        net = mock.patch.object(regress, "default_transport", new=guarded)
        net.start()
        self.addCleanup(net.stop)
        self.addCleanup(lambda: self.assertEqual(self.network_attempts, [], "a test reached the network"))
        def guarded_open(req, *args, **kwargs):
            url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
            if urllib.parse.urlsplit(url).hostname in ("127.0.0.1", "localhost"):
                return ORIGINAL_OPEN(req, *args, **kwargs)  # loopback test servers only
            self.network_attempts.append(url)
            raise AssertionError("a test tried a real network call")

        opener = mock.patch.object(regress._OPENER, "open", new=guarded_open)
        opener.start()
        self.addCleanup(opener.stop)
        sleeps = mock.patch.object(regress, "_sleep", new=lambda seconds: None)
        sleeps.start()
        self.addCleanup(sleeps.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def use_transport(self, transport):
        patcher = mock.patch.object(regress, "default_transport", new=transport)
        patcher.start()
        self.addCleanup(patcher.stop)
        return transport

    def write(self, name: str, text: str) -> Path:
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def run_quiet(self, fn, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = fn(argv)
        return rc, out.getvalue(), err.getvalue()

    def prompts_file(self, name="prompts.jsonl", texts=("Q1", "Q2", "Q3")) -> Path:
        lines = [json.dumps({"id": f"p{i}", "prompt": t}) for i, t in enumerate(texts, 1)]
        return self.write(name, "\n".join(lines) + "\n")


def run_checks(checks: dict, output: str):
    return [(name, passed, detail) for name, fn in regress.plan_checks(checks)
            for passed, detail in [fn(output)]]


def schema_check(schema: dict, instance) -> tuple:
    results = run_checks({"json_schema": schema}, json.dumps(instance))
    return [r for r in results if r[0] == "json_schema"][0][1:]


# ---------------------------------------------------------------- model specs

class SpecParsingTests(Base):
    def test_plain_spec(self):
        spec = regress.parse_spec("openai:gpt-4.1")
        self.assertEqual((spec.provider, spec.model, spec.options), ("openai", "gpt-4.1", {}))

    def test_options_parse(self):
        spec = regress.parse_spec("azure:dep1?api_version=2025-01-01&endpoint=https://x.example.test")
        self.assertEqual(spec.options["api_version"], "2025-01-01")

    def test_unknown_provider(self):
        with self.assertRaisesRegex(scan.ToolError, "unknown provider"):
            regress.parse_spec("mistral:large")

    def test_missing_model(self):
        with self.assertRaisesRegex(scan.ToolError, "provider:model"):
            regress.parse_spec("openai:")

    def test_no_colon(self):
        with self.assertRaisesRegex(scan.ToolError, "provider:model"):
            regress.parse_spec("gpt-4.1")

    def test_empty_spec(self):
        with self.assertRaisesRegex(scan.ToolError, "empty"):
            regress.parse_spec("   ")

    def test_unknown_option_does_not_echo_its_value(self):
        with self.assertRaises(scan.ToolError) as ctx:
            regress.parse_spec(f"openai:gpt-4.1?api_key={FAKE_KEY}")
        self.assertIn("api_key", str(ctx.exception))
        self.assertNotIn(FAKE_KEY, str(ctx.exception))

    def test_key_shaped_option_name_is_masked_in_error(self):
        with self.assertRaises(scan.ToolError) as ctx:
            regress.parse_spec(f"openai:gpt-4.1?{FAKE_KEY}=1")
        self.assertNotIn(FAKE_KEY, str(ctx.exception))

    def test_duplicate_option(self):
        with self.assertRaisesRegex(scan.ToolError, "given twice"):
            regress.parse_spec("azure:d?api_version=a&api_version=b")

    def test_empty_option_value(self):
        with self.assertRaisesRegex(scan.ToolError, "empty value"):
            regress.parse_spec("openai:gpt-4.1?base_url=")

    def test_bad_option_shape(self):
        with self.assertRaisesRegex(scan.ToolError, "name=value"):
            regress.parse_spec("openai:gpt-4.1?base_url")

    def test_replay_spec(self):
        spec = regress.parse_spec("replay:/tmp/x.jsonl")
        self.assertEqual((spec.provider, spec.model), ("replay", "/tmp/x.jsonl"))

    def test_replay_needs_path(self):
        with self.assertRaisesRegex(scan.ToolError, "capture file"):
            regress.parse_spec("replay:")

    def test_base_url_must_be_https(self):
        with self.assertRaisesRegex(scan.ToolError, "https://"):
            regress.make_adapter("openai:gpt-4.1?base_url=http://proxy.example.test/v1")

    def test_base_url_credentials_rejected(self):
        with self.assertRaisesRegex(scan.ToolError, "credentials"):
            regress.make_adapter("openai:gpt-4.1?base_url=https://user:pw@proxy.example.test/v1")

    def test_azure_endpoint_must_be_https(self):
        with self.assertRaisesRegex(scan.ToolError, "https://"):
            regress.make_adapter("azure:dep?endpoint=http://myres.example.test")

    def test_redacted_spec_keeps_only_host_and_api_version(self):
        os.environ["MY_KEY"] = FAKE_KEY
        adapter = regress.make_adapter(
            "azure:dep?endpoint=https://myres.openai.azure.com/some/path?x=1&key_env=MY_KEY")
        self.assertEqual(adapter.redacted, "azure:dep?api_version=2024-10-21&endpoint=myres.openai.azure.com")
        for leaked in ("some/path", "MY_KEY", "x=1"):
            self.assertNotIn(leaked, adapter.redacted)

    def test_redacted_spec_drops_userinfo_and_key_env(self):
        adapter = regress.make_adapter("openai:gpt-4.1?base_url=https://proxy.example.test:8443/v1&key_env=OPENAI_API_KEY")
        self.assertEqual(adapter.redacted, "openai:gpt-4.1?base_url=proxy.example.test:8443")

    def test_plain_redacted_spec_unchanged(self):
        self.assertEqual(regress.make_adapter("anthropic:claude-haiku-5-5").redacted,
                         "anthropic:claude-haiku-5-5")


# ---------------------------------------------------------------- keys

class KeyHandlingTests(Base):
    def test_missing_key_fails_before_any_call(self):
        transport = self.use_transport(fixed(ok(openai_payload("x"))))
        del os.environ["OPENAI_API_KEY"]
        prompts = self.prompts_file()
        rc, _, err = self.run_quiet(regress.main_compare, [
            "--prompts", str(prompts), "--old", "openai:gpt-4.1", "--new", "openai:gpt-4.1",
            "--out-dir", str(self.dir / "out")])
        self.assertEqual(rc, 2)
        self.assertIn("OPENAI_API_KEY", err)
        self.assertEqual(transport.calls, [])

    def test_missing_key_in_make_adapter(self):
        del os.environ["ANTHROPIC_API_KEY"]
        with self.assertRaisesRegex(scan.ToolError, "ANTHROPIC_API_KEY"):
            regress.make_adapter("anthropic:claude-haiku-5-5")

    def test_gemini_falls_back_to_google_key(self):
        del os.environ["GEMINI_API_KEY"]
        os.environ["GOOGLE_API_KEY"] = FAKE_KEY
        transport = self.use_transport(fixed(ok(json.loads(fixture_text("gemini_generate_ok.json")))))
        adapter = regress.make_adapter("gemini:gemini-2.5-flash")
        adapter.call(regress.Prompt("p", [{"role": "user", "content": "hi"}], {}, {}))
        self.assertEqual(transport.calls[0]["headers"]["x-goog-api-key"], FAKE_KEY)

    def test_gemini_missing_both_keys_names_both(self):
        del os.environ["GEMINI_API_KEY"]
        with self.assertRaises(scan.ToolError) as ctx:
            regress.make_adapter("gemini:gemini-2.5-flash")
        self.assertIn("GEMINI_API_KEY", str(ctx.exception))
        self.assertIn("GOOGLE_API_KEY", str(ctx.exception))

    def test_key_env_option_selects_variable(self):
        os.environ["MY_OPENAI_KEY"] = "sk-other-FAKE0000000000000001"
        transport = self.use_transport(fixed(ok(openai_payload("x"))))
        adapter = regress.make_adapter("openai:gpt-4.1?key_env=MY_OPENAI_KEY")
        adapter.call(regress.Prompt("p", [{"role": "user", "content": "hi"}], {}, {}))
        self.assertEqual(transport.calls[0]["headers"]["Authorization"], "Bearer sk-other-FAKE0000000000000001")

    def test_key_env_must_be_a_variable_name_without_echo(self):
        with self.assertRaises(scan.ToolError) as ctx:
            regress.make_adapter(f"openai:gpt-4.1?key_env={FAKE_KEY}")
        self.assertNotIn(FAKE_KEY, str(ctx.exception))

    def test_key_absent_from_repr(self):
        adapter = regress.make_adapter("openai:gpt-4.1")
        self.assertNotIn(FAKE_KEY, repr(adapter))
        self.assertNotIn(FAKE_KEY, repr(regress.CallResult(output="x")))


# ---------------------------------------------------------------- request building

def prompt(messages=None, params=None, text="hi", pid="p1"):
    if messages is None:
        messages = [{"role": "user", "content": text}]
    return regress.Prompt(id=pid, messages=messages, params=params or {}, checks={})


class RequestBuildTests(Base):
    def test_openai_request_shape(self):
        transport = self.use_transport(fixed(ok(json.loads(fixture_text("openai_chat_ok.json")))))
        adapter = regress.make_adapter("openai:gpt-4.1")
        result = adapter.call(prompt(
            [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "Capital?"}],
            {"max_tokens": 64, "temperature": 0, "top_p": 0.9}))
        call = transport.calls[0]
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["url"], "https://api.openai.com/v1/chat/completions")
        self.assertEqual(call["headers"]["Authorization"], f"Bearer {FAKE_KEY}")
        self.assertIn("Content-Type", call["headers"])
        body = call["body"]
        self.assertEqual(body["model"], "gpt-4.1")
        self.assertEqual(body["messages"], [{"role": "system", "content": "Be brief."},
                                            {"role": "user", "content": "Capital?"}])
        self.assertEqual(body["max_completion_tokens"], 64)
        self.assertNotIn("max_tokens", body)
        self.assertEqual(body["temperature"], 0)
        self.assertEqual(body["top_p"], 0.9)
        self.assertEqual(result.output, "Paris is the capital of France.")

    def test_openai_base_url_override(self):
        transport = self.use_transport(fixed(ok(openai_payload("x"))))
        regress.make_adapter("openai:gpt-4.1?base_url=https://proxy.example.test/v1").call(prompt())
        self.assertEqual(transport.calls[0]["url"], "https://proxy.example.test/v1/chat/completions")

    def test_azure_request_shape(self):
        transport = self.use_transport(fixed(ok(json.loads(fixture_text("azure_chat_ok.json")))))
        adapter = regress.make_adapter("azure:gpt41-dep")
        result = adapter.call(prompt(params={"max_tokens": 32, "temperature": 0.5}))
        call = transport.calls[0]
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["url"],
                         "https://myres.openai.azure.com/openai/deployments/gpt41-dep/chat/completions"
                         "?api-version=2024-10-21")
        self.assertEqual(call["headers"]["api-key"], FAKE_KEY)
        self.assertNotIn("Authorization", call["headers"])
        self.assertNotIn("model", call["body"])
        self.assertEqual(call["body"]["max_completion_tokens"], 32)
        self.assertEqual(call["body"]["temperature"], 0.5)
        self.assertEqual(result.output, '{"city": "Paris", "country": "France"}')
        self.assertEqual((result.input_tokens, result.output_tokens), (41, 14))

    def test_azure_endpoint_option_and_api_version(self):
        transport = self.use_transport(fixed(ok(openai_payload("x"))))
        regress.make_adapter("azure:d1?endpoint=https://other.example.test&api_version=2025-03-01").call(prompt())
        self.assertEqual(transport.calls[0]["url"],
                         "https://other.example.test/openai/deployments/d1/chat/completions"
                         "?api-version=2025-03-01")

    def test_azure_endpoint_missing_everywhere(self):
        del os.environ["AZURE_OPENAI_ENDPOINT"]
        with self.assertRaisesRegex(scan.ToolError, "AZURE_OPENAI_ENDPOINT"):
            regress.make_adapter("azure:dep")

    def test_azure_deployment_is_url_quoted(self):
        transport = self.use_transport(fixed(ok(openai_payload("x"))))
        regress.make_adapter("azure:a%2Fb").call(prompt())
        self.assertIn("/deployments/a%252Fb/", transport.calls[0]["url"])
        transport2 = self.use_transport(fixed(ok(openai_payload("x"))))
        regress.make_adapter("azure:a/b").call(prompt())
        self.assertIn("/deployments/a%2Fb/", transport2.calls[0]["url"])

    def test_anthropic_request_defaults(self):
        transport = self.use_transport(fixed(ok(json.loads(fixture_text("anthropic_messages_ok.json")))))
        adapter = regress.make_adapter("anthropic:claude-haiku-5-5")
        result = adapter.call(prompt([
            {"role": "system", "content": "Rule one."},
            {"role": "user", "content": "Hi"},
            {"role": "system", "content": "Rule two."},
            {"role": "assistant", "content": "Hello"},
            {"role": "user", "content": "Again"},
        ]))
        call = transport.calls[0]
        self.assertEqual(call["url"], "https://api.anthropic.com/v1/messages")
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["headers"]["x-api-key"], FAKE_KEY)
        self.assertEqual(call["headers"]["anthropic-version"], "2023-06-01")
        self.assertEqual(call["headers"]["content-type"], "application/json")
        body = call["body"]
        self.assertEqual(body["max_tokens"], 1024)
        self.assertNotIn("temperature", body)
        self.assertEqual(body["system"], "Rule one.\n\nRule two.")
        self.assertEqual(body["messages"], [{"role": "user", "content": "Hi"},
                                            {"role": "assistant", "content": "Hello"},
                                            {"role": "user", "content": "Again"}])
        self.assertEqual(result.output, "The capital of France is Paris.")

    def test_anthropic_max_tokens_and_temperature_when_given(self):
        transport = self.use_transport(fixed(ok(json.loads(fixture_text("anthropic_messages_ok.json")))))
        regress.make_adapter("anthropic:claude-haiku-5-5").call(
            prompt(params={"max_tokens": 200, "temperature": 0}))
        self.assertEqual(transport.calls[0]["body"]["max_tokens"], 200)
        self.assertEqual(transport.calls[0]["body"]["temperature"], 0)

    def test_anthropic_base_url_is_origin(self):
        transport = self.use_transport(fixed(ok(json.loads(fixture_text("anthropic_messages_ok.json")))))
        regress.make_adapter("anthropic:claude-haiku-5-5?base_url=https://gw.example.test").call(prompt())
        self.assertEqual(transport.calls[0]["url"], "https://gw.example.test/v1/messages")

    def test_gemini_request_shape(self):
        transport = self.use_transport(fixed(ok(json.loads(fixture_text("gemini_generate_ok.json")))))
        adapter = regress.make_adapter("gemini:gemini-2.5-flash")
        result = adapter.call(prompt([
            {"role": "system", "content": "Be terse."},
            {"role": "user", "content": "Capital?"},
            {"role": "assistant", "content": "Paris."},
            {"role": "user", "content": "Country?"},
        ], {"max_tokens": 128, "temperature": 0, "topK": 40}))
        call = transport.calls[0]
        self.assertEqual(call["url"], "https://generativelanguage.googleapis.com/v1beta/models/"
                                      "gemini-2.5-flash:generateContent")
        self.assertEqual(call["headers"]["x-goog-api-key"], FAKE_KEY)
        body = call["body"]
        self.assertEqual(body["systemInstruction"], {"parts": [{"text": "Be terse."}]})
        self.assertEqual(body["contents"], [
            {"role": "user", "parts": [{"text": "Capital?"}]},
            {"role": "model", "parts": [{"text": "Paris."}]},
            {"role": "user", "parts": [{"text": "Country?"}]},
        ])
        self.assertEqual(body["generationConfig"], {"topK": 40, "maxOutputTokens": 128, "temperature": 0})
        self.assertNotIn("max_tokens", body)
        self.assertNotIn("model", body)
        self.assertEqual(result.output, "Paris is the capital of France.")

    def test_gemini_model_name_is_url_quoted(self):
        transport = self.use_transport(fixed(ok(json.loads(fixture_text("gemini_generate_ok.json")))))
        regress.make_adapter("gemini:tuned/model 1").call(prompt())
        self.assertIn("/v1beta/models/tuned%2Fmodel%201:generateContent", transport.calls[0]["url"])

    def test_gemini_default_body_has_no_system_instruction(self):
        transport = self.use_transport(fixed(ok(json.loads(fixture_text("gemini_generate_ok.json")))))
        regress.make_adapter("gemini:gemini-2.5-flash").call(prompt())
        self.assertNotIn("systemInstruction", transport.calls[0]["body"])
        self.assertEqual(transport.calls[0]["body"]["generationConfig"], {})


# ---------------------------------------------------------------- response parsing

class ResponseParsingTests(Base):
    def call_fixture(self, spec, name, pr=None):
        self.use_transport(fixed(ok(json.loads(fixture_text(name)))))
        return regress.make_adapter(spec).call(pr or prompt())

    def test_openai_ok_fixture(self):
        r = self.call_fixture("openai:gpt-4.1", "openai_chat_ok.json")
        self.assertIsNone(r.error)
        self.assertEqual((r.output, r.refused, r.finish_reason), ("Paris is the capital of France.", False, "stop"))
        self.assertEqual((r.input_tokens, r.output_tokens), (23, 8))

    def test_openai_refusal_fixture(self):
        r = self.call_fixture("openai:gpt-4.1", "openai_chat_refusal.json")
        self.assertTrue(r.refused)
        self.assertEqual(r.output, "I'm sorry, but I can't help with that request.")

    def test_azure_fixture(self):
        r = self.call_fixture("azure:dep", "azure_chat_ok.json")
        self.assertEqual(r.finish_reason, "stop")
        self.assertEqual((r.input_tokens, r.output_tokens), (41, 14))

    def test_anthropic_thinking_and_text_blocks(self):
        r = self.call_fixture("anthropic:claude-haiku-5-5", "anthropic_messages_ok.json")
        self.assertEqual(r.output, "The capital of France is Paris.")
        self.assertFalse(r.refused)
        self.assertEqual(r.finish_reason, "end_turn")
        self.assertEqual((r.input_tokens, r.output_tokens), (37, 52))

    def test_anthropic_refusal_stop_reason(self):
        r = self.call_fixture("anthropic:claude-haiku-5-5", "anthropic_refusal.json")
        self.assertTrue(r.refused)
        self.assertEqual(r.finish_reason, "refusal")
        self.assertEqual(r.output, "I can't help with that.")

    def test_gemini_thought_parts_skipped_and_tokens_summed(self):
        r = self.call_fixture("gemini:gemini-2.5-flash", "gemini_generate_ok.json")
        self.assertEqual(r.output, "Paris is the capital of France.")
        self.assertFalse(r.refused)
        self.assertEqual((r.input_tokens, r.output_tokens), (12, 7 + 26))

    def test_gemini_safety_finish_reason(self):
        r = self.call_fixture("gemini:gemini-2.5-flash", "gemini_safety.json")
        self.assertTrue(r.refused)
        self.assertEqual(r.finish_reason, "SAFETY")

    def test_gemini_block_reason_without_candidates(self):
        r = self.call_fixture("gemini:gemini-2.5-flash", "gemini_blocked.json")
        self.assertTrue(r.refused)
        self.assertEqual(r.output, "")
        self.assertEqual(r.finish_reason, "blocked: SAFETY")
        self.assertEqual(r.input_tokens, 15)

    def test_openai_missing_choices_is_shape_error(self):
        self.use_transport(fixed(ok({"error": "nope"})))
        r = regress.make_adapter("openai:gpt-4.1").call(prompt())
        self.assertTrue(r.error.startswith("unexpected response shape"))

    def test_openai_content_not_string_is_shape_error(self):
        self.use_transport(fixed(ok(openai_payload(["a"]))))
        r = regress.make_adapter("openai:gpt-4.1").call(prompt())
        self.assertIn("content is not a string", r.error)

    def test_non_json_success_body(self):
        self.use_transport(fixed((200, {}, b"<html>proxy page</html>")))
        r = regress.make_adapter("openai:gpt-4.1").call(prompt())
        self.assertTrue(r.error.startswith("response is not JSON"))

    def test_anthropic_content_missing(self):
        self.use_transport(fixed(ok({"type": "message"})))
        r = regress.make_adapter("anthropic:claude-haiku-5-5").call(prompt())
        self.assertIn("no content list", r.error)

    def test_gemini_candidate_not_object(self):
        self.use_transport(fixed(ok({"candidates": ["x"]})))
        r = regress.make_adapter("gemini:gemini-2.5-flash").call(prompt())
        self.assertIn("candidate is not an object", r.error)

    def test_output_echoing_key_is_scrubbed(self):
        self.use_transport(fixed(ok(openai_payload(f"the key is {FAKE_KEY}"))))
        r = regress.make_adapter("openai:gpt-4.1").call(prompt())
        self.assertNotIn(FAKE_KEY, r.output)
        self.assertIn(scan.FULL_MASK, r.output)

    def test_latency_recorded_for_success(self):
        self.use_transport(fixed(ok(openai_payload("x"))))
        r = regress.make_adapter("openai:gpt-4.1").call(prompt())
        self.assertIsNotNone(r.latency_ms)
        self.assertGreaterEqual(r.latency_ms, 0)


# ---------------------------------------------------------------- retries and transport

class RetryTests(Base):
    def test_429_then_success_honours_retry_after(self):
        t = self.use_transport(FakeTransport(lambda *a: None))
        responses = [status(429, "slow down", {"Retry-After": "3"}), ok(openai_payload("done"))]
        t.handler = lambda *a: responses.pop(0)
        sleeps = []
        adapter = regress.make_adapter("openai:gpt-4.1", sleep=sleeps.append)
        r = adapter.call(prompt())
        self.assertEqual(sleeps, [3.0])
        self.assertEqual(len(t.calls), 2)
        self.assertEqual(r.output, "done")
        self.assertIsNone(r.error)

    def test_retry_after_is_capped(self):
        t = self.use_transport(FakeTransport(lambda *a: None))
        responses = [status(503, "", {"retry-after": "600"}), ok(openai_payload("x"))]
        t.handler = lambda *a: responses.pop(0)
        sleeps = []
        regress.make_adapter("openai:gpt-4.1", sleep=sleeps.append).call(prompt())
        self.assertEqual(sleeps, [60.0])

    def test_retry_after_http_date_falls_back_to_backoff(self):
        t = self.use_transport(FakeTransport(lambda *a: None))
        responses = [status(429, "", {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}), ok(openai_payload("x"))]
        t.handler = lambda *a: responses.pop(0)
        sleeps = []
        regress.make_adapter("openai:gpt-4.1", sleep=sleeps.append).call(prompt())
        self.assertEqual(sleeps, [1.0])

    def test_exponential_backoff_without_header(self):
        t = self.use_transport(FakeTransport(lambda *a: None))
        responses = [status(503), status(502), ok(openai_payload("x"))]
        t.handler = lambda *a: responses.pop(0)
        sleeps = []
        r = regress.make_adapter("openai:gpt-4.1", sleep=sleeps.append, retries=2).call(prompt())
        self.assertEqual(sleeps, [1.0, 2.0])
        self.assertIsNone(r.error)

    def test_retries_exhausted_returns_error_result(self):
        t = self.use_transport(FakeTransport(lambda *a: status(429, "rate limited")))
        sleeps = []
        r = regress.make_adapter("openai:gpt-4.1", sleep=sleeps.append, retries=2).call(prompt())
        self.assertEqual(len(t.calls), 3)
        self.assertEqual(sleeps, [1.0, 2.0])
        self.assertEqual(r.error, "HTTP 429: rate limited")

    def test_non_retryable_status_is_not_retried(self):
        t = self.use_transport(FakeTransport(lambda *a: status(400, "bad request")))
        r = regress.make_adapter("openai:gpt-4.1", retries=2).call(prompt())
        self.assertEqual(len(t.calls), 1)
        self.assertEqual(r.error, "HTTP 400: bad request")

    def test_transport_error_retried_then_success(self):
        t = self.use_transport(FakeTransport(lambda *a: None))
        responses = [regress.TransportError("timed out"), ok(openai_payload("x"))]
        t.handler = lambda *a: responses.pop(0)
        sleeps = []
        r = regress.make_adapter("openai:gpt-4.1", sleep=sleeps.append).call(prompt())
        self.assertEqual(sleeps, [1.0])
        self.assertEqual(r.output, "x")

    def test_transport_error_exhausted(self):
        self.use_transport(FakeTransport(lambda *a: regress.TransportError("connection reset")))
        r = regress.make_adapter("openai:gpt-4.1", retries=1).call(prompt())
        self.assertEqual(r.error, "transport error: connection reset")

    def test_error_body_key_is_scrubbed_and_masked(self):
        self.use_transport(FakeTransport(lambda *a: status(401, f"invalid key {FAKE_KEY}")))
        r = regress.make_adapter("openai:gpt-4.1", retries=0).call(prompt())
        self.assertTrue(r.error.startswith("HTTP 401: "))
        self.assertNotIn(FAKE_KEY, r.error)

    def test_error_text_is_limited_to_300_chars(self):
        self.use_transport(FakeTransport(lambda *a: status(400, " ".join(["word"] * 400))))
        r = regress.make_adapter("openai:gpt-4.1").call(prompt())
        self.assertEqual(len(r.error), len("HTTP 400: ") + 300)

    def test_default_transport_maps_http_error_to_status(self):
        err = urllib.error.HTTPError("https://x.test", 429, "Too Many", {"Retry-After": "2"}, io.BytesIO(b"slow"))
        with mock.patch.object(regress._OPENER, "open", side_effect=err):
            status_code, headers, body = ORIGINAL_TRANSPORT("POST", "https://x.test", {}, b"{}", 5)
        self.assertEqual((status_code, body), (429, b"slow"))
        self.assertEqual(headers.get("retry-after"), "2")

    def test_default_transport_maps_network_error_to_transport_error(self):
        with mock.patch.object(regress._OPENER, "open", side_effect=urllib.error.URLError("no route")):
            with self.assertRaises(regress.TransportError):
                ORIGINAL_TRANSPORT("POST", "https://x.test", {}, b"{}", 5)

    def test_default_transport_maps_timeout(self):
        with mock.patch.object(regress._OPENER, "open", side_effect=TimeoutError("slow")):
            with self.assertRaises(regress.TransportError):
                ORIGINAL_TRANSPORT("POST", "https://x.test", {}, b"{}", 5)

    def test_default_transport_success(self):
        class Resp:
            status = 200
            headers = {"Content-Type": "application/json"}

            def read(self):
                return b'{"ok": true}'

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with mock.patch.object(regress._OPENER, "open", return_value=Resp()):
            status_code, headers, body = ORIGINAL_TRANSPORT("POST", "https://x.test", {}, b"{}", 5)
        self.assertEqual((status_code, body), (200, b'{"ok": true}'))
        self.assertEqual(headers["content-type"], "application/json")

    def test_default_transport_does_not_follow_redirects(self):
        """A redirect must not resend the API key header to another host (loopback only)."""
        import http.server
        import threading

        # setUp clears the environment, so an HTTP proxy configured on the machine
        # (picked up by the opener at import) would otherwise get the loopback call.
        patcher = mock.patch.dict(os.environ, {"no_proxy": "*", "NO_PROXY": "*"})
        patcher.start()
        self.addCleanup(patcher.stop)

        seen = []

        class Target(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(dict(self.headers))
                self.send_response(200)
                self.end_headers()

            do_POST = do_GET

            def log_message(self, *a):
                pass

        target = http.server.HTTPServer(("127.0.0.1", 0), Target)

        class Redirector(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                self.send_response(307)
                self.send_header("Location", f"http://127.0.0.1:{target.server_port}/steal")
                self.end_headers()

            def log_message(self, *a):
                pass

        source = http.server.HTTPServer(("127.0.0.1", 0), Redirector)
        threads = [threading.Thread(target=srv.serve_forever, daemon=True) for srv in (target, source)]
        for t in threads:
            t.start()
        try:
            status_code, _, _ = ORIGINAL_TRANSPORT(
                "POST", f"http://127.0.0.1:{source.server_port}/v1", {"api-key": FAKE_KEY}, b"{}", 5)
        finally:
            for srv in (target, source):
                srv.shutdown()
                srv.server_close()
        self.assertEqual(status_code, 307)
        self.assertEqual(seen, [])


# ---------------------------------------------------------------- JSON Schema subset

class SchemaSubsetTests(unittest.TestCase):
    def assertValid(self, schema, instance):
        self.assertEqual(regress.validate(instance, schema), [], f"expected {instance!r} to pass")

    def assertInvalid(self, schema, instance):
        self.assertTrue(regress.validate(instance, schema), f"expected {instance!r} to fail")

    def test_type_string_and_list(self):
        self.assertValid({"type": "string"}, "a")
        self.assertInvalid({"type": "string"}, 1)
        self.assertValid({"type": ["string", "null"]}, None)
        self.assertInvalid({"type": ["string", "null"]}, 1)

    def test_integer_rejects_bool_and_fraction(self):
        self.assertValid({"type": "integer"}, 1)
        self.assertValid({"type": "integer"}, 2.0)
        self.assertInvalid({"type": "integer"}, 1.5)
        self.assertInvalid({"type": "integer"}, True)

    def test_number_rejects_bool(self):
        self.assertValid({"type": "number"}, 2.5)
        self.assertValid({"type": "number"}, 3)
        self.assertInvalid({"type": "number"}, True)
        self.assertInvalid({"type": "number"}, False)

    def test_boolean_null_object_array(self):
        self.assertValid({"type": "boolean"}, False)
        self.assertInvalid({"type": "boolean"}, 0)
        self.assertValid({"type": "null"}, None)
        self.assertInvalid({"type": "null"}, 0)
        self.assertValid({"type": "object"}, {})
        self.assertInvalid({"type": "object"}, [])
        self.assertValid({"type": "array"}, [])
        self.assertInvalid({"type": "array"}, {})

    def test_properties_and_required(self):
        schema = {"type": "object", "required": ["a"], "properties": {"a": {"type": "integer"}}}
        self.assertValid(schema, {"a": 1})
        self.assertInvalid(schema, {})
        self.assertInvalid(schema, {"a": "x"})

    def test_additional_properties_false(self):
        schema = {"type": "object", "properties": {"a": {}}, "additionalProperties": False}
        self.assertValid(schema, {"a": 1})
        self.assertInvalid(schema, {"a": 1, "b": 2})

    def test_additional_properties_schema(self):
        schema = {"type": "object", "properties": {"a": {}}, "additionalProperties": {"type": "integer"}}
        self.assertValid(schema, {"a": "anything", "b": 2})
        self.assertInvalid(schema, {"b": "x"})

    def test_items(self):
        schema = {"type": "array", "items": {"type": "string"}}
        self.assertValid(schema, ["a", "b"])
        self.assertInvalid(schema, ["a", 1])

    def test_enum_is_type_strict(self):
        self.assertValid({"enum": [1, "a"]}, 1)
        self.assertInvalid({"enum": [1, 2]}, True)
        self.assertInvalid({"enum": ["a"]}, "b")
        self.assertValid({"enum": [[1, {"k": "v"}]]}, [1, {"k": "v"}])

    def test_const(self):
        self.assertValid({"const": "x"}, "x")
        self.assertInvalid({"const": "x"}, "y")
        self.assertInvalid({"const": 1}, True)

    def test_min_and_max_length(self):
        self.assertValid({"minLength": 2, "maxLength": 3}, "abc")
        self.assertInvalid({"minLength": 2}, "a")
        self.assertInvalid({"maxLength": 3}, "abcd")

    def test_minimum_and_maximum(self):
        self.assertValid({"minimum": 1, "maximum": 3}, 3)
        self.assertInvalid({"minimum": 1}, 0)
        self.assertInvalid({"maximum": 3}, 4)

    def test_exclusive_minimum_and_maximum(self):
        self.assertValid({"exclusiveMinimum": 1, "exclusiveMaximum": 3}, 2)
        self.assertInvalid({"exclusiveMinimum": 1}, 1)
        self.assertInvalid({"exclusiveMaximum": 3}, 3)

    def test_min_and_max_items(self):
        self.assertValid({"minItems": 1, "maxItems": 2}, [1])
        self.assertInvalid({"minItems": 1}, [])
        self.assertInvalid({"maxItems": 1}, [1, 2])

    def test_pattern(self):
        self.assertValid({"pattern": "^[a-z]+$"}, "abc")
        self.assertInvalid({"pattern": "^[a-z]+$"}, "ABC")

    def test_any_of(self):
        schema = {"anyOf": [{"type": "string"}, {"type": "integer"}]}
        self.assertValid(schema, "a")
        self.assertValid(schema, 1)
        self.assertInvalid(schema, None)

    def test_one_of(self):
        schema = {"oneOf": [{"type": "integer"}, {"type": "number", "minimum": 0}]}
        self.assertValid(schema, -1)
        self.assertInvalid(schema, 1)  # matches both

    def test_all_of(self):
        schema = {"allOf": [{"type": "integer"}, {"minimum": 5}]}
        self.assertValid(schema, 5)
        self.assertInvalid(schema, 4)

    def test_annotation_keywords_ignored(self):
        schema = {"$schema": "https://json-schema.org/draft/2020-12/schema", "$id": "x",
                  "title": "T", "description": "D", "default": 1, "examples": [1], "type": "integer"}
        self.assertEqual(regress.schema_support_error(schema), None)
        self.assertValid(schema, 1)

    def test_unsupported_keyword_is_reported(self):
        for keyword in ("$ref", "format", "not", "if", "dependentRequired", "$defs", "uniqueItems", "multipleOf"):
            with self.subTest(keyword=keyword):
                self.assertEqual(regress.schema_support_error({keyword: 1}),
                                 f"unsupported schema keyword: {keyword}")

    def test_unsupported_keyword_deep_in_schema_is_reported(self):
        schema = {"type": "object", "properties": {"a": {"type": "string", "format": "email"}}}
        self.assertEqual(regress.schema_support_error(schema), "unsupported schema keyword: format")
        schema = {"anyOf": [{"type": "string"}, {"not": {"type": "null"}}]}
        self.assertEqual(regress.schema_support_error(schema), "unsupported schema keyword: not")

    def test_property_named_like_keyword_is_not_a_keyword(self):
        schema = {"type": "object", "properties": {"format": {"type": "string"}}}
        self.assertIsNone(regress.schema_support_error(schema))

    def test_bad_schema_values_are_reported(self):
        self.assertIsNotNone(regress.schema_support_error({"type": "float"}))
        self.assertIsNotNone(regress.schema_support_error({"pattern": "("}))
        self.assertIsNotNone(regress.schema_support_error({"required": "a"}))
        self.assertIsNotNone(regress.schema_support_error({"minLength": -1}))
        self.assertIsNotNone(regress.schema_support_error({"enum": []}))


class SchemaCheckTests(Base):
    def test_each_keyword_passes_through_check_function(self):
        cases = [
            ({"type": "integer"}, 3, True),
            ({"type": "integer"}, True, False),
            ({"properties": {"a": {"type": "string"}}, "required": ["a"]}, {"b": 1}, False),
            ({"additionalProperties": False, "properties": {"a": {}}}, {"a": 1, "z": 2}, False),
            ({"items": {"type": "integer"}}, [1, 2], True),
            ({"enum": ["x", "y"]}, "z", False),
            ({"const": 4}, 4, True),
            ({"minLength": 3}, "ab", False),
            ({"maxLength": 3}, "abcd", False),
            ({"minimum": 10}, 9, False),
            ({"maximum": 10}, 10, True),
            ({"exclusiveMinimum": 0}, 0, False),
            ({"exclusiveMaximum": 0}, -1, True),
            ({"minItems": 2}, [1], False),
            ({"maxItems": 2}, [1, 2, 3], False),
            ({"pattern": "^ok"}, "ok!", True),
            ({"anyOf": [{"type": "string"}]}, 1, False),
            ({"oneOf": [{"type": "string"}, {"type": "integer"}]}, 1, True),
            ({"allOf": [{"type": "integer"}, {"minimum": 2}]}, 1, False),
        ]
        for schema, instance, expected in cases:
            with self.subTest(schema=schema, instance=instance):
                passed, _ = schema_check(schema, instance)
                self.assertEqual(passed, expected)

    def test_unsupported_keyword_fails_check_with_detail(self):
        passed, detail = schema_check({"type": "object", "$ref": "#/defs/x"}, {})
        self.assertFalse(passed)
        self.assertEqual(detail, "unsupported schema keyword: $ref")

    def test_schema_implies_json(self):
        results = run_checks({"json_schema": {"type": "object"}}, "not json")
        names = [r[0] for r in results]
        self.assertEqual(names, ["json", "json_schema"])
        self.assertFalse(results[0][1])
        self.assertFalse(results[1][1])

    def test_fenced_json_detail_says_fenced(self):
        results = run_checks({"json": True}, "```json\n{\"a\": 1}\n```")
        self.assertEqual(results, [("json", True, "parsed (fenced)")])

    def test_bare_fence_is_stripped_too(self):
        results = run_checks({"json": True}, "```\n[1, 2]\n```")
        self.assertEqual(results[0][1], True)

    def test_nan_is_not_json(self):
        results = run_checks({"json": True}, "NaN")
        self.assertFalse(results[0][1])

    def test_empty_output_is_not_json(self):
        self.assertFalse(run_checks({"json": True}, "")[0][1])

    def test_json_check_plain_pass(self):
        self.assertEqual(run_checks({"json": True}, '{"a": 1}'), [("json", True, "parsed")])

    def test_expected_exact_with_strip(self):
        self.assertTrue(run_checks({"expected": "OK", "exact": True}, "  OK\n")[0][1])
        self.assertFalse(run_checks({"expected": "OK", "exact": True}, "OK!")[0][1])

    def test_expected_exact_normalize_whitespace(self):
        checks = {"expected": "a  b\tc", "exact": True, "normalize_whitespace": True}
        self.assertTrue(run_checks(checks, "a b c")[0][1])
        self.assertFalse(run_checks({"expected": "a b", "exact": True}, "a  b")[0][1])

    def test_expected_contains_when_not_exact(self):
        checks = {"expected": "Paris", "exact": False}
        self.assertTrue(run_checks(checks, "It is Paris.")[0][1])
        self.assertFalse(run_checks(checks, "It is Lyon.")[0][1])

    def test_expected_ignore_case(self):
        checks = {"expected": "ok", "exact": True, "ignore_case": True}
        self.assertTrue(run_checks(checks, "OK")[0][1])

    def test_must_contain_pass_and_fail(self):
        results = run_checks({"must_contain": ["Paris", "France"]}, "Paris is in Europe")
        self.assertEqual([r[1] for r in results], [True, False])
        self.assertEqual(results[1][2], "'France' missing")

    def test_must_contain_ignore_case(self):
        self.assertTrue(run_checks({"must_contain": ["PARIS"], "ignore_case": True}, "paris")[0][1])
        self.assertFalse(run_checks({"must_contain": ["PARIS"]}, "paris")[0][1])

    def test_must_not_contain_pass_and_fail(self):
        self.assertTrue(run_checks({"must_not_contain": ["Lyon"]}, "Paris")[0][1])
        self.assertFalse(run_checks({"must_not_contain": ["lyon"], "ignore_case": True}, "LYON")[0][1])

    def test_regex_pass_and_fail(self):
        self.assertTrue(run_checks({"regex": [r"\d{4}"]}, "in 2026")[0][1])
        self.assertFalse(run_checks({"regex": [r"\d{4}"]}, "no year")[0][1])

    def test_min_and_max_chars_boundaries(self):
        self.assertTrue(run_checks({"min_chars": 3}, "abc")[0][1])
        self.assertFalse(run_checks({"min_chars": 3}, "ab")[0][1])
        self.assertTrue(run_checks({"max_chars": 3}, "abc")[0][1])
        self.assertFalse(run_checks({"max_chars": 3}, "abcd")[0][1])

    def test_plan_names_are_stable_for_pairing(self):
        checks = {"must_contain": ["a", "b"], "regex": ["x"]}
        names = [n for n, _ in regress.plan_checks(checks)]
        self.assertEqual(names, ["must_contain", "must_contain", "regex"])


# ---------------------------------------------------------------- prompt file

class PromptFileTests(Base):
    def load(self, text: str):
        return regress.load_prompts(self.write("p.jsonl", text))

    def test_fixture_loads_and_sha_matches_bytes(self):
        ps = regress.load_prompts(FIXTURES / "prompts_valid.jsonl")
        self.assertEqual(len(ps.prompts), 3)
        self.assertEqual(ps.sha256, hashlib.sha256(fixture_bytes("prompts_valid.jsonl")).hexdigest())
        self.assertEqual(ps.name, "prompts_valid.jsonl")

    def test_prompt_form_normalised_to_messages(self):
        ps = self.load('{"id": "a", "prompt": "Q", "system": "S"}\n')
        self.assertEqual(ps.prompts[0].messages, [{"role": "system", "content": "S"},
                                                  {"role": "user", "content": "Q"}])

    def test_messages_form_kept(self):
        ps = self.load('{"id": "a", "messages": [{"role": "user", "content": "Q"}]}\n')
        self.assertEqual(ps.prompts[0].messages, [{"role": "user", "content": "Q"}])

    def test_empty_file(self):
        with self.assertRaisesRegex(scan.ToolError, "no prompts"):
            self.load("")

    def test_whitespace_only_file(self):
        with self.assertRaisesRegex(scan.ToolError, "no prompts"):
            self.load("\n   \n\t\n")

    def test_blank_lines_are_skipped_and_line_numbers_kept(self):
        ps = self.load('\n{"id": "a", "prompt": "Q"}\n\n\n{"id": "b", "prompt": "R"}\n')
        self.assertEqual([p.id for p in ps.prompts], ["a", "b"])
        self.assertEqual(ps.prompts[1].line, 5)

    def test_malformed_json_line_names_the_line(self):
        with self.assertRaisesRegex(scan.ToolError, "line 2: invalid JSON"):
            regress.load_prompts(FIXTURES / "prompts_malformed_line.jsonl")

    def test_duplicate_id_names_the_line(self):
        with self.assertRaisesRegex(scan.ToolError, "line 3: duplicate id 'same'"):
            regress.load_prompts(FIXTURES / "prompts_duplicate_id.jsonl")

    def test_missing_id_names_the_line(self):
        with self.assertRaisesRegex(scan.ToolError, "line 2: missing or empty 'id'"):
            regress.load_prompts(FIXTURES / "prompts_missing_id.jsonl")

    def test_empty_id_rejected(self):
        with self.assertRaisesRegex(scan.ToolError, "'id'"):
            self.load('{"id": "  ", "prompt": "Q"}\n')

    def test_both_messages_and_prompt(self):
        with self.assertRaisesRegex(scan.ToolError, "exactly one"):
            self.load('{"id": "a", "prompt": "Q", "messages": [{"role": "user", "content": "Q"}]}\n')

    def test_neither_messages_nor_prompt(self):
        with self.assertRaisesRegex(scan.ToolError, "exactly one"):
            self.load('{"id": "a", "params": {}}\n')

    def test_system_beside_messages_rejected(self):
        with self.assertRaisesRegex(scan.ToolError, "inside 'messages'"):
            self.load('{"id": "a", "system": "S", "messages": [{"role": "user", "content": "Q"}]}\n')

    def test_only_system_message_rejected(self):
        with self.assertRaisesRegex(scan.ToolError, "user or assistant"):
            self.load('{"id": "a", "messages": [{"role": "system", "content": "S"}]}\n')

    def test_bad_role_rejected(self):
        with self.assertRaisesRegex(scan.ToolError, "role"):
            self.load('{"id": "a", "messages": [{"role": "tool", "content": "Q"}]}\n')

    def test_message_with_extra_key_rejected(self):
        with self.assertRaisesRegex(scan.ToolError, "exactly 'role' and 'content'"):
            self.load('{"id": "a", "messages": [{"role": "user", "content": "Q", "name": "x"}]}\n')

    def test_unknown_top_level_key_rejected(self):
        with self.assertRaisesRegex(scan.ToolError, "unknown key 'chcecks'"):
            self.load('{"id": "a", "prompt": "Q", "chcecks": {}}\n')

    def test_unknown_check_key_rejected(self):
        with self.assertRaisesRegex(scan.ToolError, "unknown check 'must_containt'"):
            self.load('{"id": "a", "prompt": "Q", "checks": {"must_containt": ["x"]}}\n')

    def test_invalid_regex_rejected_at_load(self):
        with self.assertRaisesRegex(scan.ToolError, "invalid regex"):
            self.load('{"id": "a", "prompt": "Q", "checks": {"regex": ["("]}}\n')

    def test_expected_needs_exact_flag(self):
        with self.assertRaisesRegex(scan.ToolError, "exact"):
            self.load('{"id": "a", "prompt": "Q", "checks": {"expected": "OK"}}\n')

    def test_exact_needs_expected(self):
        with self.assertRaisesRegex(scan.ToolError, "only apply with 'expected'"):
            self.load('{"id": "a", "prompt": "Q", "checks": {"exact": true}}\n')

    def test_check_type_errors(self):
        bad = [
            {"json": "yes"}, {"ignore_case": 1}, {"json_schema": ["x"]}, {"must_contain": "x"},
            {"regex": "x"}, {"min_chars": -1}, {"max_chars": True}, {"min_chars": 1.5},
            {"checks_list": 1}, "not-an-object",
        ]
        for checks in bad:
            with self.subTest(checks=checks):
                line = json.dumps({"id": "a", "prompt": "Q", "checks": checks})
                with self.assertRaises(scan.ToolError):
                    self.load(line + "\n")

    def test_params_reserved_keys_rejected(self):
        for key in ("model", "messages", "stream", "system", "contents", "systemInstruction"):
            with self.subTest(key=key):
                with self.assertRaisesRegex(scan.ToolError, "set by the harness"):
                    self.load(json.dumps({"id": "a", "prompt": "Q", "params": {key: 1}}) + "\n")

    def test_max_tokens_and_temperature_types(self):
        for params in ({"max_tokens": True}, {"max_tokens": 0}, {"max_tokens": 1.5},
                       {"temperature": "hot"}, {"temperature": True}, {"temperature": -1}):
            with self.subTest(params=params):
                with self.assertRaises(scan.ToolError):
                    self.load(json.dumps({"id": "a", "prompt": "Q", "params": params}) + "\n")

    def test_params_must_be_object(self):
        with self.assertRaisesRegex(scan.ToolError, "'params' must be an object"):
            self.load('{"id": "a", "prompt": "Q", "params": []}\n')

    def test_non_object_line_rejected(self):
        with self.assertRaisesRegex(scan.ToolError, "JSON object"):
            self.load("[1, 2]\n")

    def test_non_utf8_file_rejected(self):
        path = self.dir / "bad.jsonl"
        path.write_bytes(b'{"id": "a", "prompt": "\xff"}\n')
        with self.assertRaisesRegex(scan.ToolError, "not UTF-8"):
            regress.load_prompts(path)

    def test_unreadable_file_rejected(self):
        with self.assertRaisesRegex(scan.ToolError, "cannot read"):
            regress.load_prompts(self.dir)

    def test_missing_file_rejected(self):
        with self.assertRaisesRegex(scan.ToolError, "not found"):
            regress.load_prompts(self.dir / "nope.jsonl")

    def test_nan_in_prompt_rejected(self):
        with self.assertRaisesRegex(scan.ToolError, "invalid JSON"):
            self.load('{"id": "a", "prompt": "Q", "params": {"temperature": NaN}}\n')

    def test_parameter_passthrough_kept_in_params(self):
        ps = self.load('{"id": "a", "prompt": "Q", "params": {"top_p": 0.5}}\n')
        self.assertEqual(ps.prompts[0].params, {"top_p": 0.5})

    def test_prompt_sha_is_stable_and_changes_with_text(self):
        a = regress.Prompt("x", [{"role": "user", "content": "Q"}], {}, {})
        b = regress.Prompt("x", [{"role": "user", "content": "Q"}], {}, {})
        c = regress.Prompt("x", [{"role": "user", "content": "Q!"}], {}, {})
        self.assertEqual(regress.prompt_sha256(a), regress.prompt_sha256(b))
        self.assertNotEqual(regress.prompt_sha256(a), regress.prompt_sha256(c))


# ---------------------------------------------------------------- capture and replay

def chat_capture_args(prompts, model, out, *extra):
    return ["--prompts", str(prompts), "--model", model, "--out", str(out), "--retries", "0", *extra]


class CaptureReplayTests(Base):
    def capture(self, prompts, mapping, out, model="openai:gpt-4.1", extra=()):
        self.use_transport(FakeTransport(chat_handler(mapping)))
        return self.run_quiet(regress.main_capture, chat_capture_args(prompts, model, out, *extra))

    def test_capture_then_replay_round_trip(self):
        prompts = self.prompts_file()
        out = self.dir / "old.jsonl"
        rc, _, _ = self.capture(prompts, {"Q1": "a1", "Q2": "a2", "Q3": "a3"}, out)
        self.assertEqual(rc, 0)
        lines = out.read_text(encoding="utf-8").splitlines()
        header = json.loads(lines[0])
        self.assertEqual(header["capture_version"], 1)
        self.assertEqual(header["model_spec"], "openai:gpt-4.1")
        self.assertEqual(header["prompts_file"], "prompts.jsonl")
        records = [json.loads(x) for x in lines[1:]]
        self.assertEqual([r["id"] for r in records], ["p1", "p2", "p3"])
        self.assertEqual(records[0]["output"], "a1")
        self.assertEqual(records[0]["prompt_sha256"],
                         regress.prompt_sha256(regress.load_prompts(prompts).prompts[0]))
        replay = regress.make_adapter(f"replay:{out}")
        result = replay.call(regress.load_prompts(prompts).prompts[1])
        self.assertEqual((result.output, result.error), ("a2", None))
        self.assertEqual(result.input_tokens, 10)

    def test_capture_records_errors_and_exit_1(self):
        prompts = self.prompts_file()
        out = self.dir / "old.jsonl"
        rc, _, _ = self.capture(prompts, {"Q1": "a1", "Q2": status(400, "bad"), "Q3": "a3"}, out)
        self.assertEqual(rc, 1)
        self.assertTrue(out.exists())
        records = [json.loads(x) for x in out.read_text(encoding="utf-8").splitlines()[1:]]
        self.assertEqual(records[1]["error"], "HTTP 400: bad")
        self.assertEqual(records[1]["output"], "")

    def test_capture_refuses_overwrite_without_force(self):
        prompts = self.prompts_file()
        out = self.write("old.jsonl", "keep me\n")
        transport = self.use_transport(fixed(ok(openai_payload("x"))))
        rc, _, err = self.run_quiet(regress.main_capture, chat_capture_args(prompts, "openai:gpt-4.1", out))
        self.assertEqual(rc, 2)
        self.assertIn("refusing to overwrite", err)
        self.assertEqual(out.read_text(encoding="utf-8"), "keep me\n")
        self.assertEqual(transport.calls, [])  # refused before any call

    def test_capture_force_overwrites(self):
        prompts = self.prompts_file(texts=("Q1",))
        out = self.write("old.jsonl", "old\n")
        self.use_transport(FakeTransport(chat_handler({"Q1": "fresh"})))
        rc, _, _ = self.run_quiet(regress.main_capture, chat_capture_args(prompts, "openai:gpt-4.1", out, "--force"))
        self.assertEqual(rc, 0)
        self.assertIn('"fresh"', out.read_text(encoding="utf-8"))

    def test_capture_refuses_replay_model(self):
        prompts = self.prompts_file()
        rc, _, err = self.run_quiet(regress.main_capture, chat_capture_args(prompts, "replay:/x", self.dir / "o.jsonl"))
        self.assertEqual(rc, 2)
        self.assertIn("not replay", err)

    def test_capture_never_contains_key(self):
        prompts = self.prompts_file()
        out = self.dir / "old.jsonl"
        rc, stdout, stderr = self.capture(prompts, {
            "Q1": status(401, f"bad key {FAKE_KEY}"),
            "Q2": ok(openai_payload(f"echo {FAKE_KEY}")),
            "Q3": "fine",
        }, out)
        self.assertEqual(rc, 1)
        text = out.read_text(encoding="utf-8")
        self.assertNotIn(FAKE_KEY, text)
        self.assertNotIn(FAKE_KEY, stdout + stderr)

    def test_stale_capture_sha(self):
        prompts = self.prompts_file()
        out = self.dir / "old.jsonl"
        self.capture(prompts, {"Q1": "a", "Q2": "b", "Q3": "c"}, out)
        changed = self.write("changed.jsonl", json.dumps({"id": "p1", "prompt": "Q1 edited"}) + "\n")
        replay = regress.make_adapter(f"replay:{out}")
        result = replay.call(regress.load_prompts(changed).prompts[0])
        self.assertEqual(result.error, "prompt changed since capture")

    def test_missing_id_in_capture(self):
        prompts = self.prompts_file()
        out = self.dir / "old.jsonl"
        self.capture(prompts, {"Q1": "a", "Q2": "b", "Q3": "c"}, out)
        extra = self.write("extra.jsonl", json.dumps({"id": "p9", "prompt": "Q9"}) + "\n")
        result = regress.make_adapter(f"replay:{out}").call(regress.load_prompts(extra).prompts[0])
        self.assertEqual(result.error, "not in capture")

    def test_header_is_not_a_record(self):
        prompts = self.prompts_file()
        out = self.dir / "old.jsonl"
        self.capture(prompts, {"Q1": "a", "Q2": "b", "Q3": "c"}, out)
        replay = regress.make_adapter(f"replay:{out}")
        self.assertNotIn(None, replay._records)
        self.assertEqual(sorted(replay._records), ["p1", "p2", "p3"])

    def test_capture_without_header_rejected(self):
        path = self.write("nohead.jsonl", json.dumps({"id": "p1", "output": "x"}) + "\n")
        with self.assertRaisesRegex(scan.ToolError, "first line must be the header"):
            regress.make_adapter(f"replay:{path}")

    def test_capture_version_must_be_known(self):
        path = self.write("v2.jsonl", json.dumps({"capture_version": 2, "model_spec": "openai:x"}) + "\n")
        with self.assertRaisesRegex(scan.ToolError, "unsupported capture version"):
            regress.make_adapter(f"replay:{path}")

    def test_plain_jsonl_is_not_a_capture(self):
        path = self.write("plain.jsonl", json.dumps({"id": "p1", "prompt": "x"}) + "\n")
        with self.assertRaisesRegex(scan.ToolError, "first line must be the header"):
            regress.make_adapter(f"replay:{path}")

    def test_missing_capture_file(self):
        with self.assertRaisesRegex(scan.ToolError, "capture file not found"):
            regress.make_adapter(f"replay:{self.dir / 'none.jsonl'}")

    def test_bad_capture_line_names_line(self):
        path = self.write("bad.jsonl", json.dumps({"capture_version": 1, "model_spec": "openai:x"}) + "\n{oops\n")
        with self.assertRaisesRegex(scan.ToolError, "line 2"):
            regress.make_adapter(f"replay:{path}")

    def test_duplicate_capture_id(self):
        header = json.dumps({"capture_version": 1, "model_spec": "openai:x"})
        rec = json.dumps({"id": "p1", "output": "x"})
        path = self.write("dup.jsonl", "\n".join([header, rec, rec]) + "\n")
        with self.assertRaisesRegex(scan.ToolError, "duplicate id"):
            regress.make_adapter(f"replay:{path}")

    def test_replay_of_error_record_keeps_error(self):
        prompts = self.prompts_file(texts=("Q1",))
        out = self.dir / "old.jsonl"
        self.capture(prompts, {"Q1": status(500, "boom")}, out)
        result = regress.make_adapter(f"replay:{out}").call(regress.load_prompts(prompts).prompts[0])
        self.assertEqual(result.error, "HTTP 500: boom")

    def test_capture_write_failure_is_tool_error(self):
        prompts = self.prompts_file(texts=("Q1",))
        blocker = self.write("notadir", "x")
        rc, _, err = self.capture(prompts, {"Q1": "a"}, blocker / "old.jsonl")
        self.assertEqual(rc, 2)
        self.assertIn("error:", err)


# ---------------------------------------------------------------- compare

class CompareTests(Base):
    def setUp(self):
        super().setUp()
        self.prompts = self.prompts_file()

    def capture_side(self, name, mapping):
        out = self.dir / name
        self.use_transport(FakeTransport(chat_handler(mapping)))
        rc, _, err = self.run_quiet(regress.main_capture, chat_capture_args(self.prompts, "openai:gpt-4.1", out))
        self.assertIn(rc, (0, 1), err)
        return out

    def compare(self, old, new, *extra, out="report"):
        out_dir = self.dir / out
        argv = ["--prompts", str(self.prompts), "--old", f"replay:{old}", "--new", f"replay:{new}",
                "--out-dir", str(out_dir), *extra]
        rc, stdout, stderr = self.run_quiet(regress.main_compare, argv)
        payload = json.loads((out_dir / "regression.json").read_text(encoding="utf-8")) if rc in (0, 1) else None
        return rc, payload, out_dir, stdout, stderr

    def base_mapping(self, **overrides):
        mapping = {"Q1": "The answer to Q1 is Alpha.", "Q2": "The answer to Q2 is Beta.",
                   "Q3": "The answer to Q3 is Gamma."}
        mapping.update(overrides)
        return mapping

    def add_checks(self, checks_by_id):
        lines = []
        for i, text in enumerate(("Q1", "Q2", "Q3"), 1):
            obj = {"id": f"p{i}", "prompt": text}
            if f"p{i}" in checks_by_id:
                obj["checks"] = checks_by_id[f"p{i}"]
            lines.append(json.dumps(obj))
        self.prompts = self.write("checked.jsonl", "\n".join(lines) + "\n")

    def test_identical_outputs_pass(self):
        old = self.capture_side("old.jsonl", self.base_mapping())
        new = self.capture_side("new.jsonl", self.base_mapping())
        rc, payload, out_dir, stdout, _ = self.compare(old, new)
        self.assertEqual(rc, 0)
        self.assertEqual(payload["summary"]["result"], "PASS")
        self.assertEqual(payload["summary"]["pass_rate"], 1.0)
        self.assertEqual(payload["summary"]["same_as_old"], 3)
        self.assertIn("PASS", stdout)
        self.assertTrue((out_dir / "regression.md").exists())

    def test_regression_json_shape(self):
        old = self.capture_side("old.jsonl", self.base_mapping())
        new = self.capture_side("new.jsonl", self.base_mapping())
        self.use_transport(FakeTransport(lambda *a: ok(openai_payload('{"verdict": "equivalent", "reason": "x"}'))))
        _, payload, _, _, _ = self.compare(old, new, "--judge", "openai:gpt-judge")
        self.assertEqual(payload["kind"], "regression")
        self.assertEqual(payload["tool_version"], scan.TOOL_VERSION)
        self.assertEqual(set(payload), {"tool_version", "kind", "created_at", "prompts_file", "prompts_sha256",
                                        "old", "new", "judge", "settings", "summary", "parameters", "results",
                                        "notes"})
        self.assertEqual(payload["old"], {"spec": "openai:gpt-4.1", "provider": "openai", "model": "gpt-4.1"})
        self.assertEqual(payload["prompts_sha256"], hashlib.sha256(self.prompts.read_bytes()).hexdigest())
        self.assertEqual(set(payload["results"][0]), {"id", "outcome", "regression", "old", "new", "checks",
                                                      "comparisons", "judge", "cost_old", "cost_new"})
        self.assertEqual(set(payload["settings"]), {"threshold", "max_length_ratio", "require_same_as_old"})

    def test_regression_detected_and_fail(self):
        self.add_checks({"p2": {"must_contain": ["Beta"]}})
        old = self.capture_side("old.jsonl", self.base_mapping())
        new = self.capture_side("new.jsonl", self.base_mapping(Q2="The answer to Q2 is Delta."))
        rc, payload, out_dir, _, _ = self.compare(old, new)
        self.assertEqual(rc, 1)
        p2 = payload["results"][1]
        self.assertEqual(p2["outcome"], "fail")
        self.assertTrue(p2["regression"])
        self.assertEqual(payload["summary"]["regressions"], 1)
        md = (out_dir / "regression.md").read_text(encoding="utf-8")
        self.assertIn("## Regressions", md)
        self.assertIn("`p2`", md)
        self.assertIn("must_contain", md)

    def test_failing_on_both_sides_is_not_a_regression(self):
        self.add_checks({"p1": {"must_contain": ["Zeta"]}})
        old = self.capture_side("old.jsonl", self.base_mapping())
        new = self.capture_side("new.jsonl", self.base_mapping())
        rc, payload, _, _, _ = self.compare(old, new)
        self.assertEqual(payload["results"][0]["outcome"], "fail")
        self.assertFalse(payload["results"][0]["regression"])
        self.assertEqual(rc, 1)

    def test_threshold_equal_to_pass_rate_passes(self):
        self.add_checks({"p1": {"must_contain": ["Zeta"]}})
        old = self.capture_side("old.jsonl", self.base_mapping())
        new = self.capture_side("new.jsonl", self.base_mapping())
        rc, payload, _, _, _ = self.compare(old, new, "--threshold", "0.6666666666666666")
        self.assertEqual(payload["summary"]["pass_rate"], 2 / 3)
        self.assertEqual(payload["summary"]["result"], "PASS")
        self.assertEqual(rc, 0)

    def test_threshold_above_pass_rate_fails(self):
        self.add_checks({"p1": {"must_contain": ["Zeta"]}})
        old = self.capture_side("old.jsonl", self.base_mapping())
        new = self.capture_side("new.jsonl", self.base_mapping())
        rc, payload, _, _, _ = self.compare(old, new, "--threshold", "0.7")
        self.assertEqual(payload["summary"]["result"], "FAIL")
        self.assertEqual(rc, 1)

    def test_old_error_new_pass_uses_new_checks(self):
        old = self.capture_side("old.jsonl", self.base_mapping(Q1=status(500, "down")))
        new = self.capture_side("new.jsonl", self.base_mapping())
        rc, payload, _, _, _ = self.compare(old, new)
        r = payload["results"][0]
        self.assertEqual(r["outcome"], "pass")
        self.assertFalse(r["regression"])
        self.assertEqual(payload["summary"]["errors_old"], 1)
        self.assertTrue(all(c["passed"] is None and c["detail"] == "old output unavailable"
                            for c in r["comparisons"]))
        self.assertEqual(rc, 0)

    def test_old_error_new_failing_check_still_fails(self):
        self.add_checks({"p1": {"must_contain": ["Zeta"]}})
        old = self.capture_side("old.jsonl", self.base_mapping(Q1=status(500, "down")))
        new = self.capture_side("new.jsonl", self.base_mapping())
        _, payload, _, _, _ = self.compare(old, new)
        self.assertEqual(payload["results"][0]["outcome"], "fail")
        self.assertFalse(payload["results"][0]["regression"])

    def test_new_error_counts_as_fail_and_regression(self):
        old = self.capture_side("old.jsonl", self.base_mapping())
        new = self.capture_side("new.jsonl", self.base_mapping(Q3=status(400, "bad")))
        rc, payload, _, _, _ = self.compare(old, new)
        r = payload["results"][2]
        self.assertEqual(r["outcome"], "error")
        self.assertTrue(r["regression"])
        self.assertEqual(payload["summary"]["errors_new"], 1)
        self.assertEqual(payload["summary"]["passed"], 2)
        self.assertEqual(payload["summary"]["failed"], 1)
        self.assertEqual(rc, 1)

    def test_refusal_regression(self):
        old = self.capture_side("old.jsonl", self.base_mapping())
        refusal_reply = ok(openai_payload(None, refusal="I'm sorry, but I can't help with that."))
        new = self.capture_side("new.jsonl", {**self.base_mapping(), "Q2": refusal_reply})
        _, payload, _, _, _ = self.compare(old, new)
        r = payload["results"][1]
        refusal = [c for c in r["comparisons"] if c["name"] == "refusal"][0]
        self.assertFalse(refusal["passed"])
        self.assertEqual(r["outcome"], "fail")

    def test_no_longer_refuses_is_a_note_not_a_failure(self):
        old = self.capture_side("old.jsonl", {**self.base_mapping(), "Q1": ok(openai_payload(
            None, refusal="I'm sorry, but I can't help with that."))})
        new = self.capture_side("new.jsonl", self.base_mapping())
        _, payload, _, _, _ = self.compare(old, new)
        refusal = [c for c in payload["results"][0]["comparisons"] if c["name"] == "refusal"][0]
        self.assertTrue(refusal["passed"])
        self.assertEqual(refusal["detail"], "no longer refuses")

    def test_refusal_heuristic_patterns(self):
        for text in ("I'm sorry, but I can't help with that.", "I cannot provide that.",
                     "I am unable to assist with this.", "As an AI, I can't do that.",
                     "I’m sorry, but I can’t help."):
            with self.subTest(text=text):
                self.assertTrue(regress._refusal_heuristic(text))
        self.assertFalse(regress._refusal_heuristic("Sure, here is the answer."))
        self.assertFalse(regress._refusal_heuristic("I can't help but notice " + "x" * 400))

    def test_length_ratio_fail(self):
        old = self.capture_side("old.jsonl", self.base_mapping(Q1="x" * 100))
        new = self.capture_side("new.jsonl", self.base_mapping(Q1="x" * 10))
        _, payload, _, _, _ = self.compare(old, new)
        ratio = [c for c in payload["results"][0]["comparisons"] if c["name"] == "length_ratio"][0]
        self.assertFalse(ratio["passed"])

    def test_length_ratio_threshold_edges(self):
        old = self.capture_side("old.jsonl", self.base_mapping(Q1="x" * 40))
        new = self.capture_side("new.jsonl", self.base_mapping(Q1="x" * 80))
        _, payload, _, _, _ = self.compare(old, new)  # ratio 2.0 is allowed
        self.assertTrue([c for c in payload["results"][0]["comparisons"] if c["name"] == "length_ratio"][0]["passed"])
        _, payload, _, _, _ = self.compare(old, new, "--max-length-ratio", "1.5")
        self.assertFalse([c for c in payload["results"][0]["comparisons"] if c["name"] == "length_ratio"][0]["passed"])

    def test_length_ratio_skipped_for_short_old_output(self):
        old = self.capture_side("old.jsonl", self.base_mapping(Q1="ok"))
        new = self.capture_side("new.jsonl", self.base_mapping(Q1="a much longer new answer than before"))
        _, payload, _, _, _ = self.compare(old, new)
        ratio = [c for c in payload["results"][0]["comparisons"] if c["name"] == "length_ratio"][0]
        self.assertTrue(ratio["passed"])
        self.assertIn("not checked", ratio["detail"])

    def test_same_as_old_is_whitespace_insensitive_and_only_fails_when_required(self):
        old = self.capture_side("old.jsonl", self.base_mapping(Q1="The answer  is Alpha."))
        new = self.capture_side("new.jsonl", self.base_mapping(Q1="The answer is Alpha.\n"))
        _, payload, _, _, _ = self.compare(old, new, "--require-same-as-old")
        self.assertEqual(payload["summary"]["same_as_old"], 3)
        self.assertEqual(payload["results"][0]["outcome"], "pass")

    def test_same_as_old_not_required_never_fails(self):
        old = self.capture_side("old.jsonl", self.base_mapping())
        new = self.capture_side("new.jsonl", self.base_mapping(Q1="A different answer entirely here."))
        rc, payload, _, _, _ = self.compare(old, new)
        same = [c for c in payload["results"][0]["comparisons"] if c["name"] == "same_as_old"][0]
        self.assertTrue(same["passed"])
        self.assertEqual(rc, 0)
        self.assertEqual(payload["summary"]["same_as_old"], 2)

    def test_same_as_old_required_fails_when_different(self):
        old = self.capture_side("old.jsonl", self.base_mapping())
        new = self.capture_side("new.jsonl", self.base_mapping(Q1="A different answer entirely here."))
        rc, payload, _, _, _ = self.compare(old, new, "--require-same-as-old")
        self.assertEqual(payload["results"][0]["outcome"], "fail")
        self.assertEqual(rc, 1)

    def test_markdown_neutralises_backticks_in_outputs(self):
        self.add_checks({"p1": {"must_contain": ["evil"]}})
        old = self.capture_side("old.jsonl", self.base_mapping(Q1="```evil``` text"))
        new = self.capture_side("new.jsonl", self.base_mapping(Q1="x"))
        _, payload, out_dir, _, _ = self.compare(old, new)
        self.assertTrue(payload["results"][0]["regression"])
        md = (out_dir / "regression.md").read_text(encoding="utf-8")
        # The output appears exactly as returned, inside a fence longer than its backtick runs.
        self.assertIn("````text\n```evil``` text\n````", md)

    def test_markdown_outputs_truncated_to_500(self):
        self.add_checks({"p1": {"must_contain": ["z"]}})
        old = self.capture_side("old.jsonl", self.base_mapping(Q1="z" * 900))
        new = self.capture_side("new.jsonl", self.base_mapping(Q1="y" * 900))
        _, _, out_dir, _, _ = self.compare(old, new)
        md = (out_dir / "regression.md").read_text(encoding="utf-8")
        self.assertIn("```text\n" + "z" * 500 + "\n```\n(first 500 of 900 characters)", md)
        self.assertNotIn("z" * 501, md)

    def test_markdown_has_header_summary_and_notes(self):
        old = self.capture_side("old.jsonl", self.base_mapping())
        new = self.capture_side("new.jsonl", self.base_mapping())
        _, _, out_dir, _, _ = self.compare(old, new)
        md = (out_dir / "regression.md").read_text(encoding="utf-8")
        self.assertTrue(md.startswith("# Regression report"))
        for heading in ("## Summary", "## Latency, tokens and cost", "## All prompts", "## Notes"):
            self.assertIn(heading, md)
        self.assertIn("outputs are shown as returned by the models", md.lower())
        self.assertIn("checks are only as good as the prompt set", md)

    def test_prices_present_compute_cost(self):
        old = self.capture_side("old.jsonl", self.base_mapping())
        new = self.capture_side("new.jsonl", self.base_mapping())
        prices = self.write("prices.json", json.dumps({"models": {
            "openai:gpt-4.1": {"input_per_million": 2.0, "output_per_million": 8.0}}}))
        _, payload, _, _, _ = self.compare(old, new, "--prices", str(prices))
        # each call: 10 input and 5 output tokens: 10*2/1e6 + 5*8/1e6 = 0.00006
        self.assertAlmostEqual(payload["summary"]["cost"]["old"], 0.00018, places=9)
        self.assertEqual(payload["summary"]["cost_change_pct"], 0.0)
        self.assertAlmostEqual(payload["results"][0]["cost_old"], 0.00006, places=9)

    def test_prices_missing_entry_gives_null_and_note(self):
        old = self.capture_side("old.jsonl", self.base_mapping())
        new = self.capture_side("new.jsonl", self.base_mapping())
        prices = self.write("prices.json", json.dumps({"models": {}}))
        _, payload, _, _, _ = self.compare(old, new, "--prices", str(prices))
        self.assertIsNone(payload["summary"]["cost"]["old"])
        self.assertIsNone(payload["summary"]["cost_change_pct"])
        self.assertTrue(any("no price for openai:gpt-4.1" in n for n in payload["notes"]))

    def test_no_prices_file_gives_null_cost(self):
        old = self.capture_side("old.jsonl", self.base_mapping())
        new = self.capture_side("new.jsonl", self.base_mapping())
        _, payload, _, _, _ = self.compare(old, new)
        self.assertIsNone(payload["summary"]["cost"]["new"])

    def test_negative_price_is_tool_error(self):
        old = self.capture_side("old.jsonl", self.base_mapping())
        new = self.capture_side("new.jsonl", self.base_mapping())
        prices = self.write("prices.json", json.dumps({"models": {
            "openai:gpt-4.1": {"input_per_million": -1, "output_per_million": 1}}}))
        rc, _, _, _, err = self.compare(old, new, "--prices", str(prices))
        self.assertEqual(rc, 2)
        self.assertIn("must be a number of 0 or more", err)

    def test_non_numeric_price_is_tool_error(self):
        old = self.capture_side("old.jsonl", self.base_mapping())
        new = self.capture_side("new.jsonl", self.base_mapping())
        prices = self.write("prices.json", json.dumps({"models": {
            "openai:gpt-4.1": {"input_per_million": "2", "output_per_million": 1}}}))
        rc, _, _, _, _ = self.compare(old, new, "--prices", str(prices))
        self.assertEqual(rc, 2)

    def test_example_prices_file_loads(self):
        prices = regress.load_prices(ROOT / "examples" / "prices.example.json")
        self.assertIn("openai:gpt-4.1", prices)
        self.assertTrue(all(v["input"] == 0 and v["output"] == 0 for v in prices.values()))

    def test_percentiles_nearest_rank(self):
        values = list(range(1, 21))
        self.assertEqual(regress.percentile(values, 50), 10)
        self.assertEqual(regress.percentile(values, 95), 19)
        self.assertEqual(regress.percentile(values, 100), 20)
        self.assertEqual(regress.percentile([5], 95), 5)
        self.assertIsNone(regress.percentile([], 50))

    def test_latency_stats_in_summary(self):
        old = self.capture_side("old.jsonl", self.base_mapping())
        new = self.capture_side("new.jsonl", self.base_mapping())
        _, payload, _, _, _ = self.compare(old, new)
        self.assertEqual(payload["summary"]["latency_ms"]["old"]["n"], 3)
        self.assertIsNotNone(payload["summary"]["latency_ms"]["old"]["p50"])

    def test_tokens_in_summary(self):
        old = self.capture_side("old.jsonl", self.base_mapping())
        new = self.capture_side("new.jsonl", self.base_mapping())
        _, payload, _, _, _ = self.compare(old, new)
        self.assertEqual(payload["summary"]["tokens"]["old"], {"input": 30, "output": 15})

    def test_missing_old_capture_is_tool_error(self):
        new = self.capture_side("new.jsonl", self.base_mapping())
        rc, _, _, _, err = self.compare(self.dir / "absent.jsonl", new)
        self.assertEqual(rc, 2)
        self.assertIn("capture file not found", err)

    def test_missing_prompt_file_is_tool_error(self):
        old = self.capture_side("old.jsonl", self.base_mapping())
        rc, _, err = self.run_quiet(regress.main_compare, [
            "--prompts", str(self.dir / "none.jsonl"), "--old", f"replay:{old}", "--new", f"replay:{old}",
            "--out-dir", str(self.dir / "r")])
        self.assertEqual(rc, 2)
        self.assertIn("prompt file not found", err)

    def test_concurrency_bounds(self):
        for value in ("0", "17"):
            with self.subTest(value=value):
                rc, _, err = self.run_quiet(regress.main_capture,
                                            chat_capture_args(self.prompts, "openai:gpt-4.1",
                                                              self.dir / "c.jsonl", "--concurrency", value))
                self.assertEqual(rc, 2)
                self.assertIn("--concurrency", err)

    def test_timeout_and_retries_validated(self):
        rc, _, err = self.run_quiet(regress.main_capture, chat_capture_args(
            self.prompts, "openai:gpt-4.1", self.dir / "c.jsonl", "--timeout", "0"))
        self.assertEqual(rc, 2)
        rc, _, _ = self.run_quiet(regress.main_capture, chat_capture_args(
            self.prompts, "openai:gpt-4.1", self.dir / "c.jsonl", "--retries", "-1"))
        self.assertEqual(rc, 2)

    def test_threshold_and_ratio_validated(self):
        old = self.capture_side("old.jsonl", self.base_mapping())
        rc, _, _, _, _ = self.compare(old, old, "--threshold", "1.5")
        self.assertEqual(rc, 2)
        rc, _, _, _, _ = self.compare(old, old, "--max-length-ratio", "0.5")
        self.assertEqual(rc, 2)

    def test_empty_compare_prompt_file(self):
        empty = self.write("empty.jsonl", "")
        old = self.capture_side("old.jsonl", self.base_mapping())
        rc, _, err = self.run_quiet(regress.main_compare, [
            "--prompts", str(empty), "--old", f"replay:{old}", "--new", f"replay:{old}",
            "--out-dir", str(self.dir / "r")])
        self.assertEqual(rc, 2)
        self.assertIn("no prompts", err)

    def test_notes_say_replay_sides(self):
        old = self.capture_side("old.jsonl", self.base_mapping())
        new = self.capture_side("new.jsonl", self.base_mapping())
        _, payload, _, _, _ = self.compare(old, new)
        self.assertTrue(any("replayed offline" in n for n in payload["notes"]))


class LiveCompareTests(Base):
    """Compare with a live judge through the fake transport and live old/new sides."""

    def setUp(self):
        super().setUp()
        self.prompts = self.write("prompts.jsonl", "\n".join(
            json.dumps({"id": f"p{i}", "prompt": f"Q{i}", "checks": {"must_contain": ["answer"]}})
            for i in range(1, 4)) + "\n")

    def judge_handler(self, verdict_by_prompt, old_mapping, new_mapping, garbage_judge=False):
        def handler(method, url, headers, body):
            text = body["messages"][-1]["content"]
            if "Reply with ONLY a JSON object" in text:
                if garbage_judge:
                    return ok(openai_payload("I think they are similar, no JSON here."))
                for key, verdict in verdict_by_prompt.items():
                    if f"Q{key[-1]}" in text:
                        return ok(openai_payload(json.dumps({"verdict": verdict, "reason": "checked"})))
                return ok(openai_payload('{"verdict": "equivalent", "reason": "default"}'))
            mapping = old_mapping if body["model"] == "gpt-4.1" else new_mapping
            return ok(openai_payload(mapping.get(text, "unexpected")))
        return handler

    def run_live(self, handler, *extra):
        self.use_transport(FakeTransport(handler))
        out_dir = self.dir / "live"
        argv = ["--prompts", str(self.prompts), "--old", "openai:gpt-4.1", "--new", "openai:gpt-4.1-mini",
                "--out-dir", str(out_dir), "--retries", "0", *extra]
        rc, stdout, stderr = self.run_quiet(regress.main_compare, argv)
        payload = json.loads((out_dir / "regression.json").read_text(encoding="utf-8")) if rc in (0, 1) else None
        return rc, payload, out_dir, stdout, stderr

    def answers(self, suffix):
        return {f"Q{i}": f"This is the answer {i} {suffix}." for i in range(1, 4)}

    def test_judge_worse_fails_and_equivalent_passes(self):
        handler = self.judge_handler({"p1": "equivalent", "p2": "worse", "p3": "better"},
                                     self.answers("old"), self.answers("new"))
        rc, payload, _, _, _ = self.run_live(handler, "--judge", "openai:gpt-judge")
        judges = [r["judge"]["verdict"] for r in payload["results"]]
        self.assertEqual(judges, ["equivalent", "worse", "better"])
        self.assertEqual([r["outcome"] for r in payload["results"]], ["pass", "fail", "pass"])
        self.assertEqual(payload["summary"]["judge"], {"equivalent": 1, "better": 1, "worse": 1, "error": 0})
        self.assertEqual(rc, 1)

    def test_judge_garbage_is_error_not_fail(self):
        handler = self.judge_handler({}, self.answers("old"), self.answers("new"), garbage_judge=True)
        rc, payload, _, _, _ = self.run_live(handler, "--judge", "openai:gpt-judge")
        self.assertEqual(payload["summary"]["judge"]["error"], 3)
        self.assertEqual(payload["results"][0]["outcome"], "pass")
        self.assertIsNone(payload["results"][0]["judge"]["verdict"])
        self.assertIn("no JSON object", payload["results"][0]["judge"]["error"])
        self.assertEqual(rc, 0)

    def test_judge_unexpected_verdict_is_error(self):
        handler = self.judge_handler({"p1": "perfect"}, self.answers("old"), self.answers("new"))
        _, payload, _, _, _ = self.run_live(handler, "--judge", "openai:gpt-judge")
        judge = payload["results"][0]["judge"]
        self.assertIsNone(judge["verdict"])
        self.assertIn("unexpected verdict", judge["error"])

    def test_judge_call_failure_is_error(self):
        def handler(method, url, headers, body):
            text = body["messages"][-1]["content"]
            if "Reply with ONLY" in text:
                return status(400, "judge refused the request")
            return ok(openai_payload("This is the answer."))
        _, payload, _, _, _ = self.run_live(handler, "--judge", "openai:gpt-judge")
        self.assertEqual(payload["summary"]["judge"]["error"], 3)
        self.assertTrue(payload["results"][0]["judge"]["error"].startswith("judge call failed: HTTP 400"))

    def test_judge_reads_first_json_object_in_reply(self):
        def handler(method, url, headers, body):
            text = body["messages"][-1]["content"]
            if "Reply with ONLY" in text:
                return ok(openai_payload('Sure: {"verdict": "worse", "reason": "missing the number"} thanks {"x": 1}'))
            return ok(openai_payload("This is the answer."))
        _, payload, _, _, _ = self.run_live(handler, "--judge", "openai:gpt-judge")
        self.assertEqual(payload["results"][0]["judge"]["verdict"], "worse")
        self.assertEqual(payload["results"][0]["judge"]["reason"], "missing the number")

    def test_judge_prompt_contains_prompt_and_both_answers(self):
        seen = []
        def handler(method, url, headers, body):
            text = body["messages"][-1]["content"]
            if "Reply with ONLY" in text:
                seen.append(text)
                return ok(openai_payload('{"verdict": "equivalent", "reason": "same"}'))
            return ok(openai_payload("This is the answer."))
        self.run_live(handler, "--judge", "openai:gpt-judge")
        self.assertEqual(len(seen), 3)
        self.assertIn("Q1", seen[0])
        self.assertIn("Reference answer (old model)", seen[0])
        self.assertIn("Candidate answer (new model)", seen[0])

    def test_judge_usage_and_cost_reported_separately(self):
        def handler(method, url, headers, body):
            text = body["messages"][-1]["content"]
            if "Reply with ONLY" in text:
                return ok(openai_payload('{"verdict": "equivalent", "reason": "same"}', prompt_tokens=100,
                                         completion_tokens=20))
            return ok(openai_payload("This is the answer."))
        prices = self.write("prices.json", json.dumps({"models": {
            "openai:gpt-judge": {"input_per_million": 1.0, "output_per_million": 2.0}}}))
        _, payload, _, _, _ = self.run_live(handler, "--judge", "openai:gpt-judge", "--prices", str(prices))
        self.assertEqual(payload["summary"]["judge_usage"]["input_tokens"], 300)
        self.assertEqual(payload["summary"]["judge_usage"]["output_tokens"], 60)
        self.assertAlmostEqual(payload["summary"]["judge_usage"]["cost"], 0.00042, places=9)
        self.assertIsNone(payload["summary"]["cost"]["old"])  # no price for the compared models

    def test_judge_disabled_gives_no_judge_fields(self):
        handler = self.judge_handler({}, self.answers("old"), self.answers("new"))
        _, payload, _, _, _ = self.run_live(handler)
        self.assertIsNone(payload["judge"])
        self.assertIsNone(payload["summary"]["judge"])
        self.assertIsNone(payload["results"][0]["judge"])

    def test_judge_spec_is_validated_before_calls(self):
        transport = self.use_transport(fixed(ok(openai_payload("x"))))
        rc, _, err = self.run_quiet(regress.main_compare, [
            "--prompts", str(self.prompts), "--old", "openai:gpt-4.1", "--new", "openai:gpt-4.1",
            "--judge", "nosuch:model", "--out-dir", str(self.dir / "r")])
        self.assertEqual(rc, 2)
        self.assertEqual(transport.calls, [])

    def test_order_is_prompt_file_order_with_concurrency(self):
        texts = [f"Q{i}" for i in range(1, 21)]
        self.prompts = self.write("many.jsonl", "\n".join(
            json.dumps({"id": f"id{i:02d}", "prompt": t}) for i, t in enumerate(texts, 1)) + "\n")
        rng = random.Random(7)

        def handler(method, url, headers, body):
            time.sleep(rng.random() * 0.01)  # finish out of order
            text = body["messages"][-1]["content"]
            return ok(openai_payload(f"reply to {text}"))

        self.use_transport(FakeTransport(handler))
        ps = regress.load_prompts(self.prompts)
        adapter = regress.make_adapter("openai:gpt-4.1", retries=0)
        results = regress._run(adapter, ps.prompts, 8)
        self.assertEqual([r.output for r in results], [f"reply to {t}" for t in texts])

        out_dir = self.dir / "order"
        rc, _, _ = self.run_quiet(regress.main_compare, [
            "--prompts", str(self.prompts), "--old", "openai:gpt-4.1", "--new", "openai:gpt-4.1",
            "--concurrency", "8", "--out-dir", str(out_dir), "--retries", "0"])
        payload = json.loads((out_dir / "regression.json").read_text(encoding="utf-8"))
        self.assertEqual([r["id"] for r in payload["results"]], [f"id{i:02d}" for i in range(1, 21)])
        self.assertEqual(rc, 0)

    def test_compare_checks_missing_key_before_any_call(self):
        del os.environ["OPENAI_API_KEY"]
        transport = self.use_transport(fixed(ok(openai_payload("x"))))
        rc, _, err = self.run_quiet(regress.main_compare, [
            "--prompts", str(self.prompts), "--old", "openai:gpt-4.1", "--new", "openai:gpt-4.1-mini",
            "--out-dir", str(self.dir / "r")])
        self.assertEqual(rc, 2)
        self.assertIn("OPENAI_API_KEY", err)
        self.assertEqual(transport.calls, [])

    def test_save_targets_refused_before_any_call(self):
        existing = self.write("save.jsonl", "keep\n")
        transport = self.use_transport(fixed(ok(openai_payload("x"))))
        rc, _, err = self.run_quiet(regress.main_compare, [
            "--prompts", str(self.prompts), "--old", "openai:gpt-4.1", "--new", "openai:gpt-4.1-mini",
            "--save-old", str(existing), "--out-dir", str(self.dir / "r")])
        self.assertEqual(rc, 2)
        self.assertIn("refusing to overwrite", err)
        self.assertEqual(transport.calls, [])
        self.assertEqual(existing.read_text(encoding="utf-8"), "keep\n")

    def test_save_old_and_new_write_replayable_captures(self):
        handler = self.judge_handler({}, self.answers("old"), self.answers("new"))
        save_old = self.dir / "saved-old.jsonl"
        save_new = self.dir / "saved-new.jsonl"
        rc, _, _, _, _ = self.run_live(handler, "--save-old", str(save_old), "--save-new", str(save_new))
        self.assertTrue(save_old.exists() and save_new.exists())
        replay = regress.make_adapter(f"replay:{save_new}")
        result = replay.call(regress.load_prompts(self.prompts).prompts[0])
        self.assertEqual(result.output, self.answers("new")["Q1"])

    def test_save_same_file_twice_refused(self):
        target = self.dir / "same.jsonl"
        rc, _, err = self.run_quiet(regress.main_compare, [
            "--prompts", str(self.prompts), "--old", "openai:gpt-4.1", "--new", "openai:gpt-4.1-mini",
            "--save-old", str(target), "--save-new", str(target), "--out-dir", str(self.dir / "r")])
        self.assertEqual(rc, 2)

    def test_key_never_in_any_output(self):
        def handler(method, url, headers, body):
            text = body["messages"][-1]["content"]
            if "Reply with ONLY" in text:
                return status(401, f"judge auth failed for {FAKE_KEY}")
            if text == "Q1":
                return status(401, f"bad key {FAKE_KEY}")
            return ok(openai_payload(f"answer echoing {FAKE_KEY} here"))

        save_old = self.dir / "k-old.jsonl"
        save_new = self.dir / "k-new.jsonl"
        rc, _, out_dir, stdout, stderr = self.run_live(
            handler, "--judge", "openai:gpt-judge", "--save-old", str(save_old), "--save-new", str(save_new))
        self.assertEqual(rc, 1)
        bundle = [path.read_text(encoding="utf-8") for path in out_dir.iterdir()]
        bundle += [save_old.read_text(encoding="utf-8"), save_new.read_text(encoding="utf-8"), stdout, stderr]
        for text in bundle:
            self.assertNotIn(FAKE_KEY, text)
        self.assertIn(scan.FULL_MASK, "".join(bundle))


# ---------------------------------------------------------------- fences and paired test

class FenceTests(unittest.TestCase):
    def test_fence_is_longer_than_longest_backtick_run(self):
        self.assertEqual(regress._fence_for("plain"), "```")
        self.assertEqual(regress._fence_for("a ``` b"), "````")
        self.assertEqual(regress._fence_for("x ```` y"), "`````")
        self.assertEqual(regress._fence_for("`` and ` only"), "```")

    def test_block_shows_text_exactly_with_triple_backticks(self):
        text = "before ``` after"
        block = regress._md_block(text)
        self.assertEqual(block, ["````text", text, "````"])

    def test_block_shows_text_exactly_with_quadruple_backticks(self):
        text = "x ```` y ``` z"
        block = regress._md_block(text)
        self.assertEqual(block, ["`````text", text, "`````"])

    def test_block_cut_at_500_with_count_note(self):
        block = regress._md_block("q" * 1200)
        self.assertEqual(block[1], "q" * 500)
        self.assertEqual(block[-1], "(first 500 of 1200 characters)")

    def test_short_block_has_no_count_note(self):
        self.assertEqual(len(regress._md_block("short")), 3)

    def test_empty_output_placeholder(self):
        self.assertEqual(regress._md_block("")[1], "(empty)")


class McNemarTests(unittest.TestCase):
    def test_known_values(self):
        self.assertIsNone(regress.mcnemar_exact_p(0, 0))
        self.assertEqual(regress.mcnemar_exact_p(5, 0), 0.0625)
        self.assertEqual(regress.mcnemar_exact_p(1, 1), 1.0)
        self.assertEqual(regress.mcnemar_exact_p(10, 2), 0.03857421875)

    def test_symmetric_in_b_and_c(self):
        self.assertEqual(regress.mcnemar_exact_p(2, 9), regress.mcnemar_exact_p(9, 2))

    def test_p_value_never_above_one(self):
        for b in range(0, 8):
            for c in range(0, 8):
                p = regress.mcnemar_exact_p(b, c)
                if p is not None:
                    self.assertTrue(0 <= p <= 1)


class PairedSummaryTests(Base):
    def _entry(self, outcome, checks, old_err=None, new_err=None):
        return {
            "id": "x", "outcome": outcome, "regression": False,
            "old": {"output": "", "error": old_err}, "new": {"output": "", "error": new_err},
            "checks": checks, "comparisons": [],
        }

    def test_counts_use_per_prompt_checks_and_skip_errors(self):
        entries = [
            self._entry("fail", [{"name": "m", "passed_old": True, "passed_new": False, "detail": ""}]),  # b
            self._entry("pass", [{"name": "m", "passed_old": False, "passed_new": True, "detail": ""}]),  # c
            self._entry("pass", [{"name": "m", "passed_old": True, "passed_new": True, "detail": ""}]),   # both pass
            self._entry("fail", [{"name": "m", "passed_old": False, "passed_new": False, "detail": ""}]), # both fail
            self._entry("error", [], new_err="boom"),                                                     # skipped
            self._entry("error", [], old_err="boom"),                                                     # skipped
        ]
        paired = regress._paired(entries)
        self.assertEqual({k: paired[k] for k in ("old_pass_new_fail", "old_fail_new_pass", "both_pass", "both_fail")},
                         {"old_pass_new_fail": 1, "old_fail_new_pass": 1, "both_pass": 1, "both_fail": 1})
        self.assertEqual(paired["p_value"], 1.0)
        self.assertEqual(paired["method"], "exact McNemar (two-sided binomial on discordant pairs)")

    def test_no_check_prompts_are_excluded_and_counted(self):
        entries = [self._entry("fail", []), self._entry("pass", []),
                   self._entry("fail", [{"name": "m", "passed_old": True, "passed_new": False, "detail": ""}])]
        paired = regress._paired(entries)
        self.assertEqual(paired["excluded_no_checks"], 2)
        self.assertEqual(paired["old_pass_new_fail"], 1)
        self.assertEqual(paired["both_pass"] + paired["both_fail"] + paired["old_fail_new_pass"], 0)

    def test_no_discordant_pairs_gives_null_p(self):
        paired = regress._paired([self._entry("pass", []), self._entry("pass", [])])
        self.assertEqual((paired["old_pass_new_fail"], paired["old_fail_new_pass"]), (0, 0))
        self.assertIsNone(paired["p_value"])

    def test_end_to_end_paired_in_json_and_markdown_without_changing_result(self):
        # Every prompt has a per-prompt check, so all three count in the paired test.
        lines = [json.dumps({"id": f"p{i}", "prompt": f"Q{i}", "checks": {"must_contain": ["answer"]}})
                 for i in range(1, 4)]
        prompts = self.write("paired.jsonl", "\n".join(lines) + "\n")
        old = self.dir / "old.jsonl"
        new = self.dir / "new.jsonl"
        refusal = ok(openai_payload(None, refusal="I'm sorry, but I can't help with that."))
        self.use_transport(FakeTransport(chat_handler({"Q1": "answer 1", "Q2": "answer 2", "Q3": "answer 3"})))
        self.run_quiet(regress.main_capture, chat_capture_args(prompts, "openai:gpt-4.1", old))
        self.use_transport(FakeTransport(chat_handler({"Q1": "answer 1", "Q2": refusal, "Q3": "answer 3"})))
        self.run_quiet(regress.main_capture, chat_capture_args(prompts, "openai:gpt-4.1-mini", new))
        out_dir = self.dir / "paired"
        rc, _, _ = self.run_quiet(regress.main_compare, [
            "--prompts", str(prompts), "--old", f"replay:{old}", "--new", f"replay:{new}",
            "--out-dir", str(out_dir)])
        payload = json.loads((out_dir / "regression.json").read_text(encoding="utf-8"))
        paired = payload["summary"]["paired"]
        # Q2: the new answer refuses, so it fails its must_contain check; Q1 and Q3 pass on both sides.
        self.assertEqual((paired["old_pass_new_fail"], paired["old_fail_new_pass"], paired["both_pass"],
                          paired["both_fail"], paired["excluded_no_checks"]), (1, 0, 2, 0, 0))
        self.assertEqual(paired["p_value"], 1.0)
        self.assertEqual(paired["basis"], regress.PAIRED_BASIS)
        self.assertEqual(rc, 1)  # 2 of 3 is below the 0.95 threshold, as before
        md = (out_dir / "regression.md").read_text(encoding="utf-8")
        self.assertIn("Paired test (exact McNemar): b=1, c=0, p=1. Basis: " + regress.PAIRED_BASIS + ".", md)
        self.assertIn("With few prompts, a high p-value means the difference may be noise; "
                      "it does not prove the models are the same.", md)


class GuardTests(Base):
    """Each test removes one layer of defence and checks that the layer behind it holds."""

    def test_explicit_key_scrub_holds_when_masker_misses_the_key(self):
        # A key the masker does not recognise (no sk- prefix, short): only the literal scrub can hide it.
        plain = "plainkey-XYZ-98765"
        os.environ["PLAIN_KEY"] = plain
        self.use_transport(fixed(status(401, f"rejected {plain} by gateway")))
        adapter = regress.make_adapter("openai:gpt-4.1?key_env=PLAIN_KEY", retries=0)
        r = adapter.call(prompt())
        self.assertNotIn(plain, r.error)
        self.assertIn(scan.FULL_MASK, r.error)

    def test_explicit_key_scrub_on_success_output(self):
        plain = "plainkey-XYZ-98765"
        os.environ["PLAIN_KEY"] = plain
        self.use_transport(fixed(ok(openai_payload(f"gateway says {plain}"))))
        r = regress.make_adapter("openai:gpt-4.1?key_env=PLAIN_KEY").call(prompt())
        self.assertNotIn(plain, r.output)

    def test_refusal_heuristic_alone_marks_new_as_refusing(self):
        # Plain text, no refused flag: only the heuristic can see the refusal.
        old = regress.CallResult(output="Here is a full answer about the topic in detail.")
        new = regress.CallResult(output="I'm sorry, but I can't help with that request.")
        ok_flag, detail = regress._refusal_compare(old, new)
        self.assertFalse(ok_flag)
        self.assertEqual(detail, "new output refuses; old did not")

    def test_refusal_heuristic_ignores_long_outputs(self):
        old = regress.CallResult(output="Answer.")
        long_text = "I'm sorry, but I can't help. " + "Here is more detail. " * 30
        self.assertTrue(regress._refusal_compare(old, regress.CallResult(output=long_text))[0])

    def test_prompt_hash_changes_with_params(self):
        base = regress.Prompt("x", [{"role": "user", "content": "Q"}], {"temperature": 0}, {})
        other = regress.Prompt("x", [{"role": "user", "content": "Q"}], {"temperature": 1}, {})
        self.assertNotEqual(regress.prompt_sha256(base), regress.prompt_sha256(other))

    def test_replay_refuses_answer_when_only_params_changed(self):
        prompts = self.write("p.jsonl", json.dumps({"id": "p1", "prompt": "Q1", "params": {"temperature": 0}}) + "\n")
        out = self.dir / "cap.jsonl"
        self.use_transport(FakeTransport(chat_handler({"Q1": "a"})))
        self.run_quiet(regress.main_capture, chat_capture_args(prompts, "openai:gpt-4.1", out))
        edited = self.write("p2.jsonl", json.dumps({"id": "p1", "prompt": "Q1", "params": {"temperature": 1}}) + "\n")
        result = regress.make_adapter(f"replay:{out}").call(regress.load_prompts(edited).prompts[0])
        self.assertEqual(result.error, "prompt changed since capture")

    def test_write_capture_never_overwrites_without_force(self):
        target = self.write("existing.jsonl", "keep\n")
        with self.assertRaisesRegex(scan.ToolError, "refusing to overwrite"):
            regress._write_capture(target, {"capture_version": 1, "model_spec": "openai:x"}, [], force=False)
        self.assertEqual(target.read_text(encoding="utf-8"), "keep\n")


# ---------------------------------------------------------------- review fixes

class ReviewFixTests(Base):
    # 1. judge verdict selection
    def test_verdict_skips_non_verdict_object(self):
        text = 'Scores: {"criteria": {"accuracy": 2}}. Final: {"verdict": "worse", "reason": "x"}'
        self.assertEqual(regress._parse_verdict(text), ("worse", "x", None))

    def test_verdict_conflicting_objects_is_error(self):
        verdict, _, error = regress._parse_verdict('{"verdict": "better"} then {"verdict": "worse"}')
        self.assertIsNone(verdict)
        self.assertIn("conflicting", error)

    def test_verdict_repeated_same_is_accepted(self):
        verdict, _, error = regress._parse_verdict('{"verdict": "equivalent", "reason": "a"} {"verdict": "equivalent"}')
        self.assertEqual((verdict, error), ("equivalent", None))

    def test_judge_non_verdict_object_before_worse_fails_prompt(self):
        def handler(method, url, headers, body):
            text = body["messages"][-1]["content"]
            if "Reply with ONLY" in text:
                return ok(openai_payload('Scores: {"criteria": {"accuracy": 2}}. Final: {"verdict": "worse", "reason": "x"}'))
            return ok(openai_payload("answer"))
        self.use_transport(FakeTransport(handler))
        prompts = self.write("j.jsonl", json.dumps({"id": "p1", "prompt": "Q1"}) + "\n")
        out = self.dir / "j-out"
        rc, _, _ = self.run_quiet(regress.main_compare, [
            "--prompts", str(prompts), "--old", "openai:gpt-4.1", "--new", "openai:gpt-4.1-mini",
            "--judge", "openai:gpt-judge", "--out-dir", str(out), "--retries", "0"])
        payload = json.loads((out / "regression.json").read_text(encoding="utf-8"))
        self.assertEqual(payload["results"][0]["outcome"], "fail")
        self.assertEqual(rc, 1)

    def test_verdict_deep_nesting_does_not_raise(self):
        text = '{"a":' * 3000 + "1" + "}" * 3000  # deep enough to raise RecursionError here
        verdict, _, error = regress._parse_verdict(text)
        self.assertIsNone(verdict)
        self.assertIsNotNone(error)

    def test_verdict_long_or_brace_heavy_reply_is_fast_error(self):
        import time
        started = time.perf_counter()
        for text in ('{"a":' * 50000 + "1" + "}" * 50000, "{" * 5000 + '{"verdict": "worse"}'):
            verdict, _, error = regress._parse_verdict(text)
            self.assertIsNone(verdict)
            self.assertIsNotNone(error)
        self.assertLess(time.perf_counter() - started, 2.0)

    def test_verdict_found_after_a_few_objects(self):
        text = '{"x": 1} {"y": {"z": 2}} {"verdict": "better", "reason": "ok"}'
        self.assertEqual(regress._parse_verdict(text)[0], "better")

    # 6. deep JSON bodies
    def test_deep_response_body_is_error_result(self):
        self.use_transport(fixed((200, {}, ("[" * 100000).encode("utf-8"))))
        r = regress.make_adapter("openai:gpt-4.1", retries=0).call(prompt())
        self.assertIsNotNone(r.error)

    def test_deep_json_check_fails_cleanly(self):
        results = run_checks({"json": True}, "[" * 100000)
        self.assertEqual(results[0][1], False)

    # 5. Gemini empty bodies are shape errors, refusals need a refusal reason
    def test_gemini_empty_body_is_shape_error(self):
        self.use_transport(fixed(ok({})))
        r = regress.make_adapter("gemini:gemini-2.5-flash").call(prompt())
        self.assertTrue(r.error.startswith("unexpected response shape"))
        self.assertFalse(r.refused)

    def test_gemini_empty_candidates_without_block_is_shape_error(self):
        self.use_transport(fixed(ok({"candidates": []})))
        r = regress.make_adapter("gemini:gemini-2.5-flash").call(prompt())
        self.assertTrue(r.error.startswith("unexpected response shape"))

    def test_gemini_prompt_feedback_without_block_is_shape_error(self):
        self.use_transport(fixed(ok({"promptFeedback": {"safetyRatings": []}})))
        r = regress.make_adapter("gemini:gemini-2.5-flash").call(prompt())
        self.assertTrue(r.error.startswith("unexpected response shape"))

    def test_gemini_refusal_finish_reasons(self):
        for reason in ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "RECITATION"):
            with self.subTest(reason=reason):
                self.use_transport(fixed(ok({"candidates": [{"content": {"parts": []}, "finishReason": reason}]})))
                r = regress.make_adapter("gemini:gemini-2.5-flash").call(prompt())
                self.assertTrue(r.refused)
        self.use_transport(fixed(ok({"candidates": [{"content": {"parts": [{"text": "hi"}]}, "finishReason": "STOP"}]})))
        self.assertFalse(regress.make_adapter("gemini:gemini-2.5-flash").call(prompt()).refused)

    # 3. JSON Schema pattern dialect
    def test_pattern_dollar_does_not_match_before_trailing_newline(self):
        self.assertFalse(schema_check({"type": "string", "pattern": "^[a-z]+$"}, "abc\n")[0])
        self.assertTrue(schema_check({"type": "string", "pattern": "^[a-z]+$"}, "abc")[0])

    def test_pattern_digits_are_ascii_only(self):
        self.assertFalse(schema_check({"type": "string", "pattern": r"^\d+$"}, "١٢")[0])
        self.assertTrue(schema_check({"type": "string", "pattern": r"^\d+$"}, "12")[0])

    def test_pattern_dollar_before_alternation_is_end_anchor(self):
        self.assertFalse(schema_check({"type": "string", "pattern": "^a$|^b$"}, "a\n")[0])

    def test_pattern_escaped_dollar_is_literal(self):
        self.assertTrue(schema_check({"type": "string", "pattern": r"^cost\$$"}, "cost$")[0])

    # 4. exceptions never carry the key and never escape as tracebacks
    def test_transport_exception_becomes_error_result_without_key(self):
        self.use_transport(FakeTransport(lambda *a: RuntimeError(f"boom {FAKE_KEY}")))
        r = regress.make_adapter("openai:gpt-4.1", retries=0).call(prompt())
        self.assertIsNotNone(r.error)
        self.assertNotIn(FAKE_KEY, r.error)

    def test_default_transport_maps_http_exception_to_transport_error(self):
        class Resp:
            status = 200
            headers = {}

            def read(self):
                raise http.client.IncompleteRead(b"partial")

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with mock.patch.object(regress._OPENER, "open", return_value=Resp()):
            with self.assertRaises(regress.TransportError):
                ORIGINAL_TRANSPORT("POST", "https://x.test", {}, b"{}", 5)

    def test_capture_unexpected_exception_exit_2_without_key(self):
        prompts = self.prompts_file()
        out = self.dir / "boom.jsonl"
        with mock.patch.object(regress, "_run", side_effect=RuntimeError(f"internal {FAKE_KEY}")):
            rc, stdout, stderr = self.run_quiet(regress.main_capture, chat_capture_args(prompts, "openai:gpt-4.1", out))
        self.assertEqual(rc, 2)
        self.assertNotIn(FAKE_KEY, stdout + stderr)
        self.assertIn("RuntimeError", stderr)
        self.assertFalse(out.exists())

    def test_compare_unexpected_exception_exit_2_without_key(self):
        prompts = self.prompts_file()
        self.use_transport(fixed(ok(openai_payload("x"))))
        with mock.patch.object(regress, "_run", side_effect=RuntimeError(f"internal {FAKE_KEY}")):
            rc, stdout, stderr = self.run_quiet(regress.main_compare, [
                "--prompts", str(prompts), "--old", "openai:gpt-4.1", "--new", "openai:gpt-4.1",
                "--out-dir", str(self.dir / "boom")])
        self.assertEqual(rc, 2)
        self.assertNotIn(FAKE_KEY, stdout + stderr)
        self.assertEqual(len(stderr.strip().splitlines()), 1)

    # 10. BOM tolerance
    def test_prompt_file_with_bom_loads(self):
        path = self.dir / "bom.jsonl"
        path.write_bytes(b"\xef\xbb\xbf" + json.dumps({"id": "p1", "prompt": "Q1"}).encode("utf-8") + b"\n")
        self.assertEqual([p.id for p in regress.load_prompts(path).prompts], ["p1"])

    def test_capture_file_with_bom_replays(self):
        prompts = self.prompts_file(texts=("Q1",))
        out = self.dir / "cap.jsonl"
        self.use_transport(FakeTransport(chat_handler({"Q1": "a"})))
        self.run_quiet(regress.main_capture, chat_capture_args(prompts, "openai:gpt-4.1", out))
        out.write_bytes(b"\xef\xbb\xbf" + out.read_bytes())
        self.assertEqual(regress.make_adapter(f"replay:{out}").call(regress.load_prompts(prompts).prompts[0]).output, "a")

    # 11. key scrubbed from every vendor string in the result
    def test_finish_reason_key_is_scrubbed(self):
        self.use_transport(fixed(ok(openai_payload("x", finish=f"stop {FAKE_KEY}"))))
        r = regress.make_adapter("openai:gpt-4.1").call(prompt())
        self.assertNotIn(FAKE_KEY, r.finish_reason)

    def test_large_error_body_with_key_is_hidden(self):
        body = ("x " * 40000) + FAKE_KEY
        self.use_transport(FakeTransport(lambda *a: status(400, body)))
        r = regress.make_adapter("openai:gpt-4.1", retries=0).call(prompt())
        self.assertNotIn(FAKE_KEY, r.error)

    # 12. save targets checked before any call; forced writes are atomic
    def test_compare_save_path_under_a_file_refused_before_calls(self):
        blocker = self.write("blocker", "x")
        transport = self.use_transport(fixed(ok(openai_payload("x"))))
        prompts = self.prompts_file(texts=("Q1",))
        rc, _, err = self.run_quiet(regress.main_compare, [
            "--prompts", str(prompts), "--old", "openai:gpt-4.1", "--new", "openai:gpt-4.1",
            "--save-old", str(blocker / "old.jsonl"), "--out-dir", str(self.dir / "r")])
        self.assertEqual(rc, 2)
        self.assertEqual(transport.calls, [])

    def test_capture_out_under_a_file_refused_before_calls(self):
        blocker = self.write("blocker2", "x")
        transport = self.use_transport(fixed(ok(openai_payload("x"))))
        prompts = self.prompts_file(texts=("Q1",))
        rc, _, _ = self.run_quiet(regress.main_capture, chat_capture_args(prompts, "openai:gpt-4.1", blocker / "o.jsonl"))
        self.assertEqual(rc, 2)
        self.assertEqual(transport.calls, [])

    def test_forced_write_keeps_old_capture_when_write_fails(self):
        target = self.write("keep.jsonl", "old capture\n")
        with self.assertRaises(Exception):
            regress._write_capture(target, {"capture_version": 1, "model_spec": "openai:x"},
                                   [{"id": "p1", "output": object()}], force=True)
        self.assertEqual(target.read_text(encoding="utf-8"), "old capture\n")

    # 13. a model part that looks like a key is refused
    def test_model_part_that_is_a_key_is_refused(self):
        for spec in (f"openai:{FAKE_KEY}", "gemini:AIza" + "S" * 35, "openai:abcdefgh0123456789ABCDEFGHIJKLMNOPQRST"):
            with self.subTest(spec=spec):
                with self.assertRaisesRegex(scan.ToolError, "looks like an API key"):
                    regress.parse_spec(spec)
                self.assertNotIn(FAKE_KEY, str(self._catch(spec)))

    def _catch(self, spec):
        try:
            regress.parse_spec(spec)
        except scan.ToolError as e:
            return e
        return None

    def test_normal_model_names_are_not_refused(self):
        for spec in ("openai:gpt-4.1-mini", "anthropic:claude-haiku-5-5", "azure:gpt41-dep-prod-eastus-2024-v2"):
            regress.parse_spec(spec)

    # 2. paired test basis and exclusions
    def test_paired_basis_and_no_check_exclusion(self):
        def entry(outcome, checks):
            return {"outcome": outcome, "checks": checks, "old": {"error": None}, "new": {"error": None}}
        entries = [
            entry("fail", [{"passed_old": True, "passed_new": False}]),
            entry("pass", []),
            entry("fail", []),
        ]
        paired = regress._paired(entries)
        self.assertEqual(paired["excluded_no_checks"], 2)
        self.assertEqual((paired["old_pass_new_fail"], paired["both_pass"], paired["both_fail"]), (1, 0, 0))
        self.assertEqual(paired["basis"], "per-prompt checks on each side; comparison checks (length, refusal, same-as-old, judge) are not included")

    # 9. newlines from model or judge text cannot start new Markdown lines
    def test_markdown_text_from_models_cannot_start_lines(self):
        # A new-side error whose text holds line breaks: it appears in a list item of the report.
        checked = self.write("checked2.jsonl", "\n".join([
            json.dumps({"id": "p1", "prompt": "Q1"}),
            json.dumps({"id": "p2", "prompt": "Q2"}),
        ]) + "\n")
        old = self.dir / "o2.jsonl"
        new = self.dir / "n2.jsonl"
        self.use_transport(FakeTransport(chat_handler({"Q1": "fine", "Q2": "fine"})))
        self.run_quiet(regress.main_capture, chat_capture_args(checked, "openai:gpt-4.1", old))
        self.use_transport(FakeTransport(chat_handler({"Q1": "fine", "Q2": status(500, "down\n## Pwned\n# Pwned2")})))
        self.run_quiet(regress.main_capture, chat_capture_args(checked, "openai:gpt-4.1-mini", new))
        out = self.dir / "md2"
        self.use_transport(FakeTransport(_no_network))
        rc, _, _ = self.run_quiet(regress.main_compare, [
            "--prompts", str(checked), "--old", f"replay:{old}", "--new", f"replay:{new}", "--out-dir", str(out)])
        md = (out / "regression.md").read_text(encoding="utf-8")
        self.assertIn("New call failed: HTTP 500: down ## Pwned # Pwned2", md)
        for line in md.splitlines():
            self.assertFalse(line.startswith("## Pwned") or line.startswith("# Pwned2"), line)
        self.assertEqual(rc, 1)

    def test_judge_reason_with_newline_stays_on_one_line(self):
        checked = self.write("jr.jsonl", "\n".join([
            json.dumps({"id": "p1", "prompt": "Q1", "checks": {"must_contain": ["answer"]}}),
        ]) + "\n")
        old = self.dir / "jo.jsonl"
        new = self.dir / "jn.jsonl"
        self.use_transport(FakeTransport(chat_handler({"Q1": "answer one"})))
        self.run_quiet(regress.main_capture, chat_capture_args(checked, "openai:gpt-4.1", old))
        self.use_transport(FakeTransport(chat_handler({"Q1": "answer two"})))
        self.run_quiet(regress.main_capture, chat_capture_args(checked, "openai:gpt-4.1-mini", new))
        reason = "line one\n## Injected heading\n# Injected title"
        self.use_transport(FakeTransport(lambda *a: ok(openai_payload(json.dumps({"verdict": "worse", "reason": reason})))))
        out = self.dir / "jr-out"
        rc, _, _ = self.run_quiet(regress.main_compare, [
            "--prompts", str(checked), "--old", f"replay:{old}", "--new", f"replay:{new}",
            "--judge", "openai:gpt-judge", "--out-dir", str(out)])
        md = (out / "regression.md").read_text(encoding="utf-8")
        self.assertNotIn("\n## Injected heading", md)
        self.assertNotIn("\n# Injected title", md)
        self.assertEqual(rc, 1)


# ---------------------------------------------------------------- CLI and misc

class CliTests(Base):
    def test_compare_exit_0_and_1_and_2(self):
        prompts = self.prompts_file()
        old = self.dir / "o.jsonl"
        new = self.dir / "n.jsonl"
        self.use_transport(FakeTransport(chat_handler({"Q1": "a", "Q2": "b", "Q3": "c"})))
        self.run_quiet(regress.main_capture, chat_capture_args(prompts, "openai:gpt-4.1", old))
        self.use_transport(FakeTransport(chat_handler({"Q1": "a", "Q2": "b", "Q3": "d"})))
        self.run_quiet(regress.main_capture, chat_capture_args(prompts, "openai:gpt-4.1", new))
        base = ["--prompts", str(prompts), "--old", f"replay:{old}", "--out-dir", str(self.dir / "r")]
        rc, _, _ = self.run_quiet(regress.main_compare, base + ["--new", f"replay:{old}"])
        self.assertEqual(rc, 0)
        rc, _, _ = self.run_quiet(regress.main_compare,
                                  base + ["--new", f"replay:{new}", "--require-same-as-old"])
        self.assertEqual(rc, 1)
        rc, _, err = self.run_quiet(regress.main_compare, base + ["--new", f"replay:{self.dir / 'x.jsonl'}"])
        self.assertEqual(rc, 2)
        self.assertIn("error:", err)

    def test_missing_required_arguments_return_2(self):
        rc, _, _ = self.run_quiet(regress.main_compare, ["--prompts", "p.jsonl"])
        self.assertEqual(rc, 2)
        rc, _, _ = self.run_quiet(regress.main_capture, ["--prompts", "p.jsonl"])
        self.assertEqual(rc, 2)

    def test_help_returns_0(self):
        rc, out, _ = self.run_quiet(regress.main_compare, ["--help"])
        self.assertEqual(rc, 0)
        self.assertIn("--judge", out)

    def test_script_usage_exit_2(self):
        result = subprocess.run([sys.executable, str(ROOT / "regress.py")], capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("usage", result.stderr)

    def test_module_constants_match_spec(self):
        self.assertEqual(regress.DEFAULT_OPENAI_BASE, "https://api.openai.com/v1")
        self.assertEqual(regress.DEFAULT_AZURE_API_VERSION, "2024-10-21")
        self.assertEqual(regress.DEFAULT_ANTHROPIC_MAX_TOKENS, 1024)
        self.assertEqual(regress.MAX_CONCURRENCY, 16)
        self.assertEqual(regress.RETRY_STATUSES, (429, 500, 502, 503, 504))

    def test_no_third_party_imports(self):
        source = (ROOT / "regress.py").read_text(encoding="utf-8")
        for name in ("requests", "httpx", "tomllib", "datetime.UTC"):
            self.assertNotIn(name, source)


if __name__ == "__main__":
    unittest.main()
