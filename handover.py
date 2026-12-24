#!/usr/bin/env python3
"""Combine scan, Azure and regression reports into one hand-over report.

Reads the JSON written by scan.py (report.json), azure_scan.py (azure-report.json)
and regress.py (regression.json). Standard library only. It reads JSON files only:
it never imports azure_scan or regress, and never opens a network connection.

Exit codes: 0 = report written, 2 = error (bad or missing input, bad argument).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import scan

ToolError = scan.ToolError

DEFAULT_TITLE = "Model retirement migration report"
DEFAULT_OUT_DIR = "handover-report"
DEFAULT_STALE_DAYS = 30
NO_VALUE = "—"
ACTIVE_MATCHES = ("retiring", "fine-tuned")
KIND_FLAG = {"scan": "--scan", "azure": "--azure", "regression": "--regression"}
REQUIRED_KEYS = {
    "scan": ("tool_version", "scanned_root", "today", "findings", "summary", "data",
             "not_scanned", "errors"),
    "azure": ("tool_version", "today", "deployments", "summary", "data", "errors"),
    "regression": ("tool_version", "created_at", "prompts_file", "prompts_sha256", "old", "new",
                   "summary", "results"),
}
# Vendor pages name the provider in different ways (e.g. platform.claude.com for Anthropic).
SOURCE_HINTS = {"openai": ("openai",), "anthropic": ("anthropic", "claude"),
                "google": ("google", "gemini")}
LIMITS = (
    "Dates come from the vendor pages as fetched on the dates shown; re-check the page before quoting them.",
    "Azure retirement dates are Microsoft's and can differ from the OpenAI and Anthropic direct dates.",
    "The code scan matches exact model IDs, not deployment names.",
    "IaC expressions are not evaluated: values that could not be resolved are shown as expressions.",
    "Regression results cover only the prompts in the prompt set.",
    "Judge verdicts are model opinions, not measurements.",
    "Costs come from the prices file, not vendor bills.",
    "Regression evidence is matched to items by model name only (case-insensitive), not by behaviour.",
)


# ---------------------------------------------------------------- helpers

def md(value: object) -> str:
    """Escape an untrusted value for a Markdown table cell or bullet: pipes, backticks and
    newlines (scan._cell), '<' so no raw HTML is emitted, and square brackets so no link
    can be formed. Inputs written by others are data, never markup."""
    # Carriage returns and Unicode line/paragraph separators start new lines in Markdown too.
    text = CONTROL_BREAK_RE.sub(" ", str(value))
    text = scan._cell(text)
    return text.replace("<", "&lt;").replace("[", "\\[").replace("]", "\\]")


CONTROL_BREAK_RE = re.compile("[\r\x0b\x0c\x1c-\x1e\x85\u2028\u2029]")


def _as_list(value: object) -> list:
    """A list as is; a single string or value is one item; null is no items."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _date(value: object, where: str) -> dt.date:
    if not isinstance(value, str):
        raise ToolError(f"{where}: expected a YYYY-MM-DD date, got {value!r}")
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        raise ToolError(f"{where}: expected a YYYY-MM-DD date, got {value!r}")


def _opt_date(value: object, where: str) -> dt.date | None:
    return None if value is None else _date(value, where)


def _num(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _clean_replacement(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return None if text in ("", NO_VALUE, "-") else text


def days_text(days: int | None) -> str:
    if days is None:
        return NO_VALUE
    if days < 0:
        n = -days
        return f"retired {n} day{'s' if n != 1 else ''} ago"
    return str(days)


def _root_name(root: str) -> str:
    return Path(root).name or root


def _source_for(provider: str, urls: list[str]) -> str | None:
    hints = SOURCE_HINTS.get(provider, (provider.lower(),))
    for url in urls:
        if any(h in url.lower() for h in hints):
            return url
    return urls[0] if len(urls) == 1 else None


# ---------------------------------------------------------------- loading

@dataclass
class Loaded:
    kind: str       # scan | azure | regression
    path: str       # as given on the command line (used in error messages)
    name: str       # basename (used in the report)
    doc: dict
    tool_version: str
    date: dt.date   # the input's own date: scan/azure "today", regression "created_at"


def _reject_constant(name: str):
    raise ValueError(f"{name} is not allowed in a report")


def _check_numbers(doc: object, path: str) -> None:
    """Every number must be finite and convertible to a float (a 400-digit integer is not)."""
    stack = [doc]
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            stack.extend(value.values())
        elif isinstance(value, list):
            stack.extend(value)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            try:
                number = float(value)
            except (OverflowError, ValueError):
                raise ToolError(f"{path}: a number is out of range")
            if not math.isfinite(number):
                raise ToolError(f"{path}: a number is not finite (NaN or Infinity, or out of range)")


def _read_doc(path: str) -> dict:
    try:
        raw = Path(path).expanduser().read_bytes()
    except FileNotFoundError:
        raise ToolError(f"file not found: {path}")
    except OSError as e:
        raise ToolError(f"cannot read {path}: {e.strerror or e}")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ToolError(f"not JSON (not UTF-8 text): {path}")
    try:
        doc = json.loads(text, parse_constant=_reject_constant)
    except json.JSONDecodeError as e:
        raise ToolError(f"not JSON: {path} (line {e.lineno}: {e.msg})")
    except ValueError as e:  # NaN/Infinity, or an integer too long to convert
        raise ToolError(f"not valid JSON for a report: {path} ({e})")
    except RecursionError:
        raise ToolError(f"not valid JSON for a report: {path} (nested too deeply)")
    if not isinstance(doc, dict):
        raise ToolError(f"not a report (expected a JSON object): {path}")
    _check_numbers(doc, path)
    return doc


def _kind_of(doc: dict) -> str | None:
    if "kind" in doc:
        return doc["kind"] if doc["kind"] in ("azure", "regression") else None
    if "tool_version" in doc and "scanned_root" in doc and isinstance(doc.get("findings"), list):
        return "scan"
    return None


def _check_shape(kind: str, doc: dict, path: str) -> None:
    def bad(msg: str) -> ToolError:
        return ToolError(f"{path}: {kind} report {msg}")

    def rows_ok(key: str) -> bool:
        return isinstance(doc.get(key), list) and all(isinstance(r, dict) for r in doc[key])

    if kind == "scan":
        if not rows_ok("summary"):
            raise bad("has a summary that is not a list of objects")
        if not isinstance(doc["data"], dict):
            raise bad("has a data value that is not an object")
        if not isinstance(doc["not_scanned"], dict):
            raise bad("has a not_scanned value that is not an object")
        if not isinstance(doc["errors"], list):
            raise bad("has an errors value that is not a list")
    elif kind == "azure":
        if not rows_ok("deployments"):
            raise bad("has deployments that are not a list of objects")
        if not isinstance(doc["data"], dict):
            raise bad("has a data value that is not an object")
        if not isinstance(doc["errors"], list):
            raise bad("has an errors value that is not a list")
    else:
        if not rows_ok("results") or not all("id" in r and "outcome" in r for r in doc["results"]):
            raise bad("has results without id and outcome")
        if not isinstance(doc["old"], dict) or not isinstance(doc["new"], dict):
            raise bad("has old/new values that are not objects")
        if not isinstance(doc["summary"], dict) or doc["summary"].get("result") not in ("PASS", "FAIL"):
            raise bad("has a summary without result PASS or FAIL")


def load_input(path: str, expected: str) -> Loaded:
    doc = _read_doc(path)
    kind = _kind_of(doc)
    if kind is None:
        raise ToolError(f"{path}: not a scan, azure or regression report (kind not recognised)")
    if kind != expected:
        raise ToolError(f"{path}: this is a {kind} report, but it was given under {KIND_FLAG[expected]}")
    missing = [k for k in REQUIRED_KEYS[kind] if k not in doc]
    if missing:
        raise ToolError(f"{path}: {kind} report is missing key(s): {', '.join(missing)}")
    _check_shape(kind, doc, path)
    if kind == "regression":
        created = doc["created_at"]
        if not isinstance(created, str):
            raise ToolError(f"{path}: created_at must be a timestamp string")
        day = _date(created[:10], f"{path}: created_at")
    else:
        day = _date(doc["today"], f"{path}: today")
    return Loaded(kind=kind, path=path, name=Path(path).name, doc=doc,
                  tool_version=str(doc["tool_version"]), date=day)


# ---------------------------------------------------------------- timeline

@dataclass
class Row:
    when: dt.date | None
    what: str
    label: str           # name used in open items
    where: str
    provider: str
    replacement: str | None
    notes: str
    source: str | None
    names: tuple[str, ...]   # lowercase names used for regression matching
    kind: str                # scan | azure
    input: str


def _scan_rows(loaded: Loaded) -> list[Row]:
    doc = loaded.doc
    root_name = _root_name(str(doc["scanned_root"]))
    urls = [str(u) for u in _as_list(doc["data"].get("source_urls"))]
    rows = []
    for item in doc["summary"]:
        model_id = str(item.get("model_id") or "")
        if not model_id:
            raise ToolError(f"{loaded.path}: a scan summary row has no model_id")
        when = _date(item.get("shutdown_date"), f"{loaded.path}: {model_id} shutdown_date")
        occurrences = item.get("occurrences", 0)
        files = item.get("files", 0)
        provider = str(item.get("provider") or "unknown")
        source = _source_for(provider, urls)
        note = str(item.get("note") or "")
        notes = []
        if source:
            notes.append(f"Source: {source}")
        if note:
            notes.append(note)
        rows.append(Row(
            when=when, what=model_id, label=model_id,
            where=f"code: {occurrences} occurrence(s) in {files} file(s) under {root_name}",
            provider=provider, replacement=_clean_replacement(item.get("replacement")),
            notes="; ".join(notes) or NO_VALUE, source=source,
            names=(model_id.lower(),), kind="scan", input=loaded.name,
        ))
    return rows


def _azure_where(d: dict) -> str:
    if d.get("source") == "iac":
        file = d.get("file") or "?"
        line = d.get("line")
        return f"{file}:{line}" if line is not None else str(file)
    return f"{d.get('account') or '?'}/{d.get('deployment_name') or '?'}"


def _azure_name(d: dict) -> str:
    return str(d.get("model_name") or d.get("deployment_name") or "?")


def _azure_rows(loaded: Loaded) -> list[Row]:
    source = (loaded.doc["data"].get("source_url") or None)
    rows = []
    for index, d in enumerate(loaded.doc["deployments"]):
        if d.get("match") not in ACTIVE_MATCHES:
            continue
        when = _opt_date(d.get("retirement_date"), f"{loaded.path}: deployments[{index}] retirement_date")
        if when is None:
            continue  # reported as an open item instead
        name = _azure_name(d)
        version = d.get("model_version")
        what = f"{name} {version}" if version else name
        where = _azure_where(d)
        outlook = d.get("upgrade_outlook") or NO_VALUE
        if d.get("match") == "fine-tuned":
            outlook = f"Fine-tuned model. {outlook}" if outlook != NO_VALUE else "Fine-tuned model."
        extra = [str(n) for n in _as_list(d.get("notes_resolution")) if str(n).strip()]
        if extra:
            outlook = f"{outlook} ({'; '.join(extra)})" if outlook != NO_VALUE else "; ".join(extra)
        names = tuple(str(n).lower() for n in (d.get("model_name"), d.get("deployment_name")) if n)
        rows.append(Row(
            when=when, what=what, label=f"{name} ({where})", where=where,
            provider=f"Azure ({d.get('deployment_type') or 'unknown'})",
            replacement=_clean_replacement(d.get("replacement")), notes=outlook,
            source=source, names=names, kind="azure", input=loaded.name,
        ))
    return rows


def _sorted_timeline(rows: list[Row]) -> list[Row]:
    return sorted(rows, key=lambda r: (r.when is None, r.when or dt.date.max, r.kind, r.what))


def _row_json(row: Row, today: dt.date) -> dict:
    days = (row.when - today).days if row.when else None
    return {
        "date": row.when.isoformat() if row.when else None,
        "days_left": days,
        "status": None if days is None else ("already retired" if days < 0 else "upcoming"),
        "what": row.what,
        "where": row.where,
        "provider": row.provider,
        "replacement": row.replacement,
        "notes": row.notes,
        "source": row.source,
        "input": row.input,
    }


# ---------------------------------------------------------------- regression runs

def _spec(side: dict) -> str:
    return str(side.get("spec") or f"{side.get('provider')}:{side.get('model')}")


def _metric_pair(summary: dict, key: str, names: tuple[str, ...]) -> dict:
    """summary[key] = {"old": {...}, "new": {...}}; returns numeric values or None."""
    block = summary.get(key) or {}
    out = {}
    for side in ("old", "new"):
        part = block.get(side) or {}
        out[side] = {n: _num(part.get(n)) for n in names}
    return out


def _parameters(block: object) -> dict | None:
    """The parameter-check block of a regression.json, or None when the file has none."""
    if not isinstance(block, dict) or not isinstance(block.get("findings"), list):
        return None
    findings = []
    for f in block["findings"]:
        if not isinstance(f, dict):
            continue
        findings.append({
            "prompt_id": str(f.get("prompt_id")), "param": str(f.get("param")),
            "severity": str(f.get("severity")), "rule": str(f.get("rule")),
            "source": str(f.get("source")), "source_status": str(f.get("source_status") or ""),
            "dropped": f.get("dropped") is True,
        })
    return {
        "applies": block.get("applies") is True,
        "model": block.get("model"),
        "api_version": block.get("api_version"),
        "rules_checked": block.get("rules_checked"),
        "drop_rejected": block.get("drop_rejected") is True,
        "findings": findings,
        "errors": sum(1 for f in findings if f["severity"] == "error"),
        "warnings": sum(1 for f in findings if f["severity"] == "warning"),
        "dropped": sum(1 for f in findings if f["dropped"]),
        "blocking": sum(1 for f in findings if f["severity"] == "error" and not f["dropped"]),
    }


def _regression_run(loaded: Loaded) -> dict:
    doc = loaded.doc
    summary = doc["summary"]
    old, new = doc["old"], doc["new"]
    old_spec, new_spec = _spec(old), _spec(new)
    prompts_file = str(doc.get("prompts_file") or "?")
    sha = str(doc.get("prompts_sha256") or "")
    pass_rate = _num(summary.get("pass_rate"))
    threshold = _num(summary.get("threshold"))
    result = summary["result"]
    parameters = _parameters(doc.get("parameters"))
    mismatch = False
    if pass_rate is not None and threshold is not None:
        blocking = bool(parameters and parameters["blocking"])
        mismatch = ("PASS" if pass_rate >= threshold and not blocking else "FAIL") != result

    regressions = []
    for r in doc["results"]:
        if r.get("regression") is not True:
            continue
        failing = [str(c.get("name")) for c in (r.get("checks") or [])
                   if isinstance(c, dict) and c.get("passed_new") is False]
        failing += [str(c.get("name")) for c in (r.get("comparisons") or [])
                    if isinstance(c, dict) and c.get("passed") is False]
        if not failing and r.get("outcome") == "error":
            failing = ["new call error"]
        regressions.append({"id": str(r.get("id")), "failing": failing})

    # Metric keys as written by regress.py: summary.latency_ms / tokens / cost are
    # {"old": {...}, "new": {...}}; cost_change_pct is top level.
    latency = _metric_pair(summary, "latency_ms", ("p50", "p95", "mean"))
    tokens = _metric_pair(summary, "tokens", ("input", "output"))
    cost_block = summary.get("cost") if isinstance(summary.get("cost"), dict) else {}
    cost = {"old": _num(cost_block.get("old")), "new": _num(cost_block.get("new")),
            "change_pct": _num(summary.get("cost_change_pct"))}
    judge = summary.get("judge") if isinstance(summary.get("judge"), dict) else None

    return {
        "input": loaded.name,
        "label": f"{old_spec} -> {new_spec} ({prompts_file})",
        "old": old_spec,
        "new": new_spec,
        "old_model": str(old["model"]) if old.get("model") else None,
        "prompts_file": prompts_file,
        "prompts_sha256_prefix": sha[:12],
        "created_at": str(doc["created_at"]),
        "result": result,
        "pass_rate": pass_rate,
        "threshold": threshold,
        "result_matches_pass_rate": not mismatch,
        "prompts": _num(summary.get("prompts")),
        "passed": _num(summary.get("passed")),
        "failed": _num(summary.get("failed")),
        "errors_old": _num(summary.get("errors_old")) or 0,
        "errors_new": _num(summary.get("errors_new")) or 0,
        "regressions": regressions,
        "latency_ms": latency,
        "tokens": tokens,
        "cost": cost,
        "judge": judge,
        "parameters": parameters,
    }


# ---------------------------------------------------------------- open items

def _open_items(rows: list[Row], scans: list[Loaded], azures: list[Loaded],
                runs: list[dict], today: dt.date, stale_days: int) -> list[dict]:
    items: list[dict] = []

    def add(kind: str, text: str) -> None:
        if not any(i["kind"] == kind and i["text"] == text for i in items):
            items.append({"kind": kind, "text": text})

    run_models = {r["old_model"].lower() for r in runs if r["old_model"]}
    for row in rows:
        if not run_models.intersection(row.names):
            add("no-regression-evidence", f"no regression evidence for {row.label}")

    for run in runs:
        if run["result"] == "FAIL":
            add("regression-fail",
                f"regression run {run['label']} FAILED: pass rate {_pct(run['pass_rate'])} "
                f"vs threshold {_pct(run['threshold'])}; {len(run['regressions'])} regression(s)")
        params = run.get("parameters")
        if params and params["blocking"]:
            add("parameters-rejected",
                f"regression run {run['label']}: the new model rejects {params['blocking']} "
                "parameter finding(s) in the prompt set; remove them or re-run with --drop-rejected-params")
        if params and params["warnings"]:
            add("parameters-warning",
                f"regression run {run['label']}: {params['warnings']} parameter finding(s) need a check "
                "(see the parameters section)")
        if params and params["dropped"]:
            add("parameters-dropped",
                f"regression run {run['label']}: {params['dropped']} rejected parameter(s) were dropped "
                "for the new model, so its answers were made without them")
        if run["errors_new"]:
            add("regression-errors",
                f"regression run {run['label']}: {int(run['errors_new'])} error(s) on the new model")
        if not run["result_matches_pass_rate"]:
            add("regression-record-mismatch",
                f"regression run {run['label']}: recorded result {run['result']} does not match "
                f"pass rate {_pct(run['pass_rate'])} vs threshold {_pct(run['threshold'])}")

    for loaded in azures:
        for index, d in enumerate(loaded.doc["deployments"]):
            match = d.get("match")
            where = _azure_where(d)
            name = _azure_name(d)
            if match == "version-not-pinned":
                cands = [c for c in (d.get("candidates") or []) if isinstance(c, dict)]
                detail = "; ".join(
                    f"{c.get('version') or '?'} retires {c.get('retirement_date') or 'no date'}"
                    for c in cands) or "no candidate versions"
                add("version-not-pinned",
                    f"Azure version not pinned: {where} ({name}); candidates: {detail}")
            elif match == "unresolved":
                add("unresolved",
                    f"Azure value could not be resolved: {where} (model "
                    f"{d.get('model_name_expr') or name}, version "
                    f"{d.get('model_version_expr') or d.get('model_version') or 'not set'})")
            elif match in ACTIVE_MATCHES and d.get("retirement_date") is None:
                add("no-date", f"no retirement date listed for {name} ({where}, match {match})")
            elif match == "loop" and (loaded.doc.get("summary") or {}).get("loop_without_configs"):
                add("loop-inputs",
                    f"Azure deployment loop with no deployment list found: check its inputs by hand "
                    f"({where}, model {d.get('model_name_expr') or name})")
            if match in ACTIVE_MATCHES and (d.get("type_unknown")
                                            or (d.get("deployment_type") or "unknown") == "unknown"):
                add("type-unknown",
                    f"Azure deployment type unknown: check whether {name} ({where}) is Provisioned, "
                    f"which is not upgraded automatically")

    for row in rows:
        if row.replacement is None:
            add("no-replacement", f"no replacement named by the vendor for {row.label}")

    for loaded in scans:
        errors = len(loaded.doc["errors"])
        if errors:
            add("scan-errors", f"scan reported {errors} error(s) ({loaded.name})")
        not_scanned = loaded.doc["not_scanned"].get("files") or 0
        if not_scanned:
            add("scan-not-scanned", f"scan did not read {not_scanned} file(s) ({loaded.name})")
    for loaded in azures:
        errors = len(loaded.doc["errors"])
        if errors:
            add("azure-errors", f"azure report reported {errors} error(s) ({loaded.name})")

    for loaded in scans + azures:
        for fetched in _fetched_dates(loaded):
            if (today - fetched).days > stale_days:
                add("data-stale", f"re-check vendor dates (data fetched {fetched.isoformat()})")

    for row in rows:
        if row.when is not None and (row.when - today).days < 0:
            add("already-retired", f"{row.what} is already retired ({row.when.isoformat()})")
    return items


def _fetched_dates(loaded: Loaded) -> list[dt.date]:
    values = _as_list(loaded.doc["data"].get("fetched"))
    out = []
    for value in values:
        if value is None:
            continue
        out.append(_date(value, f"{loaded.path}: data fetched"))
    return out


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


# ---------------------------------------------------------------- payload

def build_payload(loaded: list[Loaded], today: dt.date, title: str, generated_at: str,
                  stale_days: int) -> dict:
    scans = [x for x in loaded if x.kind == "scan"]
    azures = [x for x in loaded if x.kind == "azure"]
    regs = [x for x in loaded if x.kind == "regression"]

    rows: list[Row] = []
    for s in scans:
        rows += _scan_rows(s)
    for a in azures:
        rows += _azure_rows(a)
    rows = _sorted_timeline(rows)

    runs = [_regression_run(r) for r in regs]
    open_items = _open_items(rows, scans, azures, runs, today, stale_days)

    timeline = [_row_json(r, today) for r in rows]
    manual = []
    for a in azures:
        for d in a.doc["deployments"]:
            if d.get("needs_manual_migration") is True:
                when = _opt_date(d.get("retirement_date"), f"{a.path}: retirement_date")
                manual.append({
                    "date": when.isoformat() if when else None,
                    "days_left": (when - today).days if when else None,
                    "what": f"{_azure_name(d)} {d.get('model_version')}" if d.get("model_version")
                    else _azure_name(d),
                    "where": _azure_where(d),
                    "deployment_type": d.get("deployment_type"),
                    "upgrade_outlook": d.get("upgrade_outlook"),
                    "replacement": _clean_replacement(d.get("replacement")),
                    "input": a.name,
                })
    manual.sort(key=lambda m: (m["date"] is None, m["date"] or "9999-99-99", m["what"]))

    dated = [r for r in timeline if r["date"]]
    earliest = min(dated, key=lambda r: r["date"]) if dated else None
    summary = {
        "retiring_items": len(timeline),
        "already_retired": sum(1 for r in timeline if r["days_left"] is not None and r["days_left"] < 0),
        "earliest_date": earliest["date"] if earliest else None,
        "earliest_days_left": earliest["days_left"] if earliest else None,
        "manual_migration": len(manual),
        "regression_runs": len(runs),
        "regression_pass": sum(1 for r in runs if r["result"] == "PASS"),
        "regression_fail": sum(1 for r in runs if r["result"] == "FAIL"),
        "open_items": len(open_items),
    }

    # One entry per URL; the inputs that cite it are listed together.
    by_url: dict[str, dict] = {}
    for loaded_input in scans + azures:
        if loaded_input.kind == "scan":
            urls = [str(u) for u in _as_list(loaded_input.doc["data"].get("source_urls"))]
        else:
            urls = [str(loaded_input.doc["data"].get(k)) for k in ("source_url", "lifecycle_url")
                    if loaded_input.doc["data"].get(k)]
        fetched = ", ".join(d.isoformat() for d in _fetched_dates(loaded_input)) or NO_VALUE
        for url in urls:
            entry = by_url.setdefault(url, {"url": url, "fetched": fetched, "inputs": []})
            if loaded_input.name not in entry["inputs"]:
                entry["inputs"].append(loaded_input.name)
    unique = list(by_url.values())

    return {
        "tool_version": scan.TOOL_VERSION,
        "kind": "handover",
        "title": title,
        "today": today.isoformat(),
        "generated_at": generated_at,
        "inputs": [{"kind": x.kind, "file": x.name, "tool_version": x.tool_version,
                    "date": x.date.isoformat()} for x in loaded],
        "summary": summary,
        "timeline": timeline,
        "manual_migration": manual,
        "regression_runs": runs,
        "open_items": open_items,
        "sources": unique,
        "limits": list(LIMITS),
    }


# ---------------------------------------------------------------- markdown

INPUT_LABEL = {"scan": "scan report", "azure": "Azure report", "regression": "regression run"}


def _table(headers: list[str], rows: list[list[str]]) -> list[str]:
    lines = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    lines += ["| " + " | ".join(r) + " |" for r in rows]
    return lines


PARAM_TITLE = "Parameters the new model rejects or changes"


def _param_lines(params: dict | None) -> list[str]:
    if params is None:
        return ["Not recorded: this regression file has no parameter check "
                "(it was made before the check existed). Run `migkit.py params` on the prompt set."]
    if not params["applies"]:
        return ["Not checked: the new side was a replay of a capture file."]
    api = f", Anthropic API version {md(params['api_version'])}" if params["api_version"] else ""
    head = (f"Checked `{md(params['model'])}`{api} against the parameter rules dated "
            f"{md(params['rules_checked'])}.")
    if not params["findings"]:
        return [head + " No findings."]
    lines = [head,
             f"- Rejected (error): {params['errors']}; to check (warning): {params['warnings']}; "
             f"dropped for the new model: {params['dropped']}; blocking: {params['blocking']}"]
    rows = []
    for f in params["findings"]:
        src = f["source"] + (" (verify)" if f["source_status"] == "verify" else "")
        rows.append([f"`{md(f['prompt_id'])}`", md(f["param"]), f["severity"], md(f["rule"]),
                     "yes" if f["dropped"] else "no", md(src)])
    return lines + [""] + _table(["Prompt", "Parameter", "Severity", "Rule", "Dropped", "Source"], rows)


def _run_lines(run: dict) -> list[str]:
    cost = run["cost"]
    if cost["old"] is None and cost["new"] is None:
        cost_text = "no prices given"
    else:
        cost_text = (f"old {_money(cost['old'])}, new {_money(cost['new'])}"
                     + (f", change {cost['change_pct']:.1f}%" if cost["change_pct"] is not None else ""))
    judge = run["judge"]
    judge_text = ("equivalent {equivalent}, better {better}, worse {worse}, error {error}".format(
        equivalent=judge.get("equivalent", 0), better=judge.get("better", 0),
        worse=judge.get("worse", 0), error=judge.get("error", 0)) if judge else "no judge")
    regs = ", ".join(
        f"{md(r['id'])} ({md(', '.join(r['failing']) or 'no check name')})" for r in run["regressions"]
    ) or "none"
    return [
        f"- Prompt file: `{md(run['prompts_file'])}` (sha256 `{md(run['prompts_sha256_prefix'])}`)",
        f"- Created: {md(run['created_at'])}",
        f"- Result: {run['result']}, pass rate {_pct(run['pass_rate'])} vs threshold "
        f"{_pct(run['threshold'])} ({_num_text(run['passed'])} of {_num_text(run['prompts'])} prompts)",
        f"- Regressions: {regs}",
        f"- Errors: old {int(run['errors_old'])}, new {int(run['errors_new'])}",
        f"- Latency p50: old {_ms(run['latency_ms']['old']['p50'])}, "
        f"new {_ms(run['latency_ms']['new']['p50'])}",
        f"- Tokens in/out: old {_tok(run['tokens']['old'])}, new {_tok(run['tokens']['new'])}",
        f"- Cost: {cost_text}",
        f"- Judge: {judge_text}",
    ]


def _money(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.4f}"


def _ms(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.0f} ms"


def _tok(part: dict) -> str:
    def one(v: float | None) -> str:
        return "n/a" if v is None else str(int(v))
    return f"{one(part['input'])}/{one(part['output'])}"


def _num_text(value: float | None) -> str:
    return "n/a" if value is None else str(int(value))


def render_markdown(p: dict) -> str:
    out = [f"# {md(p['title'])}", "",
           f"- Generated: {md(p['generated_at'])} (UTC)",
           f"- Reference date (--today): {md(p['today'])}", "", "## Inputs", ""]
    for x in p["inputs"]:
        out.append(f"- {INPUT_LABEL[x['kind']]}: `{md(x['file'])}`, tool {md(x['tool_version'])}, "
                   f"report date {md(x['date'])}")

    s = p["summary"]
    if s["earliest_date"]:
        earliest = f"earliest {s['earliest_date']} ({days_text(s['earliest_days_left'])})"
    else:
        earliest = "earliest: none"
    out += ["", "## Summary", ""]
    if s["retiring_items"] == 0:
        out.append("- Retiring items: none. No retiring model IDs or deployments in the inputs.")
    else:
        out.append(f"- Retiring items: {s['retiring_items']} ({s['already_retired']} already retired)")
        out.append(f"- Timing: {earliest}")
    out += [
        f"- Needs manual migration: {s['manual_migration']}",
        f"- Regression runs: {s['regression_runs']} (PASS {s['regression_pass']}, FAIL {s['regression_fail']})",
        f"- Open items: {s['open_items']}",
    ]

    out += ["", "## What retires when", ""]
    if not p["timeline"]:
        out.append("None.")
    else:
        rows = []
        for r in p["timeline"]:
            rows.append([
                md(r["date"] or NO_VALUE), md(days_text(r["days_left"])), f"`{md(r['what'])}`",
                md(r["where"]), md(r["provider"]), md(r["replacement"] or NO_VALUE), md(r["notes"]),
            ])
        out += _table(["Date", "Days left", "What", "Where", "Provider/Platform", "Replacement",
                       "Upgrade/notes"], rows)

    out += ["", "## Manual migration needed", ""]
    if not p["manual_migration"]:
        out.append("None.")
    else:
        rows = [[md(m["date"] or NO_VALUE), md(days_text(m["days_left"])), f"`{md(m['what'])}`",
                 md(m["where"]), md(m["deployment_type"] or "unknown"), md(m["upgrade_outlook"] or NO_VALUE),
                 md(m["replacement"] or NO_VALUE)] for m in p["manual_migration"]]
        out += _table(["Date", "Days left", "What", "Where", "Deployment type", "Upgrade outlook",
                       "Replacement"], rows)

    out += ["", "## Behaviour change (regression runs)", ""]
    if not p["regression_runs"]:
        out.append("No regression runs were given.")
    for i, run in enumerate(p["regression_runs"], 1):
        if i > 1:
            out.append("")
        out += [f"### Run {i}: `{md(run['old'])}` -> `{md(run['new'])}`", ""]
        out += _run_lines(run)

    out += ["", f"## {PARAM_TITLE}", ""]
    if not p["regression_runs"]:
        out.append("No regression runs were given.")
    for i, run in enumerate(p["regression_runs"], 1):
        if i > 1:
            out.append("")
        out += [f"### Run {i}: `{md(run['old'])}` -> `{md(run['new'])}`", ""]
        out += _param_lines(run.get("parameters"))

    out += ["", "## What is left", ""]
    if not p["open_items"]:
        out.append("Nothing is open.")
    else:
        out += [f"- {md(item['text'])}" for item in p["open_items"]]

    out += ["", "## Sources and limits", "", "### Sources", ""]
    if not p["sources"]:
        out.append("No data sources in the inputs.")
    else:
        out += [f"- {md(src['url'])} (fetched {md(src['fetched'])}; from "
                f"{', '.join('`' + md(name) + '`' for name in src['inputs'])})"
                for src in p["sources"]]
    out += ["", "### Limits", ""]
    out += [f"- {md(text)}" for text in p["limits"]]
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- CLI

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Combine scan, Azure and regression reports into one hand-over report "
                    "(offline, standard library only).")
    parser.add_argument("--scan", action="append", default=[], metavar="FILE",
                        help="report.json from scan.py (repeatable)")
    parser.add_argument("--azure", action="append", default=[], metavar="FILE",
                        help="azure-report.json from azure_scan.py (repeatable)")
    parser.add_argument("--regression", action="append", default=[], metavar="FILE",
                        help="regression.json from regress.py (repeatable)")
    parser.add_argument("--title", default=DEFAULT_TITLE, help="report title")
    parser.add_argument("--today", default=None, help="reference date YYYY-MM-DD (default: system date)")
    parser.add_argument("--out-dir", default=DEFAULT_OUT_DIR,
                        help="directory for handover.md and handover.json (default: ./handover-report)")
    parser.add_argument("--stale-days", type=int, default=DEFAULT_STALE_DAYS, metavar="N",
                        help="flag vendor data fetched more than N days before --today "
                             "(default: %(default)s)")
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code not in (0, None) else 0
    try:
        if not (args.scan or args.azure or args.regression):
            raise ToolError("give at least one input: --scan, --azure or --regression")
        if args.stale_days < 0:
            raise ToolError("--stale-days must be 0 or more")
        today = scan.parse_today(args.today)
        loaded = ([load_input(p, "scan") for p in args.scan]
                  + [load_input(p, "azure") for p in args.azure]
                  + [load_input(p, "regression") for p in args.regression])
        generated_at = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        payload = build_payload(loaded, today, args.title, generated_at, args.stale_days)
        out_dir = Path(args.out_dir).expanduser().resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "handover.md").write_text(render_markdown(payload), encoding="utf-8")
        (out_dir / "handover.json").write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    except ToolError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except OSError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(f"Hand-over: {len(payload['timeline'])} timeline row(s), "
          f"{len(payload['open_items'])} open item(s). Reports: {out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
