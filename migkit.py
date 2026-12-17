#!/usr/bin/env python3
"""Command dispatcher for the migration kit: python3 migkit.py <command> [args].

Each command hands its arguments to one function and returns that function's exit code.
The target modules are imported only when their command runs, so a problem in one of
them does not stop the others (for example `report` works without azure_scan or regress).

Exit codes: 0 = success, 1 = findings or a failed gate (from the command), 2 = error.
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import scan  # noqa: E402

# command -> (module, function). The function takes argv without the command word.
COMMANDS = {
    "azure-iac": ("azure_scan", "main_iac"),
    "azure-inventory": ("azure_scan", "main_inventory"),
    "capture": ("regress", "main_capture"),
    "compare": ("regress", "main_compare"),
    "params": ("paramcheck", "main"),
    "report": ("handover", "main"),
}

USAGE = """usage: migkit.py <command> [args...]
       migkit.py --version

commands:
  azure-iac PATH              scan Bicep/ARM/Terraform for Azure OpenAI deployments
  azure-inventory FILE...     read `az cognitiveservices account deployment list` output
  capture --prompts F --model SPEC --out F
                              record model outputs for a prompt set
  params --prompts F --model SPEC
                              check the prompt set's request parameters against a model's known
                              rejections (exit 1 on findings)
  compare --prompts F --old SPEC --new SPEC
                              compare two model specs (or replay captures) on a prompt set
  report --scan F [--azure F] [--regression F]
                              combine the reports into handover.md and handover.json
"""


def _dispatch(command: str, argv: list[str]) -> int:
    module_name, function_name = COMMANDS[command]
    try:
        module = importlib.import_module(module_name)
    except ImportError as e:
        print(f"error: cannot load {module_name} for '{command}': {e}", file=sys.stderr)
        return 2
    function = getattr(module, function_name)
    return function(argv)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    if not args:
        sys.stderr.write(USAGE)
        return 2
    first = args[0]
    if first == "--version":
        print(f"migkit {scan.TOOL_VERSION}")
        return 0
    if first in ("-h", "--help"):
        sys.stdout.write(USAGE)
        return 0
    if first not in COMMANDS:
        print(f"error: unknown command: {first}", file=sys.stderr)
        sys.stderr.write(USAGE)
        return 2
    try:
        return _dispatch(first, args[1:])
    except SystemExit as e:
        return 2 if e.code not in (0, None) else 0


if __name__ == "__main__":
    sys.exit(main())
