#!/usr/bin/env python3
"""Find model IDs scheduled for retirement in a source tree.

Standard library only. Reads a local data file, walks a directory and writes
a Markdown and a JSON report. It never opens a network connection and never
reads .env files (only .env.example-style names).

Exit codes: 0 = no findings (or none within --fail-within), 1 = at least one
finding (within --fail-within days when given), 2 = error.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fnmatch
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

TOOL_VERSION = "1.4.0"
HERE = Path(__file__).resolve().parent
# Providers in the data file. A model record without a "provider" field is OpenAI (schema v1).
PROVIDERS = ("openai", "anthropic", "google")
PROVIDER_CHOICES = PROVIDERS + ("all",)
LEGACY_PROVIDER = "openai"
DEFAULT_DATA = HERE / "data" / "retirements.json"
DEFAULT_OUT_DIR = "model-retirement-report"
MAX_BYTES = 2 * 1024 * 1024
SNIPPET_MAX = 160

SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "venv", ".venv", "env", "dist",
    "build", "__pycache__", ".tox", ".mypy_cache", ".pytest_cache", ".ruff_cache",
    ".idea", ".vscode", "target", "vendor", ".next", ".gradle", "site-packages",
}

SCAN_EXTS = {
    ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".go", ".rb", ".java",
    ".kt", ".rs", ".cs", ".php", ".swift", ".sh", ".bash", ".zsh", ".ps1",
    ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".json", ".md", ".mdx", ".txt",
    ".ipynb", ".r", ".ex", ".exs", ".scala", ".clj", ".tf", ".dockerfile",
    ".html", ".sql", ".vue", ".svelte", ".xml", ".properties", ".gradle",
}
EXAMPLE_SUFFIXES = {".example", ".sample", ".template"}
SCAN_NAMES = {"dockerfile", "makefile"}
# Matched against the lower-cased file name: Dockerfile, Dockerfile.*, docker-compose*.yml/.yaml.
DOCKER_NAME_RE = re.compile(r"^(?:dockerfile(?:\..+)?|docker-compose.*\.ya?ml)$")

# A model id is delimited by anything that is not an id character. A dot
# counts as part of an id only when a letter or digit follows it (so
# "gpt-4o." at the end of a sentence still matches).
ID_CHAR = r"A-Za-z0-9_\-"

# Short ids (under SHORT_ID_LEN characters, or in LEGACY_SHORT_IDS) are easy to
# confuse with variable names, so they only count inside a quoted string
# literal, as the value of a model-like key, or after a model-like command-line flag.
SHORT_ID_LEN = 5
LEGACY_SHORT_IDS = frozenset({"ada", "babbage", "curie", "davinci", "o1", "o3"})
# No leading character class here: the key only has to end in one of these words, and
# a greedy prefix made matching quadratic on long unbroken lines (minified or hex data).
MODEL_KEY = r"(?:model|engine|deployment)(?:_?name)?[\"']?\s*[:=]\s*[\"']?"

# A command-line flag whose value follows after a space: --model o3, --chat-model o1,
# --deployment-name curie. (--model=o3 is already covered by MODEL_KEY.)
MODEL_FLAG = (r"(?<![" + ID_CHAR + r"])-{1,2}(?:[A-Za-z0-9]+[-_]){0,4}"
              r"(?:model|engine|deployment)(?:[-_]?name)?\s+[\"']?")

# Partner-platform spellings of Anthropic IDs, matched only with --partner-ids.
# Amazon Bedrock: anthropic.<id>-v1:0, with an optional region prefix (us., eu., ...).
# The lookbehind keeps it whole inside an ARN ("/us.anthropic.<id>-v1:0").
# Vertex AI: <id>@<YYYYMMDD>. The regexes only find the spelling; scan_tree decides
# whether the captured text names a listed Anthropic ID.
PARTNER_NOTE = "partner platform spelling: the partner sets its own retirement date"
BEDROCK_RE = re.compile(
    r"(?<![" + ID_CHAR + r"])(?:(?:us|eu|apac|global|jp|au|ca|us-gov)\.)?"
    r"anthropic\.(?P<bd>[A-Za-z0-9][A-Za-z0-9.\-]{0,99}?)-v\d+:\d+(?![" + ID_CHAR + r"])"
)
VERTEX_RE = re.compile(
    r"(?<![" + ID_CHAR + r"@.])(?P<vx>[A-Za-z0-9][A-Za-z0-9.\-]{0,99}@\d{8})(?![" + ID_CHAR + r"])"
)

SECRET_VALUE_RE = re.compile(r"\b(sk-[A-Za-z0-9_\-]{8,})")
# Key-named values: the key ends in one of these words, optionally followed by more
# name parts (SECRET_ACCESS_KEY, api_key_prod, token_id). Spaces around '=' or ':' are
# allowed. The whole value is masked, including quoted values that contain spaces or
# escaped quotes. A value whose quote never closes is masked to the end of the line.
# There is no leading name pattern: the text before the key word is left as it is.
SECRET_KEY_WORDS = (
    r"api[_-]?key|apikey|secret|token|passwd|password|passphrase|pwd|(?<![A-Za-z])pass"
    r"|auth|credentials?|private[_-]?key|access[_-]?key"
)
SECRET_ASSIGN_RE = re.compile(
    r"(?i)("
    r"(?:" + SECRET_KEY_WORDS + r")"
    r"(?:key|secret|token)?(?:[_-][A-Za-z0-9]+){0,8}"
    r"['\"]?\s*[:=]\s*)"
    r"(?:\"((?:[^\"\\\n]|\\.)*)\"|'((?:[^'\\\n]|\\.)*)'|([\"'][^\n]*)|([^\s'\",;]+))"
)
# Authorization headers: the scheme word is kept, the credential is masked whole.
AUTH_HEADER_RE = re.compile(
    r"(?i)(\bauthorization[\"']?\s*[:=]\s*[\"']?(?:(?:basic|bearer|digest|token|negotiate|apikey)\s+)?)"
    r"[^\s\"',;]+"
)
LONG_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9+/_\-])[A-Za-z0-9+/_\-]{32,}={0,2}(?![A-Za-z0-9+/_\-])")
URL_CRED_RE = re.compile(r"(://)[^\s/@]+@")
BEARER_RE = re.compile(r"(?i)(\bbearer\s+)[A-Za-z0-9._~+/=\-]{9,}")
AWS_KEY_RE = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")
JWT_RE = re.compile(
    r"(?<![A-Za-z0-9_\-])[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}(?![A-Za-z0-9_\-])"
)
FULL_MASK = "****"


class ToolError(Exception):
    """Bad input: missing path, malformed data file, bad date or argument."""


@dataclass
class Model:
    id: str
    shutdown_date: dt.date
    replacement: str
    source_url: str
    fetched: str
    notice_date: str | None = None
    provider: str = "openai"
    section: str = ""


@dataclass
class Finding:
    file: str
    line: int
    snippet: str
    model_id: str
    shutdown_date: str
    days_left: int
    status: str
    replacement: str
    source_url: str
    provider: str = LEGACY_PROVIDER
    # "" for a listed spelling; PARTNER_NOTE for a partner-platform spelling (--partner-ids).
    note: str = ""


@dataclass
class ScanResult:
    root: str
    today: dt.date
    findings: list[Finding] = field(default_factory=list)
    # One entry per provider scanned: provider, source_url, fetched, count of IDs.
    providers: list[dict] = field(default_factory=list)
    ignore_case: bool = False
    partner_ids: bool = False
    provider_filter: str = "all"
    files_scanned: int = 0
    skipped: list[dict] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)
    # Files that were seen but not read, counted by reason and by extension.
    not_scanned_reasons: dict[str, int] = field(default_factory=dict)
    not_scanned_exts: dict[str, int] = field(default_factory=dict)
    # Directories that were pruned (by name), counted but not walked.
    not_scanned_dirs: dict[str, int] = field(default_factory=dict)
    data_sources: list[str] = field(default_factory=list)
    data_fetched: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- data

def load_models(path: Path) -> list[Model]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ToolError(f"data file not found: {path}")
    except (OSError, UnicodeDecodeError) as e:
        raise ToolError(f"cannot read data file {path}: {e}")
    except json.JSONDecodeError as e:
        raise ToolError(f"data file is not valid JSON: {path}: {e}")
    items = raw.get("models") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        raise ToolError("data file must contain a 'models' list")
    models: list[Model] = []
    seen: set[str] = set()
    for n, item in enumerate(items):
        if not isinstance(item, dict):
            raise ToolError(f"models[{n}] is not an object")
        mid = item.get("id")
        if not isinstance(mid, str) or not mid.strip():
            raise ToolError(f"models[{n}] has no id")
        if mid in seen:
            raise ToolError(f"duplicate model id in data file: {mid}")
        seen.add(mid)
        try:
            shutdown = dt.date.fromisoformat(str(item.get("shutdown_date")))
        except ValueError:
            raise ToolError(f"models[{n}] ({mid}) has a bad shutdown_date")
        provider = item.get("provider", LEGACY_PROVIDER)
        if not isinstance(provider, str) or not provider.strip():
            raise ToolError(f"models[{n}] ({mid}) has a bad provider")
        models.append(Model(
            id=mid,
            shutdown_date=shutdown,
            replacement=str(item.get("replacement", "")),
            source_url=str(item.get("source_url", "")),
            fetched=str(item.get("fetched", "")),
            notice_date=item.get("notice_date"),
            provider=provider.strip().lower(),
            section=str(item.get("section", "")),
        ))
    return models


def parse_today(value: str | None) -> dt.date:
    if value is None:
        return dt.date.today()
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        raise ToolError(f"--today must be YYYY-MM-DD, got {value!r}")


# ---------------------------------------------------------------- matching

def is_short_id(mid: str) -> bool:
    return len(mid) < SHORT_ID_LEN or mid in LEGACY_SHORT_IDS


def build_matcher(models: list[Model], ignore_case: bool = False,
                  partner_ids: bool = False) -> re.Pattern:
    """One compiled pattern with these named alternatives:

    - bd, vx: partner-platform spellings (Bedrock, Vertex AI). Only with partner_ids,
      and only when the data has Anthropic IDs. They come first, so a Vertex spelling
      such as claude-3-haiku@20240307 is not read as the plain alias.
    - long: a whole-token id (longest first, so the longest id wins).
    - q: a short id that is exactly a quoted string literal.
    - k: a short id that is the value of a model-like key (model, engine, deployment ...).
    - f: a short id that follows a model-like command-line flag (--model o3).

    With ignore_case, the ids match regardless of letter case (see scan_tree for
    how a match is mapped back to its data id).
    """
    ids = {m.id for m in models}
    longs = sorted((i for i in ids if not is_short_id(i)), key=lambda s: (-len(s), s))
    shorts = sorted((i for i in ids if is_short_id(i)), key=lambda s: (-len(s), s))
    parts = []
    if partner_ids and any(m.provider == "anthropic" for m in models):
        parts.append(BEDROCK_RE.pattern)
        parts.append(VERTEX_RE.pattern)
    if longs:
        alt = "|".join(re.escape(i) for i in longs)
        parts.append(r"(?<![" + ID_CHAR + r"])(?P<long>" + alt + r")(?![" + ID_CHAR + r"])(?!\.[A-Za-z0-9])")
    if shorts:
        alt = "|".join(re.escape(i) for i in shorts)
        parts.append(r"(?<=[\"'])(?P<q>" + alt + r")(?=[\"'])")
        parts.append(r"(?i:" + MODEL_KEY + r")(?P<k>" + alt + r")(?![" + ID_CHAR + r"])(?!\.[A-Za-z0-9])")
        parts.append(r"(?i:" + MODEL_FLAG + r")(?P<f>" + alt + r")(?![" + ID_CHAR + r"])(?!\.[A-Za-z0-9])")
    if not parts:
        return re.compile(r"(?!x)x")  # matches nothing
    flags = re.IGNORECASE if ignore_case else 0
    return re.compile("|".join("(?:" + p + ")" for p in parts), flags)


def find_matches(line: str, matcher: re.Pattern) -> list[tuple[int, int, str, str]]:
    """(start, end, text, kind) for each match. kind is the name of the alternative
    that matched: long, q, k, f, bd (Bedrock) or vx (Vertex)."""
    out = []
    for m in matcher.finditer(line):
        # groupdict() holds only the groups this pattern has: a data file with only
        # short ids has no "long" group, and one with only long ids has no "q" or "k".
        for name, value in m.groupdict().items():
            if value is not None:
                out.append((m.start(name), m.end(name), value, name))
                break
    return out


def find_ids(line: str, matcher: re.Pattern) -> list[tuple[int, int, str]]:
    return [(start, end, text) for start, end, text, _ in find_matches(line, matcher)]


def partner_model(kind: str, text: str, anthropic: dict[str, Model],
                  ignore_case: bool) -> Model | None:
    """The listed Anthropic model a partner spelling names, or None.

    Bedrock: the text is the ID between "anthropic." and "-v1:0".
    Vertex: <id>@<date> is the dated ID <id>-<date>, or the undated alias <id>.
    """
    key = text.lower() if ignore_case else text
    if kind == "bd":
        return anthropic.get(key)
    base, _, date = key.partition("@")
    return anthropic.get(f"{base}-{date}") or anthropic.get(base)


def _resolve_partner(line: str, matches: list[tuple[int, int, str, str]],
                     plain_matcher: re.Pattern, anthropic: dict[str, Model],
                     ignore_case: bool) -> list[tuple[int, int, str, str]]:
    """Replace each partner match that names no listed Anthropic ID with the matches a
    default run finds inside the same span (for example gpt-4o in "gpt-4o@20240307")."""
    plain = None
    out = []
    for start, end, text, kind in matches:
        if kind not in ("bd", "vx") or partner_model(kind, text, anthropic, ignore_case):
            out.append((start, end, text, kind))
            continue
        if plain is None:
            plain = find_matches(line, plain_matcher)
        out.extend(m for m in plain if start <= m[0] and m[1] <= end)
    return out


# ---------------------------------------------------------------- secrets

def _mask(value: str) -> str:
    """Partial mask, kept for sk- keys and long random strings (first 4 chars shown)."""
    if len(value) <= 8:
        return FULL_MASK
    return value[:4] + FULL_MASK


def _assign_repl(m: re.Match) -> str:
    head = m.group(1)
    if m.group(2) is not None:
        return head + '"' + FULL_MASK + '"'
    if m.group(3) is not None:
        return head + "'" + FULL_MASK + "'"
    if m.group(4) is not None:
        # The quote never closes on this line: hide everything after it.
        return head + m.group(4)[0] + FULL_MASK
    return head + FULL_MASK


def mask_secrets(text: str) -> str:
    # Whole-value masks first: URL credentials, Bearer tokens, AWS key IDs, JWT-like strings.
    text = URL_CRED_RE.sub(lambda m: m.group(1) + FULL_MASK + "@", text)
    text = BEARER_RE.sub(lambda m: m.group(1) + FULL_MASK, text)
    text = AUTH_HEADER_RE.sub(lambda m: m.group(1) + FULL_MASK, text)
    text = AWS_KEY_RE.sub(FULL_MASK, text)
    text = JWT_RE.sub(FULL_MASK, text)
    # Then the partial masks (legacy behaviour) and key-named values.
    text = SECRET_VALUE_RE.sub(lambda m: _mask(m.group(1)), text)
    text = SECRET_ASSIGN_RE.sub(_assign_repl, text)
    text = LONG_TOKEN_RE.sub(lambda m: _mask(m.group(0)), text)
    return text


def _window(masked: str, stripped: str, rel_start: int, ident: str) -> str:
    """Keep at most SNIPPET_MAX chars of an already-masked line, around the id."""
    if len(masked) <= SNIPPET_MAX:
        return masked
    if masked == stripped:
        idx = rel_start
    else:
        # Masking changes length; look for the id near where it was, then anywhere.
        shrink = max(0, len(stripped) - len(masked))
        idx = masked.find(ident, max(0, rel_start - shrink - 16))
        if idx < 0:
            idx = masked.find(ident)
        if idx < 0:
            idx = max(0, min(rel_start, len(masked)))
    left = max(0, idx - SNIPPET_MAX // 2)
    right = min(len(masked), left + SNIPPET_MAX)
    left = max(0, right - SNIPPET_MAX)
    piece = masked[left:right]
    return ("..." if left > 0 else "") + piece + ("..." if right < len(masked) else "")


def make_snippet(line: str, start: int, end: int, masked: str | None = None) -> str:
    """Mask secrets, then keep a window of at most SNIPPET_MAX chars around the match.

    Pass `masked` (mask_secrets of the stripped line) to reuse one masking pass for
    every finding on the same line."""
    stripped = line.strip()
    offset = line.find(stripped) if stripped else 0
    if masked is None:
        masked = mask_secrets(stripped)
    return _window(masked, stripped, start - offset, line[start:end])


# ---------------------------------------------------------------- skipping

def _gitignore_patterns(root: Path, negated: bool) -> list[tuple[str, bool]]:
    path = root / ".gitignore"
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    patterns = []
    for line in lines:
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("!") != negated:
            continue
        if negated:
            s = s[1:].strip()
        dir_only = s.endswith("/")
        s = s.strip("/")
        if s:
            patterns.append((s, dir_only))
    return patterns


def load_gitignore(root: Path) -> list[tuple[str, bool]]:
    """A simplified .gitignore reader: basename globs, dir-only with a trailing slash,
    and path globs when the pattern contains a slash. Negation lines are not in this
    list; see load_gitignore_keep."""
    return _gitignore_patterns(root, negated=False)


def load_gitignore_keep(root: Path) -> list[tuple[str, bool]]:
    """Patterns from negation lines (`!pattern`). A file or folder that matches one is
    kept in the scan even when an ignore pattern also matches it, whatever the order of
    the lines. This errs towards reading more, so an allow-list style .gitignore
    (`*` then `!src/`) does not hide the whole tree."""
    return _gitignore_patterns(root, negated=True)


def _ignored(rel: str, name: str, is_dir: bool, patterns: list[tuple[str, bool]]) -> bool:
    for pat, dir_only in patterns:
        if dir_only and not is_dir:
            continue
        if "/" in pat:
            if fnmatch.fnmatch(rel, pat):
                return True
        elif fnmatch.fnmatch(name, pat):
            return True
    return False


def is_env_name(name: str) -> bool:
    """Real env files (.env, .env.local, prod.env ...). Example-style names are not env files."""
    lower = name.lower()
    if not (lower.startswith(".env") or lower.endswith(".env")):
        return False
    return not any(lower.endswith(suf) for suf in EXAMPLE_SUFFIXES)


def is_scannable_name(name: str) -> bool:
    if is_env_name(name):
        return False
    lower = name.lower()
    if lower in SCAN_NAMES or DOCKER_NAME_RE.match(lower):
        return True
    suffix = Path(lower).suffix
    if suffix in EXAMPLE_SUFFIXES:
        # Any example-style file is scanned (env.example, settings.env.sample, ...).
        return True
    return suffix in SCAN_EXTS


def _bump(counter: dict[str, int], key: str) -> None:
    counter[key] = counter.get(key, 0) + 1


def _ext_label(name: str) -> str:
    lower = name.lower()
    suffix = Path(lower).suffix
    if suffix:
        return suffix
    return lower if lower.startswith(".") else "(no extension)"


def _not_scanned(result: ScanResult, name: str, reason: str) -> None:
    _bump(result.not_scanned_reasons, reason)
    _bump(result.not_scanned_exts, _ext_label(name))


def _walk(root: Path, out_dir: Path | None, result: ScanResult):
    patterns = load_gitignore(root)
    keep_patterns = load_gitignore_keep(root)

    def ignored(rel: str, name: str, is_dir: bool) -> bool:
        return (_ignored(rel, name, is_dir, patterns)
                and not _ignored(rel, name, is_dir, keep_patterns))

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        here = Path(dirpath)
        rel_dir = here.relative_to(root).as_posix()
        keep = []
        for d in sorted(dirnames):
            rel = d if rel_dir == "." else f"{rel_dir}/{d}"
            full = here / d
            if out_dir is not None and full.resolve() == out_dir:
                continue
            if d in SKIP_DIRS or ignored(rel, d, True) or full.is_symlink():
                _bump(result.not_scanned_dirs, d)
                continue
            keep.append(d)
        dirnames[:] = keep
        for f in sorted(filenames):
            rel = f if rel_dir == "." else f"{rel_dir}/{f}"
            if ignored(rel, f, False):
                result.skipped.append({"file": rel, "reason": "gitignore"})
                _not_scanned(result, f, "gitignored")
                continue
            if is_env_name(f):
                # Never opened. Only the extension is counted, never the name.
                _not_scanned(result, f, "env file (never read)")
                continue
            if not is_scannable_name(f):
                _not_scanned(result, f, "unsupported extension")
                continue
            path = here / f
            if path.is_symlink():
                result.skipped.append({"file": rel, "reason": "symlink"})
                _not_scanned(result, f, "symlink")
                continue
            try:
                size = path.stat().st_size
            except OSError as e:
                result.errors.append({"file": rel, "error": str(e)})
                _not_scanned(result, f, "unreadable (see errors)")
                continue
            if size > MAX_BYTES:
                result.skipped.append({"file": rel, "reason": "larger than 2 MB"})
                _not_scanned(result, f, "larger than 2 MB")
                continue
            yield path, rel


# ---------------------------------------------------------------- scanning

def _read_text(path: Path) -> str | None:
    data = path.read_bytes()
    if data[:2] in (b"\xff\xfe", b"\xfe\xff") and data[2:4] != b"\x00\x00":
        return data.decode("utf-16", errors="replace")  # UTF-16 with a byte-order mark
    if b"\x00" in data[:8192]:
        return None  # binary
    return data.decode("utf-8", errors="replace")


def _status(days_left: int) -> str:
    return "already retired" if days_left < 0 else "upcoming"


def provider_summary(models: list[Model]) -> list[dict]:
    """One row per provider: its source URLs, fetch dates and number of IDs."""
    rows: dict[str, dict] = {}
    for m in models:
        row = rows.setdefault(m.provider, {"provider": m.provider, "source_urls": set(),
                                           "fetched": set(), "ids": 0})
        if m.source_url:
            row["source_urls"].add(m.source_url)
        if m.fetched:
            row["fetched"].add(m.fetched)
        row["ids"] += 1
    out = []
    for name in sorted(rows):
        row = rows[name]
        out.append({"provider": name, "source_urls": sorted(row["source_urls"]),
                    "fetched": sorted(row["fetched"]), "ids": row["ids"]})
    return out


def scan_tree(root: Path, models: list[Model], today: dt.date,
              out_dir: Path | None = None, ignore_case: bool = False,
              partner_ids: bool = False) -> ScanResult:
    root = root.resolve()
    result = ScanResult(
        root=str(root), today=today,
        data_sources=sorted({m.source_url for m in models if m.source_url}),
        data_fetched=sorted({m.fetched for m in models if m.fetched}),
        providers=provider_summary(models),
        ignore_case=ignore_case,
        partner_ids=partner_ids,
    )
    matcher = build_matcher(models, ignore_case, partner_ids)
    # The matcher without the partner spellings. A partner spelling that names no listed
    # Anthropic ID is re-read with it, so --partner-ids never hides a finding of a default run.
    plain_matcher = build_matcher(models, ignore_case) if partner_ids else matcher
    if ignore_case:
        # Ids that differ only by letter case would make a match ambiguous.
        by_key: dict[str, Model] = {}
        for m in models:
            if m.id.lower() in by_key:
                raise ToolError(f"ids differ only by case, so --ignore-case cannot tell them apart: "
                                f"{by_key[m.id.lower()].id}, {m.id}")
            by_key[m.id.lower()] = m
    else:
        by_key = {m.id: m for m in models}
    anthropic = {(k.lower() if ignore_case else k): m
                 for k, m in by_key.items() if m.provider == "anthropic"}
    for path, rel in _walk(root, out_dir.resolve() if out_dir else None, result):
        try:
            text = _read_text(path)
        except OSError as e:
            result.errors.append({"file": rel, "error": str(e)})
            _not_scanned(result, path.name, "unreadable (see errors)")
            continue
        if text is None:
            result.skipped.append({"file": rel, "reason": "binary"})
            _not_scanned(result, path.name, "binary")
            continue
        result.files_scanned += 1
        for lineno, line in enumerate(text.splitlines(), 1):
            masked = None  # one masking pass per line, however many ids it holds
            matches = find_matches(line, matcher)
            if partner_ids and any(kind in ("bd", "vx") for _, _, _, kind in matches):
                matches = _resolve_partner(line, matches, plain_matcher, anthropic, ignore_case)
            for start, end, mid, kind in matches:
                if kind in ("bd", "vx"):
                    model = partner_model(kind, mid, anthropic, ignore_case)
                    note = PARTNER_NOTE
                else:
                    model = by_key.get(mid.lower() if ignore_case else mid)
                    note = ""
                if model is None:
                    # --ignore-case also folds a few non-ASCII look-alikes (long s, dotless i,
                    # dotted capital I) onto ASCII letters. Text spelled with one of them is
                    # not a model ID, so it is not reported.
                    continue
                if masked is None:
                    masked = mask_secrets(line.strip())
                days_left = (model.shutdown_date - today).days
                result.findings.append(Finding(
                    file=rel,
                    line=lineno,
                    snippet=make_snippet(line, start, end, masked),
                    model_id=model.id,
                    shutdown_date=model.shutdown_date.isoformat(),
                    days_left=days_left,
                    status=_status(days_left),
                    replacement=model.replacement,
                    source_url=model.source_url,
                    provider=model.provider,
                    note=note,
                ))
    result.findings.sort(key=lambda f: (f.shutdown_date, f.model_id, f.note, f.file, f.line))
    return result


def summarise(result: ScanResult) -> list[dict]:
    # A listed spelling and a partner spelling of the same ID get separate rows.
    groups: dict[tuple[str, str], dict] = {}
    for f in result.findings:
        g = groups.setdefault((f.model_id, f.note), {
            "model_id": f.model_id, "shutdown_date": f.shutdown_date,
            "days_left": f.days_left, "status": f.status,
            "replacement": f.replacement, "occurrences": 0, "files": set(),
            "provider": f.provider, "note": f.note,
        })
        g["occurrences"] += 1
        g["files"].add(f.file)
    rows = []
    for g in groups.values():
        g["files"] = len(g["files"])
        rows.append(g)
    rows.sort(key=lambda g: (g["shutdown_date"], g["model_id"], g["note"]))
    return rows


def not_scanned_total(result: ScanResult) -> int:
    return sum(result.not_scanned_reasons.values())


# ---------------------------------------------------------------- reports

def _sorted_counts(counter: dict[str, int]) -> dict[str, int]:
    return dict(sorted(counter.items(), key=lambda kv: (-kv[1], kv[0])))


def _json_row(row: dict) -> dict:
    """A finding or summary row for report.json. The "note" key appears only on partner
    spellings, so default reports keep exactly the keys they had before 1.3.0."""
    if row.get("note") == "":
        row = {k: v for k, v in row.items() if k != "note"}
    return row


def render_json(result: ScanResult, data_path: Path) -> str:
    payload = {
        "tool_version": TOOL_VERSION,
        "scanned_root": result.root,
        "today": result.today.isoformat(),
        "data_file": str(data_path),
        "data": {
            "source_urls": result.data_sources,
            "fetched": result.data_fetched,
        },
        "files_scanned": result.files_scanned,
        "finding_count": len(result.findings),
        "summary": [_json_row(row) for row in summarise(result)],
        "findings": [_json_row(f.__dict__) for f in result.findings],
        "not_scanned": {
            "files": not_scanned_total(result),
            "by_reason": _sorted_counts(result.not_scanned_reasons),
            "by_extension": _sorted_counts(result.not_scanned_exts),
            "directories": _sorted_counts(result.not_scanned_dirs),
        },
        "skipped": result.skipped,
        "errors": result.errors,
    }
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def _cell(text: str) -> str:
    return (text.replace("|", "\\|").replace("`", "'")
            .replace("\r\n", " ").replace("\r", " ").replace("\n", " "))


def _model_cell(model_id: str, note: str) -> str:
    cell = f"`{model_id}`"
    if note:
        cell += f" ({note})"
    return cell


def _not_scanned_md(result: ScanResult) -> list[str]:
    total = not_scanned_total(result)
    out = ["## Not scanned\n"]
    out.append(f"{total} file(s) were seen but not read. A clean result does not cover them.\n")
    if result.not_scanned_reasons:
        out.append("| Reason | Files |")
        out.append("|---|---|")
        for reason, n in _sorted_counts(result.not_scanned_reasons).items():
            out.append(f"| {_cell(reason)} | {n} |")
        out.append("")
    if result.not_scanned_exts:
        out.append("| Extension | Files |")
        out.append("|---|---|")
        for ext, n in _sorted_counts(result.not_scanned_exts).items():
            out.append(f"| `{_cell(ext)}` | {n} |")
        out.append("")
    if result.not_scanned_dirs:
        dirs = ", ".join(f"`{_cell(d)}` ({n})" for d, n in _sorted_counts(result.not_scanned_dirs).items())
        out.append(f"Directories not walked (count of directories): {dirs}.\n")
    return out


def render_markdown(result: ScanResult, data_path: Path) -> str:
    out = []
    out.append("# Model retirement scan\n")
    out.append(f"- Scanned: `{result.root}`")
    out.append("- Data sources (provider, URL, fetched date, IDs in the data):")
    if result.providers:
        for p in result.providers:
            out.append(f"  - {p['provider']}: {', '.join(p['source_urls']) or 'unknown'}, "
                       f"fetched {', '.join(p['fetched']) or 'unknown'}, {p['ids']} IDs")
    else:
        out.append("  - unknown")
    out.append(f"- Provider filter: {result.provider_filter}")
    out.append(f"- Matching: {'case-insensitive (--ignore-case)' if result.ignore_case else 'case-sensitive'}")
    if result.partner_ids:
        out.append("- Partner platform spellings: matched (--partner-ids). Rows marked "
                   f"\"{PARTNER_NOTE}\" are not the provider's own date.")
    out.append(f"- Date used for days left: {result.today.isoformat()}")
    out.append(f"- Files scanned: {result.files_scanned}")
    out.append(f"- Files not scanned: {not_scanned_total(result)} (see Not scanned)")
    out.append(f"- Findings: {len(result.findings)}")
    out.append(f"- Data file: `{data_path.name}`")
    out.append("- Provider pages change. Re-check the source page before you quote a date.\n")
    summary = summarise(result)
    out.append("## Summary (soonest shutdown first)\n")
    if not summary:
        out.append("No retiring model IDs found.\n")
    else:
        out.append("| Model ID | Provider | Shutdown | Days left | Status | Replacement | Occurrences | Files |")
        out.append("|---|---|---|---|---|---|---|---|")
        for g in summary:
            out.append(
                f"| {_model_cell(g['model_id'], g['note'])} | {g['provider']} | {g['shutdown_date']} | {g['days_left']} | {g['status']} | "
                f"{_cell(g['replacement'])} | {g['occurrences']} | {g['files']} |"
            )
        out.append("")
    out.append("## Findings\n")
    if result.findings:
        out.append("| File | Line | Model ID | Provider | Shutdown | Days left | Replacement | Snippet |")
        out.append("|---|---|---|---|---|---|---|---|")
        for f in result.findings:
            out.append(
                f"| `{_cell(f.file)}` | {f.line} | {_model_cell(f.model_id, f.note)} | {f.provider} | {f.shutdown_date} | "
                f"{f.days_left} | {_cell(f.replacement)} | `{_cell(f.snippet)}` |"
            )
        out.append("")
    else:
        out.append("None.\n")
    if result.errors:
        out.append("## Errors (files not read)\n")
        for e in result.errors:
            out.append(f"- `{_cell(e['file'])}`: {_cell(e['error'])}")
        out.append("")
    out.extend(_not_scanned_md(result))
    out.append("## Notes\n")
    out.append("- Matching is by exact model ID with word boundaries. The longest ID wins. Matching is case-sensitive unless --ignore-case is given.")
    out.append("- Short legacy IDs (ada, babbage, curie, davinci, o1, o3 and any ID under 5 characters) count only inside a quoted string, after a model-like key, or after a flag such as --model.")
    out.append("- Secrets in snippets are masked. Review the source file before sharing this report.")
    out.append("- Dates come from the data file, which records the source page and fetch date.")
    if any(p["provider"] == "google" for p in result.providers):
        out.append("- Google lists the earliest possible shutdown date, so the real date can be later. "
                   "For some Gemini IDs, Google sends calls to the replacement model instead of "
                   "failing them. The dates are for the Gemini API, not Vertex AI.")
    out.append("- Dates are for the provider's own API. Partner platforms (Amazon Bedrock, Vertex AI) "
               "set their own schedules, and their ID spellings are mostly not matched.")
    if result.partner_ids:
        out.append("- With --partner-ids, Bedrock spellings (anthropic.<id>-v1:0, with an optional region "
                   "prefix or inside an ARN) and Vertex AI spellings (<id>@<YYYYMMDD>) of Anthropic IDs "
                   f"are matched. Each is marked \"{PARTNER_NOTE}\". Check the platform's own schedule.")
    out.append("- Deployment names and aliases are not detected.")
    out.append("- This tool does not test your code. Run your own tests after any change.\n")
    return "\n".join(out)


# ---------------------------------------------------------------- CLI

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Find retiring model IDs in a source tree (offline, standard library only)."
    )
    parser.add_argument("path", help="directory to scan")
    parser.add_argument("--data", default=str(DEFAULT_DATA), help="retirement data file (JSON)")
    parser.add_argument("--today", default=None, help="reference date YYYY-MM-DD (default: system date)")
    parser.add_argument("--out-dir", default=DEFAULT_OUT_DIR,
                        help="directory for report.md and report.json (default: ./model-retirement-report)")
    parser.add_argument("--fail-within", type=int, default=None, metavar="DAYS",
                        help="exit 1 only for findings due within DAYS of --today, or already retired "
                             "(for CI gates). Default: exit 1 for any finding.")
    parser.add_argument("--provider", type=str.lower, choices=PROVIDER_CHOICES, default="all",
                        help="only search the IDs of this provider: openai, anthropic, google or all "
                             "(default: all)")
    parser.add_argument("--ignore-case", action="store_true",
                        help="match IDs regardless of letter case (default: case-sensitive)")
    parser.add_argument("--partner-ids", action="store_true",
                        help="also match Amazon Bedrock (anthropic.<id>-v1:0) and Vertex AI (<id>@<date>) "
                             "spellings of Anthropic IDs. The partner sets its own retirement date, so "
                             "these findings are marked. Default: off.")
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code not in (0, None) else 0
    try:
        if args.fail_within is not None and args.fail_within < 0:
            raise ToolError("--fail-within must be 0 or more")
        root = Path(args.path).expanduser()
        if not root.is_dir():
            raise ToolError(f"not a directory: {args.path}")
        data_path = Path(args.data).expanduser()
        models = load_models(data_path)
        if args.provider != "all":
            models = [m for m in models if m.provider == args.provider]
            if not models:
                raise ToolError(f"the data file has no model IDs for provider {args.provider}")
        today = parse_today(args.today)
        out_dir = Path(args.out_dir).expanduser().resolve()
        result = scan_tree(root, models, today, out_dir=out_dir, ignore_case=args.ignore_case,
                           partner_ids=args.partner_ids)
        result.provider_filter = args.provider
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "report.md").write_text(render_markdown(result, data_path), encoding="utf-8")
        (out_dir / "report.json").write_text(render_json(result, data_path), encoding="utf-8")
    except ToolError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except OSError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    counts = len(result.findings)
    print(f"{counts} finding(s) in {result.files_scanned} file(s); "
          f"{not_scanned_total(result)} file(s) not scanned. Reports: {out_dir}")
    if args.fail_within is None:
        return 1 if counts else 0
    gate = [f for f in result.findings if f.days_left <= args.fail_within]
    print(f"CI gate: {len(gate)} finding(s) due within {args.fail_within} day(s) or already retired.")
    return 1 if gate else 0


if __name__ == "__main__":
    sys.exit(main())
