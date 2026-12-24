#!/usr/bin/env python3
"""Parameter compatibility check for the migration kit. Standard library only.

A prompt set can carry request parameters (temperature, top_p, thinking, ...). Newer models
reject some of them with HTTP 400. This module matches each prompt's params against the
rules in data/param_rules.json for one model spec and reports what the model rejects (error)
or needs attention for (warning). It makes no network call.

Command: python3 migkit.py params --prompts F --model SPEC [--json]
Exit codes: 0 = no findings, 1 = findings, 2 = bad input.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
RULES_PATH = HERE / "data" / "param_rules.json"
SEVERITIES = ("error", "warning")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
RULE_KEYS = frozenset({"id", "provider", "model_regex", "min_api_version", "params", "when",
                       "requires", "severity", "message", "source", "source_status", "checked"})
SECTION_TITLE = "Parameters the new model rejects or changes"


class RulesError(Exception):
    pass


def load_rules(path=None) -> dict:
    """Read and validate the rules file. Compiled regexes are added under `_re`."""
    p = Path(path) if path else RULES_PATH
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise RulesError(f"cannot read parameter rules {p.name}: {e}")
    if not isinstance(doc, dict) or not isinstance(doc.get("rules"), list):
        raise RulesError(f"{p.name}: expected an object with a rules list")
    for i, rule in enumerate(doc["rules"]):
        where = f"{p.name} rule {i + 1}"
        if not isinstance(rule, dict):
            raise RulesError(f"{where}: must be an object")
        unknown = set(rule) - RULE_KEYS
        if unknown:
            raise RulesError(f"{where}: unknown key {sorted(unknown)[0]!r}")
        for key in ("id", "provider", "model_regex", "message", "source", "checked"):
            if not isinstance(rule.get(key), str) or not rule[key]:
                raise RulesError(f"{where}: missing {key}")
        if rule.get("severity") not in SEVERITIES:
            raise RulesError(f"{where}: severity must be error or warning")
        if not (isinstance(rule.get("params"), list) and rule["params"]
                and all(isinstance(x, str) for x in rule["params"])):
            raise RulesError(f"{where}: params must be a non-empty list of strings")
        for key in ("when", "requires"):
            if key in rule and not isinstance(rule[key], dict):
                raise RulesError(f"{where}: {key} must be an object")
        if "min_api_version" in rule and not DATE_RE.match(str(rule["min_api_version"])):
            raise RulesError(f"{where}: min_api_version must be YYYY-MM-DD")
        try:
            rule["_re"] = re.compile(rule["model_regex"])
        except re.error as e:
            raise RulesError(f"{where}: bad model_regex: {e}")
    return doc


_CACHE: dict = {}


def rules() -> dict:
    if "doc" not in _CACHE:
        _CACHE["doc"] = load_rules()
    return _CACHE["doc"]


def _applies(rule: dict, provider: str, model: str, api_version: str | None) -> bool:
    if rule["provider"] != provider or not rule["_re"].search(model):
        return False
    minimum = rule.get("min_api_version")
    if minimum and not (api_version and DATE_RE.match(api_version) and api_version >= minimum):
        return False
    return True


def _triggered(rule: dict, name: str, params: dict) -> bool:
    if name not in params:
        return False
    when = rule.get("when")
    if when:
        value = params[name]
        if not (isinstance(value, dict) and all(value.get(k) == v for k, v in when.items())):
            return False
    requires = rule.get("requires")
    if requires and all(params.get(k) == v for k, v in requires.items()):
        return False
    return True


def find_findings(params: dict, provider: str, model: str, api_version: str | None = None) -> list[dict]:
    """One finding per offending param. When several rules match, an error wins over a
    warning, the first matching rule is named, and the others are listed under `also`."""
    by_param: dict[str, list[dict]] = {}
    for rule in rules()["rules"]:
        if not _applies(rule, provider, model, api_version):
            continue
        for name in rule["params"]:
            if _triggered(rule, name, params):
                by_param.setdefault(name, []).append(rule)
    findings = []
    for name, matched in by_param.items():
        matched.sort(key=lambda r: r["severity"] != "error")  # stable: errors first
        first = matched[0]
        findings.append({
            "param": name,
            "rule": first["id"],
            "also": [r["id"] for r in matched[1:]],
            "severity": first["severity"],
            "message": first["message"],
            "source": first["source"],
            "source_status": first.get("source_status", "confirmed"),
            "checked": first["checked"],
        })
    return findings


def spec_api_version(spec) -> str | None:
    """The Anthropic API version a spec will send; None for other providers."""
    if spec.provider == "anthropic":
        import regress
        return spec.options.get("anthropic_version", regress.DEFAULT_ANTHROPIC_VERSION)
    return None


def check_prompts(prompts, provider: str, model: str, api_version: str | None = None) -> list[dict]:
    """Findings for every prompt, each tagged with the prompt id."""
    out = []
    for prompt in prompts:
        for f in find_findings(prompt.params, provider, model, api_version):
            out.append({"prompt_id": prompt.id, **f})
    return out


def rejected_params(params: dict, provider: str, model: str, api_version: str | None = None) -> set[str]:
    return {f["param"] for f in find_findings(params, provider, model, api_version)
            if f["severity"] == "error"}


def strip_rejected(params: dict, provider: str, model: str, api_version: str | None = None):
    """Copy of params without the rejected ones, and the names that were removed."""
    drop = rejected_params(params, provider, model, api_version)
    return {k: v for k, v in params.items() if k not in drop}, sorted(drop)


def build_section(prompts, provider: str | None, model: str | None, api_version: str | None,
                  drop: bool) -> dict:
    """The `parameters` block written into regression.json."""
    findings = [] if provider is None else check_prompts(prompts, provider, model, api_version)
    for f in findings:
        f["dropped"] = bool(drop and f["severity"] == "error")
    return {
        "applies": provider is not None,
        "model": None if provider is None else f"{provider}:{model}",
        "api_version": api_version,
        "rules_checked": rules().get("checked"),
        "drop_rejected": bool(drop),
        "findings": findings,
        "errors": sum(1 for f in findings if f["severity"] == "error"),
        "warnings": sum(1 for f in findings if f["severity"] == "warning"),
        "dropped": [{"prompt_id": f["prompt_id"], "param": f["param"]} for f in findings if f["dropped"]],
        "blocking": sum(1 for f in findings if f["severity"] == "error" and not f["dropped"]),
    }


def format_findings(findings: list[dict]) -> list[str]:
    return [f"{f['severity'].upper()} prompt {f['prompt_id']}: param {f['param']} "
            f"(rule {f['rule']}): {f['message']} Source: {f['source']}"
            + (" (verify)" if f.get("source_status") == "verify" else "")
            for f in findings]


def main(argv: list[str] | None = None) -> int:
    import regress
    parser = argparse.ArgumentParser(
        prog="migkit params",
        description="Check a prompt set's request parameters against a model's known rejections.")
    parser.add_argument("--prompts", required=True, help="prompt file (JSONL)")
    parser.add_argument("--model", required=True, help="provider:model[?opts] of the new model")
    parser.add_argument("--json", action="store_true", help="print the findings as JSON")
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code not in (0, None) else 0
    try:
        spec = regress.parse_spec(args.model)
        if spec.provider == "replay":
            raise regress.ToolError("params needs a live model spec, not replay:")
        ps = regress.load_prompts(args.prompts)
        section = build_section(ps.prompts, spec.provider, spec.model, spec_api_version(spec), False)
    except (regress.ToolError, RulesError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(section, indent=2, ensure_ascii=False))
    else:
        for line in format_findings(section["findings"]):
            print(line)
        print(f"{section['errors']} error(s), {section['warnings']} warning(s) for "
              f"{section['model']} over {len(ps.prompts)} prompt(s); rules checked {section['rules_checked']}")
    return 1 if section["findings"] else 0


if __name__ == "__main__":
    sys.exit(main())
