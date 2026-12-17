"""Tests for handover.py and migkit.py. Run with: python3 -m unittest discover -s tests -v"""
from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

import handover  # noqa: E402
import migkit  # noqa: E402
import scan  # noqa: E402

FIX = HERE / "fixtures" / "handover"
SCAN_FIX = FIX / "scan_report.json"
AZ_INV = FIX / "azure_report_inventory.json"
AZ_IAC = FIX / "azure_report_iac.json"
REG_PASS = FIX / "regression_pass.json"
REG_FAIL = FIX / "regression_fail.json"
TODAY = "2026-12-16"
MIGKIT = ROOT / "migkit.py"
HANDOVER_KEYS = {"tool_version", "kind", "title", "today", "generated_at", "inputs", "summary",
                 "timeline", "manual_migration", "regression_runs", "open_items", "sources", "limits"}


def run_handover(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = handover.main(argv)
    return code, out.getvalue(), err.getvalue()


def run_migkit(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = migkit.main(argv)
    return code, out.getvalue(), err.getvalue()


class HandoverCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def fixture(self, path: Path, mutate=None, name: str | None = None) -> str:
        """Copy a fixture (optionally mutated in memory) into the temp dir."""
        doc = json.loads(path.read_text(encoding="utf-8"))
        if mutate is not None:
            mutate(doc)
        target = self.dir / (name or path.name)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        return str(target)

    def write(self, name: str, content: str | bytes) -> str:
        target = self.dir / name
        target.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)
        return str(target)

    def report(self, scans=(), azures=(), regressions=(), extra=(), today: str = TODAY):
        """Run handover into a fresh out dir. Returns (code, out_dir, stdout, stderr)."""
        out_dir = Path(tempfile.mkdtemp(dir=self.dir))
        argv = []
        for path in scans:
            argv += ["--scan", path]
        for path in azures:
            argv += ["--azure", path]
        for path in regressions:
            argv += ["--regression", path]
        argv += ["--today", today, "--out-dir", str(out_dir)] + list(extra)
        code, stdout, stderr = run_handover(argv)
        return code, out_dir, stdout, stderr

    def ok(self, **kwargs):
        code, out_dir, stdout, stderr = self.report(**kwargs)
        self.assertEqual(code, 0, stderr)
        payload = json.loads((out_dir / "handover.json").read_text(encoding="utf-8"))
        md = (out_dir / "handover.md").read_text(encoding="utf-8")
        return payload, md

    def open_texts(self, payload) -> list[str]:
        return [item["text"] for item in payload["open_items"]]


class InputTests(HandoverCase):
    def test_scan_alone(self):
        payload, md = self.ok(scans=[str(SCAN_FIX)])
        self.assertEqual([i["kind"] for i in payload["inputs"]], ["scan"])
        self.assertIn("gpt-4o", md)
        self.assertIn("## What retires when", md)
        self.assertTrue(all(r["what"] for r in payload["timeline"]))

    def test_azure_alone(self):
        payload, md = self.ok(azures=[str(AZ_INV), str(AZ_IAC)])
        self.assertEqual([i["kind"] for i in payload["inputs"]], ["azure", "azure"])
        self.assertEqual({r["provider"] for r in payload["timeline"]}, {
            "Azure (batch)", "Azure (standard)", "Azure (provisioned)"})
        self.assertIn("aoai-eastus/prod-gpt4o", md)

    def test_regression_alone(self):
        payload, md = self.ok(regressions=[str(REG_PASS)])
        self.assertEqual([i["kind"] for i in payload["inputs"]], ["regression"])
        self.assertEqual(len(payload["regression_runs"]), 1)
        self.assertEqual(payload["summary"]["regression_pass"], 1)
        self.assertIn("## Behaviour change (regression runs)", md)

    def test_all_three_together(self):
        payload, md = self.ok(scans=[str(SCAN_FIX)], azures=[str(AZ_INV), str(AZ_IAC)],
                              regressions=[str(REG_PASS), str(REG_FAIL)])
        self.assertEqual(len(payload["inputs"]), 5)
        self.assertEqual(payload["summary"]["regression_pass"], 1)
        self.assertEqual(payload["summary"]["regression_fail"], 1)
        self.assertEqual(payload["summary"]["manual_migration"], 3)
        self.assertEqual(payload["summary"]["retiring_items"], len(payload["timeline"]))
        # The sections come in the order the spec gives.
        headings = [line for line in md.splitlines() if line.startswith("## ")]
        self.assertEqual(headings, [
            "## Inputs", "## Summary", "## What retires when", "## Manual migration needed",
            "## Behaviour change (regression runs)", "## Parameters the new model rejects or changes",
            "## What is left", "## Sources and limits"])

    def test_no_inputs_is_error(self):
        code, _, stderr = run_handover(["--today", TODAY])
        self.assertEqual(code, 2)
        self.assertIn("give at least one input", stderr)

    def test_azure_report_under_scan_flag(self):
        code, _, _, stderr = self.report(scans=[str(AZ_INV)])
        self.assertEqual(code, 2)
        self.assertIn(str(AZ_INV), stderr)
        self.assertIn("azure report, but it was given under --scan", stderr)

    def test_scan_report_under_azure_flag(self):
        code, _, _, stderr = self.report(azures=[str(SCAN_FIX)])
        self.assertEqual(code, 2)
        self.assertIn("scan report, but it was given under --azure", stderr)

    def test_regression_report_under_scan_flag(self):
        code, _, _, stderr = self.report(scans=[str(REG_PASS)])
        self.assertEqual(code, 2)
        self.assertIn("regression report, but it was given under --scan", stderr)

    def test_scan_report_under_regression_flag(self):
        code, _, _, stderr = self.report(regressions=[str(SCAN_FIX)])
        self.assertEqual(code, 2)
        self.assertIn("scan report, but it was given under --regression", stderr)

    def test_not_json_is_error(self):
        path = self.write("broken.json", "{not json")
        code, _, _, stderr = self.report(scans=[path])
        self.assertEqual(code, 2)
        self.assertIn("not JSON", stderr)
        self.assertIn("broken.json", stderr)

    def test_json_that_is_not_an_object_is_error(self):
        path = self.write("list.json", "[1, 2, 3]")
        code, _, _, stderr = self.report(scans=[path])
        self.assertEqual(code, 2)
        self.assertIn("expected a JSON object", stderr)

    def test_non_utf8_is_error(self):
        path = self.write("latin.json", b"\xff\xfe\x00bad")
        code, _, _, stderr = self.report(scans=[path])
        self.assertEqual(code, 2)
        self.assertIn("latin.json", stderr)

    def test_missing_file_is_error(self):
        missing = str(self.dir / "does-not-exist.json")
        code, _, _, stderr = self.report(scans=[missing])
        self.assertEqual(code, 2)
        self.assertIn("file not found", stderr)
        self.assertIn("does-not-exist.json", stderr)

    def test_unreadable_file_is_error(self):
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("root can read files with mode 000")
        path = self.fixture(SCAN_FIX)
        os.chmod(path, 0)
        self.addCleanup(os.chmod, path, 0o600)
        code, _, _, stderr = self.report(scans=[path])
        self.assertEqual(code, 2)
        self.assertIn("cannot read", stderr)
        self.assertIn("scan_report.json", stderr)

    def test_directory_given_as_file_is_error(self):
        code, _, _, stderr = self.report(scans=[str(self.dir)])
        self.assertEqual(code, 2)
        self.assertIn("cannot read", stderr)

    def test_unknown_kind_is_error(self):
        path = self.fixture(SCAN_FIX, lambda d: d.update({"kind": "other"}), name="odd.json")
        code, _, _, stderr = self.report(scans=[path])
        self.assertEqual(code, 2)
        self.assertIn("not a scan, azure or regression report", stderr)

    def test_missing_required_key_is_error(self):
        path = self.fixture(SCAN_FIX, lambda d: d.pop("not_scanned"), name="partial.json")
        code, _, _, stderr = self.report(scans=[path])
        self.assertEqual(code, 2)
        self.assertIn("missing key(s): not_scanned", stderr)
        self.assertIn("partial.json", stderr)

    def test_regression_with_bad_result_is_error(self):
        path = self.fixture(REG_PASS, lambda d: d["summary"].update({"result": "MAYBE"}))
        code, _, _, stderr = self.report(regressions=[path])
        self.assertEqual(code, 2)
        self.assertIn("PASS or FAIL", stderr)

    def test_bad_date_in_scan_row_is_error(self):
        path = self.fixture(SCAN_FIX, lambda d: d["summary"][0].update({"shutdown_date": "2027-13-01"}))
        code, _, _, stderr = self.report(scans=[path])
        self.assertEqual(code, 2)
        self.assertIn("gpt-4o shutdown_date", stderr)

    def test_bad_today_is_error(self):
        code, _, _, stderr = self.report(scans=[str(SCAN_FIX)], today="2026-02-30")
        self.assertEqual(code, 2)
        self.assertIn("--today must be YYYY-MM-DD", stderr)

    def test_negative_stale_days_is_error(self):
        code, _, _, stderr = self.report(scans=[str(SCAN_FIX)], extra=["--stale-days", "-1"])
        self.assertEqual(code, 2)
        self.assertIn("--stale-days must be 0 or more", stderr)

    def test_non_numeric_stale_days_is_error(self):
        code, _, _, _ = self.report(scans=[str(SCAN_FIX)], extra=["--stale-days", "soon"])
        self.assertEqual(code, 2)

    def test_writes_both_files(self):
        code, out_dir, _, _ = self.report(scans=[str(SCAN_FIX)])
        self.assertEqual(code, 0)
        self.assertTrue((out_dir / "handover.md").is_file())
        self.assertTrue((out_dir / "handover.json").is_file())


class TimelineTests(HandoverCase):
    def test_empty_scan_says_none(self):
        def empty(d):
            d["summary"] = []
            d["findings"] = []
            d["finding_count"] = 0
            d["not_scanned"]["files"] = 0
        payload, md = self.ok(scans=[self.fixture(SCAN_FIX, empty, name="empty.json")])
        self.assertEqual(payload["timeline"], [])
        self.assertEqual(payload["summary"]["retiring_items"], 0)
        self.assertIn("Retiring items: none", md)
        self.assertIn("## What retires when\n\nNone.", md)
        self.assertEqual(payload["open_items"], [])
        self.assertIn("Nothing is open.", md)

    def test_real_empty_scan_says_none(self):
        tree = self.dir / "clean"
        tree.mkdir()
        (tree / "app.py").write_text("print('no model here')\n", encoding="utf-8")
        out = self.dir / "scan-out"
        proc = subprocess.run([sys.executable, str(ROOT / "scan.py"), str(tree),
                               "--today", TODAY, "--out-dir", str(out)],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload, md = self.ok(scans=[str(out / "report.json")])
        self.assertEqual(payload["timeline"], [])
        self.assertIn("Retiring items: none", md)

    def test_days_left_recomputed_from_today(self):
        def wrong_days(d):
            for row in d["summary"]:
                row["days_left"] = 999
            for row in d["findings"]:
                row["days_left"] = 999
        path = self.fixture(SCAN_FIX, wrong_days, name="wrong_days.json")
        payload, _ = self.ok(scans=[path])
        gpt = next(r for r in payload["timeline"] if r["what"] == "gpt-4o")
        self.assertEqual(gpt["days_left"], 29)
        later, _ = self.ok(scans=[path], today="2026-12-30")
        gpt_later = next(r for r in later["timeline"] if r["what"] == "gpt-4o")
        self.assertEqual(gpt_later["days_left"], 15)

    def test_already_retired_wording(self):
        payload, md = self.ok(scans=[str(SCAN_FIX)])
        claude = next(r for r in payload["timeline"] if r["what"] == "claude-3-5-sonnet-20241022")
        self.assertEqual(claude["days_left"], -55)
        self.assertEqual(claude["status"], "already retired")
        self.assertIn("retired 55 days ago", md)

    def test_already_retired_singular_day(self):
        _, md = self.ok(scans=[str(SCAN_FIX)], today="2026-10-23")
        self.assertIn("retired 1 day ago", md)

    def test_timeline_soonest_first(self):
        payload, _ = self.ok(scans=[str(SCAN_FIX)], azures=[str(AZ_INV), str(AZ_IAC)])
        dates = [r["date"] for r in payload["timeline"]]
        self.assertEqual(dates, sorted(dates))
        self.assertEqual(payload["timeline"][0]["date"], "2026-01-04")

    def test_azure_rows_only_for_retiring_and_fine_tuned(self):
        payload, _ = self.ok(azures=[str(AZ_INV), str(AZ_IAC)])
        whats = [r["what"] for r in payload["timeline"]]
        self.assertIn("gpt-4o-2024-08-06.ft-abc123", whats)
        self.assertNotIn("my-custom-model 1", whats)  # not-listed: informational only
        self.assertEqual(sum(1 for r in payload["timeline"] if r["where"] == "aoai-dev/dev-gpt4o-unpinned"), 0)
        self.assertEqual(len(payload["timeline"]), 5)

    def test_azure_where_and_what(self):
        payload, _ = self.ok(azures=[str(AZ_INV), str(AZ_IAC)])
        by_where = {r["where"]: r for r in payload["timeline"]}
        self.assertEqual(by_where["aoai-eastus/prod-gpt4o"]["what"], "gpt-4o 2024-05-13")
        self.assertEqual(by_where["infra/main.bicep:14"]["what"], "gpt-4o 2024-05-13")
        self.assertEqual(by_where["infra/main.bicep:14"]["provider"], "Azure (standard)")

    def test_fine_tuned_notes_are_marked(self):
        payload, _ = self.ok(azures=[str(AZ_INV)])
        ft = next(r for r in payload["timeline"] if r["what"].startswith("gpt-4o-2024-08-06.ft"))
        self.assertTrue(ft["notes"].startswith("Fine-tuned model."))

    def test_replacement_dash_is_missing(self):
        payload, _ = self.ok(scans=[str(SCAN_FIX)])
        davinci = next(r for r in payload["timeline"] if r["what"] == "text-davinci-003")
        self.assertIsNone(davinci["replacement"])

    def test_pipes_and_backticks_escaped_in_markdown(self):
        def odd_id(d):
            d["summary"][0]["model_id"] = "gpt|4`o-x"
        payload, md = self.ok(scans=[self.fixture(SCAN_FIX, odd_id, name="odd_id.json")])
        self.assertIn("gpt\\|4'o-x", md)
        self.assertNotIn("gpt|4`o-x", md)
        # The JSON keeps the raw value; it is data, not a Markdown cell.
        self.assertTrue(any(r["what"] == "gpt|4`o-x" for r in payload["timeline"]))

    def test_html_and_brackets_escaped_in_markdown(self):
        def hostile(d):
            d["summary"][0]["model_id"] = "<img src=x onerror=alert(1)>"
            d["summary"][0]["replacement"] = "[click](http://example.test)"
        _, md = self.ok(scans=[self.fixture(SCAN_FIX, hostile, name="hostile.json")])
        self.assertNotIn("<img", md)
        self.assertIn("&lt;img", md)
        self.assertIn("\\[click\\]", md)

    def test_iac_expression_brackets_escaped(self):
        _, md = self.ok(azures=[str(AZ_IAC)])
        self.assertIn("\\[parameters('modelName')\\]", md)

    def test_azure_resolution_notes_reach_the_timeline(self):
        doc = json.loads(AZ_IAC.read_text(encoding="utf-8"))
        doc["deployments"][0]["notes_resolution"] = ["deployed only when: useEval"]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "azure-report.json"
            path.write_text(json.dumps(doc), encoding="utf-8")
            payload, md = self.ok(azures=[str(path)])
        self.assertIn("(deployed only when: useEval)", md)
        row = next(r for r in payload["timeline"] if r["where"] == "infra/main.bicep:14")
        self.assertIn("deployed only when: useEval", row["notes"])

    def test_azure_without_resolution_notes_is_unchanged(self):
        payload, _ = self.ok(azures=[str(AZ_IAC)])
        row = next(r for r in payload["timeline"] if r["where"] == "infra/main.bicep:14")
        self.assertNotIn("(", row["notes"])

    def _azure_variant(self, change):
        doc = json.loads(AZ_IAC.read_text(encoding="utf-8"))
        change(doc)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "azure-report.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        return str(path)

    def test_unknown_deployment_type_is_an_open_item(self):
        def change(doc):
            doc["deployments"][0]["deployment_type"] = "unknown"
            doc["deployments"][0]["type_unknown"] = True
        payload, _ = self.ok(azures=[self._azure_variant(change)])
        kinds = [i["kind"] for i in payload["open_items"]]
        self.assertIn("type-unknown", kinds)

    def test_known_deployment_type_is_not_an_open_item(self):
        def change(doc):
            doc["deployments"][0]["deployment_type"] = "provisioned"
            doc["deployments"][0]["type_unknown"] = False
        payload, _ = self.ok(azures=[self._azure_variant(change)])
        self.assertNotIn("type-unknown", [i["kind"] for i in payload["open_items"]])

    def test_loop_without_configs_is_an_open_item(self):
        def change(doc):
            doc["deployments"][1]["match"] = "loop"
            doc["summary"]["loop_without_configs"] = True
        payload, _ = self.ok(azures=[self._azure_variant(change)])
        self.assertIn("loop-inputs", [i["kind"] for i in payload["open_items"]])

    def test_source_matches_provider(self):
        payload, _ = self.ok(scans=[str(SCAN_FIX)])
        by_what = {r["what"]: r for r in payload["timeline"]}
        self.assertEqual(by_what["gpt-4o"]["source"],
                         "https://developers.openai.com/api/docs/deprecations")
        self.assertEqual(by_what["claude-3-5-sonnet-20241022"]["source"],
                         "https://platform.claude.com/docs/en/about-claude/model-deprecations")


class OpenItemTests(HandoverCase):
    def test_stale_data_open_item(self):
        def old_fetch(d):
            d["data"]["fetched"] = ["2026-10-01"]
        path = self.fixture(SCAN_FIX, old_fetch, name="old_fetch.json")
        payload, _ = self.ok(scans=[path])
        self.assertIn("re-check vendor dates (data fetched 2026-10-01)", self.open_texts(payload))

    def test_stale_data_respects_stale_days(self):
        def old_fetch(d):
            d["data"]["fetched"] = ["2026-10-01"]
        path = self.fixture(SCAN_FIX, old_fetch, name="old_fetch.json")
        code, out_dir, _, stderr = self.report(scans=[path], extra=["--stale-days", "120"])
        self.assertEqual(code, 0, stderr)
        payload = json.loads((out_dir / "handover.json").read_text(encoding="utf-8"))
        self.assertFalse(any("re-check vendor dates" in t for t in self.open_texts(payload)))

    def test_fresh_data_has_no_stale_item(self):
        payload, _ = self.ok(scans=[str(SCAN_FIX)])
        self.assertFalse(any("re-check vendor dates" in t for t in self.open_texts(payload)))

    def test_stale_days_zero_flags_one_day_old_data(self):
        def yesterday(d):
            d["data"]["fetched"] = ["2026-12-15"]
        path = self.fixture(SCAN_FIX, yesterday, name="yesterday.json")
        payload, _ = self.ok(scans=[path], extra=["--stale-days", "0"])
        self.assertIn("re-check vendor dates (data fetched 2026-12-15)", self.open_texts(payload))

    def test_azure_stale_data(self):
        def old_fetch(d):
            d["data"]["fetched"] = "2026-09-01"
        path = self.fixture(AZ_INV, old_fetch, name="az_old.json")
        payload, _ = self.ok(azures=[path])
        self.assertIn("re-check vendor dates (data fetched 2026-09-01)", self.open_texts(payload))

    def test_no_regression_evidence_without_runs(self):
        payload, _ = self.ok(scans=[str(SCAN_FIX)], azures=[str(AZ_INV)])
        texts = self.open_texts(payload)
        self.assertIn("no regression evidence for gpt-4o", texts)
        self.assertIn("no regression evidence for text-davinci-003", texts)
        self.assertIn("no regression evidence for gpt-4o-mini (aoai-batch/batch-gpt4o-mini)", texts)

    def test_evidence_absent_when_matching_run_exists(self):
        payload, _ = self.ok(scans=[str(SCAN_FIX)], azures=[str(AZ_INV)], regressions=[str(REG_PASS)])
        texts = self.open_texts(payload)
        # The gpt-4o scan row and the gpt-4o Azure rows have a matching run (old.model gpt-4o).
        self.assertNotIn("no regression evidence for gpt-4o", texts)
        self.assertFalse(any(t.startswith("no regression evidence for gpt-4o (") for t in texts), texts)
        # Items with no matching run are still open.
        self.assertIn("no regression evidence for text-davinci-003", texts)
        self.assertTrue(any(t.startswith("no regression evidence for gpt-4o-mini") for t in texts))

    def test_evidence_match_is_case_insensitive(self):
        path = self.fixture(REG_PASS, lambda d: d["old"].update({"model": "GPT-4O"}), name="upper.json")
        payload, _ = self.ok(scans=[str(SCAN_FIX)], regressions=[path])
        self.assertNotIn("no regression evidence for gpt-4o", self.open_texts(payload))

    def test_evidence_matches_deployment_name(self):
        path = self.fixture(REG_PASS, lambda d: d["old"].update({"model": "PROD-GPT4O"}), name="deploy.json")
        payload, _ = self.ok(azures=[str(AZ_INV)], regressions=[path])
        texts = self.open_texts(payload)
        self.assertFalse(any("aoai-eastus/prod-gpt4o" in t for t in texts), texts)

    def test_fail_run_open_item(self):
        payload, _ = self.ok(regressions=[str(REG_FAIL)])
        self.assertIn(
            "regression run anthropic:claude-3-5-sonnet-20241022 -> anthropic:claude-sonnet-4-5 "
            "(prompts-extra.jsonl) FAILED: pass rate 33.3% vs threshold 95.0%; 2 regression(s)",
            self.open_texts(payload))

    def test_no_fail_item_for_passing_run(self):
        payload, _ = self.ok(regressions=[str(REG_PASS)])
        self.assertFalse(any("FAILED" in t for t in self.open_texts(payload)))

    def test_new_model_errors_open_item(self):
        payload, _ = self.ok(regressions=[str(REG_FAIL)])
        self.assertTrue(any("1 error(s) on the new model" in t for t in self.open_texts(payload)))

    def test_recorded_result_mismatch_open_item(self):
        path = self.fixture(REG_FAIL, lambda d: d["summary"].update({"result": "PASS"}), name="mismatch.json")
        payload, _ = self.ok(regressions=[path])
        self.assertTrue(any("does not match pass rate" in t for t in self.open_texts(payload)))

    def test_version_not_pinned_open_item(self):
        payload, _ = self.ok(azures=[str(AZ_INV), str(AZ_IAC)])
        texts = self.open_texts(payload)
        self.assertIn("Azure version not pinned: aoai-dev/dev-gpt4o-unpinned (gpt-4o); candidates: "
                      "2024-05-13 retires 2027-01-14; 2024-08-06 retires 2027-02-01", texts)
        self.assertIn("Azure version not pinned: infra/dev.tf:7 (gpt-4o); candidates: "
                      "2024-05-13 retires 2027-01-14", texts)

    def test_unresolved_open_item_has_file_and_line(self):
        payload, _ = self.ok(azures=[str(AZ_IAC)])
        self.assertTrue(any(t.startswith("Azure value could not be resolved: infra/main.bicep:30")
                            for t in self.open_texts(payload)))

    def test_fine_tuned_without_date_open_item(self):
        def no_date(d):
            d["deployments"][4]["retirement_date"] = None
        payload, _ = self.ok(azures=[self.fixture(AZ_INV, no_date, name="nodate.json")])
        self.assertTrue(any("no retirement date listed for gpt-4o-2024-08-06.ft-abc123"
                            in t for t in self.open_texts(payload)))

    def test_replacement_missing_open_item(self):
        payload, _ = self.ok(scans=[str(SCAN_FIX)])
        self.assertIn("no replacement named by the vendor for text-davinci-003",
                      self.open_texts(payload))

    def test_scan_errors_and_not_scanned_open_items(self):
        def noisy(d):
            d["errors"] = [{"file": "x.py", "error": "boom"}]
        path = self.fixture(SCAN_FIX, noisy, name="noisy.json")
        payload, _ = self.ok(scans=[path])
        texts = self.open_texts(payload)
        self.assertIn("scan reported 1 error(s) (noisy.json)", texts)
        self.assertIn("scan did not read 2 file(s) (noisy.json)", texts)

    def test_no_scan_error_item_when_clean(self):
        payload, _ = self.ok(scans=[str(SCAN_FIX)])
        self.assertFalse(any(t.startswith("scan reported") for t in self.open_texts(payload)))

    def test_azure_errors_open_item(self):
        payload, _ = self.ok(azures=[str(AZ_IAC)])
        self.assertIn("azure report reported 1 error(s) (azure_report_iac.json)", self.open_texts(payload))

    def test_already_retired_open_item(self):
        payload, _ = self.ok(scans=[str(SCAN_FIX)])
        self.assertIn("claude-3-5-sonnet-20241022 is already retired (2026-10-22)",
                      self.open_texts(payload))

    def test_open_item_kinds_for_all_inputs(self):
        payload, _ = self.ok(scans=[str(SCAN_FIX)], azures=[str(AZ_INV), str(AZ_IAC)],
                             regressions=[str(REG_FAIL)])
        kinds = {item["kind"] for item in payload["open_items"]}
        # no-date needs a fine-tuned or retiring record without a date: not in these fixtures.
        self.assertEqual(kinds, {"no-regression-evidence", "regression-fail", "regression-errors",
                                 "version-not-pinned", "unresolved", "no-replacement",
                                 "scan-not-scanned", "azure-errors", "already-retired"})
        self.assertNotIn("data-stale", kinds)
        self.assertEqual(payload["summary"]["open_items"], len(payload["open_items"]))


class RegressionSectionTests(HandoverCase):
    def test_passing_run_section(self):
        payload, md = self.ok(regressions=[str(REG_PASS)])
        self.assertIn("### Run 1: `openai:gpt-4o` -> `openai:gpt-6-luna`", md)
        self.assertIn("(sha256 `3f1c9a7e2b4d`)", md)
        self.assertIn("Result: PASS, pass rate 100.0% vs threshold 95.0% (3 of 3 prompts)", md)
        self.assertIn("Regressions: none", md)
        self.assertIn("Cost: no prices given", md)
        self.assertIn("Judge: no judge", md)
        self.assertIn("Latency p50: old 812 ms, new 640 ms", md)
        self.assertIn("Tokens in/out: old 310/190, new 310/205", md)

    def test_failing_run_section(self):
        payload, md = self.ok(regressions=[str(REG_FAIL)])
        self.assertIn("Result: FAIL, pass rate 33.3% vs threshold 95.0% (1 of 3 prompts)", md)
        self.assertIn("Regressions: p2 (json, length_ratio), p3 (new call error)", md)
        self.assertIn("Errors: old 0, new 1", md)
        self.assertIn("Cost: old 0.0123, new 0.0345, change 180.5%", md)
        self.assertIn("Judge: equivalent 1, better 0, worse 1, error 0", md)

    def test_prompt_sha_is_truncated_everywhere(self):
        payload, md = self.ok(regressions=[str(REG_PASS)])
        full = json.loads(REG_PASS.read_text(encoding="utf-8"))["prompts_sha256"]
        self.assertNotIn(full, md)
        self.assertEqual(payload["regression_runs"][0]["prompts_sha256_prefix"], full[:12])

    def test_run_counts_in_summary(self):
        payload, md = self.ok(regressions=[str(REG_PASS), str(REG_FAIL)])
        self.assertEqual(payload["summary"]["regression_runs"], 2)
        self.assertIn("Regression runs: 2 (PASS 1, FAIL 1)", md)

    def test_no_runs_message(self):
        _, md = self.ok(scans=[str(SCAN_FIX)])
        self.assertIn("No regression runs were given.", md)

    def test_run_prices_present(self):
        def priced(d):
            d["summary"]["cost"] = {"old": 0.5, "new": None}
        _, md = self.ok(regressions=[self.fixture(REG_PASS, priced, name="priced.json")])
        self.assertIn("Cost: old 0.5000, new n/a", md)

    def test_regression_metrics_missing_are_n_a(self):
        def bare(d):
            d["summary"].pop("latency_ms")
            d["summary"].pop("tokens")
        _, md = self.ok(regressions=[self.fixture(REG_PASS, bare, name="bare.json")])
        self.assertIn("Latency p50: old n/a, new n/a", md)
        self.assertIn("Tokens in/out: old n/a/n/a, new n/a/n/a", md)

    def test_regression_judge_block_is_shown(self):
        payload, _ = self.ok(regressions=[str(REG_FAIL)])
        self.assertEqual(payload["regression_runs"][0]["judge"]["worse"], 1)


class SourcesAndJsonTests(HandoverCase):
    def test_sources_listed_with_fetched_date(self):
        _, md = self.ok(scans=[str(SCAN_FIX)])
        self.assertIn("https://developers.openai.com/api/docs/deprecations (fetched 2026-12-16; "
                      "from `scan_report.json`)", md)

    def test_azure_sources_deduplicated(self):
        payload, md = self.ok(azures=[str(AZ_INV), str(AZ_IAC)])
        urls = [s["url"] for s in payload["sources"]]
        self.assertEqual(len(urls), len(set(urls)))
        self.assertEqual(md.count("model-retirement-schedule (fetched"), 1)
        schedule = next(s for s in payload["sources"] if s["url"].endswith("model-retirement-schedule"))
        self.assertEqual(sorted(schedule["inputs"]), sorted(["azure_report_inventory.json",
                                                             "azure_report_iac.json"]))

    def test_limits_are_fixed_bullets(self):
        payload, md = self.ok(scans=[str(SCAN_FIX)])
        self.assertIn("Regression evidence is matched to items by model name only", md)
        self.assertIn("Azure retirement dates are Microsoft's", md)
        self.assertIn("The code scan matches exact model IDs, not deployment names.", md)
        self.assertEqual(payload["limits"], list(handover.LIMITS))

    def test_json_shape(self):
        payload, _ = self.ok(scans=[str(SCAN_FIX)], azures=[str(AZ_INV)], regressions=[str(REG_PASS)])
        self.assertEqual(set(payload), HANDOVER_KEYS)
        self.assertEqual(payload["kind"], "handover")
        self.assertEqual(payload["tool_version"], scan.TOOL_VERSION)
        self.assertEqual(payload["today"], TODAY)
        self.assertRegex(payload["generated_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertEqual(set(payload["summary"]), {
            "retiring_items", "already_retired", "earliest_date", "earliest_days_left",
            "manual_migration", "regression_runs", "regression_pass", "regression_fail",
            "open_items"})
        for item in payload["open_items"]:
            self.assertEqual(set(item), {"kind", "text"})

    def test_inputs_record_their_own_date_and_basename(self):
        payload, _ = self.ok(scans=[str(SCAN_FIX)], azures=[str(AZ_INV)], regressions=[str(REG_PASS)])
        by_kind = {i["kind"]: i for i in payload["inputs"]}
        self.assertEqual(by_kind["scan"]["file"], "scan_report.json")
        self.assertEqual(by_kind["scan"]["date"], "2026-12-16")
        self.assertEqual(by_kind["scan"]["tool_version"], "1.3.0")
        self.assertEqual(by_kind["azure"]["date"], "2026-12-16")
        self.assertEqual(by_kind["regression"]["date"], "2026-12-16")
        self.assertEqual(by_kind["regression"]["tool_version"], "1.4.0")
        for item in payload["inputs"]:
            self.assertNotIn("/", item["file"])

    def test_title_default_and_custom(self):
        _, md = self.ok(scans=[str(SCAN_FIX)])
        self.assertTrue(md.startswith("# Model retirement migration report\n"))
        code, out_dir, _, _ = self.report(scans=[str(SCAN_FIX)], extra=["--title", "Q1 review"])
        self.assertEqual(code, 0)
        self.assertTrue((out_dir / "handover.md").read_text().startswith("# Q1 review\n"))
        payload = json.loads((out_dir / "handover.json").read_text())
        self.assertEqual(payload["title"], "Q1 review")

    def test_manual_migration_section(self):
        payload, md = self.ok(azures=[str(AZ_INV)])
        self.assertEqual(payload["summary"]["manual_migration"], 3)
        self.assertEqual([m["what"] for m in payload["manual_migration"]],
                         ["gpt-4o-mini 2024-07-18", "gpt-4o 2024-05-13", "gpt-4o 2024-08-06"])
        self.assertIn("| 2027-02-01 | 47 | `gpt-4o 2024-08-06` | aoai-eastus/prov-gpt4o | provisioned |", md)

    def test_no_manual_migration_says_none(self):
        _, md = self.ok(scans=[str(SCAN_FIX)])
        self.assertIn("## Manual migration needed\n\nNone.", md)

    def test_unlisted_azure_record_not_in_timeline(self):
        payload, _ = self.ok(azures=[str(AZ_INV)])
        self.assertFalse(any("my-custom-model" in r["what"] for r in payload["timeline"]))


class EndToEndTests(HandoverCase):
    def test_real_scan_report_feeds_handover(self):
        tree = self.dir / "tree"
        tree.mkdir()
        (tree / "app.py").write_text('client.chat(model="gpt-4o")\n', encoding="utf-8")
        out = self.dir / "scan-out"
        proc = subprocess.run([sys.executable, str(ROOT / "scan.py"), str(tree),
                               "--today", TODAY, "--out-dir", str(out)],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        report = json.loads((out / "report.json").read_text(encoding="utf-8"))
        row = next(r for r in report["summary"] if r["model_id"] == "gpt-4o")
        payload, md = self.ok(scans=[str(out / "report.json")])
        timeline = next(r for r in payload["timeline"] if r["what"] == "gpt-4o")
        self.assertEqual(timeline["date"], row["shutdown_date"])
        self.assertEqual(timeline["days_left"], (dt.date.fromisoformat(row["shutdown_date"])
                                                 - dt.date(2026, 12, 16)).days)
        self.assertEqual(timeline["replacement"], row["replacement"])
        self.assertIn("code: 1 occurrence(s) in 1 file(s) under tree", md)

    def test_migkit_report_subprocess_from_other_directory(self):
        out = self.dir / "subout"
        proc = subprocess.run([sys.executable, str(MIGKIT), "report", "--scan", str(SCAN_FIX),
                               "--today", TODAY, "--out-dir", str(out)],
                              cwd=str(self.dir), capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((out / "handover.md").is_file())
        self.assertIn("Hand-over:", proc.stdout)

    def test_migkit_report_error_exit_code(self):
        proc = subprocess.run([sys.executable, str(MIGKIT), "report"],
                              cwd=str(self.dir), capture_output=True, text=True)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("give at least one input", proc.stderr)


class MigkitTests(HandoverCase):
    def fake(self, name: str, **functions):
        module = types.ModuleType(name)
        for fn_name, fn in functions.items():
            setattr(module, fn_name, fn)
        return module

    def test_version(self):
        code, out, _ = run_migkit(["--version"])
        self.assertEqual(code, 0)
        self.assertEqual(out, f"migkit {scan.TOOL_VERSION}\n")

    def test_version_from_other_directory(self):
        proc = subprocess.run([sys.executable, str(MIGKIT), "--version"],
                              cwd=str(self.dir), capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), f"migkit {scan.TOOL_VERSION}")

    def test_no_command_returns_2_with_usage(self):
        code, _, err = run_migkit([])
        self.assertEqual(code, 2)
        self.assertIn("usage: migkit.py", err)

    def test_unknown_command_returns_2(self):
        code, _, err = run_migkit(["bogus"])
        self.assertEqual(code, 2)
        self.assertIn("unknown command: bogus", err)
        self.assertIn("usage: migkit.py", err)

    def test_help_returns_0(self):
        code, out, _ = run_migkit(["--help"])
        self.assertEqual(code, 0)
        self.assertIn("commands:", out)

    def test_unknown_command_subprocess_exit_code(self):
        proc = subprocess.run([sys.executable, str(MIGKIT), "nope"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 2)

    def test_dispatch_azure_iac(self):
        fake = self.fake("azure_scan", main_iac=mock.Mock(return_value=7))
        with mock.patch.dict(sys.modules, {"azure_scan": fake}):
            code, _, _ = run_migkit(["azure-iac", "infra", "--today", TODAY])
        self.assertEqual(code, 7)
        fake.main_iac.assert_called_once_with(["infra", "--today", TODAY])

    def test_dispatch_azure_inventory(self):
        fake = self.fake("azure_scan", main_inventory=mock.Mock(return_value=0))
        with mock.patch.dict(sys.modules, {"azure_scan": fake}):
            code, _, _ = run_migkit(["azure-inventory", "a.json", "-"])
        self.assertEqual(code, 0)
        fake.main_inventory.assert_called_once_with(["a.json", "-"])

    def test_dispatch_capture(self):
        fake = self.fake("regress", main_capture=mock.Mock(return_value=1))
        with mock.patch.dict(sys.modules, {"regress": fake}):
            code, _, _ = run_migkit(["capture", "--prompts", "p.jsonl", "--model", "openai:x"])
        self.assertEqual(code, 1)
        fake.main_capture.assert_called_once_with(["--prompts", "p.jsonl", "--model", "openai:x"])

    def test_dispatch_compare(self):
        fake = self.fake("regress", main_compare=mock.Mock(return_value=0))
        with mock.patch.dict(sys.modules, {"regress": fake}):
            code, _, _ = run_migkit(["compare", "--old", "a", "--new", "b"])
        self.assertEqual(code, 0)
        fake.main_compare.assert_called_once_with(["--old", "a", "--new", "b"])

    def test_dispatch_report(self):
        fake = self.fake("handover", main=mock.Mock(return_value=0))
        with mock.patch.dict(sys.modules, {"handover": fake}):
            code, _, _ = run_migkit(["report", "--scan", "r.json"])
        self.assertEqual(code, 0)
        fake.main.assert_called_once_with(["--scan", "r.json"])

    def test_systemexit_from_target_becomes_2(self):
        fake = self.fake("azure_scan", main_iac=mock.Mock(side_effect=SystemExit(2)))
        with mock.patch.dict(sys.modules, {"azure_scan": fake}):
            code, _, _ = run_migkit(["azure-iac", "x"])
        self.assertEqual(code, 2)

    def test_missing_target_module_returns_2(self):
        with mock.patch.dict(sys.modules, {"azure_scan": None}):
            code, _, err = run_migkit(["azure-iac", "x"])
        self.assertEqual(code, 2)
        self.assertIn("cannot load azure_scan for 'azure-iac'", err)

    def test_report_works_when_other_modules_are_broken(self):
        out = self.dir / "independent"
        with mock.patch.dict(sys.modules, {"azure_scan": None, "regress": None}):
            code, _, _ = run_migkit(["report", "--scan", str(SCAN_FIX), "--today", TODAY,
                                     "--out-dir", str(out)])
        self.assertEqual(code, 0)
        self.assertTrue((out / "handover.md").is_file())

    def test_importing_migkit_does_not_import_targets(self):
        code = ("import sys; sys.path.insert(0, %r); import migkit; "
                "print(any(m in sys.modules for m in ('azure_scan', 'regress', 'handover')))"
                % str(ROOT))
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "False")


class ReviewFixHandoverTests(HandoverCase):
    def run_main(self, scan_path, out="out"):
        out_dir = self.dir / out
        code, _, err = run_handover(["--scan", scan_path, "--today", TODAY, "--out-dir", str(out_dir)])
        return code, err, out_dir

    # 7. a string where a list is expected is one item
    def test_scan_source_urls_string_is_one_url(self):
        def mutate(doc):
            doc["data"]["source_urls"] = "https://x.example.test/a"
        path = self.fixture(SCAN_FIX, mutate=mutate, name="scan_str_urls.json")
        code, err, out_dir = self.run_main(path)
        self.assertEqual(code, 0, err)
        payload = json.loads((out_dir / "handover.json").read_text(encoding="utf-8"))
        urls = [s["url"] for s in payload["sources"]]
        self.assertIn("https://x.example.test/a", urls)
        self.assertFalse(any(len(u) == 1 for u in urls), urls)

    def test_scan_fetched_string_is_one_date(self):
        def mutate(doc):
            doc["data"]["fetched"] = "2026-12-01"
        path = self.fixture(SCAN_FIX, mutate=mutate, name="scan_str_fetched.json")
        code, err, out_dir = self.run_main(path)
        self.assertEqual(code, 0, err)
        text = (out_dir / "handover.json").read_text(encoding="utf-8")
        self.assertIn("2026-12-01", text)

    def test_azure_notes_resolution_string_is_one_note(self):
        def mutate(doc):
            doc["deployments"][0]["notes_resolution"] = "Check the lifecycle page"
        path = self.fixture(AZ_INV, mutate=mutate, name="az_str_notes.json")
        out_dir = self.dir / "az-out"
        code, _, err = run_handover(["--azure", path, "--today", TODAY, "--out-dir", str(out_dir)])
        self.assertEqual(code, 0, err)
        text = (out_dir / "handover.json").read_text(encoding="utf-8")
        self.assertIn("Check the lifecycle page", text)
        self.assertNotIn("C; h; e", text)

    # 8. NaN, Infinity and out-of-range numbers are rejected, naming the file
    def _with_extra(self, literal: str) -> str:
        doc = json.loads(SCAN_FIX.read_text(encoding="utf-8"))
        text = json.dumps(doc, ensure_ascii=False)
        assert text.endswith("}")
        path = self.dir / "scan_extra.json"
        path.write_text(text[:-1] + ', "extra": ' + literal + "}", encoding="utf-8")
        return str(path)

    def test_nan_in_input_is_rejected(self):
        path = self._with_extra("NaN")
        code, _, err = run_handover(["--scan", path, "--today", TODAY, "--out-dir", str(self.dir / "n")])
        self.assertEqual(code, 2)
        self.assertIn("scan_extra.json", err)

    def test_infinity_in_input_is_rejected(self):
        path = self._with_extra("Infinity")
        code, _, err = run_handover(["--scan", path, "--today", TODAY, "--out-dir", str(self.dir / "i")])
        self.assertEqual(code, 2)
        self.assertIn("scan_extra.json", err)

    def test_overflowing_float_literal_is_rejected(self):
        path = self._with_extra("1e400")
        code, _, err = run_handover(["--scan", path, "--today", TODAY, "--out-dir", str(self.dir / "f")])
        self.assertEqual(code, 2)
        self.assertIn("scan_extra.json", err)

    def test_huge_integer_is_rejected(self):
        path = self._with_extra("1" + "0" * 400)
        code, _, err = run_handover(["--scan", path, "--today", TODAY, "--out-dir", str(self.dir / "h")])
        self.assertEqual(code, 2)
        self.assertIn("scan_extra.json", err)

    # 9. control line breaks in model text cannot start Markdown lines
    def test_carriage_return_and_line_separator_cannot_start_lines(self):
        def mutate(doc):
            doc["summary"][0]["replacement"] = "use x\r## Injected heading\u2028# Injected title"
        path = self.fixture(SCAN_FIX, mutate=mutate, name="scan_ctrl.json")
        code, err, out_dir = self.run_main(path, out="ctrl")
        self.assertEqual(code, 0, err)
        md = (out_dir / "handover.md").read_text(encoding="utf-8")
        for line in md.splitlines():
            self.assertFalse(line.startswith("## Injected"), line)
            self.assertFalse(line.startswith("# Injected"), line)


if __name__ == "__main__":
    unittest.main()
