#!/usr/bin/env python3
"""Build data/azure_retirements.json from a saved copy of Microsoft's Azure model
retirement schedule page.

This script never fetches anything. Save the page yourself, then run it:

    curl -sSL -o schedule.html \
      https://learn.microsoft.com/en-us/azure/foundry/openai/concepts/model-retirement-schedule
    python3 tools/azure_data_from_html.py schedule.html --fetched 2026-12-16 > data/azure_retirements.json

Every table row on the page becomes one record. A dash (—) for version, date or
replacement becomes null. Footnote markers are kept as numbers, and the footnote
texts are copied into the output so a reader can check what each one says.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import html.parser
import json
import re
import sys

SOURCE_URL = "https://learn.microsoft.com/en-us/azure/foundry/openai/concepts/model-retirement-schedule"
LIFECYCLE_URL = "https://learn.microsoft.com/en-us/azure/foundry/openai/concepts/model-retirements"
DASHES = {"", "—", "-", "–", "N/A"}
DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
FOOT_RE = re.compile(r"\[\^(\d+)\]")
# A model name cell with a trailing note in brackets: the name is the part before it.
NAME_NOTE_RE = re.compile(r"^(\S+)\s+\(([^()]+)\)$")


class _Tables(html.parser.HTMLParser):
    """Collects every <table> with the h2 and h3 headings above it. <sup> text is
    wrapped as [^n] so footnote markers do not run into dates."""

    def __init__(self):
        super().__init__()
        self.tables: list[dict] = []
        self.h2 = self.h3 = ""
        self._head: str | None = None
        self._htext = ""
        self.cell: str | None = None
        self.row: list[str] | None = None
        self.meta: dict[str, str] = {}

    def handle_starttag(self, tag, attrs):
        if tag == "meta":
            a = dict(attrs)
            if a.get("name") in ("updated_at", "ms.date"):
                self.meta[a["name"]] = a.get("content", "")
        elif tag == "table":
            self.tables.append({"h2": self.h2, "h3": self.h3, "rows": []})
        elif tag == "tr" and self.tables:
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            self.cell = ""
        elif tag in ("h2", "h3"):
            self._head, self._htext = tag, ""
        elif tag == "br" and self.cell is not None:
            self.cell += " "
        elif tag == "sup" and self.cell is not None:
            self.cell += "[^"

    def handle_endtag(self, tag):
        if tag == "sup" and self.cell is not None:
            self.cell += "]"
        elif tag in ("td", "th") and self.cell is not None and self.row is not None:
            self.row.append(" ".join(self.cell.split()))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            if self.tables:
                self.tables[-1]["rows"].append(self.row)
            self.row = None
        elif tag == self._head:
            text = " ".join(self._htext.split())
            if tag == "h2":
                self.h2, self.h3 = text, ""
            else:
                self.h3 = text
            self._head = None

    def handle_data(self, data):
        if self.cell is not None:
            self.cell += data
        if self._head:
            self._htext += data


def _split(cell: str) -> tuple[str | None, list[int]]:
    notes = [int(n) for n in FOOT_RE.findall(cell)]
    text = " ".join(FOOT_RE.sub("", cell).split())
    return (None if text in DASHES else text), notes


def _date(cell: str) -> tuple[str | None, list[int], str]:
    text, notes = _split(cell)
    if text is None:
        return None, notes, ""
    m = DATE_RE.search(text)
    if not m:
        raise ValueError(f"no date in cell {cell!r}")
    dt.date.fromisoformat(m.group(1))
    qualifier = "no earlier than" if "earlier" in text.lower() else ""
    return m.group(1), notes, qualifier


def _footnotes(page: str) -> dict[str, str]:
    """Numbered footnote paragraphs, keyed "<section>:<n>" by the h2/h3 they sit under."""
    body = re.sub(r"<script.*?</script>|<style.*?</style>", "", page, flags=re.S)
    out: dict[str, str] = {}
    h2 = h3 = ""
    pat = r"<(h2|h3)[^>]*>(.*?)</\1>|<p[^>]*>\s*<sup>(\d+)</sup>(.*?)</p>(\s*<ul>.*?</ul>)?"
    for m in re.finditer(pat, body, re.S):
        if m.group(1):
            text = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", m.group(2))).split())
            if m.group(1) == "h2":
                h2, h3 = text, ""
            else:
                h3 = text
            continue
        raw = m.group(4) + ((" " + m.group(5)) if m.group(5) and m.group(4).rstrip().endswith(":") else "")
        text = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", raw)).split())
        out[f"{h2} / {h3}:{m.group(3)}"] = text
    return out


def convert(page: str, fetched: str) -> dict:
    p = _Tables()
    p.feed(page)
    models: list[dict] = []
    seen: set[tuple] = set()
    for t in p.tables:
        if not t["rows"]:
            continue
        header = [h.lower() for h in t["rows"][0]]
        if not header or header[0] != "model":
            continue
        section = f"{t['h2']} / {t['h3']}" if t["h3"] else t["h2"]
        fine_tuned = "training retirement date" in header
        for row in t["rows"][1:]:
            if not any(c.strip() for c in row):
                continue
            if len(row) != len(header):
                raise ValueError(f"row width {len(row)} != header {len(header)} in {section}: {row}")
            name, name_notes = _split(row[0])
            version, _ = _split(row[1])
            if name is None:
                raise ValueError(f"row without a model name in {section}: {row}")
            name_note = None
            m = NAME_NOTE_RE.match(name)
            if m:  # e.g. "claude-mythos-preview (gated research preview)"
                name, name_note = m.group(1), m.group(2)
            rec: dict = {"name": name, "version": version, "section": section}
            if name_note:
                rec["name_note"] = name_note
            if fine_tuned:
                train, tnotes, tq = _date(row[2])
                dep, dnotes, _ = _date(row[3])
                rec.update({"kind": "fine-tuned", "lifecycle": None,
                            "retirement_date": dep, "replacement": None,
                            "training_retirement": (f"{tq} {train}".strip() if train else None),
                            "footnotes": sorted(set(name_notes + tnotes + dnotes))})
            else:
                life, _ = _split(row[2])
                date, dnotes, _ = _date(row[3])
                repl, rnotes = _split(row[4])
                rec.update({"kind": "base", "lifecycle": life, "retirement_date": date,
                            "replacement": repl,
                            "footnotes": sorted(set(name_notes + dnotes + rnotes))})
            key = (rec["kind"], rec["section"], name, version)
            if key in seen:
                raise ValueError(f"duplicate row: {key}")
            seen.add(key)
            models.append(rec)
    if not models:
        raise ValueError("no model tables found: is this the retirement schedule page?")
    return {
        "schema_version": 1,
        "source_url": SOURCE_URL,
        "lifecycle_url": LIFECYCLE_URL,
        "fetched": fetched,
        "page_updated_at": p.meta.get("updated_at", ""),
        "page_sha256": hashlib.sha256(page.encode("utf-8")).hexdigest(),
        "rules": {
            "auto_upgrade": (
                "Lifecycle page (fetched the same day): for Global Standard, Data Zone Standard and "
                "Standard deployment types, Microsoft manages automatic upgrades when a model version "
                "is retired. Provisioned deployments are NOT auto-upgraded; Provisioned customers must "
                "migrate by hand. For gpt-4o 2024-05-13 the shared retirement date does not imply "
                "automatic upgrades for Global Batch. Batch deployments follow side-by-side migration. "
                "Priority Processing upgrades like Standard."),
            "version_upgrade_option": (
                "versionUpgradeOption on a deployment: OnceNewDefaultVersionAvailable, "
                "OnceCurrentVersionExpired, or NoAutoUpgrade (never auto-upgrade: the deployment stops "
                "working at retirement)."),
            "retired": "Retired model versions return 410 Gone for all inference requests.",
            "extensions": "Microsoft states retirement dates are not extendable.",
        },
        # Verbatim sentences from the lifecycle page (LIFECYCLE_URL), read on the fetch date.
        # The converter does not read that page: update these by hand when it changes.
        "lifecycle_quotes": [
            "For Global Standard, Data Zone Standard, and Standard deployment types, Microsoft "
            "manages automatic upgrades when a model version is retired:",
            "Provisioned deployments are NOT auto-upgraded. Provisioned customers must manually "
            "migrate to the replacement model.",
            "Replacement model becomes available to test in provisioned regions where the "
            "predecessor is retiring approximately 30 days before retirement, giving provisioned "
            "customers a manual migration window.",
            "For Provisioned deployments, you must ensure quota is available for the target model "
            "before migrating.",
            "NoAutoUpgrade (never auto-upgrade—deployment stops working at retirement)",
            "Batch deployments follow the side-by-side (multi-deployment) migration approach",
            "The shared retirement date doesn't imply automatic upgrades for Global Batch offers.",
            "Retirement dates aren't extendable.",
            "Removed from service. All inference requests return 410 Gone.",
        ],
        "footnotes": _footnotes(page),
        "models": models,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("html", help="saved copy of the retirement schedule page")
    ap.add_argument("--fetched", required=True, help="date the page was saved, YYYY-MM-DD")
    a = ap.parse_args(argv)
    dt.date.fromisoformat(a.fetched)
    with open(a.html, encoding="utf-8") as f:
        page = f.read()
    json.dump(convert(page, a.fetched), sys.stdout, indent=2, ensure_ascii=False)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
