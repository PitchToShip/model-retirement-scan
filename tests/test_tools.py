"""Tests for tools/azure_data_from_html.py and for the committed Azure data file."""
from __future__ import annotations

import datetime as dt
import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import azure_data_from_html as conv  # noqa: E402
import scan  # noqa: E402

PAGE = """<html><head><meta name="updated_at" content="2026-12-16T01:08:00Z"></head><body>
<h2>Foundry Models sold by Azure</h2>
<h3>Azure OpenAI</h3>
<table>
<tr><th>Model</th><th>Version</th><th>Lifecycle</th><th>Retirement date</th><th>Replacement</th></tr>
<tr><td>gpt-4o</td><td>2024-05-13</td><td>Deprecated</td><td>2027-01-14<sup>2</sup></td><td>gpt-5.1 (2025-11-13)</td></tr>
<tr><td>gpt-5</td><td>2025-08-07</td><td>GA</td><td>2027-02-09</td><td>&mdash;</td></tr>
<tr><td>o3</td><td>2025-04-16</td><td>Deprecated</td><td>2026-11-19</td><td>gpt-5.6-sol<sup>4</sup></td></tr>
</table>
<p><sup>2</sup> Footnote two text.</p>
<p><sup>4</sup> Footnote four starts:</p>
<ul><li>Batch: gpt-5.4</li></ul>
<h3>Fine-tuned models</h3>
<table>
<tr><th>Model</th><th>Version</th><th>Training retirement date</th><th>Deployment retirement date</th></tr>
<tr><td>gpt-4o</td><td>2024-08-06</td><td>No earlier than 2027-04-01<sup>1</sup></td><td>2027-10-01</td></tr>
</table>
<h2>Foundry Models from partners and community</h2>
<h3>Anthropic</h3>
<table>
<tr><th>Model</th><th>Version</th><th>Lifecycle</th><th>Retirement date</th><th>Replacement</th></tr>
<tr><td>claude-mythos-preview (gated research preview)</td><td>&mdash;</td><td>Preview</td><td>2027-04-02</td><td>&mdash;</td></tr>
<tr><td>Mistral-Large-3</td><td>1</td><td>Preview</td><td>&mdash;</td><td>&mdash;</td></tr>
</table>
</body></html>"""


class ConverterTests(unittest.TestCase):
    def setUp(self):
        self.data = conv.convert(PAGE, "2026-12-16")
        self.by = {(m["kind"], m["name"], m["version"]): m for m in self.data["models"]}

    def test_header_fields(self):
        self.assertEqual(self.data["fetched"], "2026-12-16")
        self.assertEqual(self.data["page_updated_at"], "2026-12-16T01:08:00Z")
        self.assertEqual(len(self.data["page_sha256"]), 64)
        self.assertTrue(self.data["lifecycle_quotes"])

    def test_footnote_marker_is_split_from_the_date(self):
        m = self.by[("base", "gpt-4o", "2024-05-13")]
        self.assertEqual(m["retirement_date"], "2027-01-14")
        self.assertEqual(m["footnotes"], [2])
        self.assertEqual(m["replacement"], "gpt-5.1 (2025-11-13)")
        self.assertEqual(m["section"], "Foundry Models sold by Azure / Azure OpenAI")

    def test_dash_becomes_null(self):
        self.assertIsNone(self.by[("base", "gpt-5", "2025-08-07")]["replacement"])
        self.assertIsNone(self.by[("base", "Mistral-Large-3", "1")]["retirement_date"])

    def test_replacement_footnote_and_footnote_list(self):
        self.assertEqual(self.by[("base", "o3", "2025-04-16")]["replacement"], "gpt-5.6-sol")
        notes = self.data["footnotes"]
        self.assertEqual(notes["Foundry Models sold by Azure / Azure OpenAI:2"], "Footnote two text.")
        self.assertIn("Batch: gpt-5.4", notes["Foundry Models sold by Azure / Azure OpenAI:4"])

    def test_fine_tuned_table(self):
        m = self.by[("fine-tuned", "gpt-4o", "2024-08-06")]
        self.assertEqual(m["retirement_date"], "2027-10-01")
        self.assertEqual(m["training_retirement"], "no earlier than 2027-04-01")

    def test_name_note_is_split_from_the_name(self):
        m = self.by[("base", "claude-mythos-preview", None)]
        self.assertEqual(m["name_note"], "gated research preview")
        self.assertEqual(m["retirement_date"], "2027-04-02")

    def test_page_without_tables_is_an_error(self):
        with self.assertRaises(ValueError):
            conv.convert("<html><body><p>nothing</p></body></html>", "2026-12-16")

    def test_bad_date_cell_is_an_error(self):
        with self.assertRaises(ValueError):
            conv.convert(PAGE.replace("2027-02-09", "soon"), "2026-12-16")


class CommittedDataTests(unittest.TestCase):
    """Facts checked by hand on Microsoft's page on 2026-12-16."""

    @classmethod
    def setUpClass(cls):
        cls.data = json.loads((ROOT / "data" / "azure_retirements.json").read_text(encoding="utf-8"))

    def find(self, name, version, kind="base"):
        rows = [m for m in self.data["models"] if m["name"] == name and m["version"] == version
                and m["kind"] == kind and "Azure OpenAI" in m["section"]]
        self.assertEqual(len(rows), 1, (name, version, kind))
        return rows[0]

    def test_known_dates(self):
        self.assertEqual(self.find("gpt-4o", "2024-05-13")["retirement_date"], "2027-01-14")
        self.assertEqual(self.find("gpt-4o", "2024-08-06")["retirement_date"], "2027-04-14")
        self.assertEqual(self.find("gpt-5", "2025-08-07")["retirement_date"], "2027-02-09")
        self.assertEqual(self.find("gpt-4.1", "2025-04-14")["retirement_date"], "2027-04-14")
        self.assertEqual(self.find("gpt-5.4-mini", "2026-03-17")["retirement_date"], "2027-09-21")
        self.assertEqual(self.find("gpt-5.5", "2026-04-24")["retirement_date"], "2027-10-26")
        self.assertEqual(self.find("gpt-4o", "2024-08-06", "fine-tuned")["retirement_date"], "2027-10-01")

    def test_refresh_of_2026_12_20(self):
        # Refetched 2026-12-20: the page text changed within the day (its updated-at
        # stamp did not), so rows were rebuilt with tools/azure_data_from_html.py.
        self.assertEqual(len(self.data["models"]), 174)
        self.assertEqual(self.find("gpt-image-1-mini", "2025-10-06")["retirement_date"], "2027-03-01")
        self.assertEqual(self.find("gpt-image-1.5", "2025-12-16")["retirement_date"], "2027-03-01")
        self.assertEqual(self.find("gpt-image-2", "2026-04-21")["retirement_date"], "2027-03-01")
        self.assertIn("gpt-image-2.6-flare", self.find("gpt-image-2", "2026-04-21")["replacement"])
        self.assertIn("gpt-6-luna", self.find("gpt-4o", "2024-11-20")["replacement"])
        names = {m["name"] for m in self.data["models"]}
        self.assertNotIn("gpt-live-1", names)
        self.assertIn("gpt-image-2.6-sunburst", names)

    def test_every_row_is_well_formed(self):
        self.assertEqual(self.data["fetched"], "2026-12-20")
        for m in self.data["models"]:
            self.assertRegex(m["name"], r"^\S+$")
            self.assertIn(m["kind"], ("base", "fine-tuned"))
            if m["retirement_date"] is not None:
                dt.date.fromisoformat(m["retirement_date"])

    def test_quotes_are_present(self):
        quotes = " ".join(self.data["lifecycle_quotes"])
        self.assertIn("Provisioned customers must manually migrate", quotes)
        self.assertIn("Retirement dates aren't extendable.", quotes)


class CellTests(unittest.TestCase):
    def test_carriage_returns_do_not_break_a_table_row(self):
        cell = scan._cell("gpt-4o\r# Heading\r\n| x |")
        self.assertNotIn("\r", cell)
        self.assertNotIn("\n", cell)
        self.assertIn("\\|", cell)


if __name__ == "__main__":
    unittest.main()
