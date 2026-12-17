"""Tests for paramcheck.py and its use by capture, compare, migkit and handover.

Offline only: the transport is a fake (see test_regress.Base). Run with:
python3 -m unittest discover -s tests -v"""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

import handover  # noqa: E402
import migkit  # noqa: E402
import paramcheck  # noqa: E402
import regress  # noqa: E402
import scan  # noqa: E402
from test_regress import Base, FakeTransport, ok, openai_payload  # noqa: E402

TITLE = "Parameters the new model rejects or changes"


def anthropic_payload(text):
    return {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn",
            "usage": {"input_tokens": 3, "output_tokens": 2}}


def find(params, provider, model, version=None):
    return paramcheck.find_findings(params, provider, model, version)


class RuleMatchingTests(unittest.TestCase):
    def test_rules_file_is_valid_and_dated(self):
        doc = paramcheck.load_rules()
        self.assertEqual(doc["checked"], "2026-12-17")
        for rule in doc["rules"]:
            self.assertEqual(rule["checked"], "2026-12-17", rule["id"])
            self.assertTrue(rule["source"].startswith("https://"), rule["id"])
            self.assertEqual(rule["source_status"], "verify", rule["id"])
            self.assertIn(rule["severity"], ("error", "warning"))

    def test_sampling_params_hit_on_new_anthropic_models(self):
        for model in ("claude-opus-4-7", "claude-opus-4-8", "claude-opus-5-5", "claude-sonnet-5",
                      "claude-sonnet-5-5", "claude-fable-5", "claude-fable-5-2"):
            for name in ("temperature", "top_p", "top_k"):
                got = find({name: 0.5}, "anthropic", model, "2023-06-01")
                self.assertEqual([(f["param"], f["severity"]) for f in got], [(name, "error")],
                                 f"{model} {name}")

    def test_thinking_budget_hit(self):
        params = {"thinking": {"type": "enabled", "budget_tokens": 2000}}
        got = find(params, "anthropic", "claude-opus-5-5", "2023-06-01")
        self.assertEqual([(f["param"], f["severity"]) for f in got], [("thinking", "error")])

    def test_thinking_other_type_is_not_flagged(self):
        got = find({"thinking": {"type": "adaptive"}}, "anthropic", "claude-opus-5-5", "2023-06-01")
        self.assertEqual(got, [])

    def test_older_models_are_a_miss(self):
        for model in ("claude-opus-4-1-20250805", "claude-opus-4-20250514", "claude-opus-4-6",
                      "claude-sonnet-4-5", "claude-sonnet-4-20250514", "claude-haiku-4-5",
                      "claude-3-7-sonnet-latest"):
            self.assertEqual(find({"temperature": 0.2, "top_p": 0.9}, "anthropic", model, "2023-06-01"),
                             [], model)

    def test_unknown_model_or_provider_has_no_finding(self):
        self.assertEqual(find({"temperature": 1}, "anthropic", "claude-mystery-9", "2023-06-01"), [])
        self.assertEqual(find({"temperature": 1}, "gemini", "gemini-3.8-flash"), [])
        self.assertEqual(find({"temperature": 1}, "azure", "claude-opus-5-5"), [])
        self.assertEqual(find({"temperature": 1}, "openai", "totally-new-model"), [])

    def test_api_version_rule_applies_to_every_model(self):
        got = find({"temperature": 0.3}, "anthropic", "claude-sonnet-4-5", "2026-10-21")
        self.assertEqual([(f["rule"], f["severity"]) for f in got],
                         [("anthropic-api-2026-10-21-sampling", "error")])
        self.assertEqual(find({"temperature": 0.3}, "anthropic", "claude-sonnet-4-5", "2026-10-20"), [])
        self.assertEqual(len(find({"top_k": 5}, "anthropic", "claude-haiku-4-5", "2027-01-01")), 1)

    def test_two_matching_rules_give_one_finding(self):
        got = find({"temperature": 0.3}, "anthropic", "claude-opus-5-5", "2026-10-21")
        self.assertEqual(len(got), 1)
        self.assertEqual(len(got[0]["also"]), 1)

    def test_no_params_no_findings(self):
        self.assertEqual(find({}, "anthropic", "claude-opus-5-5", "2026-10-21"), [])
        self.assertEqual(find({"max_tokens": 50}, "anthropic", "claude-opus-5-5", "2026-10-21"), [])

    def test_luna_function_calling_is_a_warning(self):
        got = find({"tools": [{"type": "function"}]}, "openai", "gpt-6-luna")
        self.assertEqual([(f["param"], f["severity"]) for f in got], [("tools", "warning")])
        self.assertIn("none", got[0]["message"])
        self.assertEqual(got[0]["source"], "https://platform.openai.com/docs/models")

    def test_luna_with_reasoning_effort_none_is_clean(self):
        params = {"tools": [{"type": "function"}], "reasoning_effort": "none"}
        self.assertEqual(find(params, "openai", "gpt-6-luna"), [])

    def test_luna_with_other_effort_still_warns(self):
        params = {"tools": [{"type": "function"}], "reasoning_effort": "high"}
        self.assertEqual(len(find(params, "openai", "gpt-6-luna")), 1)

    def test_luna_without_tools_or_other_openai_model_is_clean(self):
        self.assertEqual(find({"temperature": 0.2}, "openai", "gpt-6-luna"), [])
        self.assertEqual(find({"tools": []}, "openai", "gpt-4.1"), [])

    def test_strip_rejected_keeps_warnings_and_others(self):
        params = {"max_tokens": 10, "temperature": 0.1, "top_p": 1, "stop": ["x"]}
        kept, dropped = paramcheck.strip_rejected(params, "anthropic", "claude-opus-5-5", "2023-06-01")
        self.assertEqual(kept, {"max_tokens": 10, "stop": ["x"]})
        self.assertEqual(dropped, ["temperature", "top_p"])
        warn = {"tools": [1]}
        self.assertEqual(paramcheck.strip_rejected(warn, "openai", "gpt-6-luna")[0], warn)

    def test_bad_rules_file_is_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "r.json"
            path.write_text(json.dumps({"rules": [{"id": "x"}]}), encoding="utf-8")
            with self.assertRaises(paramcheck.RulesError):
                paramcheck.load_rules(path)
            path.write_text("{oops", encoding="utf-8")
            with self.assertRaises(paramcheck.RulesError):
                paramcheck.load_rules(path)


class SpecTests(unittest.TestCase):
    def test_anthropic_version_option(self):
        spec = regress.parse_spec("anthropic:claude-opus-5-5?anthropic_version=2026-10-21")
        self.assertEqual(spec.options["anthropic_version"], "2026-10-21")
        self.assertEqual(paramcheck.spec_api_version(spec), "2026-10-21")

    def test_default_version_is_reported(self):
        spec = regress.parse_spec("anthropic:claude-opus-5-5")
        self.assertEqual(paramcheck.spec_api_version(spec), "2023-06-01")

    def test_bad_version_is_an_error(self):
        with self.assertRaisesRegex(scan.ToolError, "anthropic_version"):
            regress.parse_spec("anthropic:claude-opus-5-5?anthropic_version=latest")

    def test_option_only_for_anthropic(self):
        with self.assertRaises(scan.ToolError):
            regress.parse_spec("openai:gpt-4.1?anthropic_version=2026-10-21")


class CommandBase(Base):
    def prompts_with(self, params, name="p.jsonl"):
        return self.write(name, json.dumps({"id": "a1", "prompt": "Hi", "params": params}) + "\n")

    def params_cmd(self, prompts, model, *extra):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = migkit.main(["params", "--prompts", str(prompts), "--model", model, *extra])
        return rc, out.getvalue(), err.getvalue()


class ParamsCommandTests(CommandBase):
    def test_exit_0_when_clean(self):
        rc, out, _ = self.params_cmd(self.prompts_with({"temperature": 0}), "anthropic:claude-sonnet-4-5")
        self.assertEqual(rc, 0)
        self.assertIn("0 error(s), 0 warning(s)", out)

    def test_exit_1_with_findings(self):
        rc, out, _ = self.params_cmd(self.prompts_with({"temperature": 0}), "anthropic:claude-opus-5-5")
        self.assertEqual(rc, 1)
        self.assertIn("ERROR prompt a1: param temperature", out)
        self.assertIn("https://docs.anthropic.com", out)
        self.assertIn("(verify)", out)

    def test_exit_1_for_warning_only(self):
        rc, out, _ = self.params_cmd(self.prompts_with({"tools": [{"type": "function"}]}),
                                     "openai:gpt-6-luna")
        self.assertEqual(rc, 1)
        self.assertIn("WARNING", out)

    def test_version_option_changes_the_result(self):
        prompts = self.prompts_with({"temperature": 0})
        self.assertEqual(self.params_cmd(prompts, "anthropic:claude-sonnet-4-5")[0], 0)
        rc, out, _ = self.params_cmd(prompts, "anthropic:claude-sonnet-4-5?anthropic_version=2026-10-21")
        self.assertEqual(rc, 1)
        self.assertIn("anthropic-api-2026-10-21-sampling", out)

    def test_json_output(self):
        rc, out, _ = self.params_cmd(self.prompts_with({"top_p": 1}), "anthropic:claude-opus-5-5", "--json")
        self.assertEqual(rc, 1)
        data = json.loads(out)
        self.assertEqual(data["blocking"], 1)
        self.assertEqual(data["findings"][0]["param"], "top_p")

    def test_exit_2_bad_input(self):
        good = self.prompts_with({})
        for argv in (
            ("--prompts", str(self.dir / "missing.jsonl"), "--model", "anthropic:claude-opus-5-5"),
            ("--prompts", str(good), "--model", "nonsense"),
            ("--prompts", str(good), "--model", "mystery:model-1"),
            ("--prompts", str(good), "--model", "replay:cap.jsonl"),
            ("--prompts", str(good), "--model", "anthropic:m?anthropic_version=latest"),
            ("--model", "anthropic:claude-opus-5-5"),
            ("--prompts", str(good), "--model", "anthropic:claude-opus-5-5", "--bogus"),
        ):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = migkit.main(["params", *argv])
            self.assertEqual(rc, 2, argv)
        bad = self.write("bad.jsonl", "{oops\n")
        self.assertEqual(self.params_cmd(bad, "anthropic:claude-opus-5-5")[0], 2)

    def test_makes_no_network_call(self):
        self.params_cmd(self.prompts_with({"temperature": 0}), "anthropic:claude-opus-5-5")
        self.assertEqual(self.network_attempts, [])

    def test_listed_in_help(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            migkit.main(["--help"])
        self.assertIn("params --prompts F --model SPEC", out.getvalue())


def anthropic_handler(seen):
    def handler(method, url, headers, body):
        seen.append({"url": url, "headers": dict(headers), "body": body})
        return ok(anthropic_payload("Hello"))
    return handler


class CompareParamTests(CommandBase):
    """The original gap: an Anthropic new-model spec with temperature went out unchecked."""

    def setUp(self):
        super().setUp()
        self.prompts = self.prompts_with({"temperature": 0, "max_tokens": 20})
        self.seen: list = []
        self.use_transport(FakeTransport(anthropic_handler(self.seen)))
        self.baseline = self.dir / "old.jsonl"
        rc, _, err = self.run_quiet(regress.main_capture, [
            "--prompts", str(self.prompts), "--model", "anthropic:claude-sonnet-4-5",
            "--out", str(self.baseline), "--retries", "0"])
        self.assertEqual(rc, 0, err)
        self.seen.clear()

    def compare(self, new, *extra, out="rep"):
        out_dir = self.dir / out
        rc, stdout, stderr = self.run_quiet(regress.main_compare, [
            "--prompts", str(self.prompts), "--old", f"replay:{self.baseline}", "--new", new,
            "--out-dir", str(out_dir), "--retries", "0", *extra])
        payload = json.loads((out_dir / "regression.json").read_text(encoding="utf-8"))
        md = (out_dir / "regression.md").read_text(encoding="utf-8")
        return rc, payload, md, stderr

    def test_original_gap_new_anthropic_model_with_temperature_is_a_finding(self):
        rc, payload, md, stderr = self.compare("anthropic:claude-opus-5-5")
        params = payload["parameters"]
        self.assertEqual(params["blocking"], 1)
        finding = params["findings"][0]
        self.assertEqual((finding["prompt_id"], finding["param"], finding["severity"]),
                         ("a1", "temperature", "error"))
        self.assertEqual(finding["checked"], "2026-12-17")
        self.assertIn("https://docs.anthropic.com", finding["source"])
        self.assertEqual(payload["summary"]["result"], "FAIL")
        self.assertEqual(rc, 1)
        self.assertIn(f"## {TITLE}", md)
        self.assertIn("temperature", md)
        self.assertIn("ERROR prompt a1", stderr)

    def test_default_does_not_drop(self):
        self.compare("anthropic:claude-opus-5-5")
        self.assertEqual(self.seen[0]["body"]["temperature"], 0)

    def test_blocking_finding_fails_even_when_every_answer_passes(self):
        rc, payload, _, _ = self.compare("anthropic:claude-opus-5-5")
        self.assertEqual(payload["summary"]["pass_rate"], 1.0)
        self.assertEqual(payload["summary"]["result"], "FAIL")
        self.assertTrue(any("sent" in n for n in payload["notes"]))

    def test_drop_option_strips_and_records(self):
        rc, payload, md, _ = self.compare("anthropic:claude-opus-5-5", "--drop-rejected-params")
        body = self.seen[0]["body"]
        self.assertNotIn("temperature", body)
        self.assertEqual(body["max_tokens"], 20)
        params = payload["parameters"]
        self.assertTrue(params["drop_rejected"])
        self.assertEqual(params["dropped"], [{"prompt_id": "a1", "param": "temperature"}])
        self.assertEqual(params["blocking"], 0)
        self.assertEqual(payload["summary"]["result"], "PASS")
        self.assertEqual(rc, 0)
        self.assertIn("were dropped", md)
        self.assertTrue(any("dropped" in n for n in payload["notes"]))

    def test_drop_leaves_old_side_untouched(self):
        _, payload, _, _ = self.compare("anthropic:claude-opus-5-5", "--drop-rejected-params")
        self.assertIsNone(payload["results"][0]["old"]["error"])

    def test_clean_new_model_has_empty_section(self):
        rc, payload, md, _ = self.compare("anthropic:claude-sonnet-4-5")
        self.assertEqual(payload["parameters"]["findings"], [])
        self.assertEqual(payload["summary"]["result"], "PASS")
        self.assertEqual(rc, 0)
        self.assertIn("No findings.", md)

    def test_version_option_is_sent_and_checked(self):
        rc, payload, _, _ = self.compare("anthropic:claude-sonnet-4-5?anthropic_version=2026-10-21")
        self.assertEqual(self.seen[0]["headers"]["anthropic-version"], "2026-10-21")
        self.assertEqual(payload["parameters"]["api_version"], "2026-10-21")
        self.assertEqual(payload["parameters"]["blocking"], 1)
        self.assertEqual(rc, 1)

    def test_default_version_header_is_unchanged(self):
        self.compare("anthropic:claude-sonnet-4-5")
        self.assertEqual(self.seen[0]["headers"]["anthropic-version"], "2023-06-01")

    def test_replay_new_side_is_not_checked(self):
        rc, payload, md, _ = self.compare(f"replay:{self.baseline}")
        self.assertFalse(payload["parameters"]["applies"])
        self.assertIn("Not checked", md)
        self.assertEqual(rc, 0)

    def test_warning_does_not_block(self):
        self.prompts = self.prompts_with({"tools": [{"type": "function"}]}, name="w.jsonl")
        self.use_transport(FakeTransport(lambda *a: ok(openai_payload("Hello"))))
        base = self.dir / "w-old.jsonl"
        rc, _, err = self.run_quiet(regress.main_capture, [
            "--prompts", str(self.prompts), "--model", "openai:gpt-4.1", "--out", str(base), "--retries", "0"])
        self.assertEqual(rc, 0, err)
        out_dir = self.dir / "w-rep"
        rc, _, err = self.run_quiet(regress.main_compare, [
            "--prompts", str(self.prompts), "--old", f"replay:{base}", "--new", "openai:gpt-6-luna",
            "--out-dir", str(out_dir), "--retries", "0"])
        payload = json.loads((out_dir / "regression.json").read_text(encoding="utf-8"))
        self.assertEqual(payload["parameters"]["warnings"], 1)
        self.assertEqual(payload["parameters"]["blocking"], 0)
        self.assertEqual(payload["summary"]["result"], "PASS")
        self.assertEqual(rc, 0, err)


class CaptureParamTests(CommandBase):
    def capture(self, model, *extra):
        self.seen: list = []
        self.use_transport(FakeTransport(anthropic_handler(self.seen)))
        out = self.dir / "cap.jsonl"
        rc, _, err = self.run_quiet(regress.main_capture, [
            "--prompts", str(self.prompts_with({"temperature": 0})), "--model", model,
            "--out", str(out), "--retries", "0", *extra])
        header = json.loads(out.read_text(encoding="utf-8").splitlines()[0])
        return rc, header, err

    def test_capture_reports_and_exits_1(self):
        rc, header, err = self.capture("anthropic:claude-opus-5-5")
        self.assertEqual(rc, 1)
        self.assertIn("ERROR prompt a1", err)
        self.assertEqual(self.seen[0]["body"]["temperature"], 0)
        self.assertEqual(header["dropped_params"], [])

    def test_capture_drop_records_in_header(self):
        rc, header, _ = self.capture("anthropic:claude-opus-5-5", "--drop-rejected-params")
        self.assertEqual(rc, 0)
        self.assertNotIn("temperature", self.seen[0]["body"])
        self.assertEqual(header["dropped_params"], [{"prompt_id": "a1", "param": "temperature"}])

    def test_capture_clean_has_no_param_keys(self):
        rc, header, _ = self.capture("anthropic:claude-sonnet-4-5")
        self.assertEqual(rc, 0)
        self.assertNotIn("dropped_params", header)


class HandoverParamTests(CommandBase):
    def regression_json(self, *extra, model="anthropic:claude-opus-5-5"):
        prompts = self.prompts_with({"temperature": 0})
        self.use_transport(FakeTransport(anthropic_handler([])))
        base = self.dir / "b.jsonl"
        self.run_quiet(regress.main_capture, ["--prompts", str(prompts), "--model",
                                              "anthropic:claude-sonnet-4-5", "--out", str(base),
                                              "--retries", "0"])
        out_dir = self.dir / "r"
        self.run_quiet(regress.main_compare, ["--prompts", str(prompts), "--old", f"replay:{base}",
                                              "--new", model, "--out-dir", str(out_dir),
                                              "--retries", "0", *extra])
        return out_dir / "regression.json"

    def handover(self, path):
        out_dir = Path(tempfile.mkdtemp(dir=self.dir))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = handover.main(["--regression", str(path), "--today", "2026-12-17", "--out-dir", str(out_dir)])
        self.assertEqual(rc, 0, err.getvalue())
        return (json.loads((out_dir / "handover.json").read_text(encoding="utf-8")),
                (out_dir / "handover.md").read_text(encoding="utf-8"))

    def test_section_and_open_item_for_blocking_finding(self):
        payload, md = self.handover(self.regression_json())
        self.assertIn(f"## {TITLE}", md)
        self.assertIn("| `a1` | temperature | error |", md)
        self.assertIn("https://docs.anthropic.com (verify)", md)
        texts = [i["text"] for i in payload["open_items"]]
        self.assertTrue(any("rejects 1 parameter finding" in t for t in texts), texts)
        self.assertFalse(any("does not match" in t for t in texts), texts)
        self.assertEqual(payload["regression_runs"][0]["parameters"]["blocking"], 1)

    def test_section_says_what_was_dropped(self):
        payload, md = self.handover(self.regression_json("--drop-rejected-params"))
        self.assertIn("| `a1` | temperature | error |", md)
        self.assertIn("| yes |", md)
        texts = [i["text"] for i in payload["open_items"]]
        self.assertTrue(any("were dropped" in t for t in texts), texts)
        self.assertFalse(any("rejects 1" in t for t in texts), texts)

    def test_clean_run_says_no_findings(self):
        _, md = self.handover(self.regression_json(model="anthropic:claude-sonnet-4-5"))
        self.assertIn("No findings.", md)

    def test_old_regression_file_without_block_is_marked_not_recorded(self):
        fixture = ROOT / "tests" / "fixtures" / "handover" / "regression_pass.json"
        payload, md = self.handover(fixture)
        self.assertIn(f"## {TITLE}", md)
        self.assertIn("Not recorded", md)
        self.assertIsNone(payload["regression_runs"][0]["parameters"])

    def test_no_regression_runs(self):
        out_dir = Path(tempfile.mkdtemp(dir=self.dir))
        scan_fix = ROOT / "tests" / "fixtures" / "handover" / "scan_report.json"
        with contextlib.redirect_stdout(io.StringIO()):
            rc = handover.main(["--scan", str(scan_fix), "--today", "2026-12-17", "--out-dir", str(out_dir)])
        self.assertEqual(rc, 0)
        md = (out_dir / "handover.md").read_text(encoding="utf-8")
        self.assertIn(f"## {TITLE}\n\nNo regression runs were given.", md)


class DisabledCheckTests(CommandBase):
    """Proof that the gap test depends on the check: with it switched off, no finding appears."""

    def test_with_the_rules_removed_the_gap_reappears(self):
        prompts = self.prompts_with({"temperature": 0})
        with mock.patch.object(paramcheck, "rules", return_value={"checked": "x", "rules": []}):
            rc, _, _ = self.params_cmd(prompts, "anthropic:claude-opus-5-5")
        self.assertEqual(rc, 0)  # the unchecked behaviour
        rc, _, _ = self.params_cmd(prompts, "anthropic:claude-opus-5-5")
        self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
