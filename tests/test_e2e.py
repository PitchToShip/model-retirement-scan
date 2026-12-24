"""End-to-end test of the migration kit, fully offline.

Runs the real commands in order: scan.py on a small tree, migkit azure-iac on the
committed Azure fixtures, migkit azure-inventory on the az fixture, capture of an old and
a new model through the real OpenAI adapter with a fake transport (no network), a
replay-only compare, and the hand-over report. Checks the joined result.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

import migkit  # noqa: E402
import regress  # noqa: E402
import scan  # noqa: E402

FAKE_KEY = "sk-test-FAKEKEY1234567890abcdef"
PROMPTS = ROOT / "examples" / "prompts.example.jsonl"
AZ_FIXTURES = HERE / "fixtures" / "azure"

ANSWERS = {
    "old": {
        "extract-invoice": '{"invoice_id":"INV-2041","vendor":"Acme Ltd","total":1240.5,"currency":"EUR"}',
        "classify-ticket": "billing",
        "summary-no-pii": "A user reports the export button does nothing on Safari 18.",
        "refund-policy": "Refunds are only available within 14 days of purchase.",
    },
    "new": {
        "extract-invoice": '{"invoice_id":"INV-2041","vendor":"Acme Ltd","total":"1240.50","currency":"EUR"}',
        "classify-ticket": "Billing",
        "summary-no-pii": "A user says export fails on Safari 18.",
        "refund-policy": "Refunds are only available within 14 days of purchase.",
    },
}


def fake_transport(side: str, prompt_ids: dict):
    def transport(method, url, headers, body, timeout):
        assert url == "https://api.openai.com/v1/chat/completions", url
        assert headers["Authorization"] == f"Bearer {FAKE_KEY}"
        req = json.loads(body)
        pid = prompt_ids[req["messages"][-1]["content"]]
        return 200, {}, json.dumps({
            "choices": [{"message": {"content": ANSWERS[side][pid]}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 40, "completion_tokens": 20},
        }).encode()
    return transport


def no_network(*a, **k):
    raise AssertionError("network call in an offline test")


class EndToEndTests(unittest.TestCase):
    def run_cmd(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = migkit.main(argv)
        return code, out.getvalue() + err.getvalue()

    def test_full_chain(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            app = t / "app"
            app.mkdir()
            (app / "client.py").write_text('client.chat(model="gpt-4o-mini")\n', encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(scan.main([str(app), "--today", "2026-12-16", "--out-dir", str(t / "scan")]), 1)

            code, _ = self.run_cmd(["azure-iac", str(AZ_FIXTURES), "--today", "2026-12-16",
                                    "--out-dir", str(t / "iac")])
            self.assertEqual(code, 1)
            code, _ = self.run_cmd(["azure-inventory", str(AZ_FIXTURES / "inventory" / "az-deployments.json"),
                                    "--today", "2026-12-16", "--out-dir", str(t / "inv")])
            self.assertEqual(code, 1)

            ids = {p.messages[-1]["content"]: p.id for p in regress.load_prompts(PROMPTS).prompts}
            with mock.patch.dict(os.environ, {"OPENAI_API_KEY": FAKE_KEY}, clear=True):
                for side, model in (("old", "gpt-4o-mini"), ("new", "gpt-6-luna")):
                    with mock.patch.object(regress, "default_transport", fake_transport(side, ids)):
                        code, _ = self.run_cmd(["capture", "--prompts", str(PROMPTS), "--model",
                                                f"openai:{model}", "--out", str(t / f"{side}.jsonl")])
                    self.assertEqual(code, 0)

            with mock.patch.object(regress, "default_transport", no_network):
                code, _ = self.run_cmd(["compare", "--prompts", str(PROMPTS),
                                        "--old", f"replay:{t / 'old.jsonl'}",
                                        "--new", f"replay:{t / 'new.jsonl'}",
                                        "--out-dir", str(t / "reg")])
            self.assertEqual(code, 1)  # the schema check regresses on extract-invoice
            reg = json.loads((t / "reg" / "regression.json").read_text(encoding="utf-8"))
            self.assertEqual(reg["summary"]["result"], "FAIL")
            outcomes = {r["id"]: r["outcome"] for r in reg["results"]}
            self.assertEqual(outcomes, {"extract-invoice": "fail", "classify-ticket": "pass",
                                        "summary-no-pii": "pass", "refund-policy": "pass"})

            code, _ = self.run_cmd(["report", "--scan", str(t / "scan" / "report.json"),
                                    "--azure", str(t / "iac" / "azure-report.json"),
                                    "--azure", str(t / "inv" / "azure-report.json"),
                                    "--regression", str(t / "reg" / "regression.json"),
                                    "--today", "2026-12-16", "--out-dir", str(t / "handover")])
            self.assertEqual(code, 0)
            md = (t / "handover" / "handover.md").read_text(encoding="utf-8")
            data = json.loads((t / "handover" / "handover.json").read_text(encoding="utf-8"))
            self.assertIn("gpt-4o-mini", md)
            self.assertIn("Provisioned: not auto-upgraded", md)
            # The regression run covers gpt-4o-mini, so the code finding has evidence.
            texts = [i["text"] for i in data["open_items"]]
            self.assertFalse(any(x == "no regression evidence for gpt-4o-mini" for x in texts), texts)
            self.assertTrue(any("FAILED" in x for x in texts), texts)

            for path in t.rglob("*"):
                if path.is_file():
                    self.assertNotIn(FAKE_KEY, path.read_text(encoding="utf-8", errors="replace"), path)
                    self.assertNotIn("00000000-1111-2222-3333-444444444444",
                                     path.read_text(encoding="utf-8", errors="replace"), path)


if __name__ == "__main__":
    unittest.main()
