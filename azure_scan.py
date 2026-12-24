#!/usr/bin/env python3
"""Azure OpenAI / Foundry model deployments: retirement dates for IaC and az inventories.

Standard library only. Reads the Azure retirement data file, finds model deployments in
ARM, Bicep, Terraform and az CLI output, and writes azure-report.json and azure-report.md.
It never opens a network connection and never reads .env files.

Exit codes: 0 = clean, 1 = a deployment is due within --fail-within days or already
retired (any such record when the flag is absent), 2 = error.
"""
from __future__ import annotations

import argparse
import bisect
import datetime as dt
import json
import os
import re
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

import scan
from scan import ToolError

HERE = Path(__file__).resolve().parent
DEFAULT_DATA = HERE / "data" / "azure_retirements.json"
DEFAULT_OUT_DIR = "azure-report"
KINDS = ("base", "fine-tuned")
DATE_FORMAT_NOTE = "YYYY-MM-DD"

OUTLOOK_PROVISIONED = ("Provisioned: not auto-upgraded. Create a replacement deployment "
                       "and move traffic before the retirement date.")
OUTLOOK_BATCH = "Batch: not auto-upgraded. Deploy the replacement side by side and resubmit jobs."
OUTLOOK_NOAUTO = "NoAutoUpgrade is set: the deployment stops working at retirement."
OUTLOOK_STANDARD = ("Standard: Azure upgrades it automatically at retirement, so behaviour "
                    "changes without a code change. Test the replacement before the date.")
OUTLOOK_OTHER = "Check this deployment type's upgrade rules on the lifecycle page."
OUTLOOK_UNKNOWN = "Deployment type unknown: check whether it is Provisioned."

ARM_DEPLOYMENT_TYPE = "microsoft.cognitiveservices/accounts/deployments"
ARM_ACCOUNT_TYPE = "microsoft.cognitiveservices/accounts"
PARAM_JSON_SUFFIX = ".parameters.json"
ARM_SCHEMA_RE = re.compile(r"deployment(?:Template|Parameters)", re.IGNORECASE)
# Text that makes a JSON file count as an ARM template or parameter file even when it does
# not parse (then the parse failure is an error rather than a silent skip).
ARM_TEXT_RE = re.compile(r'"\$schema"\s*:\s*"[^"]*deployment(?:Template|Parameters)', re.IGNORECASE)
AZD_DEFAULT_RE = re.compile(r"^\$\{[A-Za-z_][A-Za-z0-9_]*=([^}]*)\}$")


# ---------------------------------------------------------------- data

@dataclass
class AzureData:
    path: str
    source_url: str | None
    lifecycle_url: str | None
    fetched: str | None
    page_updated_at: str | None
    rules: dict
    footnotes: dict
    models: list[dict]
    # (name, version or None, kind) -> rows, in file order
    index: dict = field(default_factory=dict)


def _parse_date(value, where: str) -> dt.date | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ToolError(f"{where}: date must be a string or null, got {value!r}")
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        raise ToolError(f"{where}: bad date {value!r} (expected {DATE_FORMAT_NOTE})")


def load_azure_data(path: Path) -> AzureData:
    try:
        raw = path.read_bytes()
    except OSError as e:
        raise ToolError(f"cannot read Azure data file {path}: {e}")
    try:
        doc = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as e:
        raise ToolError(f"Azure data file {path} is not valid JSON: {e}")
    if not isinstance(doc, dict):
        raise ToolError(f"Azure data file {path}: top level must be a JSON object")
    models = doc.get("models")
    if not isinstance(models, list):
        raise ToolError(f"Azure data file {path}: 'models' must be a list")
    index: dict = {}
    for i, row in enumerate(models):
        where = f"Azure data file {path}: models[{i}]"
        if not isinstance(row, dict):
            raise ToolError(f"{where} must be an object")
        name = row.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ToolError(f"{where} needs a non-empty 'name'")
        kind = row.get("kind")
        if kind not in KINDS:
            raise ToolError(f"{where} 'kind' must be one of {', '.join(KINDS)}, got {kind!r}")
        version = row.get("version")
        if version is not None and not isinstance(version, str):
            raise ToolError(f"{where} 'version' must be a string or null")
        _parse_date(row.get("retirement_date"), f"{where} retirement_date")
        index.setdefault((name.lower(), version, kind), []).append(row)
    footnotes = doc.get("footnotes", {})
    if footnotes is None:
        footnotes = {}
    if not isinstance(footnotes, dict):
        raise ToolError(f"Azure data file {path}: 'footnotes' must be an object")
    rules = doc.get("rules", {})
    if rules is None:
        rules = {}
    if not isinstance(rules, dict):
        raise ToolError(f"Azure data file {path}: 'rules' must be an object")
    return AzureData(
        path=str(path),
        source_url=doc.get("source_url"),
        lifecycle_url=doc.get("lifecycle_url"),
        fetched=doc.get("fetched"),
        page_updated_at=doc.get("page_updated_at"),
        rules=rules,
        footnotes=footnotes,
        models=models,
        index=index,
    )


def _rows_for(data: AzureData, name: str, kind: str) -> list[dict]:
    """All data rows for a model name and kind, any version, in file order."""
    out = []
    for row in data.models:
        if row["kind"] == kind and row["name"].lower() == name.lower():
            out.append(row)
    return out


def _pick_row(rows: list[dict]) -> dict | None:
    """Prefer the row sold by Azure when the same name and version appear in two sections."""
    if not rows:
        return None
    for row in rows:
        if "sold by azure" in (row.get("section") or "").lower():
            return row
    return rows[0]


def _footnote_texts(data: AzureData, row: dict) -> list[str]:
    out = []
    for n in row.get("footnotes") or []:
        text = data.footnotes.get(f"{row.get('section')}:{n}")
        if text:
            out.append(text)
    return out


# ---------------------------------------------------------------- classification

def deployment_type(sku_name: str | None) -> str:
    if sku_name is None:
        return "unknown"
    s = sku_name.lower()
    if "provisioned" in s:
        return "provisioned"
    if "batch" in s:
        return "batch"
    if s in ("standard", "globalstandard", "datazonestandard"):
        return "standard"
    if "developer" in s:
        return "developer"
    return "other"


OUTLOOK_STANDARD_NO_REPLACEMENT = (
    "Standard: Microsoft upgrades Standard types automatically at retirement, but its schedule "
    "names no replacement for this version yet. Re-check the schedule before the date and test "
    "whatever it names.")


def upgrade_outlook(dtype: str, version_upgrade_option: str | None,
                    replacement: str | None = None) -> str:
    if dtype == "provisioned":
        return OUTLOOK_PROVISIONED
    if dtype == "batch":
        return OUTLOOK_BATCH
    if dtype == "standard":
        if version_upgrade_option and version_upgrade_option.lower() == "noautoupgrade":
            return OUTLOOK_NOAUTO
        return OUTLOOK_STANDARD if replacement else OUTLOOK_STANDARD_NO_REPLACEMENT
    if dtype == "unknown":
        return OUTLOOK_UNKNOWN
    return OUTLOOK_OTHER


def days_between(today: dt.date, date: dt.date | None) -> int | None:
    return None if date is None else (date - today).days


FT_NOT_IN_SCHEDULE = ("fine-tuned model; this base version is not in Microsoft's fine-tuned "
                      "schedule")


def _candidates(data: AzureData, name: str) -> list[dict]:
    return _candidate_rows(_rows_for(data, name, "base"))


def _candidate_rows(rows: list) -> list[dict]:
    out = [{"version": r.get("version"), "retirement_date": r.get("retirement_date"),
            "replacement": r.get("replacement")} for r in rows]
    out.sort(key=lambda c: (c["retirement_date"] or "9999-99-99", c["version"] or ""))
    return out


@dataclass
class Deployment:
    source: str
    file: str | None = None
    line: int | None = None
    resource_group: str | None = None
    account: str | None = None
    deployment_name: str | None = None
    kind: str = "resource"
    model_format: str | None = None
    model_name: str | None = None
    model_version: str | None = None
    model_name_expr: str | None = None
    model_version_expr: str | None = None
    sku_name: str | None = None
    sku_capacity: int | None = None
    version_upgrade_option: str | None = None
    deployment_type: str = "unknown"
    match: str = "unresolved"
    retirement_date: str | None = None
    days_left: int | None = None
    status: str | None = None
    replacement: str | None = None
    lifecycle: str | None = None
    section: str | None = None
    notes: list[str] = field(default_factory=list)
    candidates: list[dict] = field(default_factory=list)
    upgrade_outlook: str | None = None
    needs_manual_migration: bool = False
    # Why a value was resolved from a default (e.g. an empty azd parameter), for the report.
    notes_resolution: list[str] = field(default_factory=list)
    # The SKU (deployment type) could not be resolved for a retiring deployment: whether it is
    # Provisioned must be checked by hand. Not counted as needing manual migration.
    type_unknown: bool = False


def _split_finetuned(model_name: str, version: str | None) -> tuple[str, str | None]:
    base = model_name.split(".ft-", 1)[0]
    m = re.search(r"-(\d{4}-\d{2}-\d{2})$", base)
    if m:
        return base[: m.start()], m.group(1)
    return base, version


def classify(dep: Deployment, data: AzureData, today: dt.date, *, fine_tuned: bool = False) -> None:
    """Fill match, dates and outlook on a deployment from the data file.

    `dep.model_name` and `dep.model_version` hold resolved literals or None; the *_expr
    fields hold raw text for unresolved values. Sets dep.match and related fields in place.
    """
    dep.deployment_type = deployment_type(dep.sku_name)
    dep.needs_manual_migration = False
    name = dep.model_name
    if name is None or dep.model_name_expr is not None:
        dep.match = "unresolved"
        return
    if fine_tuned or ".ft-" in name:
        base, version = _split_finetuned(name, dep.model_version)
        if dep.model_version is None:
            dep.model_version = version
        rows = _rows_for(data, base, "fine-tuned")
        if not rows:
            dep.match = "not-listed"
            return
        if dep.model_version is None:
            dep.match = "version-not-pinned"
            dep.candidates = _candidate_rows(rows)
            return
        # Only the exact version is evaluated: another version of the same model has its own
        # retirement date, so it must not stand in for this one.
        row = _pick_row([r for r in rows if r.get("version") == dep.model_version])
        if row is None:
            dep.match = "not-listed"
            dep.notes_resolution = [FT_NOT_IN_SCHEDULE]
            return
        _fill_from_row(dep, data, row, today)
        dep.match = "fine-tuned"
        _set_manual(dep)
        return
    if dep.model_version_expr is not None:
        dep.match = "unresolved"
        dep.candidates = _candidates(data, name)
        return
    rows = _rows_for(data, name, "base")
    if not rows:
        dep.match = "not-listed"
        return
    if dep.model_version is None:
        dep.match = "version-not-pinned"
        dep.candidates = _candidates(data, name)
        return
    row = _pick_row([r for r in rows if r.get("version") == dep.model_version])
    if row is None:
        dep.match = "not-listed"
        return
    _fill_from_row(dep, data, row, today)
    dep.match = "retiring" if row.get("retirement_date") else "no-date"
    _set_manual(dep)


def _fill_from_row(dep: Deployment, data: AzureData, row: dict, today: dt.date) -> None:
    date = _parse_date(row.get("retirement_date"), "data row")
    dep.retirement_date = date.isoformat() if date else None
    dep.days_left = days_between(today, date)
    dep.status = None if dep.days_left is None else scan._status(dep.days_left)
    dep.replacement = row.get("replacement")
    dep.lifecycle = row.get("lifecycle")
    dep.section = row.get("section")
    dep.notes = _footnote_texts(data, row)
    if row.get("training_retirement"):
        dep.notes.append(f"Training retirement: {row['training_retirement']}")


def _set_manual(dep: Deployment) -> None:
    dep.upgrade_outlook = None
    dep.needs_manual_migration = False
    if dep.match not in ("retiring", "fine-tuned"):
        return
    dep.upgrade_outlook = upgrade_outlook(dep.deployment_type, dep.version_upgrade_option,
                                          dep.replacement)
    no_auto = (dep.version_upgrade_option or "").lower() == "noautoupgrade"
    dep.needs_manual_migration = (dep.deployment_type in ("provisioned", "batch")) or no_auto


# ---------------------------------------------------------------- syntax trees (Bicep, HCL)

class ParseError(Exception):
    """A Bicep or HCL file that cannot be parsed (unbalanced brackets, unterminated string)."""


OPENERS = ("{", "[", "(")
CLOSERS = ("}", "]", ")")
TWO_CHAR_OPS = ("==", "!=", "<=", ">=", "&&", "||", "=>", "??", "?.", ".?", "=~", "!~", "+=", "-=", "..")
IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
NUM_RE = re.compile(r"[0-9]+(?:\.[0-9]+)?")
DOTTED_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")


@dataclass
class Tok:
    kind: str          # str, num, id, op, nl, heredoc, eof
    raw: str           # source text of the token
    value: object      # decoded string (None when interpolated), number, or identifier text
    line: int
    pos: int
    end: int
    interp: bool = False


@dataclass
class Node:
    """A parsed value. kind: obj, arr, for, cond, str, lit, expr, heredoc."""
    kind: str
    line: int
    text: str = ""
    value: object = None
    interp: bool = False
    members: list | None = None   # obj: [(key, Node, line)]
    items: list | None = None     # arr: [Node]
    body: Node | None = None      # for / cond / tern / coal: the value produced (then-branch)
    nested: list | None = None    # obj: child resources declared inside the body
    orelse: Node | None = None    # tern / coal: the else-branch
    cond: str | None = None       # tern / cond: the condition text


@dataclass
class Resource:
    sym: str | None
    type_name: str | None         # None when the type string is interpolated
    api: str | None
    line: int
    body: Node | None
    parent_type: str | None = None
    loop: bool = False
    conditional: bool = False
    loopvars: frozenset = frozenset()


def unwrap(node: Node | None) -> tuple[Node | None, bool, bool]:
    """Strip for/if wrappers. Returns (value node, is_loop, is_conditional)."""
    loop = cond = False
    while node is not None and node.kind in ("for", "cond"):
        if node.kind == "for":
            loop = True
        else:
            cond = True
        node = node.body
    return node, loop, cond


def _line_at(src: str, pos: int) -> int:
    return src.count("\n", 0, pos) + 1


# ---------------------------------------------------------------- Bicep tokenizer

def _bicep_skip_interp(src: str, i: int) -> int:
    """`i` points at '${'. Returns the index just after the matching '}'.

    Strings and comments inside the interpolation are skipped so that braces in them do
    not change the depth."""
    depth = 1
    j = i + 2
    n = len(src)
    while j < n:
        c = src[j]
        if c == "'":
            j = _bicep_string(src, j)[0]
            continue
        if src.startswith("//", j):
            k = src.find("\n", j)
            j = n if k < 0 else k
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    raise ParseError("unterminated ${...} interpolation")


_BICEP_ESC = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", "'": "'", "$": "$"}


def _bicep_string(src: str, i: int) -> tuple[int, str | None]:
    """Parse a Bicep string starting at src[i]. Returns (index after it, decoded value or
    None when it contains an interpolation)."""
    triple = src.startswith("'''", i)
    quote = "'''" if triple else "'"
    j = i + len(quote)
    out: list[str] = []
    interp = False
    start_line = _line_at(src, i)
    n = len(src)
    while True:
        if j >= n:
            raise ParseError(f"line {start_line}: unterminated string")
        if src.startswith(quote, j):
            return j + len(quote), (None if interp else "".join(out))
        c = src[j]
        if c == "\n" and not triple:
            raise ParseError(f"line {start_line}: string is not closed before end of line")
        if c == "\\" and not triple:
            nxt = src[j + 1] if j + 1 < n else ""
            out.append(_BICEP_ESC.get(nxt, nxt))
            j += 2
            continue
        if src.startswith("${", j):
            interp = True
            j = _bicep_skip_interp(src, j)
            continue
        out.append(c)
        j += 1


def bicep_tokens(src: str) -> list[Tok]:
    toks: list[Tok] = []
    i = 0
    n = len(src)
    line = 1
    while i < n:
        c = src[i]
        if c == "\n":
            toks.append(Tok("nl", "\n", None, line, i, i + 1))
            line += 1
            i += 1
            continue
        if c in " \t\r\f\v﻿":
            i += 1
            continue
        if src.startswith("//", i) or c == "#":  # '#' is a directive such as #disable-next-line
            k = src.find("\n", i)
            i = n if k < 0 else k
            continue
        if src.startswith("/*", i):
            k = src.find("*/", i + 2)
            if k < 0:
                raise ParseError(f"line {line}: unterminated /* comment")
            line += src.count("\n", i, k)
            i = k + 2
            continue
        if c == "'":
            end, value = _bicep_string(src, i)
            raw = src[i:end]
            toks.append(Tok("str", raw, value, line, i, end, interp=value is None))
            line += raw.count("\n")
            i = end
            continue
        m = NUM_RE.match(src, i)
        if m and c.isdigit():
            text = m.group(0)
            toks.append(Tok("num", text, float(text) if "." in text else int(text), line, i, m.end()))
            i = m.end()
            continue
        m = IDENT_RE.match(src, i)
        if m:
            toks.append(Tok("id", m.group(0), m.group(0), line, i, m.end()))
            i = m.end()
            continue
        if src[i:i + 2] in TWO_CHAR_OPS:
            toks.append(Tok("op", src[i:i + 2], src[i:i + 2], line, i, i + 2))
            i += 2
            continue
        toks.append(Tok("op", c, c, line, i, i + 1))
        i += 1
    toks.append(Tok("eof", "", None, line, n, n))
    return toks


# ---------------------------------------------------------------- Bicep parser

class _Skip(Exception):
    """A construct the parser does not model. The enclosing member or statement is skipped
    to the next line at the same bracket depth, so the rest of the file is still read."""


# An operator at the end of a line, or one of these at the start of the next line, means
# the value continues on the next line (multi-line ternaries, chained member access).
CONT_OPS = frozenset({"?", ":", "&&", "||", "??", "+", "-", "*", "/", "==", "!=", "=~", "!~",
                      "<", ">", "<=", ">=", "=>", ".", "?.", ".?"})
CONT_START = frozenset({"?", ":", "&&", "||", "??", ".", "?.", ".?", "==", "!=", "=~",
                        "<", ">", "<=", ">="})


@dataclass
class BicepFile:
    params: dict            # name -> Node (default value), or None when the param has no default
    variables: dict         # name -> Node
    resources: list         # Resource, nested ones included
    usings: list            # strings from `using '...'`
    modules: list = field(default_factory=list)  # module bodies (Node), walked for configs
    refs: dict = field(default_factory=dict)     # statement name -> names used as `name.member`


def _split_top_commas(toks: list) -> list:
    """Split a token run on commas at bracket depth 0."""
    parts: list = [[]]
    depth = 0
    for t in toks:
        if t.kind == "op":
            if t.value in OPENERS:
                depth += 1
            elif t.value in CLOSERS:
                depth -= 1
            elif t.value == "," and depth == 0:
                parts.append([])
                continue
        parts[-1].append(t)
    return parts


def _strip_nl(toks: list) -> list:
    start, end = 0, len(toks)
    while start < end and toks[start].kind == "nl":
        start += 1
    while end > start and toks[end - 1].kind == "nl":
        end -= 1
    return toks[start:end]


def _match_index(toks: list, k: int) -> int | None:
    """Index of the bracket that closes the opener at toks[k], or None."""
    depth = 0
    for j in range(k, len(toks)):
        t = toks[j]
        if t.kind != "op":
            continue
        if t.value in OPENERS:
            depth += 1
        elif t.value in CLOSERS:
            depth -= 1
            if depth == 0:
                return j
    return None


class _BicepParser:
    def __init__(self, src: str, toks: list[Tok]):
        self.src = src
        self.toks = toks
        self.i = 0
        self.resources: list[Resource] = []
        self.modules: list[Node] = []
        self.refs: dict = {}

    # token helpers
    def peek(self, k: int = 0) -> Tok:
        j = min(self.i + k, len(self.toks) - 1)
        return self.toks[j]

    def next(self) -> Tok:
        t = self.toks[self.i]
        if t.kind != "eof":
            self.i += 1
        return t

    def is_op(self, t: Tok, *ops: str) -> bool:
        return t.kind == "op" and t.value in ops

    def skip_nl(self) -> None:
        while self.peek().kind == "nl" or self.is_op(self.peek(), ";", ","):
            self.next()

    def group(self, stop_nl: bool = False, stop_ops: tuple = (), stop_ids: tuple = ()) -> list[Tok]:
        """Consume tokens up to a stop token at bracket depth 0 (the stop is not consumed).
        Closing brackets at depth 0 always stop. Raises on an unclosed bracket at EOF."""
        depth = 0
        open_line = None
        out: list[Tok] = []
        while True:
            t = self.peek()
            if t.kind == "eof":
                if depth > 0:
                    raise ParseError(f"line {open_line}: unbalanced brackets (missing closing bracket)")
                break
            if depth == 0:
                if t.kind == "nl" and stop_nl:
                    break
                if t.kind == "op" and (t.value in stop_ops or t.value in CLOSERS):
                    break
                if t.kind == "id" and t.value in stop_ids:
                    break
            if t.kind == "op" and t.value in OPENERS:
                if depth == 0:
                    open_line = t.line
                depth += 1
            elif t.kind == "op" and t.value in CLOSERS:
                depth -= 1
            out.append(t)
            self.i += 1
        return out

    def text_of(self, toks: list[Tok]) -> str:
        if not toks:
            return ""
        return self.src[toks[0].pos:toks[-1].end]

    def lookahead_end(self, k: int) -> bool:
        t = self.peek(k)
        return t.kind in ("nl", "eof") or self.is_op(t, ",", ";", *CLOSERS)

    def sub(self, toks: list[Tok]) -> "_BicepParser":
        """A parser over a token run (used for a value that was already cut out)."""
        end = toks[-1].end if toks else 0
        line = toks[-1].line if toks else 0
        child = type(self)(self.src, list(toks) + [Tok("eof", "", None, line, end, end)])
        child.resources = self.resources
        child.modules = self.modules
        return child

    def _skip_line(self) -> None:
        """Skip to the next line at this bracket depth. Always makes progress unless at a
        closing bracket, which the caller handles."""
        start = self.i
        self.group(stop_nl=True)
        if self.i == start:
            t = self.peek()
            if t.kind not in ("nl", "eof") and not self.is_op(t, *CLOSERS):
                self.next()

    # values
    def _continues(self, out: list[Tok]) -> bool:
        if out and out[-1].kind == "op" and out[-1].value in CONT_OPS:
            return True
        j = self.i
        while self.toks[j].kind == "nl":
            j += 1
        nxt = self.toks[j]
        return nxt.kind == "op" and nxt.value in CONT_START

    def value_tokens(self) -> list[Tok]:
        """The tokens of one value: up to a newline or comma at bracket depth 0, extended over
        newlines that continue an expression. Newlines inside brackets are kept."""
        out: list[Tok] = []
        depth = 0
        open_line = None
        while True:
            t = self.peek()
            if t.kind == "eof":
                if depth > 0:
                    raise ParseError(f"line {open_line}: unbalanced brackets (missing closing bracket)")
                break
            if t.kind == "nl":
                if depth == 0:
                    if out and not self._continues(out):
                        break
                    self.i += 1
                    continue
                out.append(t)
                self.i += 1
                continue
            if depth == 0 and t.kind == "op" and (t.value in (",", ";") or t.value in CLOSERS):
                break
            if t.kind == "op" and t.value in OPENERS:
                if depth == 0:
                    open_line = t.line
                depth += 1
            elif t.kind == "op" and t.value in CLOSERS:
                depth -= 1
            out.append(t)
            self.i += 1
        return out

    def node_from_tokens(self, toks: list[Tok]) -> Node:
        """Build the node for one value's tokens: ternary, `??`, `if (...)`, object, array,
        literal, or an expression kept as text."""
        toks = _strip_nl(toks)
        if not toks:
            return Node("expr", 0, text="", value=None)
        if self.is_op(toks[0], "(") and _match_index(toks, 0) == len(toks) - 1 and len(toks) > 2:
            return self.node_from_tokens(toks[1:-1])  # (a ? b : c) is the same value as a ? b : c
        line = toks[0].line
        text = self.text_of(toks)
        depth = 0
        q = cc = None
        for idx, t in enumerate(toks):
            if t.kind != "op":
                continue
            if t.value in OPENERS:
                depth += 1
            elif t.value in CLOSERS:
                depth -= 1
            elif depth == 0 and t.value == "?" and q is None:
                q = idx
            elif depth == 0 and t.value == "??" and cc is None:
                cc = idx
        if q is not None:
            depth = 0
            colon = None
            for idx in range(q + 1, len(toks)):
                t = toks[idx]
                if t.kind != "op":
                    continue
                if t.value in OPENERS:
                    depth += 1
                elif t.value in CLOSERS:
                    depth -= 1
                elif depth == 0 and t.value == ":":
                    colon = idx
                    break
            if colon is None:
                return Node("expr", line, text=text, value=None)
            return Node("tern", line, text=text, cond=self.text_of(toks[:q]),
                        body=self.node_from_tokens(toks[q + 1:colon]),
                        orelse=self.node_from_tokens(toks[colon + 1:]))
        if cc is not None:
            return Node("coal", line, text=text, body=self.node_from_tokens(toks[:cc]),
                        orelse=self.node_from_tokens(toks[cc + 1:]))
        if toks[0].kind == "id" and toks[0].value == "if" and len(toks) > 1 and self.is_op(toks[1], "("):
            close = _match_index(toks, 1)
            if close is not None:
                return Node("cond", line, text=text, cond=self.text_of(toks[2:close]),
                            body=self.node_from_tokens(toks[close + 1:]))
        if toks[0].kind == "op" and toks[0].value == "{" and len(toks) > 1 and toks[1].kind == "id" \
                and toks[1].value == "for" and _match_index(toks, 0) == len(toks) - 1:
            return Node("expr", line, text=text, value=None)  # { for k, v in x : ... } is opaque
        if toks[0].kind == "op" and toks[0].value in ("{", "[") and _match_index(toks, 0) == len(toks) - 1:
            child = self.sub(toks)
            return child.parse_object() if toks[0].value == "{" else child.parse_array()
        if len(toks) == 1:
            t = toks[0]
            if t.kind == "str":
                return Node("str", line, text=t.raw, value=t.value, interp=t.interp)
            if t.kind == "num":
                return Node("lit", line, text=t.raw, value=t.value)
            if t.kind == "id" and t.value in ("true", "false", "null"):
                return Node("lit", line, text=t.raw,
                            value={"true": True, "false": False, "null": None}[t.value])
        if toks[0].kind == "id" and len(toks) > 2 and self.is_op(toks[1], "(") \
                and _match_index(toks, 1) == len(toks) - 1:
            # a call such as concat(a, b): each argument is a value, so configs inside are found
            args = []
            for seg in _split_top_commas(toks[2:-1]):
                seg = _strip_nl(seg)
                if seg:
                    args.append(self.node_from_tokens(seg))
            return Node("call", line, text=text, value=toks[0].value, items=args)
        value = text if DOTTED_RE.fullmatch(text) else None
        return Node("expr", line, text=text, value=value)

    def parse_value(self) -> Node:
        return self.node_from_tokens(self.value_tokens())

    def parse_object(self) -> Node:
        opener = self.next()
        members: list = []
        nested: list = []
        while True:
            self.skip_nl()
            t = self.peek()
            if t.kind == "eof":
                raise ParseError(f"line {opener.line}: unbalanced '{{' (missing closing brace)")
            if self.is_op(t, "}"):
                self.next()
                break
            start = self.i
            try:
                if self.is_op(t, "@", "..."):
                    self.group(stop_nl=True)
                    continue
                if t.kind == "id" and t.value == "resource" and self.peek(1).kind in ("id", "str"):
                    nested.append(self.parse_resource())
                    continue
                if t.kind not in ("id", "str") or (t.kind == "str" and t.interp):
                    raise _Skip()
                self.next()
                if not self.is_op(self.peek(), ":"):
                    raise _Skip()
                self.next()
                members.append((t.value, self.parse_value(), t.line))
            except _Skip:
                self.i = start
                self._skip_line()
        return Node("obj", opener.line, members=members, nested=nested)

    def parse_array(self) -> Node:
        opener = self.next()
        self.skip_nl()
        if self.peek().kind == "id" and self.peek().value == "for":
            self.next()
            var_toks = self.group(stop_nl=False, stop_ops=(), stop_ids=("in",))
            if self.peek().kind != "id" or self.peek().value != "in":
                raise _Skip()
            self.next()
            iter_toks = self.group(stop_nl=False, stop_ops=(":",), stop_ids=())
            if not self.is_op(self.peek(), ":"):
                raise _Skip()
            self.next()
            self.skip_nl()
            body = self.parse_value()
            self.skip_nl()
            if not self.is_op(self.peek(), "]"):
                raise ParseError(f"line {opener.line}: for-expression not closed with ']'")
            self.next()
            loop_names = frozenset(t.value for t in var_toks if t.kind == "id")
            return Node("for", opener.line, text=self.text_of(iter_toks), body=body, value=loop_names)
        items: list[Node] = []
        while True:
            self.skip_nl()
            t = self.peek()
            if t.kind == "eof":
                raise ParseError(f"line {opener.line}: unbalanced '[' (missing closing bracket)")
            if self.is_op(t, "]"):
                self.next()
                break
            start = self.i
            items.append(self.parse_value())
            if self.i == start:
                self.next()  # a stray closing bracket of another kind: consume it
        return Node("arr", opener.line, items=items)

    # statements
    def skip_statement(self) -> None:
        self.group(stop_nl=True)
        if self.is_op(self.peek(), *CLOSERS):
            t = self.next()
            raise ParseError(f"line {t.line}: unexpected {t.raw!r} (unbalanced brackets)")

    def parse_resource(self) -> Resource:
        kw = self.next()  # 'resource'
        sym_tok = self.next()
        sym = sym_tok.value if sym_tok.kind == "id" else None
        type_tok = self.peek()
        if type_tok.kind != "str":
            raise _Skip()
        self.next()
        type_name, api = None, None
        if not type_tok.interp:
            type_name, _, api = str(type_tok.value).partition("@")
            api = api or None
        self.group(stop_nl=True, stop_ops=("=",))  # 'existing' and similar, on the same line
        if not self.is_op(self.peek(), "="):
            raise _Skip()
        self.next()
        self.skip_nl()
        body = self.parse_value()
        inner, loop, cond = unwrap(body)
        loopvars: set = set()
        wrapper = body
        while wrapper is not None and wrapper.kind in ("for", "cond"):
            if wrapper.kind == "for":
                loopvars |= set(wrapper.value or ())
            wrapper = wrapper.body
        res = Resource(sym=sym, type_name=type_name, api=api, line=kw.line,
                       body=inner, loop=loop, conditional=cond,
                       loopvars=frozenset(loopvars))
        # Child resources declared inside this body get this resource's type as parent.
        if inner is not None and inner.kind == "obj":
            for child in inner.nested or []:
                child.parent_type = type_name
        self.resources.append(res)
        return res

    def parse_module(self) -> None:
        self.next()  # 'module'
        self.group(stop_nl=True, stop_ops=("=",))
        if not self.is_op(self.peek(), "="):
            raise _Skip()
        self.next()
        self.skip_nl()
        inner, _, _ = unwrap(self.parse_value())
        if inner is not None:
            self.modules.append(inner)

    def parse_top(self) -> BicepFile:
        params: dict = {}
        variables: dict = {}
        usings: list = []
        while True:
            self.skip_nl()
            t = self.peek()
            if t.kind == "eof":
                break
            start = self.i
            try:
                if t.kind == "id" and t.value in ("param", "var"):
                    self.next()
                    name_tok = self.next()
                    if name_tok.kind != "id":
                        raise _Skip()
                    # type annotation for param, then '='
                    self.group(stop_nl=True, stop_ops=("=",))
                    value = None
                    if self.is_op(self.peek(), "="):
                        self.next()
                        self.skip_nl()
                        value = self.parse_value()
                    (params if t.value == "param" else variables)[name_tok.value] = value
                    self.group(stop_nl=True)
                elif t.kind == "id" and t.value == "resource":
                    self.parse_resource()
                    self.group(stop_nl=True)
                elif t.kind == "id" and t.value == "module":
                    self.parse_module()
                    self.group(stop_nl=True)
                elif t.kind == "id" and t.value == "using" and self.peek(1).kind == "str":
                    self.next()
                    usings.append(str(self.next().value))
                    self.group(stop_nl=True)
                else:
                    self.skip_statement()
            except _Skip:
                self.i = start
                self._skip_line()
            self._record_refs(start, t)
            if self.i == start:
                tok = self.next()
                raise ParseError(f"line {tok.line}: unexpected {tok.raw!r}")
        return BicepFile(params=params, variables=variables, resources=self.resources,
                         usings=usings, modules=self.modules, refs=self.refs)

    def _record_refs(self, start: int, t: Tok) -> None:
        """Record the names a top-level statement uses as `name.member` (dedup input)."""
        if t.kind != "id" or t.value not in ("param", "var", "resource", "module"):
            return
        if start + 1 >= len(self.toks) or self.toks[start + 1].kind != "id":
            return
        seg = self.toks[start:self.i]
        heads = set()
        for k in range(len(seg) - 2):
            a, b, c = seg[k], seg[k + 1], seg[k + 2]
            if a.kind == "id" and b.kind == "op" and b.value in (".", "?.", ".?") and c.kind == "id":
                if k == 0 or not (seg[k - 1].kind == "op" and seg[k - 1].value == "."):
                    heads.add(a.value)
        self.refs.setdefault(self.toks[start + 1].value, set()).update(heads)


def parse_bicep(src: str) -> BicepFile:
    toks = bicep_tokens(src)
    return _BicepParser(src, toks).parse_top()


# ---------------------------------------------------------------- HCL (Terraform) tokenizer

def _hcl_skip_template(src: str, i: int) -> int:
    """`i` points at '${' or '%{'. Returns the index just after the matching '}'."""
    depth = 1
    j = i + 2
    n = len(src)
    while j < n:
        c = src[j]
        if c == '"':
            j = _hcl_string(src, j)[0]
            continue
        if src.startswith("#", j) or src.startswith("//", j):
            k = src.find("\n", j)
            j = n if k < 0 else k
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    raise ParseError("unterminated ${...} or %{...} template")


_HCL_ESC = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", '"': '"'}


def _hcl_string(src: str, i: int) -> tuple[int, str | None]:
    """Parse a double-quoted HCL string at src[i]. Returns (index after it, decoded value or
    None when it contains a template interpolation)."""
    j = i + 1
    out: list[str] = []
    interp = False
    start_line = _line_at(src, i)
    n = len(src)
    while True:
        if j >= n or src[j] == "\n":
            raise ParseError(f"line {start_line}: string is not closed before end of line")
        c = src[j]
        if c == '"':
            return j + 1, (None if interp else "".join(out))
        if c == "\\":
            nxt = src[j + 1] if j + 1 < n else ""
            out.append(_HCL_ESC.get(nxt, nxt))
            j += 2
            continue
        if src.startswith("$${", j) or src.startswith("%%{", j):
            out.append(src[j:j + 3])
            j += 3
            continue
        if src.startswith("${", j) or src.startswith("%{", j):
            interp = True
            j = _hcl_skip_template(src, j)
            continue
        out.append(c)
        j += 1


HEREDOC_RE = re.compile(r"<<(-?)([A-Za-z_][A-Za-z0-9_]*)[ \t]*\r?\n")


def hcl_tokens(src: str) -> list[Tok]:
    toks: list[Tok] = []
    i = 0
    n = len(src)
    line = 1
    while i < n:
        c = src[i]
        if c == "\n":
            toks.append(Tok("nl", "\n", None, line, i, i + 1))
            line += 1
            i += 1
            continue
        if c in " \t\r\f\v﻿":
            i += 1
            continue
        if c == "#" or src.startswith("//", i):
            k = src.find("\n", i)
            i = n if k < 0 else k
            continue
        if src.startswith("/*", i):
            k = src.find("*/", i + 2)
            if k < 0:
                raise ParseError(f"line {line}: unterminated /* comment")
            line += src.count("\n", i, k)
            i = k + 2
            continue
        if c == '"':
            end, value = _hcl_string(src, i)
            raw = src[i:end]
            toks.append(Tok("str", raw, value, line, i, end, interp=value is None))
            i = end
            continue
        if src.startswith("<<", i):
            m = HEREDOC_RE.match(src, i)
            if not m:
                raise ParseError(f"line {line}: malformed heredoc")
            indent, marker = m.group(1) == "-", m.group(2)
            body_start = m.end()
            pos = body_start
            body_lines = []
            end_of_marker = None
            while pos <= n:
                k = src.find("\n", pos)
                stop = n if k < 0 else k
                text = src[pos:stop].rstrip("\r")
                probe = text.strip() if indent else text
                if probe == marker:
                    end_of_marker = stop
                    break
                body_lines.append(text)
                if k < 0:
                    break
                pos = k + 1
            if end_of_marker is None:
                raise ParseError(f"line {line}: heredoc {marker} is never closed")
            raw = src[i:end_of_marker]
            body = "\n".join(body_lines) + "\n"
            interp = "${" in body or "%{" in body
            toks.append(Tok("str", raw, None if interp else body, line, i, end_of_marker, interp=interp))
            line += raw.count("\n")
            i = end_of_marker
            continue
        m = NUM_RE.match(src, i)
        if m and c.isdigit():
            text = m.group(0)
            toks.append(Tok("num", text, float(text) if "." in text else int(text), line, i, m.end()))
            i = m.end()
            continue
        m = HCL_IDENT_RE.match(src, i)
        if m:
            toks.append(Tok("id", m.group(0), m.group(0), line, i, m.end()))
            i = m.end()
            continue
        if src[i:i + 2] in TWO_CHAR_OPS:
            toks.append(Tok("op", src[i:i + 2], src[i:i + 2], line, i, i + 2))
            i += 2
            continue
        toks.append(Tok("op", c, c, line, i, i + 1))
        i += 1
    toks.append(Tok("eof", "", None, line, n, n))
    return toks


HCL_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_\-]*")


# ---------------------------------------------------------------- HCL parser

@dataclass
class HAttr:
    name: str
    value: Node
    line: int


@dataclass
class HBody:
    attrs: list
    blocks: list


@dataclass
class HBlock:
    type: str
    labels: list          # str, or None for an interpolated label
    body: HBody
    line: int


@dataclass
class HclFile:
    body: HBody


class _HclParser(_BicepParser):
    def parse_value(self) -> Node:
        t = self.peek()
        j = 1
        while self.peek(j).kind == "nl":
            j += 1
        if self.is_op(t, "{", "[") and self.peek(j).kind == "id" and self.peek(j).value == "for":
            # a `for` expression ({ for k, v in x : k => v } or [for ...]) is kept as opaque text
            self.next()
            self.group()
            if not self.is_op(self.peek(), *CLOSERS):
                raise ParseError(f"line {t.line}: for-expression is not closed")
            closer = self.next()
            return Node("expr", t.line, text=self.src[t.pos:closer.end], value=None)
        if self.is_op(t, "{"):
            return self.parse_object()
        if self.is_op(t, "["):
            return self.parse_array()
        if t.kind == "id" and t.value == "jsonencode" and self.is_op(self.peek(1), "("):
            line = t.line
            self.next()
            self.next()
            inner = self.parse_value()
            self.skip_nl()
            if not self.is_op(self.peek(), ")"):
                raise ParseError(f"line {line}: jsonencode( not closed with ')'")
            self.next()
            return Node("json", line, body=inner)
        if t.kind in ("str", "num") and self.lookahead_end(1):
            self.next()
            if t.kind == "num":
                return Node("lit", t.line, text=t.raw, value=t.value)
            return Node("str", t.line, text=t.raw, value=t.value, interp=t.interp)
        if t.kind == "id" and t.value in ("true", "false", "null") and self.lookahead_end(1):
            self.next()
            return Node("lit", t.line, text=t.raw, value={"true": True, "false": False, "null": None}[t.value])
        if t.kind == "id" and self.is_op(self.peek(1), "("):
            close = _match_index(self.toks, self.i + 1)
            if close is not None and self.toks[close + 1].kind in ("nl", "eof") \
                    or (close is not None and self.is_op(self.toks[close + 1], ",", *CLOSERS)):
                # a function call such as concat(...), merge(...), tolist(...): its arguments
                # are values, so configs inside them are found
                call_toks = self.toks[self.i:close + 1]
                start = self.i
                try:
                    node = self.node_from_tokens(call_toks)
                except ParseError:
                    node = None  # arguments this parser cannot read: keep the call as text
                self.i = close + 1
                if node is not None:
                    return node
                self.i = start
        line = t.line
        toks = self.group(stop_nl=True, stop_ops=(",",))
        if not toks:
            raise ParseError(f"line {line}: expected a value, found {t.raw!r}")
        text = self.text_of(toks)
        value = text if DOTTED_RE.fullmatch(text) else None
        return Node("expr", line, text=text, value=value)

    def parse_object(self) -> Node:
        opener = self.next()
        members: list = []
        while True:
            self.skip_nl()
            t = self.peek()
            if t.kind == "eof":
                raise ParseError(f"line {opener.line}: unbalanced '{{' (missing closing brace)")
            if self.is_op(t, "}"):
                self.next()
                break
            if self.is_op(t, ","):
                self.next()
                continue
            if t.kind not in ("id", "str") or (t.kind == "str" and t.interp):
                raise ParseError(f"line {t.line}: unexpected {t.raw!r} in object")
            self.next()
            if not (self.is_op(self.peek(), "=") or self.is_op(self.peek(), ":")):
                raise ParseError(f"line {t.line}: expected '=' or ':' after {t.value!r}")
            self.next()
            value = self.parse_value()
            members.append((t.value, value, t.line))
            self.group(stop_nl=True, stop_ops=(",",))
        return Node("obj", opener.line, members=members, nested=[])

    def parse_array(self) -> Node:
        opener = self.next()
        self.skip_nl()
        if self.peek().kind == "id" and self.peek().value == "for":
            toks = self.group(stop_nl=False)  # comprehension: not evaluated
            if not self.is_op(self.peek(), "]"):
                raise ParseError(f"line {opener.line}: for-expression not closed with ']'")
            self.next()
            return Node("expr", opener.line, text=self.text_of(toks), value=None)
        items: list[Node] = []
        while True:
            self.skip_nl()
            t = self.peek()
            if t.kind == "eof":
                raise ParseError(f"line {opener.line}: unbalanced '[' (missing closing bracket)")
            if self.is_op(t, "]"):
                self.next()
                break
            if self.is_op(t, ","):
                self.next()
                continue
            items.append(self.parse_value())
        return Node("arr", opener.line, items=items)

    def parse_body(self, closing: bool) -> HBody:
        attrs: list[HAttr] = []
        blocks: list[HBlock] = []
        start_line = self.peek().line
        while True:
            self.skip_nl()
            t = self.peek()
            if t.kind == "eof":
                if closing:
                    raise ParseError(f"line {start_line}: unbalanced '{{' (missing closing brace)")
                break
            if self.is_op(t, "}"):
                if not closing:
                    raise ParseError(f"line {t.line}: unexpected '}}' (unbalanced braces)")
                self.next()
                break
            if t.kind != "id":
                raise ParseError(f"line {t.line}: unexpected {t.raw!r}")
            if self.is_op(self.peek(1), "="):
                self.next()
                self.next()
                value = self.parse_value()
                attrs.append(HAttr(t.value, value, t.line))
                self.group(stop_nl=True)
                continue
            self.next()
            labels: list = []
            while not (self.is_op(self.peek(), "{") or self.peek().kind in ("nl", "eof")):
                lt = self.next()
                if lt.kind == "str":
                    labels.append(None if lt.interp else lt.value)
                elif lt.kind == "id":
                    labels.append(lt.value)
                else:
                    raise ParseError(f"line {lt.line}: unexpected {lt.raw!r} in block header")
            if not self.is_op(self.peek(), "{"):
                raise ParseError(f"line {t.line}: block {t.value!r} has no '{{'")
            self.next()
            blocks.append(HBlock(t.value, labels, self.parse_body(closing=True), t.line))
        return HBody(attrs=attrs, blocks=blocks)


def parse_hcl(src: str) -> HclFile:
    toks = hcl_tokens(src)
    parser = _HclParser(src, toks)
    return HclFile(body=parser.parse_body(closing=False))

# ---------------------------------------------------------------- JSON with line numbers

_JSON_WS = re.compile(r"[ \t\r\n]*")
_JSON_NUM = re.compile(r"-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][-+]?\d+)?")


def json_node_with_lines(text: str) -> Node:
    """Build the Node model from JSON text that json.loads already accepted, recording the
    line of every object, array, string and key. Best effort: a line is where the token
    starts, which is what the report needs; it is not a full source map."""
    newlines = [i for i, ch in enumerate(text) if ch == "\n"]

    def line_of(pos: int) -> int:
        return bisect.bisect_right(newlines, pos) + 1

    def ws(i: int) -> int:
        return _JSON_WS.match(text, i).end()

    def value(i: int):
        i = ws(i)
        c = text[i]
        line = line_of(i)
        if c == "{":
            members: list = []
            i = ws(i + 1)
            if text[i] == "}":
                return Node("obj", line, members=members, nested=[]), i + 1
            while True:
                i = ws(i)
                kpos = i
                key, i = json.decoder.scanstring(text, i + 1)
                i = ws(i)
                if text[i] != ":":
                    raise ValueError("expected ':'")
                val, i = value(i + 1)
                members.append((key, val, line_of(kpos)))
                i = ws(i)
                if text[i] == ",":
                    i += 1
                    continue
                if text[i] == "}":
                    return Node("obj", line, members=members, nested=[]), i + 1
                raise ValueError("expected ',' or '}'")
        if c == "[":
            items: list = []
            i = ws(i + 1)
            if text[i] == "]":
                return Node("arr", line, items=items), i + 1
            while True:
                val, i = value(i)
                items.append(val)
                i = ws(i)
                if text[i] == ",":
                    i += 1
                    continue
                if text[i] == "]":
                    return Node("arr", line, items=items), i + 1
                raise ValueError("expected ',' or ']'")
        if c == '"':
            s, end = json.decoder.scanstring(text, i + 1)
            return Node("str", line, text=s, value=s), end
        for word, val in (("true", True), ("false", False), ("null", None)):
            if text.startswith(word, i):
                return Node("lit", line, value=val), i + len(word)
        m = _JSON_NUM.match(text, i)
        if not m:
            raise ValueError(f"unexpected character at {i}")
        raw = m.group(0)
        num = float(raw) if any(ch in raw for ch in ".eE") else int(raw)
        return Node("lit", line, text=raw, value=num), m.end()

    root, _ = value(0)
    return root


# ---------------------------------------------------------------- YAML (block style, best effort)

# A mapping key: quoted, or plain text up to a colon followed by a space or the end of the line.
_YAML_KEY_RE = re.compile(r"""("(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|[^\s"'#\-\[{&*!|>?][^:]*?)\s*:(?=\s|$)""")
_YAML_DOC_RE = re.compile(r"^(---|\.\.\.)(\s|$)")


def _yaml_strip_comment(raw: str) -> str:
    """Remove a `#` comment (a `#` at the start or after a space, outside quotes)."""
    in_single = in_double = False
    for i, ch in enumerate(raw):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double and (i == 0 or raw[i - 1] in " \t"):
            return raw[:i].rstrip()
    return raw.rstrip()


def _yaml_unquote(s: str) -> str:
    if len(s) >= 2 and s[0] == s[-1] == '"':
        return re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t"}.get(m.group(1), m.group(1)), s[1:-1])
    if len(s) >= 2 and s[0] == s[-1] == "'":
        return s[1:-1].replace("''", "'")
    return s


def _yaml_opaque(text: str) -> bool:
    """Values kept as text: anchors, aliases, tags, block scalars, and flow collections."""
    return text[:1] in ("&", "*", "!", "|", ">", "{", "[")


class _YamlReader:
    """Block-style YAML: mappings, sequences, plain and quoted scalars, comments and `---`.
    Anything else is kept as opaque text. It never raises on odd input."""

    def __init__(self, text: str):
        self.lines: list = []  # [indent, content, line number]
        for n, raw in enumerate(text.splitlines(), 1):
            if _YAML_DOC_RE.match(raw):
                continue
            s = _yaml_strip_comment(raw.replace("\t", "  "))
            if not s.strip():
                continue
            indent = len(s) - len(s.lstrip(" "))
            self.lines.append([indent, s[indent:], n])
        self.i = 0

    @staticmethod
    def is_seq(content: str) -> bool:
        return content == "-" or content.startswith("- ")

    def parse_block(self, min_indent: int):
        if self.i >= len(self.lines):
            return None
        indent, content, n = self.lines[self.i]
        if indent < min_indent:
            return None
        if self.is_seq(content):
            return self.parse_seq(indent)
        if _YAML_KEY_RE.match(content):
            return self.parse_map(indent)
        self.i += 1
        if _yaml_opaque(content):
            return Node("expr", n, text=content, value=None)
        return Node("str", n, text=content, value=_yaml_unquote(content))

    def _skip_deeper(self, indent: int) -> None:
        while self.i < len(self.lines) and self.lines[self.i][0] > indent:
            self.i += 1

    def _block_after(self, indent: int):
        """The block under a `key:` line that has no value on the line."""
        if self.i >= len(self.lines):
            return None
        ind, content, _ = self.lines[self.i]
        if ind > indent:
            return self.parse_block(ind)
        if ind == indent and self.is_seq(content):
            return self.parse_seq(indent)
        return None

    def parse_map(self, indent: int) -> Node:
        start = self.lines[self.i][2]
        members: list = []
        while self.i < len(self.lines):
            ind, content, n = self.lines[self.i]
            if ind > indent:
                self.i += 1  # a stray deeper line: skip it, keep the rest
                continue
            if ind < indent or self.is_seq(content):
                break
            m = _YAML_KEY_RE.match(content)
            self.i += 1
            if not m:
                continue
            key = _yaml_unquote(m.group(1).strip())
            rest = content[m.end():].strip()
            if rest == "":
                child = self._block_after(indent)
                value = child if child is not None else Node("lit", n, value=None)
            elif _yaml_opaque(rest):
                if rest[:1] in "{[" and rest.count("{") + rest.count("[") <= rest.count("}") + rest.count("]"):
                    value = Node("expr", n, text=rest, value=None)
                else:
                    self._skip_deeper(indent)
                    value = Node("expr", n, text=rest, value=None)
            else:
                value = Node("str", n, text=rest, value=_yaml_unquote(rest))
            members.append((key, value, n))
        return Node("obj", start, members=members, nested=[])

    def parse_seq(self, indent: int) -> Node:
        start = self.lines[self.i][2]
        items: list = []
        while self.i < len(self.lines):
            ind, content, n = self.lines[self.i]
            if ind > indent:
                self.i += 1
                continue
            if ind < indent or not self.is_seq(content):
                break
            rest = content[1:].strip()
            if rest == "":
                self.i += 1
                child = None
                if self.i < len(self.lines) and self.lines[self.i][0] > indent:
                    child = self.parse_block(self.lines[self.i][0])
                items.append(child if child is not None else Node("lit", n, value=None))
            else:
                offset = len(content) - len(content[1:].lstrip())
                self.lines[self.i] = [ind + offset, rest, n]  # the item's text, as its own line
                child = self.parse_block(ind + offset)
                items.append(child if child is not None else Node("lit", n, value=None))
        return Node("arr", start, items=items)


def parse_yaml(text: str) -> Node:
    """All top-level nodes of a YAML text, under one array node. Never raises."""
    try:
        reader = _YamlReader(text)
        roots: list = []
        while reader.i < len(reader.lines):
            before = reader.i
            node = reader.parse_block(reader.lines[reader.i][0])
            if node is not None:
                roots.append(node)
            if reader.i == before:
                reader.i += 1
        return Node("arr", 1, items=roots)
    except Exception:  # odd input must not stop the scan: read it as opaque text
        return Node("expr", 1, text=text[:200], value=None)


# ---------------------------------------------------------------- values and fields

ARM_PARAM_RE = re.compile(r"\[\s*parameters\(\s*'([^']+)'\s*\)\s*\]")
ARM_VAR_RE = re.compile(r"\[\s*variables\(\s*'([^']+)'\s*\)\s*\]")
ARM_LAST_SEG_RE = re.compile(r"'/([^'/]+)'\s*\)?\s*\]?\s*$")
MAX_DEPTH = 20


def json_to_node(value) -> Node:
    """Wrap a decoded JSON value in the same Node model the Bicep and HCL parsers use."""
    if isinstance(value, dict):
        return Node("obj", 0, members=[(k, json_to_node(v), None) for k, v in value.items()],
                    nested=[])
    if isinstance(value, list):
        return Node("arr", 0, items=[json_to_node(v) for v in value])
    if isinstance(value, str):
        return Node("str", 0, text=value, value=value)
    return Node("lit", 0, value=value)


def _norm_key(key: str) -> str:
    return key.lower().replace("_", "").replace("-", "")


def member(node: Node | None, key: str) -> Node | None:
    """Exact-key lookup on an object node."""
    if node is None or node.kind != "obj":
        return None
    for k, v, _ in node.members or []:
        if k == key:
            return v
    return None


def member_norm(node: Node | None, keys: set) -> Node | None:
    """Lookup with normalised keys (case, '_' and '-' ignored). `keys` are normalised."""
    if node is None or node.kind != "obj":
        return None
    for k, v, _ in node.members or []:
        if _norm_key(k) in keys:
            return v
    return None


ARM_IF_NOT_EMPTY_RE = re.compile(
    r"\[if\(\s*not\(\s*empty\(\s*parameters\('(\w+)'\)\s*\)\s*\)\s*,\s*parameters\('(\w+)'\)\s*,"
    r"\s*'([^']*)'\s*\)\]")
ARM_IF_EMPTY_RE = re.compile(
    r"\[if\(\s*empty\(\s*parameters\('(\w+)'\)\s*\)\s*,\s*'([^']*)'\s*,\s*parameters\('(\w+)'\)\s*\)\]")


def _arm_if_empty(v: str, env: dict, depth: int):
    """`[if(not(empty(parameters('p'))), parameters('q'), 'lit')]` and
    `[if(empty(parameters('p')), 'lit', parameters('q'))]` (what bicep build emits for
    `!empty(p) ? q : 'lit'`). Returns (value, expr) or None when v is not that form."""
    m = ARM_IF_NOT_EMPTY_RE.fullmatch(v)
    if m:
        p, q, lit = m.group(1), m.group(2), m.group(3)
        empty_branch, full_branch = lit, q
    else:
        m = ARM_IF_EMPTY_RE.fullmatch(v)
        if not m:
            return None
        p, lit, q = m.group(1), m.group(2), m.group(3)
        empty_branch, full_branch = lit, q
    empty = _is_empty_name(f"parameters.{p}", env, depth)
    if empty is None:
        return None, v
    if empty:
        _note(env, f"default used: parameter {p} is empty or unset")
        return empty_branch, None
    key = f"parameters.{full_branch}"
    if key in env:
        return scalar(env[key], env, True, depth + 1)
    return None, v


def _arm_ref(v: str, env: dict, depth: int) -> tuple:
    choice = _arm_if_empty(v, env, depth)
    if choice is not None:
        return choice
    for regex, prefix in ((ARM_PARAM_RE, "parameters."), (ARM_VAR_RE, "variables.")):
        m = regex.fullmatch(v)
        if m:
            key = prefix + m.group(1)
            if key in env:
                return scalar(env[key], env, True, depth + 1)
            return None, v
    return None, v


def _path(parts: list, text: str, env: dict, arm: bool, depth: int) -> tuple:
    """Resolve a dotted reference such as `d.model.name` against the environment. The
    longest key present in env wins, so `var.x` finds the 'var.x' entry."""
    for i in range(len(parts), 0, -1):
        key = ".".join(parts[:i])
        if key in env:
            cur = env[key]
            rest = parts[i:]
            break
    else:
        return None, text
    for part in rest:
        if cur is None or cur.kind != "obj":
            return None, text
        cur = member(cur, part)
    if cur is None:
        return None, text
    return scalar(cur, env, arm, depth + 1)


NOTES_KEY = "\x00notes"  # env entry that collects resolution notes for one record
EMPTY_COND_RE = re.compile(r"\s*(!?)\s*empty\(\s*([A-Za-z_][\w.]*)\s*\)\s*")
COMPARE_COND_RE = re.compile(r"\s*([A-Za-z_][\w.]*)\s*(==|!=)\s*(-?\d+|'[^']*'|true|false)\s*")


def _note(env: dict, message: str) -> None:
    notes = env.get(NOTES_KEY)
    if notes is not None and message not in notes:
        notes.append(message)


def _literal(text: str):
    if text.startswith("'"):
        return text[1:-1]
    if text in ("true", "false"):
        return text == "true"
    return int(text)


def _is_empty_name(name: str, env: dict, depth: int) -> bool | None:
    """True when a reference has no value (unset, '' or an unset azd `${VAR}`), False when it
    has one, None when it cannot be decided (for example a reference into an output)."""
    if "." not in name and env.get(name) is None:
        return True  # declared without a value, or not declared: nothing to use
    val, expr = scalar(Node("expr", 0, text=name, value=name), env, False, depth + 1)
    if val is None:
        if expr is None or expr.startswith("${"):
            return True
        return None
    return val == ""


def _node_is_empty(node: Node, env: dict, depth: int) -> bool | None:
    if node.kind == "expr" and node.value is not None:
        return _is_empty_name(str(node.value), env, depth)
    val, expr = scalar(node, env, False, depth + 1)
    if val is None:
        if expr is None or expr.startswith("${"):
            return True
        return None
    return val == ""


def _tern_choice(cond: str, env: dict, depth: int) -> bool | None:
    """Which branch of `cond ? a : b` applies: True for a, False for b, None if undecided."""
    m = EMPTY_COND_RE.fullmatch(cond)
    if m:
        negated, name = m.group(1) == "!", m.group(2)
        empty = _is_empty_name(name, env, depth)
        if empty is None:
            return None
        if empty:
            _note(env, f"default used: parameter {name} is empty or unset")
        return (not empty) if negated else empty
    m = COMPARE_COND_RE.fullmatch(cond)
    if m:
        val, _ = scalar(Node("expr", 0, text=m.group(1), value=m.group(1)), env, False, depth + 1)
        if val is None:
            # an empty parameter (default '') compares as '' and is not equal to any literal
            empty = _is_empty_name(m.group(1), env, depth)
            if empty is not True:
                return None
            val = ""
        equal = val == _literal(m.group(3))
        return equal if m.group(2) == "==" else not equal
    return None


def _resolve_choice(node: Node, env: dict, arm: bool, depth: int) -> tuple:
    if node.kind == "tern":
        choice = _tern_choice(node.cond or "", env, depth)
        if choice is None:
            return None, node.text or None
        return scalar(node.body if choice else node.orelse, env, arm, depth + 1)
    # coalesce: `value ?? default` takes the default when the value is empty or unset
    empty = _node_is_empty(node.body, env, depth)
    if empty is None:
        return None, node.text or None
    if empty:
        name = node.body.value if node.body.kind == "expr" and node.body.value else node.body.text
        _note(env, f"default used: parameter {name} is empty or unset")
        return scalar(node.orelse, env, arm, depth + 1)
    return scalar(node.body, env, arm, depth + 1)


INTERP_RE = re.compile(r"\$\{([A-Za-z_][\w.-]*)\}")


def _interp_value(node: Node, env: dict, arm: bool, depth: int) -> tuple:
    """`'${kind}Managed'`: resolved when every `${name}` is a literal (or a parameter or
    variable whose value is one); otherwise None with the source text."""
    raw = node.text or ""
    if len(raw) < 2 or raw[0] not in "'\"":
        return None, node.text or None
    body = raw[1:-1]
    parts: list = []
    pos = 0
    for m in INTERP_RE.finditer(body):
        val, _ = scalar(Node("expr", 0, text=m.group(0), value=m.group(1)), env, arm, depth + 1)
        if val is None or isinstance(val, (dict, list, bool)):
            return None, node.text or None
        parts.append(body[pos:m.start()])
        parts.append(str(_version_text(val)))
        pos = m.end()
    parts.append(body[pos:])
    text = "".join(parts)
    if "${" in text or "%{" in text:
        return None, node.text or None
    return text, None


def scalar(node: Node | None, env: dict, arm: bool = False, depth: int = 0) -> tuple:
    """Resolve a value to (python value, None) or (None, raw expression text).

    A value that cannot be resolved to a literal keeps its source text, so the report can
    show it. Objects and arrays are never resolved here; callers look inside them."""
    if node is None:
        return None, None
    if depth > MAX_DEPTH:
        return None, node.text or None
    if node.kind in ("tern", "coal"):
        return _resolve_choice(node, env, arm, depth)
    if node.kind == "lit":
        return node.value, None
    if node.kind == "str":
        if node.interp:
            return _interp_value(node, env, arm, depth)
        v = node.value
        if not isinstance(v, str):
            return v, None
        if arm and v.startswith("[") and v.endswith("]"):
            return _arm_ref(v, env, depth)
        m = AZD_DEFAULT_RE.match(v)
        if m:
            # azd form ${NAME=default}: the default is the value when NAME is not set
            return (m.group(1), None) if m.group(1) else (None, v)
        if v.startswith("${") and v.endswith("}"):
            return None, v
        return v, None
    if node.kind == "expr":
        if node.value is None:
            return None, node.text or None
        return _path(str(node.value).split("."), node.text, env, arm, depth)
    return None, node.text or None


def _as_int(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value.strip()):
        return int(value.strip())  # ASCII digits only: str.isdigit() accepts "²" and int() fails
    return None


def _model_nodes(model: Node | None) -> tuple:
    """(name, version, format) nodes of a `model` value. A model given as a reference
    (`d.model`) yields unresolved expression nodes for name and version."""
    if model is None:
        return None, None, None
    if model.kind == "obj":
        return member(model, "name"), member(model, "version"), member(model, "format")
    base = model.text if model.kind == "expr" else str(model.value)
    if not base:
        return None, None, None
    return (Node("expr", model.line, text=f"{base}.name"),
            Node("expr", model.line, text=f"{base}.version"), None)


def resource_fields(body: Node | None) -> dict:
    """Fields of a deployment resource body. Works for ARM, Bicep (properties.model,
    sku, versionUpgradeOption), azapi body, and azurerm blocks (model {}, sku {}, scale {})."""
    out: dict = {k: None for k in ("name", "model_name", "model_version", "model_format",
                                   "sku_name", "sku_capacity", "version_upgrade_option")}
    if body is None or body.kind != "obj":
        return out
    props = member(body, "properties") or body
    out["name"] = member(body, "name")
    out["model_name"], out["model_version"], out["model_format"] = _model_nodes(
        member(props, "model") or member(body, "model"))
    sku = member(body, "sku")
    if sku is not None and sku.kind == "obj":
        out["sku_name"] = member(sku, "name")
        out["sku_capacity"] = member(sku, "capacity")
    elif sku is not None:
        out["sku_name"] = sku
    scale = member(props, "scaleSettings") or member(body, "scale")
    if out["sku_name"] is None and scale is not None and scale.kind == "obj":
        out["sku_name"] = member(scale, "scaleType") or member(scale, "type")
        out["sku_capacity"] = out["sku_capacity"] or member(scale, "capacity")
    out["version_upgrade_option"] = (member(props, "versionUpgradeOption")
                                     or member(body, "versionUpgradeOption")
                                     or member(body, "version_upgrade_option"))
    return out


def config_fields(obj: Node) -> dict | None:
    """Fields of a model configuration object (a value that describes a deployment and is
    consumed by a loop), or None when the object is not one.

    Nested form: `model: {name, version|format}`. Flat form: modelName / modelVersion keys.
    Keys are compared with case, '_' and '-' ignored."""
    if obj.kind != "obj":
        return None
    model = member_norm(obj, {"model"})
    if model is not None:
        if model.kind != "obj":
            return None
        name = member_norm(model, {"name"})
        version = member_norm(model, {"version"})
        fmt = member_norm(model, {"format"})
        if name is None or (version is None and fmt is None):
            return None
    else:
        name = member_norm(obj, {"modelname"})
        if name is None:
            return None
        version = member_norm(obj, {"modelversion", "deploymentversion"})
        fmt = member_norm(obj, {"modelformat", "format"})
        if version is None and fmt is None:
            return None  # e.g. a variable holding modelName and deploymentVersion: not a deployment
        model = obj
    fields: dict = {k: None for k in ("name", "model_name", "model_version", "model_format",
                                      "sku_name", "sku_capacity", "version_upgrade_option")}
    fields["name"] = member(obj, "name")
    fields["model_name"], fields["model_version"], fields["model_format"] = name, version, fmt
    sku = member_norm(obj, {"sku"})
    if sku is not None and sku.kind == "obj":
        fields["sku_name"] = member_norm(sku, {"name"})
        fields["sku_capacity"] = member_norm(sku, {"capacity"})
    elif sku is not None:
        fields["sku_name"] = sku
    if fields["sku_name"] is None:
        fields["sku_name"] = member_norm(obj, {"skuname", "deploymenttype", "deploymentsku", "scaletype"})
    if fields["sku_capacity"] is None:
        fields["sku_capacity"] = member_norm(obj, {"capacity", "skucapacity"})
    fields["version_upgrade_option"] = member_norm(obj, {"versionupgradeoption"})
    return fields


def _loopish(text: str | None, loopvars: set) -> bool:
    """A reference to a loop variable (`d.model.name`, `each.value.x`, `count.index`)."""
    if not text:
        return False
    return text.split(".")[0] in loopvars or text.startswith("each.") or "count.index" in text


def _version_text(value) -> str | None:
    """A version as written in the data: 1.0 (a JSON number) reads as "1"; other values
    are kept as they are."""
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def make_deployment(fields: dict, env: dict, data: AzureData, today: dt.date, *,
                    source: str, kind: str, file: str | None = None, line: int | None = None,
                    arm: bool = False, resource_group: str | None = None,
                    account: str | None = None, loopvars: set | None = None,
                    extra_notes: tuple = ()) -> Deployment:
    """Build a Deployment record from field nodes, resolving them against env. A resource
    inside a loop (`loopvars` given) whose model values are loop-variable members gets
    match "loop": its items are the config records of the loop's input."""
    notes: list = []
    env = dict(env)
    env[NOTES_KEY] = notes
    dep = Deployment(source=source, kind=kind, file=file, line=line or None,
                     resource_group=resource_group, account=account)
    name_v, name_e = scalar(fields.get("name"), env, arm)
    if isinstance(name_v, str) and name_v:
        dep.deployment_name = name_v.rsplit("/", 1)[-1] if arm else name_v
    elif arm and name_e:
        m = ARM_LAST_SEG_RE.search(name_e)
        dep.deployment_name = m.group(1) if m else None
    mv, me = scalar(fields.get("model_name"), env, arm)
    dep.model_name = mv if isinstance(mv, str) else None
    dep.model_name_expr = me
    vv, ve = scalar(fields.get("model_version"), env, arm)
    dep.model_version = _version_text(vv)
    dep.model_version_expr = ve
    fv, _ = scalar(fields.get("model_format"), env, arm)
    dep.model_format = fv if isinstance(fv, str) else None
    sn, _ = scalar(fields.get("sku_name"), env, arm)
    dep.sku_name = sn if isinstance(sn, str) else None
    cv, _ = scalar(fields.get("sku_capacity"), env, arm)
    dep.sku_capacity = _as_int(cv)
    uv, _ = scalar(fields.get("version_upgrade_option"), env, arm)
    dep.version_upgrade_option = uv if isinstance(uv, str) else None
    classify(dep, data, today)
    copy_loop = any("copyIndex(" in (x or "") for x in (dep.model_name_expr, dep.model_version_expr))
    if dep.match == "unresolved" and (copy_loop or (loopvars is not None and (
            _loopish(dep.model_name_expr, loopvars) or _loopish(dep.model_version_expr, loopvars)))):
        dep.match = "loop"
        dep.upgrade_outlook = None
        dep.needs_manual_migration = False
    merged = list(dep.notes_resolution) + [n for n in notes if n not in dep.notes_resolution]
    for note in extra_notes:
        if note not in merged:
            merged.append(note)
    dep.notes_resolution = merged
    dep.type_unknown = dep.deployment_type == "unknown" and dep.match in ("retiring", "fine-tuned")
    return dep


# ---------------------------------------------------------------- IaC result and helpers

@dataclass
class AzureResult:
    root: str | None
    today: dt.date
    mode: str
    inputs: list = field(default_factory=list)
    deployments: list = field(default_factory=list)
    files_scanned: int = 0
    skipped: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    data: dict = field(default_factory=dict)


def _data_info(data: AzureData) -> dict:
    return {"source_url": data.source_url, "lifecycle_url": data.lifecycle_url,
            "fetched": data.fetched, "page_updated_at": data.page_updated_at}


def _is_deployment_type(type_name: str | None, parent_type: str | None) -> bool:
    if not type_name:
        return False
    t = type_name.lower()
    if t == ARM_DEPLOYMENT_TYPE:
        return True
    return t == "deployments" and (parent_type or "").lower() == ARM_ACCOUNT_TYPE


def _short(text: str) -> str:
    """A condition's source text on one line, trimmed to 80 characters."""
    return " ".join((text or "").split())[:80]


def _iter_config_ctx(node: Node | None, depth: int = 0, skip_props: bool = False, conds: tuple = ()):
    """Every model configuration object under a node (pre-order), with the conditions it is
    deployed under. Ternary branches add "deployed only when: <cond>" (true branch) or
    "deployed only when not: <cond>" (else branch); nested ternaries add one note each. An
    `if (cond)` value adds "conditional: <cond>".

    Resource bodies must be excluded by the caller. `skip_props` (plain JSON) leaves out
    `properties` values: an `az` inventory export or a resource body has a `properties.model`
    that describes a deployment, not a config."""
    if node is None or depth > MAX_DEPTH * 10:
        return
    if node.kind == "obj":
        if config_fields(node) is not None:
            yield node, conds
        for key, value, _ in node.members or []:
            if skip_props and key == "properties":
                continue
            yield from _iter_config_ctx(value, depth + 1, skip_props, conds)
    elif node.kind in ("arr", "call"):
        for item in node.items or []:
            yield from _iter_config_ctx(item, depth + 1, skip_props, conds)
    elif node.kind in ("for", "json"):
        yield from _iter_config_ctx(node.body, depth + 1, skip_props, conds)
    elif node.kind == "cond":
        label = f"conditional: {_short(node.cond or '')}"
        yield from _iter_config_ctx(node.body, depth + 1, skip_props, conds + (label,))
    elif node.kind == "tern":
        c = _short(node.cond or "")
        yield from _iter_config_ctx(node.body, depth + 1, skip_props, conds + (f"deployed only when: {c}",))
        yield from _iter_config_ctx(node.orelse, depth + 1, skip_props,
                                    conds + (f"deployed only when not: {c}",))
    elif node.kind == "coal":
        yield from _iter_config_ctx(node.body, depth + 1, skip_props, conds)
        label = f"conditional: {_short(node.body.text if node.body else '')} is empty"
        yield from _iter_config_ctx(node.orelse, depth + 1, skip_props, conds + (label,))


def _iter_config(node: Node | None, depth: int = 0, skip_props: bool = False):
    for obj, _ in _iter_config_ctx(node, depth, skip_props):
        yield obj


def _emit_config(res: AzureResult, data: AzureData, today: dt.date, obj: Node, env: dict,
                 origin: str, arm: bool, strict: bool, names: set, conds: tuple = ()) -> None:
    """Add a config record. `strict` (plain JSON, not ARM) reports only literal names that
    are in the Azure data."""
    fields = config_fields(obj)
    if fields is None:
        return
    if strict:
        name, _ = scalar(fields["model_name"], env, arm)
        if not isinstance(name, str) or name.lower() not in names:
            return
    res.deployments.append(make_deployment(
        fields, env, data, today, source="iac", kind="config", file=origin,
        line=obj.line or None, arm=arm, extra_notes=conds))


def _emit_all_config(res, data, today, node, env, origin, arm=False, strict=False, names=frozenset()):
    for obj, conds in _iter_config_ctx(node, skip_props=strict):
        _emit_config(res, data, today, obj, env, origin, arm, strict, names, conds)


def _emit_var(res, data, today, node, env, origin, *, referenced: bool, arm=False,
              strict=False, names=frozenset()) -> None:
    """Walk a variable or local value. A flat config object that another statement reads
    member by member (`var.member`) is not reported itself: its values reach the report
    through the record that references them. Its nested configs are still walked."""
    if referenced and node is not None and node.kind == "obj" and config_fields(node) is not None:
        for _, value, _ in node.members or []:
            _emit_all_config(res, data, today, value, env, origin, arm=arm, strict=strict, names=names)
        return
    _emit_all_config(res, data, today, node, env, origin, arm=arm, strict=strict, names=names)


_TF_REF_RE = re.compile(r"\b(local|var)\.([A-Za-z_][\w-]*)\.")


def _node_refs(node: Node | None, depth: int = 0) -> set:
    """`local.x.y` and `var.x.y` member references inside a value, as "local.x" / "var.x"."""
    out: set = set()
    if node is None or depth > MAX_DEPTH * 10:
        return out
    if node.text:
        out.update(f"{m.group(1)}.{m.group(2)}" for m in _TF_REF_RE.finditer(node.text))
    for _, value, _ in node.members or []:
        out |= _node_refs(value, depth + 1)
    for item in node.items or []:
        out |= _node_refs(item, depth + 1)
    for child in (node.body, node.orelse):
        out |= _node_refs(child, depth + 1)
    return out


def _referenced_by_others(name: str, refs: dict) -> bool:
    return any(name in heads for owner, heads in refs.items() if owner != name)


def _hbody_node(body: HBody, line: int) -> Node:
    members = [(a.name, a.value, a.line) for a in body.attrs]
    members += [(b.type, _hbody_node(b.body, b.line), b.line) for b in body.blocks]
    return Node("obj", line, members=members, nested=[])


# ---------------------------------------------------------------- Bicep and Terraform groups

@dataclass
class _Src:
    path: Path
    rel: str
    kind: str
    text: str
    tree: object = None
    node: Node | None = None   # JSON and YAML: the Node model with line numbers


def _param_json_for(template: _Src, param_jsons: list) -> _Src | None:
    """The parameter file that goes with a template: `<stem>.parameters.json` when present,
    else the only parameter file in the directory."""
    stem = template.path.name.rsplit(".", 1)[0]
    wanted = f"{stem}.parameters.json".lower()
    for p in param_jsons:
        if p.path.name.lower() == wanted:
            return p
    return param_jsons[0] if len(param_jsons) == 1 else None


def _process_bicep(res, data, today, group: list, names: set, param_jsons: list) -> None:
    templates = [s for s in group if s.kind == "bicep" and s.tree is not None]
    bicepparams = [s for s in group if s.kind == "bicepparam" and s.tree is not None]
    for tpl in templates:
        bf = tpl.tree
        overrides: dict = {}
        overridden: set = set()
        for bp in bicepparams:
            if any(Path(u).name == tpl.path.name for u in bp.tree.usings):
                overrides.update({k: v for k, v in bp.tree.params.items() if v is not None})
        pj = _param_json_for(tpl, param_jsons)
        if pj is not None:
            for name, value in _json_param_values(pj).items():
                overrides.setdefault(name, value)
        overridden = set(overrides)
        env: dict = {}
        for name in set(bf.params) | set(overrides):
            env[name] = overrides.get(name, bf.params.get(name))
        for name, node in bf.variables.items():
            env.setdefault(name, node)
        for r in bf.resources:
            if _is_deployment_type(r.type_name, r.parent_type):
                res.deployments.append(make_deployment(
                    resource_fields(r.body), _filter_env(env, r.loopvars), data, today,
                    source="iac", kind="resource", file=tpl.rel, line=r.line,
                    loopvars=set(r.loopvars) if r.loop else None))
        # Module calls pass deployment configs in their params; walk them with this file's env.
        for mod in bf.modules:
            _emit_all_config(res, data, today, mod, env, tpl.rel)
        # Config objects: defaults that a parameter file overrides are not walked (the
        # override is what the deployment uses). Variables are always walked.
        for name, node in bf.params.items():
            if name not in overridden:
                _emit_all_config(res, data, today, node, env, tpl.rel)
        for name, node in bf.variables.items():
            _emit_var(res, data, today, node, env, tpl.rel,
                      referenced=_referenced_by_others(name, bf.refs))
    for bp in bicepparams:
        penv = {k: v for k, v in bp.tree.params.items() if v is not None}
        for name, node in bp.tree.params.items():
            _emit_all_config(res, data, today, node, penv, bp.rel)


def _filter_env(env: dict, loopvars: frozenset) -> dict:
    """Drop names shadowed by a loop variable, so `d.model` in a loop is not resolved
    against a top-level parameter called `d`."""
    if not loopvars:
        return env
    return {k: v for k, v in env.items() if k.split(".")[0] not in loopvars}


def _json_param_values(src: _Src) -> dict:
    """name -> Node of the `value` entries of an ARM parameter file."""
    out: dict = {}
    params = member(src.node or json_to_node(src.tree), "parameters") if isinstance(src.tree, dict) else None
    for name, entry, _ in (params.members or []) if params is not None else []:
        value = member(entry, "value")
        if value is not None:
            out[name] = value
    return out


def _process_terraform(res, data, today, group: list, names: set) -> None:
    files = [s for s in group if s.kind in ("tf", "tfjson") and s.tree is not None]
    defaults: dict = {}      # var name -> (Node, origin)
    overrides: dict = {}     # var name -> Node
    locals_: dict = {}       # local name -> (Node, origin)
    for s in files:
        for blk in s.tree.body.blocks:
            if blk.type == "variable" and blk.labels and blk.labels[0]:
                for a in blk.body.attrs:
                    if a.name == "default":
                        defaults[blk.labels[0]] = (a.value, s.rel)
            if blk.type == "locals":
                for a in blk.body.attrs:
                    locals_[a.name] = (a.value, s.rel)
    tfvars_all = [s for s in files if s.path.name.lower().endswith((".tfvars", ".tfvars.json"))]
    # Terraform loads terraform.tfvars and *.auto.tfvars on its own; other .tfvars files are
    # only read for config objects.
    auto = [s for s in tfvars_all
            if s.path.name.lower().startswith("terraform.tfvars")
            or s.path.name.lower().endswith((".auto.tfvars", ".auto.tfvars.json"))]
    for s in auto:
        for a in s.tree.body.attrs:
            overrides[a.name] = a.value
    env: dict = {}
    for name, (node, _) in defaults.items():
        env[f"var.{name}"] = overrides.get(name, node)
    for name, value in overrides.items():
        env.setdefault(f"var.{name}", value)
    for name, (node, _) in locals_.items():
        env[f"local.{name}"] = node
    # which blocks read `local.x.y` / `var.x.y` (decides whether a flat config is reported)
    units: dict = {}
    for s in files:
        for blk in s.tree.body.blocks:
            if blk.type == "variable" and blk.labels and blk.labels[0]:
                for a in blk.body.attrs:
                    if a.name == "default":
                        units[("var", blk.labels[0])] = _node_refs(a.value)
            elif blk.type == "locals":
                for a in blk.body.attrs:
                    units[("local", a.name)] = _node_refs(a.value)
            else:
                units[("block", s.rel, blk.line)] = _node_refs(_hbody_node(blk.body, blk.line))

    def tf_referenced(kind: str, name: str) -> bool:
        return any(f"{kind}.{name}" in refs for key, refs in units.items() if key != (kind, name))
    for s in files:
        for blk in s.tree.body.blocks:
            if blk.type != "resource" or not blk.labels:
                continue
            kind_label = blk.labels[0]
            res_node = _hbody_node(blk.body, blk.line)
            if kind_label == "azurerm_cognitive_deployment":
                fields = resource_fields(res_node)
            elif kind_label == "azapi_resource":
                type_val, _ = scalar(member(res_node, "type"), env)
                if not (isinstance(type_val, str) and _is_deployment_type(type_val.split("@")[0], ARM_ACCOUNT_TYPE)):
                    continue
                body = member(res_node, "body")
                if body is not None and body.kind == "json":
                    body = body.body
                fields = resource_fields(body)
                fields["name"] = member(res_node, "name")
            else:
                continue
            is_loop = any(a.name in ("for_each", "count") for a in blk.body.attrs)
            res.deployments.append(make_deployment(
                fields, env, data, today, source="iac", kind="resource", file=s.rel, line=blk.line,
                loopvars={"each", "count"} if is_loop else None))
    for s in files:
        for blk in s.tree.body.blocks:
            if blk.type == "module":
                # module inputs (e.g. `deployment = { ... }`) may carry model configs
                _emit_all_config(res, data, today, _hbody_node(blk.body, blk.line), env, s.rel)
    for name, (node, origin) in defaults.items():
        if name not in overrides:
            _emit_var(res, data, today, node, env, origin, referenced=tf_referenced("var", name))
    for name, (node, origin) in locals_.items():
        _emit_var(res, data, today, node, env, origin, referenced=tf_referenced("local", name))
    for s in tfvars_all:
        for a in s.tree.body.attrs:
            _emit_all_config(res, data, today, a.value, env, s.rel)


# ---------------------------------------------------------------- ARM JSON, Terraform JSON, file walk

def _is_arm_doc(doc) -> bool:
    if not isinstance(doc, dict):
        return False
    schema = doc.get("$schema")
    return isinstance(schema, str) and ARM_SCHEMA_RE.search(schema) is not None


def _is_param_file(src: _Src) -> bool:
    if not isinstance(src.tree, dict):
        return False
    schema = src.tree.get("$schema")
    if isinstance(schema, str) and "deploymentparameters" in schema.lower():
        return True
    return src.path.name.lower().endswith(PARAM_JSON_SUFFIX)


def _arm_visit(node: Node | None, parent_type: str, resources: list, cfgs: list, depth: int = 0) -> None:
    """Collect deployment resources and config objects of an ARM template. Resource bodies
    are not descended into, so their model objects are never also reported as configs."""
    if node is None or depth > MAX_DEPTH * 10:
        return
    if node.kind == "arr":
        for item in node.items or []:
            _arm_visit(item, parent_type, resources, cfgs, depth + 1)
    elif node.kind == "obj":
        t_node = member(node, "type")
        t = t_node.value.lower() if t_node is not None and isinstance(t_node.value, str) else ""
        if _is_deployment_type(t, parent_type):
            resources.append(node)
            return
        if config_fields(node) is not None:
            cfgs.append(node)
        for _, value, _ in node.members or []:
            _arm_visit(value, t, resources, cfgs, depth + 1)


def _process_arm_template(res, data, today, tpl: _Src, pj: _Src | None, names: set) -> None:
    root = tpl.node or json_to_node(tpl.tree)
    overrides = _json_param_values(pj) if pj is not None else {}
    env: dict = {}
    params = member(root, "parameters")
    resources: list = []
    cfgs: list = []
    for pname, entry, _ in (params.members or []) if params is not None and params.kind == "obj" else []:
        if pname in overrides:
            env[f"parameters.{pname}"] = overrides[pname]
        else:
            default = member(entry, "defaultValue")
            if default is not None:
                env[f"parameters.{pname}"] = default
    variables = member(root, "variables")
    for vname, vnode, _ in (variables.members or []) if variables is not None and variables.kind == "obj" else []:
        env[f"variables.{vname}"] = vnode
    for key, value, _ in root.members or []:
        if key == "parameters" and value.kind == "obj":
            # Defaults that a parameter file overrides are not walked for configs.
            for pname, entry, _ in value.members or []:
                if pname not in overrides:
                    _arm_visit(member(entry, "defaultValue"), "", resources, cfgs)
            continue
        _arm_visit(value, "", resources, cfgs)
    for r in resources:
        res.deployments.append(make_deployment(
            resource_fields(r), env, data, today, source="iac", kind="resource",
            file=tpl.rel, line=r.line or None, arm=True))
    for c in cfgs:
        _emit_config(res, data, today, c, env, tpl.rel, True, False, names)


def _dict_items(value, what: str):
    if value is None:
        return []
    if isinstance(value, dict):
        return list(value.items())
    if isinstance(value, list) and all(isinstance(v, dict) for v in value):
        out = []
        for v in value:
            out.extend(v.items())
        return out
    raise ParseError(f"Terraform JSON: '{what}' must be an object")


def _tfjson_to_hcl(doc, is_tfvars: bool) -> HclFile:
    """Map Terraform JSON onto the HCL structures, so one code path handles both."""
    if not isinstance(doc, dict):
        raise ParseError("Terraform JSON must be an object at the top level")
    if is_tfvars:
        attrs = [HAttr(k, json_to_node(v), 0) for k, v in doc.items()]
        return HclFile(body=HBody(attrs=attrs, blocks=[]))
    blocks: list = []
    for name, entry in _dict_items(doc.get("variable"), "variable"):
        if not isinstance(entry, dict):
            raise ParseError(f"Terraform JSON: variable {name!r} must be an object")
        attrs = [HAttr(k, json_to_node(v), 0) for k, v in entry.items()]
        blocks.append(HBlock("variable", [name], HBody(attrs=attrs, blocks=[]), 0))
    local_attrs = [HAttr(k, json_to_node(v), 0) for k, v in _dict_items(doc.get("locals"), "locals")]
    if local_attrs:
        blocks.append(HBlock("locals", [], HBody(attrs=local_attrs, blocks=[]), 0))
    for rtype, entries in _dict_items(doc.get("resource"), "resource"):
        if not isinstance(entries, dict):
            raise ParseError(f"Terraform JSON: resource type {rtype!r} must be an object")
        for rname, body in entries.items():
            if not isinstance(body, dict):
                raise ParseError(f"Terraform JSON: resource {rtype}.{rname} must be an object")
            attrs = [HAttr(k, json_to_node(v), 0) for k, v in body.items()]
            blocks.append(HBlock("resource", [rtype, rname], HBody(attrs=attrs, blocks=[]), 0))
    return HclFile(body=HBody(attrs=[], blocks=blocks))


def _process_json(res, data, today, group: list, names: set, param_jsons: list) -> None:
    for s in group:
        if s.kind != "json" or s.tree is None:
            continue
        if _is_param_file(s):
            for name, node in _json_param_values(s).items():
                _emit_all_config(res, data, today, node, {}, s.rel, arm=True, strict=False)
            continue
        if _is_arm_doc(s.tree):
            _process_arm_template(res, data, today, s, _param_json_for(s, param_jsons), names)
            continue
        # Plain JSON (package.json, settings.json, a Terraform JSON file without .tf, ...) gives
        # no deployment records. The code scanner reports model IDs in those files.


def _iac_kind(name: str) -> str | None:
    lower = name.lower()
    if lower.endswith(".bicepparam"):
        return "bicepparam"
    if lower.endswith(".bicep"):
        return "bicep"
    if lower.endswith(".tf.json") or lower.endswith(".tfvars.json"):
        return "tfjson"
    if lower.endswith(".tf") or lower.endswith(".tfvars"):
        return "tf"
    if lower.endswith(".yaml") or lower.endswith(".yml"):
        return "yaml"
    if lower.endswith(".json") or lower.endswith(".jsonc"):
        return "json"
    return None


def _iter_iac_files(root: Path, out_dir: Path | None, res: AzureResult):
    patterns = scan.load_gitignore(root)
    keep = scan.load_gitignore_keep(root)

    def ignored(rel: str, name: str, is_dir: bool) -> bool:
        return scan._ignored(rel, name, is_dir, patterns) and not scan._ignored(rel, name, is_dir, keep)

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        here = Path(dirpath)
        rel_dir = here.relative_to(root).as_posix()
        kept = []
        for d in sorted(dirnames):
            rel = d if rel_dir == "." else f"{rel_dir}/{d}"
            full = here / d
            if out_dir is not None and full.resolve() == out_dir:
                continue
            if d in scan.SKIP_DIRS or ignored(rel, d, True) or full.is_symlink():
                continue
            kept.append(d)
        dirnames[:] = kept
        for f in sorted(filenames):
            rel = f if rel_dir == "." else f"{rel_dir}/{f}"
            if scan.is_env_name(f):
                # Never opened; only the name is listed.
                res.skipped.append({"file": rel, "reason": "env file (never read)"})
                continue
            if _iac_kind(f) is None:
                continue
            if ignored(rel, f, False):
                res.skipped.append({"file": rel, "reason": "gitignore"})
                continue
            path = here / f
            if path.is_symlink():
                res.skipped.append({"file": rel, "reason": "symlink"})
                continue
            try:
                size = path.stat().st_size
            except OSError as e:
                res.errors.append({"file": rel, "error": f"cannot stat: {e.strerror or e}"})
                continue
            if size > scan.MAX_BYTES:
                res.skipped.append({"file": rel, "reason": "larger than 2 MB"})
                continue
            yield path, rel


def _parse_src(src: _Src):
    if src.kind in ("bicep", "bicepparam"):
        return parse_bicep(src.text)
    if src.kind == "tf":
        return parse_hcl(src.text)
    if src.kind == "yaml":
        return parse_yaml(src.text)
    if src.kind == "tfjson":
        try:
            doc = json.loads(src.text)
        except ValueError as e:
            raise ParseError(f"Terraform JSON is not valid JSON: {e}")
        return _tfjson_to_hcl(doc, src.path.name.lower().endswith(".tfvars.json"))
    # Plain JSON: a file that does not parse is an error only when it looks like ARM.
    try:
        return json.loads(src.text)
    except ValueError as e:
        if ARM_TEXT_RE.search(src.text):
            raise ParseError(f"looks like an ARM template but is not valid JSON: {e}")
        return None


def _read_iac(path: Path, rel: str, res: AzureResult) -> str | None:
    try:
        text = scan._read_text(path)
    except OSError as e:
        res.errors.append({"file": rel, "error": f"cannot read: {e.strerror or e}"})
        return None
    if text is None:
        res.skipped.append({"file": rel, "reason": "binary"})
        return None
    res.files_scanned += 1
    return text.lstrip("﻿")


def _process_yaml(res, data, today, group: list, names: set) -> None:
    """YAML: a config is reported only when its literal model name is in the Azure data, so
    workflow, compose and Kubernetes files do not add noise."""
    for s in group:
        if s.kind == "yaml" and s.tree is not None:
            _emit_all_config(res, data, today, s.tree, {}, s.rel, arm=False, strict=True, names=names)


def _process_group(res, data, today, group: list, names: set) -> None:
    param_jsons = [s for s in group if s.kind == "json" and s.tree is not None and _is_param_file(s)]
    _process_bicep(res, data, today, group, names, param_jsons)
    _process_terraform(res, data, today, group, names)
    _process_json(res, data, today, group, names, param_jsons)
    _process_yaml(res, data, today, group, names)


def scan_iac(root: Path, data: AzureData, today: dt.date, out_dir: Path | None = None) -> AzureResult:
    root = root.resolve()
    res = AzureResult(root=str(root), today=today, mode="iac", data=_data_info(data))
    names = {key[0] for key in data.index}
    srcs: list[_Src] = []
    for path, rel in _iter_iac_files(root, out_dir, res):
        text = _read_iac(path, rel, res)
        if text is None:
            continue
        src = _Src(path=path, rel=rel, kind=_iac_kind(path.name) or "json", text=text)
        try:
            src.tree = _parse_src(src)
            if src.kind == "json" and src.tree is not None:
                try:
                    src.node = json_node_with_lines(src.text)
                except (ValueError, IndexError):
                    src.node = None  # lines unknown; json_to_node is used instead
        except Exception as e:  # one bad file must not stop the scan
            msg = str(e) if isinstance(e, ParseError) else f"could not parse: {type(e).__name__}: {e}"
            res.errors.append({"file": rel, "error": msg})
            continue
        if src.tree is not None:
            srcs.append(src)
    groups: dict = {}
    for s in srcs:
        groups.setdefault(s.path.parent, []).append(s)
    for group in groups.values():
        try:
            _process_group(res, data, today, group, names)
        except Exception as e:  # a bad directory is reported, the rest of the scan goes on
            res.errors.append({"file": group[0].rel, "error": f"could not evaluate: {type(e).__name__}: {e}"})
    res.deployments.sort(key=lambda r: (r.retirement_date or "9999-99-99", r.file or "", r.line or 0))
    return res


# ---------------------------------------------------------------- inventory (az cognitiveservices account deployment list)

def _decode_bytes(raw: bytes) -> str:
    """Decode like scan._read_text: UTF-16 with a byte-order mark (PowerShell redirection),
    otherwise UTF-8 with an optional BOM."""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff") and raw[2:4] != b"\x00\x00":
        return raw.decode("utf-16", errors="replace").lstrip("﻿")
    return raw.decode("utf-8", errors="replace").lstrip("﻿")


def _inventory_docs(text: str, label: str) -> list:
    """All JSON values in the text, in order. Several arrays concatenated (one `az` output
    per account, appended to a file) are read as separate documents."""
    decoder = json.JSONDecoder()
    docs = []
    idx = 0
    n = len(text)
    while True:
        while idx < n and text[idx] in " \t\r\n":
            idx += 1
        if idx >= n:
            break
        try:
            value, idx = decoder.raw_decode(text, idx)
        except RecursionError:
            raise ToolError(f"{label} nests too deeply to read")
        except ValueError as e:
            raise ToolError(f"{label} is not JSON: {e}")
        docs.append(value)
    if not docs:
        raise ToolError(f"{label} is empty; expected the JSON printed by "
                        f"`az cognitiveservices account deployment list -o json`")
    return docs


def _inventory_elements(doc, label: str) -> list:
    if isinstance(doc, list):
        return doc
    if isinstance(doc, dict):
        value = doc.get("value")
        if isinstance(value, list):
            return value
        return [doc]
    raise ToolError(f"{label}: JSON must be an array or an object, got {type(doc).__name__}")


def _read_inventory_input(path: str, stdin_state: dict) -> str:
    if path == "-":
        raw = stdin_state.get("raw")
        if raw is None:
            raise ToolError("stdin was not provided")
        return _decode_bytes(raw)
    p = Path(path).expanduser()
    try:
        raw = p.read_bytes()
    except FileNotFoundError:
        raise ToolError(f"file not found: {path}")
    except OSError as e:
        raise ToolError(f"cannot read {path}: {e.strerror or e}")
    return _decode_bytes(raw)


def parse_inventory(paths: list[str], data: AzureData, today: dt.date, stdin=None,
                    account: str | None = None) -> AzureResult:
    """Deployments from `az cognitiveservices account deployment list -o json` output."""
    res = AzureResult(root=None, today=today, mode="inventory", inputs=list(paths),
                      data=_data_info(data))
    if isinstance(stdin, str):
        stdin = stdin.encode("utf-8")
    stdin_state = {"raw": stdin} if stdin is not None else {}
    if "-" in paths and stdin is None:
        stdin_state["raw"] = sys.stdin.buffer.read()
    consumed_stdin = False
    for path in paths:
        if path == "-":
            if consumed_stdin:
                raise ToolError("stdin ('-') can be given only once")
            consumed_stdin = True
        text = _read_inventory_input(path, stdin_state)
        res.files_scanned += 1
        for index, element in enumerate(_element_stream(_inventory_docs(text, path), path)):
            _inventory_record(res, data, today, element, path, index, account)
    res.deployments.sort(key=lambda r: (r.retirement_date or "9999-99-99", r.file or "", r.line or 0))
    return res


def _element_stream(docs: list, label: str):
    """Deployment objects in order. A `{"value": [...]}` wrapper is unwrapped at any level,
    including inside an array of pages (iterative, so deep input cannot exhaust the stack)."""
    for doc in docs:
        pending = list(reversed(_inventory_elements(doc, label)))
        while pending:
            element = pending.pop()
            if isinstance(element, dict) and "properties" not in element \
                    and isinstance(element.get("value"), list):
                pending.extend(reversed(element["value"]))
            else:
                yield element


ID_PARTS_RE = re.compile(
    r"/resourceGroups/(?P<rg>[^/]+)/providers/Microsoft\.CognitiveServices/accounts/"
    r"(?P<acct>[^/]+)/deployments/(?P<name>[^/?#\s]+)",
    re.IGNORECASE,
)


def _inventory_record(res: AzureResult, data: AzureData, today: dt.date, element, path: str,
                      index: int, account: str | None) -> None:
    if not isinstance(element, dict):
        res.skipped.append({"file": path, "reason": "not an object", "index": index})
        return
    model = element.get("properties", {}).get("model") if isinstance(element.get("properties"), dict) else None
    if not isinstance(model, dict) or not isinstance(model.get("name"), str):
        res.skipped.append({"file": path, "reason": "no properties.model.name", "index": index})
        return
    rg = acct = id_name = None
    id_value = element.get("id")
    if isinstance(id_value, str):
        m = ID_PARTS_RE.search(id_value)
        if m:
            rg, acct, id_name = m.group("rg"), m.group("acct"), m.group("name")
    if acct is None and account:
        acct = account
    fields = resource_fields(json_to_node(element))
    dep = make_deployment(fields, {}, data, today, source="inventory", kind="inventory",
                          file=path, line=None, arm=False, resource_group=rg, account=acct)
    if dep.deployment_name is None and id_name:
        dep.deployment_name = id_name
    res.deployments.append(dep)


# ---------------------------------------------------------------- summary and reports

RETIRING_MATCHES = ("retiring", "fine-tuned")


def summarise_azure(result: AzureResult) -> dict:
    deps = result.deployments
    dated = [d for d in deps if d.match in RETIRING_MATCHES and d.retirement_date]
    earliest = min((d.retirement_date for d in dated), default=None)
    loops = sum(1 for d in deps if d.match == "loop")
    configs = sum(1 for d in deps if d.kind == "config")
    return {
        "deployments": len(deps),
        "retiring": len(dated),
        "already_retired": sum(1 for d in dated if d.days_left is not None and d.days_left < 0),
        "needs_manual_migration": sum(1 for d in deps if d.needs_manual_migration),
        "version_not_pinned": sum(1 for d in deps if d.match == "version-not-pinned"),
        "unresolved": sum(1 for d in deps if d.match == "unresolved"),
        "not_listed": sum(1 for d in deps if d.match == "not-listed"),
        "loops": loops,
        # a loop deploys items it does not name itself; with no config records found, the
        # reader has to check the loop's inputs by hand
        "loop_without_configs": loops > 0 and configs == 0,
        "type_unknown_retiring": sum(1 for d in deps if d.type_unknown),
        "earliest_retirement": earliest,
    }


SUBSCRIPTION_PATH_RE = re.compile(r"/subscriptions/[^/\"'\s]*")
GUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")


PATH_KEYS = frozenset({"file", "scanned_root", "inputs", "root", "source_url", "lifecycle_url"})


def _redact_path(text: str) -> str:
    """Subscription ids and GUIDs out of a path. Paths get no secret masking: its long-token
    rule would hide the file name a reader needs (examples/.../main.tf becomes exam****.tf)."""
    text = SUBSCRIPTION_PATH_RE.sub("/subscriptions/<redacted>", text)
    return GUID_RE.sub("<guid>", text)


# Letters-only identifiers (template parameter names such as contentUnderstandingDeploymentName)
# are kept out of the long-token mask: real keys and tokens contain digits.
_IDENT_RE = re.compile(r"(?<![A-Za-z0-9+/_\-])[A-Za-z_]{32,}(?![A-Za-z0-9+/_\-])")


def _redact(text: str) -> str:
    """Free text: subscription ids and GUIDs removed, then the shared secret masks."""
    text = _redact_path(text)
    kept: dict = {}

    def hold(m: re.Match) -> str:
        token = f"IDENTHOLE{len(kept)}X"
        kept[token] = m.group(0)
        return token

    text = scan.mask_secrets(_IDENT_RE.sub(hold, text))
    for token, ident in kept.items():
        text = text.replace(token, ident)
    return text


def _redact_report(text: str, paths: list) -> str:
    """A whole report text: free text is masked, but the paths in it are kept readable. Each
    path is set aside as a placeholder while the rest is masked, then restored redacted."""
    holes: dict = {}
    for i, path in enumerate(sorted({p for p in paths if p}, key=len, reverse=True)):
        if path in text:
            token = f"PATHHOLE{i}X"
            text = text.replace(path, token)
            holes[token] = path
    text = _redact(text)
    for token, path in holes.items():
        text = text.replace(token, _redact_path(path))
    return text


def _redact_tree(value, key: str | None = None, paths_only: bool = False):
    """Every string in a report payload. Path fields and the data-file block get the GUID
    rule only (they are not user text); other strings get the full redaction."""
    if isinstance(value, str):
        return _redact_path(value) if (paths_only or key in PATH_KEYS) else _redact(value)
    if isinstance(value, dict):
        return {k: _redact_tree(v, k, paths_only or k == "data") for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_tree(v, key, paths_only) for v in value]
    return value


def _data_strings(value) -> list:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _data_strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _data_strings(v)]
    return []


def _report_paths(result: AzureResult) -> list:
    """Strings kept readable in the Markdown: paths and the data file's own metadata."""
    paths = [result.root] + [str(i) for i in result.inputs]
    paths += [d.file for d in result.deployments if d.file]
    paths += [str(x.get("file", "")) for x in result.skipped + result.errors]
    return paths + _data_strings(result.data)


def render_azure_json(result: AzureResult) -> str:
    payload = {
        "tool_version": scan.TOOL_VERSION,
        "kind": "azure",
        "mode": result.mode,
        "today": result.today.isoformat(),
        "inputs": result.inputs,
        "scanned_root": result.root,
        "data": result.data,
        "summary": summarise_azure(result),
        "deployments": [asdict(d) for d in result.deployments],
        "files_scanned": result.files_scanned,
        "skipped": result.skipped,
        "errors": result.errors,
    }
    return json.dumps(_redact_tree(payload), indent=2, ensure_ascii=False) + "\n"


def _where(d: Deployment) -> str:
    if d.source == "inventory":
        return f"{d.account or '(no account)'}/{d.deployment_name or '?'}"
    if d.line:
        return f"{d.file}:{d.line}"
    return d.file or "?"


def _deployment_row(d: Deployment) -> str:
    model = d.model_name or d.model_name_expr or "—"
    version = d.model_version or d.model_version_expr or "—"
    sku = d.sku_name or "—"
    if d.sku_capacity is not None:
        sku += f" ({d.sku_capacity})"
    if d.days_left is None:
        retires, days = "—", "—"
    else:
        retires, days = d.retirement_date, str(d.days_left)
    outlook = d.upgrade_outlook or "—"
    notes = "; ".join(d.notes_resolution) or "—"
    cells = [_where(d), d.deployment_name or "—", model, version, sku, d.deployment_type,
             retires, days, d.replacement or "—", outlook, notes]
    return "| " + " | ".join(scan._cell(c) for c in cells) + " |"


DEPLOYMENT_HEADER = ["Where", "Deployment", "Model", "Version", "SKU", "Type", "Retires",
                     "Days left", "Replacement", "Outlook", "Notes"]


def _table(header: list[str], rows: list[str]) -> list[str]:
    out = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    return out + rows


def render_azure_markdown(result: AzureResult) -> str:
    s = summarise_azure(result)
    data = result.data
    lines = ["# Azure model deployment retirement report", ""]
    lines.append(f"- Input: {', '.join(scan._cell(str(i)) for i in result.inputs) or '—'} (mode: {result.mode})")
    if result.root:
        lines.append(f"- Scanned root: {scan._cell(result.root)}")
    lines.append(f"- Today (days left are counted from this date): {result.today.isoformat()}")
    lines.append(f"- Data source: {data.get('source_url') or '—'}")
    lines.append(f"- Data fetched: {data.get('fetched') or '—'}; page updated: {data.get('page_updated_at') or '—'}")
    lines.append("")
    lines.append("## Summary")
    lines.append("")
    lines.append(f"- Records: {s['deployments']} ({s['retiring']} with a retirement date, "
                 f"{s['already_retired']} already retired)")
    lines.append(f"- Needs manual migration: {s['needs_manual_migration']}")
    lines.append(f"- Earliest retirement: {s['earliest_retirement'] or 'none'}")
    lines.append(f"- Version not pinned: {s['version_not_pinned']}; unresolved: {s['unresolved']}; "
                 f"not listed in the data: {s['not_listed']}; deployment loops: {s['loops']}")
    lines.append("")
    manual = [d for d in result.deployments if d.needs_manual_migration]
    lines.append("## Needs manual migration")
    lines.append("")
    if manual:
        lines += _table(DEPLOYMENT_HEADER, [_deployment_row(d) for d in manual])
    else:
        lines.append("None.")
    lines.append("")
    unknown_type = [d for d in result.deployments if d.type_unknown]
    lines.append("## Deployment type unknown (check whether Provisioned)")
    lines.append("")
    if unknown_type:
        lines += _table(DEPLOYMENT_HEADER, [_deployment_row(d) for d in unknown_type])
    else:
        lines.append("None.")
    lines.append("")
    lines.append("## All deployments, soonest first")
    lines.append("")
    if result.deployments:
        lines += _table(DEPLOYMENT_HEADER, [_deployment_row(d) for d in result.deployments])
    else:
        lines.append("No model deployments found.")
    lines.append("")
    pinned = [d for d in result.deployments if d.match == "version-not-pinned"]
    lines.append("## Version not pinned")
    lines.append("")
    if pinned:
        rows = []
        for d in pinned:
            cands = "; ".join(f"{c['version'] or '—'} (retires {c['retirement_date'] or '—'})"
                              for c in d.candidates) or "—"
            rows.append(f"| {scan._cell(_where(d))} | {scan._cell(d.deployment_name or '—')} | "
                        f"{scan._cell(d.model_name or '—')} | {scan._cell(cands)} |")
        lines += _table(["Where", "Deployment", "Model", "Versions in the data"], rows)
    else:
        lines.append("None.")
    lines.append("")
    loops = [d for d in result.deployments if d.match == "loop"]
    lines.append("## Deployment loops")
    lines.append("")
    if loops:
        lines.append("Deployment loops: the items they deploy are listed as config records when found.")
        if s["loop_without_configs"]:
            lines.append("")
            lines.append("No config records were found in this scan for these loops: check these "
                         "loops' inputs by hand.")
        lines.append("")
        rows = [f"| {scan._cell(_where(d))} | {scan._cell(d.model_name_expr or '—')} | "
                f"{scan._cell(d.model_version_expr or '—')} |" for d in loops]
        lines += _table(["Where", "Model", "Version"], rows)
    else:
        lines.append("None.")
    lines.append("")
    unresolved = [d for d in result.deployments if d.match == "unresolved"]
    lines.append("## Unresolved (not evaluated)")
    lines.append("")
    if unresolved:
        rows = [f"| {scan._cell(_where(d))} | {scan._cell(d.deployment_name or '—')} | "
                f"{scan._cell(d.model_name or d.model_name_expr or '—')} | "
                f"{scan._cell(d.model_version or d.model_version_expr or '—')} |" for d in unresolved]
        lines += _table(["Where", "Deployment", "Model", "Version"], rows)
    else:
        lines.append("None.")
    lines.append("")
    not_listed = [d for d in result.deployments if d.match == "not-listed"]
    lines.append("## Not listed in the data (no retirement listed)")
    lines.append("")
    if not_listed:
        rows = [f"| {scan._cell(_where(d))} | {scan._cell(d.model_name or '—')} | "
                f"{scan._cell(d.model_version or '—')} |" for d in not_listed]
        lines += _table(["Where", "Model", "Version"], rows)
    else:
        lines.append("None.")
    lines.append("")
    lines.append("## Skipped")
    lines.append("")
    if result.skipped:
        lines += [f"- {scan._cell(str(x.get('file', '?')))}: {scan._cell(str(x.get('reason', '')))}"
                  for x in result.skipped]
    else:
        lines.append("None.")
    lines.append("")
    lines.append("## Errors")
    lines.append("")
    if result.errors:
        lines += [f"- {scan._cell(str(x.get('file', '?')))}: {scan._cell(str(x.get('error', '')))}"
                  for x in result.errors]
    else:
        lines.append("None.")
    lines.append("")
    lines.append("## Notes")
    lines.append("")
    lines.append(f"- Retirement dates are Microsoft's, from {data.get('lifecycle_url') or 'the lifecycle page'}"
                 f" as fetched on {data.get('fetched') or 'an unknown date'}. Microsoft says these dates "
                 "cannot be extended; check the page again before you rely on them.")
    lines.append("- Azure dates are Microsoft's and can differ from the OpenAI or Anthropic direct dates.")
    lines.append("- Infrastructure-as-code values that are expressions are not evaluated; they are listed "
                 "as unresolved with their source text.")
    lines.append("- An `az` inventory is a point-in-time export; redeploys or changes after it are not seen.")
    lines.append("- Values filled from a default (for example an empty azd parameter or an `empty(x) ? a : b` "
                 "choice) are listed in each record's `notes_resolution` in the JSON report.")
    lines.append("- JSON line numbers are best effort: a line is where the value starts; it is not a full "
                 "source map. YAML files are read as block YAML; anchors, aliases, tags, block scalars and "
                 "multi-line flow collections are kept as opaque text.")
    lines.append("")
    return _redact_report("\n".join(lines), _report_paths(result))


def _write_reports(result: AzureResult, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "azure-report.json").write_text(render_azure_json(result), encoding="utf-8")
    (out_dir / "azure-report.md").write_text(render_azure_markdown(result), encoding="utf-8")


def _gate_count(result: AzureResult, fail_within: int | None) -> int:
    gate = [d for d in result.deployments if d.match in RETIRING_MATCHES
            and d.days_left is not None and (fail_within is None or d.days_left <= fail_within)]
    return len(gate)


# ---------------------------------------------------------------- CLI

def _common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--data", default=str(DEFAULT_DATA),
                        help="Azure retirement data file (default: data/azure_retirements.json)")
    parser.add_argument("--today", default=None, help="reference date YYYY-MM-DD (default: system date)")
    parser.add_argument("--out-dir", default=DEFAULT_OUT_DIR,
                        help="directory for azure-report.md and azure-report.json (default: ./azure-report)")
    parser.add_argument("--fail-within", type=int, default=None, metavar="DAYS",
                        help="exit 1 only for deployments due within DAYS of --today, or already retired "
                             "(for CI gates). Default: exit 1 for any retiring deployment.")


def _run(parser_args, build) -> int:
    try:
        if parser_args.fail_within is not None and parser_args.fail_within < 0:
            raise ToolError("--fail-within must be 0 or more")
        data = load_azure_data(Path(parser_args.data).expanduser())
        today = scan.parse_today(parser_args.today)
        out_dir = Path(parser_args.out_dir).expanduser().resolve()
        result = build(data, today, out_dir)
        _write_reports(result, out_dir)
    except (ToolError, OSError) as e:
        print(f"error: {_redact_path(str(e))}", file=sys.stderr)  # paths stay readable
        return 2
    except Exception as e:  # any other failure: one line, no traceback
        print(f"error: the scan stopped ({type(e).__name__}); no complete report was written",
              file=sys.stderr)
        return 2
    gate = _gate_count(result, parser_args.fail_within)
    retiring = sum(1 for d in result.deployments if d.match in RETIRING_MATCHES and d.retirement_date)
    manual = sum(1 for d in result.deployments if d.needs_manual_migration)
    unread = len(result.errors)
    print(f"{len(result.deployments)} deployment record(s) in {result.files_scanned} input(s); "
          f"{retiring} retiring, {manual} need manual migration; {unread} error(s). "
          f"Reports: {_redact_path(str(out_dir))}")
    print(f"{unread} file(s) could not be read.")
    if parser_args.fail_within is not None:
        print(f"CI gate: {gate} deployment(s) due within {parser_args.fail_within} day(s) or already retired.")
    # A gated finding exits 1. Otherwise a file that was not read exits 2, so a CI gate does
    # not pass on input that was never evaluated.
    if gate:
        return 1
    if unread:
        return 2
    return 0


def main_iac(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Find model deployments with retirement dates in Bicep, ARM, Terraform and "
                    "parameter files (offline, standard library only).")
    parser.add_argument("path", help="directory to scan")
    _common_args(parser)
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code not in (0, None) else 0

    def build(data, today, out_dir):
        root = Path(args.path).expanduser()
        if not root.is_dir():
            raise ToolError(f"not a directory: {args.path}")
        result = scan_iac(root, data, today, out_dir=out_dir)
        result.inputs = [args.path]
        return result

    return _run(args, build)


def main_inventory(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read `az cognitiveservices account deployment list -o json` output and report "
                    "retirement dates (offline, standard library only).")
    parser.add_argument("files", nargs="+", metavar="FILE",
                        help="JSON file(s) from the az command; '-' reads stdin")
    parser.add_argument("--account", default=None,
                        help="account name to use when a deployment has no id")
    _common_args(parser)
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code not in (0, None) else 0

    def build(data, today, out_dir):
        return parse_inventory(args.files, data, today, account=args.account)

    return _run(args, build)
