"""Tests for scan.py. Run with: python3 -m unittest discover -s tests -v"""
from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

import scan  # noqa: E402
from scan import Model  # noqa: E402

def D(s):
    return dt.date.fromisoformat(s)


def model(mid, shutdown="2027-01-14", replacement="repl"):
    return Model(id=mid, shutdown_date=D(shutdown), replacement=replacement,
                 source_url="https://example.test/src", fetched="2026-12-16")


def ids_in(line, models):
    return [m for _, _, m in scan.find_ids(line, scan.build_matcher(models))]


def write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def build_repo(root: Path):
    """Planted fixture repo. Real .env files are created here, not committed."""
    write(root / "app.py",
          'MODEL = "gpt-4o-mini"\nOLD = "gpt-4o"\nSNAP = "gpt-4o-mini-2024-07-18"\n'
          'SENTENCE = "use gpt-4o."\nDOTTED = "gpt-4.1-mini"\n')
    write(root / "config.yaml", "model: tts-1\nvoice: alloy\n")
    write(root / "notebooks" / "demo.ipynb",
          json.dumps({"cells": [{"cell_type": "code", "source": ["m = 'whisper-1'\n"]}]}))
    write(root / ".env.example", "OPENAI_MODEL=gpt-4.1\nOPENAI_API_KEY=sk-FAKEFAKEFAKE1234567890\n")
    write(root / ".env", "OPENAI_MODEL=gpt-4.1\n")  # must never be read
    write(root / "prod.env", "M=gpt-4.1\n")  # must never be read
    write(root / "node_modules" / "pkg" / "index.js", "const m = 'gpt-4o';\n")  # skipped dir
    write(root / "venv" / "lib.py", "M = 'gpt-4o'\n")  # skipped dir
    write(root / "ignored_dir" / "x.py", "M = 'gpt-4o'\n")  # gitignored dir
    write(root / "ignored_file.py", "M = 'tts-1'\n")  # gitignored file
    write(root / ".gitignore", "ignored_dir/\nignored_file.py\n")
    write(root / "docs" / "readme.md", "Nothing here.\n")


class MatchingTests(unittest.TestCase):
    def setUp(self):
        self.models = [model("gpt-4o"), model("gpt-4o-mini"), model("gpt-4o-mini-2024-07-18"),
                       model("gpt-4o-mini-tts"), model("gpt-4.1"), model("gpt-4.1-mini")]

    def test_exact_match(self):
        self.assertEqual(ids_in('m = "gpt-4o"', self.models), ["gpt-4o"])

    def test_gpt4o_does_not_match_inside_gpt4o_mini(self):
        self.assertEqual(ids_in('m = "gpt-4o-mini"', self.models), ["gpt-4o-mini"])

    def test_gpt4o_mini_does_not_match_inside_longer_snapshot(self):
        self.assertEqual(ids_in("gpt-4o-mini-2024-07-18", self.models), ["gpt-4o-mini-2024-07-18"])

    def test_longest_match_wins_for_tts(self):
        self.assertEqual(ids_in("use gpt-4o-mini-tts now", self.models), ["gpt-4o-mini-tts"])

    def test_dot_ids_respect_boundaries(self):
        self.assertEqual(ids_in("gpt-4.1-mini", self.models), ["gpt-4.1-mini"])
        self.assertEqual(ids_in("gpt-4.1", self.models), ["gpt-4.1"])

    def test_sentence_final_dot_still_matches(self):
        self.assertEqual(ids_in("try gpt-4o.", self.models), ["gpt-4o"])

    def test_no_match_inside_larger_word(self):
        self.assertEqual(ids_in("xgpt-4o", self.models), [])
        self.assertEqual(ids_in("gpt-4o_v2", self.models), [])
        self.assertEqual(ids_in("gpt-4o-v2", self.models), [])

    def test_multiple_ids_on_one_line(self):
        self.assertEqual(ids_in("gpt-4o and gpt-4.1", self.models), ["gpt-4o", "gpt-4.1"])

    def test_case_sensitive(self):
        self.assertEqual(ids_in("GPT-4O", self.models), [])

    def test_empty_line(self):
        self.assertEqual(ids_in("", self.models), [])

    def test_no_models_means_no_matches(self):
        self.assertEqual(ids_in("gpt-4o", []), [])


class SkipRuleTests(unittest.TestCase):
    def test_scannable_names(self):
        self.assertTrue(scan.is_scannable_name("app.py"))
        self.assertTrue(scan.is_scannable_name("config.yaml"))
        self.assertTrue(scan.is_scannable_name("nb.ipynb"))
        self.assertTrue(scan.is_scannable_name("Dockerfile"))
        self.assertTrue(scan.is_scannable_name(".env.example"))
        self.assertTrue(scan.is_scannable_name("config.yaml.example"))

    def test_any_example_style_file_is_scanned(self):
        # README: any *.example, *.sample, *.template file is scanned.
        for name in ["env.example", "env.sample", "settings.env.example",
                     "config.template", "ENV.EXAMPLE", "prod.env.template"]:
            self.assertTrue(scan.is_scannable_name(name), name)

    def test_example_named_env_file_still_never_scanned(self):
        # "example.env" ends in .env, so it is treated as a real env file.
        self.assertFalse(scan.is_scannable_name("example.env"))

    def test_env_files_never_scanned(self):
        for name in [".env", ".env.local", ".env.production", "prod.env"]:
            self.assertFalse(scan.is_scannable_name(name), name)

    def test_unknown_extensions_skipped(self):
        self.assertFalse(scan.is_scannable_name("image.png"))
        self.assertFalse(scan.is_scannable_name("lib.so"))
        self.assertFalse(scan.is_scannable_name("archive.zip"))

    def test_gitignore_patterns(self):
        with tempfile.TemporaryDirectory() as td:
            write(Path(td) / ".gitignore", "# comment\n\nbuild/\n*.log\n!keep.log\n")
            pats = scan.load_gitignore(Path(td))
            self.assertIn(("build", True), pats)
            self.assertIn(("*.log", False), pats)
            self.assertFalse(any(p == "keep.log" for p, _ in pats))  # negation ignored
            self.assertTrue(scan._ignored("x/y.log", "y.log", False, pats))
            self.assertFalse(scan._ignored("build.py", "build.py", False, pats))

    def test_missing_gitignore_is_empty(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(scan.load_gitignore(Path(td)), [])


class SecretMaskingTests(unittest.TestCase):
    def test_sk_key_masked(self):
        out = scan.mask_secrets("key = sk-FAKEFAKEFAKE1234567890")
        self.assertNotIn("FAKEFAKEFAKE1234567890", out)
        self.assertIn("sk-F****", out)

    def test_assignment_value_masked_but_model_key_kept(self):
        out = scan.mask_secrets('api_key = "abcdefghijklmnop"')
        self.assertNotIn("abcdefghijklmnop", out)
        self.assertIn("api_key", out)

    def test_long_token_masked(self):
        tok = "A" * 40
        self.assertNotIn(tok, scan.mask_secrets(f"x = '{tok}'"))

    def test_short_values_fully_masked(self):
        self.assertEqual(scan._mask("abc"), "****")

    def test_plain_model_line_untouched(self):
        self.assertEqual(scan.mask_secrets('model="gpt-4o"'), 'model="gpt-4o"')

    def test_max_tokens_not_treated_as_token_key(self):
        self.assertEqual(scan.mask_secrets("max_tokens=512"), "max_tokens=512")

    def test_snippet_trimmed(self):
        line = "x" * 300 + " gpt-4o " + "y" * 300
        start = line.index("gpt-4o")
        snip = scan.make_snippet(line, start, start + 6)
        self.assertLessEqual(len(snip), scan.SNIPPET_MAX + 6)
        self.assertIn("gpt-4o", snip)


class DateTests(unittest.TestCase):
    def test_days_left_and_status(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            write(root / "a.py", "m = 'gpt-4o'\n")
            models = [model("gpt-4o", "2027-01-14")]
            r = scan.scan_tree(root, models, D("2027-01-04"))
            self.assertEqual(r.findings[0].days_left, 10)
            self.assertEqual(r.findings[0].status, "upcoming")

    def test_already_retired_is_negative(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            write(root / "a.py", "m = 'gpt-4o'\n")
            r = scan.scan_tree(root, [model("gpt-4o", "2027-01-14")], D("2027-01-20"))
            self.assertEqual(r.findings[0].days_left, -6)
            self.assertEqual(r.findings[0].status, "already retired")

    def test_shutdown_day_is_zero_upcoming(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            write(root / "a.py", "m = 'gpt-4o'\n")
            r = scan.scan_tree(root, [model("gpt-4o", "2027-01-14")], D("2027-01-14"))
            self.assertEqual(r.findings[0].days_left, 0)

    def test_bad_today_rejected(self):
        with self.assertRaises(scan.ToolError):
            scan.parse_today("2027-13-40")

    def test_default_today_is_system_date(self):
        self.assertEqual(scan.parse_today(None), dt.date.today())

    def test_summary_sorted_by_soonest_shutdown(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            write(root / "a.py", "a = 'gpt-4.1'\nb = 'tts-1'\n")
            models = [model("gpt-4.1", "2027-01-14"), model("tts-1", "2027-01-06")]
            r = scan.scan_tree(root, models, D("2026-12-16"))
            self.assertEqual([g["model_id"] for g in scan.summarise(r)], ["tts-1", "gpt-4.1"])


class TreeScanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "repo"
        build_repo(self.root)
        self.models = scan.load_models(scan.DEFAULT_DATA)
        self.today = D("2026-12-16")

    def tearDown(self):
        self.tmp.cleanup()

    def run_scan(self, models=None):
        return scan.scan_tree(self.root, models or self.models, self.today)

    def found(self, result):
        return {(f.file, f.model_id) for f in result.findings}

    def test_planted_ids_found(self):
        f = self.found(self.run_scan())
        self.assertIn(("app.py", "gpt-4o-mini"), f)
        self.assertIn(("app.py", "gpt-4o"), f)
        self.assertIn(("app.py", "gpt-4o-mini-2024-07-18"), f)
        self.assertIn(("app.py", "gpt-4o"), f)
        self.assertIn(("app.py", "gpt-4.1-mini"), f)
        self.assertIn(("config.yaml", "tts-1"), f)
        self.assertIn((os.path.join("notebooks", "demo.ipynb").replace(os.sep, "/"), "whisper-1"), f)
        self.assertIn((".env.example", "gpt-4.1"), f)

    def test_env_files_not_read(self):
        files = {f.file for f in self.run_scan().findings}
        self.assertNotIn(".env", files)
        self.assertNotIn("prod.env", files)

    def test_skipped_dirs_and_gitignore(self):
        files = {f.file for f in self.run_scan().findings}
        self.assertFalse(any(p.startswith("node_modules") for p in files))
        self.assertFalse(any(p.startswith("venv") for p in files))
        self.assertFalse(any(p.startswith("ignored_dir") for p in files))
        self.assertNotIn("ignored_file.py", files)

    def test_sentence_dot_line_found(self):
        r = self.run_scan()
        self.assertTrue(any(f.file == "app.py" and f.line == 4 and f.model_id == "gpt-4o" for f in r.findings))

    def test_secret_not_in_report_snippet(self):
        r = self.run_scan()
        for f in r.findings:
            self.assertNotIn("FAKEFAKEFAKE1234567890", f.snippet)

    def test_files_scanned_counts_only_read_files(self):
        r = self.run_scan()
        # app.py, config.yaml, notebooks/demo.ipynb, .env.example, docs/readme.md
        self.assertEqual(r.files_scanned, 5)

    def test_findings_sorted(self):
        r = self.run_scan()
        keys = [(f.shutdown_date, f.model_id, f.file, f.line) for f in r.findings]
        self.assertEqual(keys, sorted(keys))

    def test_empty_directory(self):
        with tempfile.TemporaryDirectory() as td:
            r = scan.scan_tree(Path(td), self.models, self.today)
            self.assertEqual(r.findings, [])
            self.assertEqual(r.files_scanned, 0)
            self.assertEqual(scan.summarise(r), [])

    def test_binary_file_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "blob.py").write_bytes(b"gpt-4o\x00\x01binary")
            r = scan.scan_tree(root, self.models, self.today)
            self.assertEqual(r.findings, [])
            self.assertEqual(r.skipped[0]["reason"], "binary")

    def test_oversize_file_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            write(root / "big.py", "gpt-4o\n" * (scan.MAX_BYTES // 6 + 10))
            r = scan.scan_tree(root, self.models, self.today)
            self.assertEqual(r.findings, [])
            self.assertTrue(any(s["reason"].startswith("larger") for s in r.skipped))

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root can read chmod 000 files")
    def test_unreadable_file_reported_not_fatal(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            write(root / "ok.py", "m = 'gpt-4o'\n")
            bad = root / "locked.py"
            write(bad, "m = 'gpt-4o'\n")
            os.chmod(bad, 0)
            try:
                r = scan.scan_tree(root, [model("gpt-4o")], self.today)
            finally:
                os.chmod(bad, 0o600)
            self.assertEqual({f.file for f in r.findings}, {"ok.py"})
            self.assertEqual(len(r.errors), 1)

    def test_output_dir_inside_repo_not_rescanned(self):
        out = self.root / "model-retirement-report"
        write(out / "report.json", '{"x": "gpt-4o"}')
        r = scan.scan_tree(self.root, self.models, self.today, out_dir=out)
        self.assertFalse(any("model-retirement-report" in f.file for f in r.findings))

    def test_real_data_file_loads(self):
        models = scan.load_models(scan.DEFAULT_DATA)
        self.assertGreater(len(models), 100)
        by = {m.id: m for m in models}
        self.assertEqual(by["tts-1"].shutdown_date, D("2027-01-06"))
        self.assertEqual(by["gpt-4o-mini"].shutdown_date, D("2027-01-14"))
        self.assertEqual(by["gpt-realtime"].shutdown_date, D("2027-01-20"))

    def test_real_data_file_has_ids_rechecked_against_the_page(self):
        # IDs that were missing from the first capture; re-checked on 2026-12-16.
        models = scan.load_models(scan.DEFAULT_DATA)
        by = {m.id: m for m in models}
        self.assertEqual(len(by), 254)
        self.assertEqual(sum(1 for m in models if m.provider == "openai"), 173)
        self.assertEqual(by["gpt-3.5-turbo-completions"].shutdown_date, D("2026-10-23"))
        self.assertEqual(by["gpt-3.5-turbo-completions"].replacement, "gpt-5.6-terra")
        for mid in ["text-similarity-ada-001", "text-search-davinci-query-001",
                    "code-search-babbage-code-001"]:
            self.assertEqual(by[mid].shutdown_date, D("2024-01-04"), mid)
            self.assertEqual(by[mid].replacement, "text-embedding-3-small", mid)

    def test_real_data_entries_are_complete(self):
        for m in scan.load_models(scan.DEFAULT_DATA):
            self.assertTrue(m.replacement, m.id)
            self.assertTrue(m.source_url.startswith("https://"), m.id)
            self.assertEqual(m.fetched, "2026-12-16", m.id)

    def test_planted_example_env_names_found_in_tree(self):
        with tempfile.TemporaryDirectory() as td:
            write(Path(td) / "env.example", "OPENAI_MODEL=gpt-4o\n")
            write(Path(td) / "settings.env.sample", "M=tts-1\n")
            write(Path(td) / "local.env", "M=gpt-4o\n")  # never read
            r = scan.scan_tree(Path(td), self.models, self.today)
            self.assertEqual(sorted((f.file, f.model_id) for f in r.findings),
                             [("env.example", "gpt-4o"), ("settings.env.sample", "tts-1")])


class DataValidationTests(unittest.TestCase):
    def _load(self, obj):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "d.json"
            p.write_text(json.dumps(obj), encoding="utf-8")
            return scan.load_models(p)

    def test_missing_file(self):
        with self.assertRaises(scan.ToolError):
            scan.load_models(Path("/nonexistent/none.json"))

    def test_bad_json(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "d.json"
            p.write_text("{not json", encoding="utf-8")
            with self.assertRaises(scan.ToolError):
                scan.load_models(p)

    def test_no_models_list(self):
        with self.assertRaises(scan.ToolError):
            self._load({"nope": 1})

    def test_duplicate_id(self):
        row = {"id": "x", "shutdown_date": "2027-01-01", "replacement": "y", "source_url": "u", "fetched": "f"}
        with self.assertRaises(scan.ToolError):
            self._load({"models": [row, row]})

    def test_bad_date(self):
        with self.assertRaises(scan.ToolError):
            self._load({"models": [{"id": "x", "shutdown_date": "Jan 6, 2027"}]})

    def test_missing_id(self):
        with self.assertRaises(scan.ToolError):
            self._load({"models": [{"shutdown_date": "2027-01-06"}]})


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.repo = self.base / "repo"
        build_repo(self.repo)
        self.data = self.base / "data.json"
        self.data.write_text(json.dumps({"models": [
            {"id": "tts-1", "shutdown_date": "2027-01-06", "replacement": "r",
             "source_url": "u", "fetched": "2026-12-16"}]}), encoding="utf-8")
        self.out = self.base / "out"

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *args):
        buf = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
            code = scan.main(list(args))
        return code, buf.getvalue(), err.getvalue()

    def test_exit_1_when_findings(self):
        code, out, _ = self.run_cli(str(self.repo), "--data", str(self.data),
                                    "--today", "2026-12-16", "--out-dir", str(self.out))
        self.assertEqual(code, 1)
        self.assertIn("finding", out)

    def test_exit_0_when_none(self):
        empty = self.base / "empty"
        empty.mkdir()
        code, _, _ = self.run_cli(str(empty), "--data", str(self.data), "--out-dir", str(self.out))
        self.assertEqual(code, 0)

    def test_exit_2_missing_path(self):
        code, _, err = self.run_cli(str(self.base / "nope"), "--data", str(self.data))
        self.assertEqual(code, 2)
        self.assertIn("not a directory", err)

    def test_exit_2_bad_data(self):
        bad = self.base / "bad.json"
        bad.write_text("{", encoding="utf-8")
        code, _, _ = self.run_cli(str(self.repo), "--data", str(bad))
        self.assertEqual(code, 2)

    def test_exit_2_bad_today(self):
        code, _, _ = self.run_cli(str(self.repo), "--data", str(self.data), "--today", "tomorrow")
        self.assertEqual(code, 2)

    def test_exit_2_bad_argument(self):
        code, _, _ = self.run_cli("--no-such-flag")
        self.assertEqual(code, 2)

    def test_reports_written_and_valid(self):
        self.run_cli(str(self.repo), "--data", str(self.data), "--today", "2026-12-16",
                     "--out-dir", str(self.out))
        md = (self.out / "report.md").read_text(encoding="utf-8")
        js = json.loads((self.out / "report.json").read_text(encoding="utf-8"))
        self.assertIn("Model retirement scan", md)
        self.assertIn("| `tts-1` |", md)
        self.assertEqual(js["today"], "2026-12-16")
        self.assertEqual(js["finding_count"], len(js["findings"]))
        self.assertTrue(all(f["days_left"] == 21 for f in js["findings"] if f["model_id"] == "tts-1"))

    def test_no_network_modules_imported(self):
        src = (ROOT / "scan.py").read_text(encoding="utf-8")
        for mod in ("urllib", "http.client", "socket", "requests", "urlopen"):
            self.assertNotIn(mod, src)


class RenderTests(unittest.TestCase):
    def test_markdown_empty_report(self):
        r = scan.ScanResult(root="/x", today=D("2026-12-16"))
        md = scan.render_markdown(r, Path("data.json"))
        self.assertIn("No retiring model IDs found", md)
        self.assertIn("None.", md)

    def test_pipe_and_backtick_escaped_in_cells(self):
        self.assertNotIn("|", scan._cell("a|b").replace("\\|", ""))
        self.assertNotIn("`", scan._cell("a`b"))


def run_cli(*args):
    buf = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
        code = scan.main(list(args))
    return code, buf.getvalue(), err.getvalue()


SHORT_MODELS = [model("o1"), model("o3"), model("ada"), model("babbage"), model("curie"),
                model("davinci"), model("t5"), model("gpt-4o")]


class ShortIdTests(unittest.TestCase):
    def ids(self, line, models=SHORT_MODELS):
        return ids_in(line, models)

    def test_regression_bare_variables_o1_o3_give_no_findings(self):
        # Exact failure: `x = o1 + o3` used to report two findings.
        self.assertEqual(self.ids("x = o1 + o3"), [])
        with tempfile.TemporaryDirectory() as td:
            write(Path(td) / "calc.py", "x = o1 + o3\n")
            r = scan.scan_tree(Path(td), SHORT_MODELS, D("2026-12-16"))
            self.assertEqual(r.findings, [])

    def test_bare_words_in_prose_not_matched(self):
        self.assertEqual(self.ids("Ada Lovelace and ada wrote it"), [])
        self.assertEqual(self.ids("davinci is a word"), [])

    def test_variable_named_like_short_id_not_matched(self):
        self.assertEqual(self.ids("davinci = load()"), [])

    def test_quoted_literal_matches(self):
        self.assertEqual(self.ids('model="o1"'), ["o1"])

    def test_json_model_key_matches(self):
        self.assertEqual(self.ids('"model": "davinci"'), ["davinci"])

    def test_env_style_model_key_matches(self):
        self.assertEqual(self.ids("OPENAI_MODEL=o1"), ["o1"])
        self.assertEqual(self.ids("MODEL=o3"), ["o3"])

    def test_yaml_unquoted_engine_key_matches(self):
        self.assertEqual(self.ids("engine: curie"), ["curie"])

    def test_model_name_key_matches(self):
        self.assertEqual(self.ids("model_name = 'babbage'"), ["babbage"])

    def test_non_model_key_unquoted_not_matched(self):
        self.assertEqual(self.ids("temperature = o1"), [])

    def test_quoted_text_that_is_not_exactly_the_id_not_matched(self):
        self.assertEqual(self.ids('print("o1 is cool")'), [])
        self.assertEqual(self.ids('"o1-preview"'), [])

    def test_short_id_inside_long_id_not_matched(self):
        models = [model("text-davinci-002"), model("davinci")]
        self.assertEqual(ids_in('"text-davinci-002"', models), ["text-davinci-002"])
        self.assertEqual(ids_in("text-davinci-002 = x", models), ["text-davinci-002"])

    def test_any_id_under_five_chars_is_short(self):
        self.assertEqual(self.ids("t = t5"), [])
        self.assertEqual(self.ids('t = "t5"'), ["t5"])

    def test_long_ids_still_match_bare(self):
        self.assertEqual(self.ids("x = gpt-4o"), ["gpt-4o"])

    def test_file_level_counts(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            write(root / "app.py", 'x = o1 + o3\nmodel="o1"\n"model": "davinci"\n')
            write(root / ".env.example", "MODEL=o3\n")
            r = scan.scan_tree(root, SHORT_MODELS, D("2026-12-16"))
            self.assertEqual(sorted((f.file, f.line, f.model_id) for f in r.findings),
                             [(".env.example", 1, "o3"), ("app.py", 2, "o1"), ("app.py", 3, "davinci")])

    def test_real_data_short_ids(self):
        real = scan.load_models(scan.DEFAULT_DATA)
        self.assertEqual(ids_in("x = ada + curie", real), [])
        self.assertEqual(ids_in('model="ada"', real), ["ada"])
        self.assertEqual(ids_in('"model": "davinci"', real), ["davinci"])


class FileTypeTests(unittest.TestCase):
    NEW_EXTS = [".html", ".sql", ".vue", ".svelte", ".xml", ".properties", ".mdx", ".tf",
                ".toml", ".ini", ".cfg", ".gradle", ".kt", ".swift", ".rb", ".php", ".cs",
                ".go", ".rs", ".java", ".sh"]

    def test_every_listed_extension_is_scanned(self):
        for ext in self.NEW_EXTS:
            with self.subTest(ext=ext), tempfile.TemporaryDirectory() as td:
                write(Path(td) / f"sample{ext}", "model = 'gpt-4o'\n")
                r = scan.scan_tree(Path(td), [model("gpt-4o")], D("2026-12-16"))
                self.assertEqual(len(r.findings), 1, ext)

    def test_regression_html_was_silently_ignored(self):
        with tempfile.TemporaryDirectory() as td:
            write(Path(td) / "index.html", "<code>gpt-4o</code>\n")
            r = scan.scan_tree(Path(td), [model("gpt-4o")], D("2026-12-16"))
            self.assertEqual([f.file for f in r.findings], ["index.html"])

    def test_docker_names_scanned(self):
        for name in ["Dockerfile", "Dockerfile.prod", "dockerfile.dev", "docker-compose.yml",
                     "docker-compose.prod.yaml", "docker-compose.override.yml"]:
            self.assertTrue(scan.is_scannable_name(name), name)

    def test_docker_files_found_in_tree(self):
        with tempfile.TemporaryDirectory() as td:
            write(Path(td) / "Dockerfile.prod", "ENV M=gpt-4o\n")
            write(Path(td) / "docker-compose.prod.yaml", "image: x\nenv: gpt-4o\n")
            r = scan.scan_tree(Path(td), [model("gpt-4o")], D("2026-12-16"))
            self.assertEqual(sorted(f.file for f in r.findings),
                             ["Dockerfile.prod", "docker-compose.prod.yaml"])

    def test_unsupported_extensions_counted_by_extension(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "a.png").write_bytes(b"\x89PNG-not-really")
            (root / "b.png").write_bytes(b"x")
            write(root / "c.lock", "gpt-4o\n")
            write(root / "ok.py", "m = 'gpt-4o'\n")
            r = scan.scan_tree(root, [model("gpt-4o")], D("2026-12-16"))
            self.assertEqual(r.not_scanned_exts[".png"], 2)
            self.assertEqual(r.not_scanned_exts[".lock"], 1)
            self.assertEqual(r.not_scanned_reasons["unsupported extension"], 3)
            self.assertEqual(len(r.findings), 1)  # .lock content not read

    def test_binary_counted_under_not_scanned(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "blob.py").write_bytes(b"gpt-4o\x00binary")
            r = scan.scan_tree(Path(td), [model("gpt-4o")], D("2026-12-16"))
            self.assertEqual(r.not_scanned_reasons["binary"], 1)
            self.assertEqual(r.not_scanned_exts[".py"], 1)

    def test_oversize_counted_under_not_scanned(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            write(root / "big.py", "gpt-4o\n" * (scan.MAX_BYTES // 6 + 10))
            r = scan.scan_tree(root, [model("gpt-4o")], D("2026-12-16"))
            self.assertEqual(r.not_scanned_reasons["larger than 2 MB"], 1)

    def test_env_file_counted_but_never_read(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            write(root / ".env", "M=gpt-4o\n")
            r = scan.scan_tree(root, [model("gpt-4o")], D("2026-12-16"))
            self.assertEqual(r.findings, [])
            self.assertEqual(r.not_scanned_reasons["env file (never read)"], 1)
            self.assertEqual(r.not_scanned_exts[".env"], 1)

    def test_gitignored_and_pruned_dirs_counted(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            build_repo(root)
            r = scan.scan_tree(root, [model("gpt-4o")], D("2026-12-16"))
            self.assertEqual(r.not_scanned_reasons["gitignored"], 1)
            self.assertEqual(r.not_scanned_dirs["node_modules"], 1)
            self.assertEqual(r.not_scanned_dirs["venv"], 1)
            self.assertEqual(r.not_scanned_dirs["ignored_dir"], 1)

    def test_clean_scan_still_shows_not_scanned_section(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "a.png").write_bytes(b"x")
            r = scan.scan_tree(root, [model("gpt-4o")], D("2026-12-16"))
            self.assertEqual(r.findings, [])
            md = scan.render_markdown(r, Path("data.json"))
            self.assertIn("## Not scanned", md)
            self.assertIn("1 file(s) were seen but not read", md)
            self.assertIn("`.png`", md)
            js = json.loads(scan.render_json(r, Path("data.json")))
            self.assertEqual(js["not_scanned"]["files"], 1)
            self.assertEqual(js["not_scanned"]["by_extension"], {".png": 1})

    def test_cli_writes_not_scanned_to_both_reports(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo = base / "repo"
            build_repo(repo)
            (repo / "logo.png").write_bytes(b"x")
            data = base / "data.json"
            data.write_text(json.dumps({"models": [
                {"id": "tts-1", "shutdown_date": "2027-01-06", "replacement": "r",
                 "source_url": "https://example.test/src", "fetched": "2026-12-16"}]}), encoding="utf-8")
            out = base / "out"
            code, stdout, _ = run_cli(str(repo), "--data", str(data), "--today", "2026-12-16",
                                      "--out-dir", str(out))
            self.assertEqual(code, 1)
            self.assertIn("file(s) not scanned", stdout)
            md = (out / "report.md").read_text(encoding="utf-8")
            js = json.loads((out / "report.json").read_text(encoding="utf-8"))
            self.assertIn("## Not scanned", md)
            self.assertIn("`.png`", md)
            self.assertGreaterEqual(js["not_scanned"]["files"], 1)
            self.assertEqual(js["not_scanned"]["by_extension"][".png"], 1)


class MaskingExtensionTests(unittest.TestCase):
    def test_regression_bearer_token_under_32_chars_was_leaked(self):
        out = scan.mask_secrets("Authorization: Bearer abcDEF123456789012")
        self.assertNotIn("abcDEF123456789012", out)
        self.assertIn("Bearer ****", out)

    def test_bearer_of_nine_chars_masked_eight_not(self):
        self.assertNotIn("123456789", scan.mask_secrets("Bearer 123456789"))
        self.assertEqual(scan.mask_secrets("Bearer 12345678"), "Bearer 12345678")

    def test_aws_access_key_ids_masked(self):
        for key in ["AKIAABCD1234WXYZ5678", "ASIAABCD1234WXYZ5678"]:
            out = scan.mask_secrets(f"aws_key {key} end")
            self.assertNotIn(key, out)
            self.assertNotIn("ABCD1234WXYZ5678", out)

    def test_aws_wrong_length_not_masked(self):
        self.assertEqual(scan.mask_secrets("AKIAABCD1234WXYZ567"), "AKIAABCD1234WXYZ567")

    def test_url_credentials_masked_host_kept(self):
        out = scan.mask_secrets("postgres://admin:s3cr3tpass@db.example.test:5432/app")
        self.assertNotIn("s3cr3tpass", out)
        self.assertNotIn("admin", out)
        self.assertEqual(out, "postgres://****@db.example.test:5432/app")

    def test_url_token_as_user_masked(self):
        self.assertNotIn("ghp_abc123", scan.mask_secrets("https://ghp_abc123@github.test/x"))

    def test_plain_url_untouched(self):
        self.assertEqual(scan.mask_secrets("https://example.test/path"), "https://example.test/path")

    def test_jwt_like_string_masked(self):
        jwt = "eyJ" + "A" * 12 + "." + "B" * 16 + "." + "C" * 16
        out = scan.mask_secrets(f"token={jwt}")
        self.assertNotIn("BBBBBBBBBBBBBBBB", out)
        self.assertNotIn("CCCCCCCCCCCCCCCC", out)
        self.assertIn("****", out)

    def test_key_with_spaces_around_equals_masked(self):
        out = scan.mask_secrets("password = hunter2hunter2")
        self.assertNotIn("hunter2", out)
        self.assertIn("password", out)

    def test_regression_quoted_value_with_spaces_fully_masked(self):
        # Exact failure: only the first word was masked, the rest of the value leaked.
        out = scan.mask_secrets('password = "correct horse battery"')
        for word in ("correct", "horse", "battery"):
            self.assertNotIn(word, out)

    def test_secret_key_variant_masked(self):
        out = scan.mask_secrets("secret_key : 'abc def'")
        self.assertNotIn("abc", out)
        self.assertNotIn("def", out)

    def test_json_token_key_with_spaces_masked(self):
        out = scan.mask_secrets('{"token": "xyz123 abc"}')
        self.assertNotIn("xyz123", out)
        self.assertNotIn("abc", out)

    def test_max_tokens_still_untouched(self):
        self.assertEqual(scan.mask_secrets('"max_tokens": 512'), '"max_tokens": 512')

    def test_report_snippet_hides_bearer_token(self):
        with tempfile.TemporaryDirectory() as td:
            write(Path(td) / "a.sh", 'curl -H "Authorization: Bearer abcDEF123456789012" gpt-4o\n')
            r = scan.scan_tree(Path(td), [model("gpt-4o")], D("2026-12-16"))
            self.assertEqual(len(r.findings), 1)
            self.assertNotIn("abcDEF123456789012", r.findings[0].snippet)


class FailWithinTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.repo = self.base / "repo"
        write(self.repo / "app.py", 'm = "tts-1"\n')
        self.empty = self.base / "empty"
        self.empty.mkdir()
        self.data = self.base / "data.json"
        self.data.write_text(json.dumps({"models": [
            {"id": "tts-1", "shutdown_date": "2027-01-06", "replacement": "r",
             "source_url": "https://example.test/src", "fetched": "2026-12-16"}]}), encoding="utf-8")
        self.out = self.base / "out"

    def tearDown(self):
        self.tmp.cleanup()

    def gate(self, today, *extra, repo=None):
        return run_cli(str(repo or self.repo), "--data", str(self.data), "--today", today,
                       "--out-dir", str(self.out), *extra)

    def test_default_exits_1_for_any_finding(self):
        self.assertEqual(self.gate("2026-12-16")[0], 1)
        self.assertEqual(self.gate("2026-01-01")[0], 1)  # far away still fails by default

    def test_outside_window_exits_0(self):
        code, out, _ = self.gate("2026-12-16", "--fail-within", "7")  # 21 days left
        self.assertEqual(code, 0)
        self.assertIn("CI gate: 0 finding(s)", out)

    def test_regression_exact_boundary_is_inside_window(self):
        # 21 days left on 2026-12-16; DAYS == 21 must fail (inclusive).
        self.assertEqual(self.gate("2026-12-16", "--fail-within", "21")[0], 1)

    def test_inside_window_exits_1(self):
        self.assertEqual(self.gate("2026-12-16", "--fail-within", "30")[0], 1)

    def test_already_retired_exits_1(self):
        self.assertEqual(self.gate("2027-01-10", "--fail-within", "0")[0], 1)

    def test_zero_window_future_finding_passes(self):
        self.assertEqual(self.gate("2026-12-16", "--fail-within", "0")[0], 0)

    def test_no_findings_passes_gate(self):
        self.assertEqual(self.gate("2026-12-16", "--fail-within", "0", repo=self.empty)[0], 0)

    def test_negative_days_is_error(self):
        self.assertEqual(self.gate("2026-12-16", "--fail-within", "-1")[0], 2)

    def test_non_integer_days_is_error(self):
        self.assertEqual(self.gate("2026-12-16", "--fail-within", "soon")[0], 2)


class DocsAndHygieneTests(unittest.TestCase):
    def readme(self):
        return (ROOT / "README.md").read_text(encoding="utf-8")

    def test_readme_documents_limitations_and_freshness(self):
        text = self.readme()
        self.assertIn("Deployment names and aliases are not detected", text)
        self.assertIn("AZURE_OPENAI_DEPLOYMENT", text)
        self.assertIn("Data freshness", text)
        self.assertIn("--fail-within", text)
        self.assertIn("Not scanned", text)

    def test_readme_has_github_actions_example(self):
        text = self.readme()
        self.assertIn("actions/checkout", text)
        self.assertIn("--fail-within", text)

    def test_report_header_shows_source_and_fetched_date(self):
        openai_models = [m for m in scan.load_models(scan.DEFAULT_DATA) if m.provider == "openai"]
        with tempfile.TemporaryDirectory() as td:
            write(Path(td) / "a.py", "m = 'gpt-4o'\n")
            r = scan.scan_tree(Path(td), openai_models, D("2026-12-16"))
        header = "\n".join(scan.render_markdown(r, Path("data.json")).splitlines()[:14])
        self.assertIn("https://developers.openai.com/api/docs/deprecations", header)
        self.assertIn("fetched 2026-12-16", header)

    def test_real_data_source_in_json_report(self):
        models = scan.load_models(scan.DEFAULT_DATA)
        with tempfile.TemporaryDirectory() as td:
            write(Path(td) / "a.py", "m = 'gpt-4o'\n")
            r = scan.scan_tree(Path(td), models, D("2026-12-16"))
        js = json.loads(scan.render_json(r, scan.DEFAULT_DATA))
        self.assertEqual(set(js["data"]["source_urls"]), {
            "https://developers.openai.com/api/docs/deprecations",
            "https://platform.claude.com/docs/en/about-claude/model-deprecations",
            "https://aistudio.google.com/docs/deprecations",
        })
        self.assertEqual(js["data"]["fetched"], ["2026-12-16"])

    def test_license_is_mit_with_required_copyright(self):
        text = (ROOT / "LICENSE").read_text(encoding="utf-8")
        self.assertIn("MIT License", text)
        self.assertIn("Copyright (c) 2026 PITCHTOSHIP (OPC) PRIVATE LIMITED", text)

    def test_gitignore_covers_reports_env_and_caches(self):
        lines = {ln.strip() for ln in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()}
        for entry in ["model-retirement-report/", ".env", ".env.*", "__pycache__/", ".claude/"]:
            self.assertIn(entry, lines)

    def test_changelog_has_current_version(self):
        text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertIn(f"## {scan.TOOL_VERSION}", text)

    def test_offer_is_not_in_public_repo(self):
        self.assertFalse((ROOT / "OFFER.md").exists())
        self.assertNotIn("OFFER", self.readme())

    def test_no_personal_paths_or_private_references(self):
        banned = ["/users/", "/home/", "aryansingh", "payzli", "sealed", "ai_proj", "offer.md",
                  "gstin", "cin:"]
        skip_dirs = {".git", ".claude", "__pycache__", "model-retirement-report"}
        checked = 0
        for p in ROOT.rglob("*"):
            rel = p.relative_to(ROOT)
            if any(part in skip_dirs for part in rel.parts) or not p.is_file():
                continue
            if p.name == "test_scan.py":  # this file names the banned strings on purpose
                continue
            text = p.read_text(encoding="utf-8", errors="ignore").lower()
            checked += 1
            for word in banned:
                self.assertNotIn(word, text, f"{rel} contains {word!r}")
        self.assertGreater(checked, 5)


class ReviewRegressionTests(unittest.TestCase):
    """Defects found in the release review. Each test failed before its fix."""

    # ---- speed on long lines

    def test_regression_long_unbroken_line_does_not_hang(self):
        # Exact failure: a 200 KB line of letters and digits took more than two minutes,
        # because the model-key pattern started with a greedy character class.
        import time
        line = '{"blob": "' + "a1b2c3d4" * 40000 + '", "model": "o1", "m": "gpt-4o"}'
        matcher = scan.build_matcher([model("o1"), model("gpt-4o")])
        t0 = time.monotonic()
        got = [m for _, _, m in scan.find_ids(line, matcher)]
        self.assertEqual(got, ["o1", "gpt-4o"])
        self.assertLess(time.monotonic() - t0, 10)

    def test_regression_masking_long_unbroken_line_does_not_hang(self):
        # Exact failure: each of these 80 KB to 300 KB lines took more than 20 seconds to
        # mask (key-named pattern with an open-ended name prefix, URL pattern at every dot).
        import time
        for run in ("a1b2c3d4" * 10000, "a." * 150000, "pass_a" * 50000, "token_" * 50000):
            line = run + ' password = "hunter2hunter2" gpt-4o'
            t0 = time.monotonic()
            out = scan.mask_secrets(line)
            self.assertLess(time.monotonic() - t0, 10)
            self.assertNotIn("hunter2", out)

    def test_regression_one_masking_pass_per_line(self):
        # Exact failure: a minified line with 3,000 hits was masked 3,000 times (79 s).
        line = ";".join('var a%d={model:"gpt-4o"}' % i for i in range(300)) + "\n"
        calls = []
        real = scan.mask_secrets
        scan.mask_secrets = lambda text: (calls.append(1), real(text))[1]
        try:
            with tempfile.TemporaryDirectory() as td:
                write(Path(td) / "m.js", line + 'const k = "gpt-4o"\n')
                r = scan.scan_tree(Path(td), [model("gpt-4o")], D("2026-12-16"))
        finally:
            scan.mask_secrets = real
        self.assertEqual(len(r.findings), 301)
        self.assertEqual(len(calls), 2)  # one per line with a finding

    def test_model_key_still_matches_with_a_name_prefix(self):
        models = [model("o1"), model("o3")]
        self.assertEqual(ids_in("OPENAI_CHAT_MODEL=o1", models), ["o1"])
        self.assertEqual(ids_in("azure-deployment_name: 'o3'", models), ["o3"])
        self.assertEqual(ids_in("my.default_engine = o1", models), ["o1"])

    def test_regression_data_with_only_short_ids_does_not_crash(self):
        # Exact failure: IndexError "no such group" when the data file had no long id.
        self.assertEqual(ids_in('m = "o1"', [model("o1")]), ["o1"])
        self.assertEqual(ids_in("model: o1", [model("o1")]), ["o1"])
        self.assertEqual(ids_in("x = o1", [model("o1")]), [])
        with tempfile.TemporaryDirectory() as td:
            write(Path(td) / "a.py", 'm = "o1"\n')
            r = scan.scan_tree(Path(td), [model("o1")], D("2026-12-16"))
        self.assertEqual([f.model_id for f in r.findings], ["o1"])

    def test_data_with_only_long_ids(self):
        self.assertEqual(ids_in('m = "gpt-4o"; n = "o1"', [model("gpt-4o")]), ["gpt-4o"])

    def test_regression_short_id_after_a_command_line_flag(self):
        # Exact failure: `codex --model o3 run` gave no finding, because only
        # `key = value` and `key: value` forms counted for short ids.
        models = [model("o1"), model("o3"), model("curie"), model("o3-mini")]
        self.assertEqual(ids_in("codex --model o3 run", models), ["o3"])
        self.assertEqual(ids_in("RUN tool --chat-model o1 --fast", models), ["o1"])
        self.assertEqual(ids_in("az x --deployment-name curie", models), ["curie"])
        self.assertEqual(ids_in("tool -model o1", models), ["o1"])
        self.assertEqual(ids_in("tool --MODEL o1", models), ["o1"])
        self.assertEqual(ids_in('llm --model "o1" -q', models), ["o1"])  # one finding, not two
        self.assertEqual(ids_in("llm --model o3-mini", models), ["o3-mini"])

    def test_flag_form_does_not_widen_to_prose_or_other_flags(self):
        models = [model("o1"), model("o3")]
        for line in ["the model o3 is old", "a - model o3", "tool --models o3", "tool --temperature o1",
                     "tool --model o3x", "tool --model o1.5", "tool -m o1", "pre--model o3"]:
            self.assertEqual(ids_in(line, models), [], line)

    def test_flag_pattern_is_fast_on_long_dash_runs(self):
        import time
        matcher = scan.build_matcher([model("o1")])
        t0 = time.monotonic()
        for line in ("-" * 300000, "-a" * 150000, " -model" * 40000, "--" + "ab-" * 100000):
            scan.find_ids(line, matcher)
        self.assertLess(time.monotonic() - t0, 10)

    # ---- .gitignore negation

    def test_regression_allow_list_gitignore_does_not_hide_the_tree(self):
        # Exact failure: with `*` then `!src/` and `!*.py`, every file counted as
        # gitignored, nothing was read, and the CI gate passed on a retired id.
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as out:
            root = Path(td)
            write(root / ".gitignore", "*\n!src/\n!*.py\n")
            write(root / "src" / "a.py", 'm = "gpt-4o"\n')
            write(root / "src" / "b.js", 'm = "gpt-4o"\n')      # still ignored
            write(root / "other" / "c.py", 'm = "gpt-4o"\n')    # folder still ignored
            r = scan.scan_tree(root, [model("gpt-4o", "2026-12-01")], D("2026-12-16"))
            self.assertEqual([(f.file, f.model_id) for f in r.findings], [("src/a.py", "gpt-4o")])
            self.assertEqual(r.not_scanned_reasons.get("gitignored"), 2)  # .gitignore, b.js
            self.assertEqual(r.not_scanned_dirs, {"other": 1})
            data = root / "other" / "d.json"
            write(data, json.dumps({"models": [{"id": "gpt-4o", "shutdown_date": "2026-12-01",
                                                "replacement": "r", "source_url": "u", "fetched": "f"}]}))
            with contextlib.redirect_stdout(io.StringIO()):
                code = scan.main([td, "--data", str(data), "--today", "2026-12-16",
                                  "--fail-within", "0", "--out-dir", out])
            self.assertEqual(code, 1)

    def test_negation_line_keeps_a_file_and_only_that_file(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            write(root / ".gitignore", "gen_*.py\n! gen_keep.py\ndocs/draft-*\n!docs/draft-final.md\n!src/\n")
            for rel in ("gen_a.py", "gen_keep.py", "docs/draft-1.md", "docs/draft-final.md", "src"):
                write(root / rel, "use gpt-4o\n")  # "src" is a file here: `!src/` is for folders
            r = scan.scan_tree(root, [model("gpt-4o")], D("2026-12-16"))
            self.assertEqual(sorted(f.file for f in r.findings), ["docs/draft-final.md", "gen_keep.py"])
            self.assertEqual(sorted(s["file"] for s in r.skipped), ["docs/draft-1.md", "gen_a.py"])
            self.assertEqual(scan.load_gitignore_keep(root),
                             [("gen_keep.py", False), ("docs/draft-final.md", False), ("src", True)])
            self.assertNotIn(("gen_keep.py", False), scan.load_gitignore(root))

    def test_no_gitignore_means_no_keep_patterns(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(scan.load_gitignore_keep(Path(td)), [])

    # ---- snippet window

    def test_regression_snippet_centres_on_its_own_occurrence(self):
        # Exact failure: every hit on a long line showed the window of the first hit.
        line = 'a = "gpt-4o" ' + "pad " * 100 + ' SECOND_HIT = "gpt-4o" ' + "end " * 100
        second = line.rindex("gpt-4o")
        snip = scan.make_snippet(line, second, second + 6)
        self.assertIn("SECOND_HIT", snip)
        self.assertLessEqual(len(snip), scan.SNIPPET_MAX + 6)

    def test_snippet_window_after_masking_keeps_id_and_hides_secret(self):
        # Masking shortens the line, so the second hit is no longer where it was.
        line = ('m = "gpt-4o"; password = "correct horse battery" ' + "pad " * 80 +
                ' api_key = "abcdefgh12345678" MARK "gpt-4o" ' + "end " * 80)
        second = line.rindex("gpt-4o")
        snip = scan.make_snippet(line, second, second + 6)
        self.assertIn('MARK "gpt-4o"', snip)
        self.assertNotIn("abcdefgh12345678", snip)
        first = line.index("gpt-4o")
        snip = scan.make_snippet(line, first, first + 6)
        self.assertIn('m = "gpt-4o"', snip)
        for leaked in ("correct", "horse", "battery"):
            self.assertNotIn(leaked, snip)

    def test_snippet_reuses_a_supplied_masked_line(self):
        line = '  token = "abc def"; m = "gpt-4o"  '
        start = line.index("gpt-4o")
        masked = scan.mask_secrets(line.strip())
        self.assertEqual(scan.make_snippet(line, start, start + 6, masked),
                         scan.make_snippet(line, start, start + 6))

    # ---- secrets that leaked

    def test_regression_more_key_names_masked_whole(self):
        cases = {
            "docker run -e DB_PASS=p4ssw0rdX -e OPENAI_MODEL=gpt-4o": "p4ssw0rdX",
            'conn = "Server=x;Uid=sa;Pwd=pwdvalue9;"': "pwdvalue9",
            'private_key = "privkeyval7"': "privkeyval7",
            "access_key: acckeyval8 model: gpt-4o": "acckeyval8",
            'credentials = "credval55"': "credval55",
            "credential=credval66": "credval66",
            "PASS=topsecret1": "topsecret1",
            "SECRET_KEY_BASE=basevalue77": "basevalue77",
            "OPENAI_API_KEY_PROD = prodvalue88": "prodvalue88",
            "client_secret_value: 'two words'": "two words",
        }
        for line, secret in cases.items():
            out = scan.mask_secrets(line)
            self.assertNotIn(secret, out, line)
            self.assertIn("****", out, line)

    def test_regression_aws_secret_access_key_masked_whole(self):
        # Exact failure: the first four characters were left in the report.
        secret = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
        out = scan.mask_secrets(f"AWS_SECRET_ACCESS_KEY={secret} MODEL=gpt-4o")
        self.assertEqual(out, "AWS_SECRET_ACCESS_KEY=**** MODEL=gpt-4o")

    def test_regression_escaped_quote_in_value_masked_whole(self):
        out = scan.mask_secrets(r'password = "ab\"cdEFGH"; m = "gpt-4o"')
        self.assertNotIn("cdEFGH", out)
        self.assertIn('"gpt-4o"', out)

    def test_regression_unclosed_quote_masked_to_end_of_line(self):
        out = scan.mask_secrets('password = "abc defgh')
        self.assertNotIn("abc", out)
        self.assertNotIn("defgh", out)

    def test_regression_authorization_header_credential_masked(self):
        out = scan.mask_secrets("Authorization: Basic dXNlcjpwYXNz")
        self.assertEqual(out, "Authorization: Basic ****")
        out = scan.mask_secrets('{"Authorization": "Token abc123"}')
        self.assertNotIn("abc123", out)
        self.assertNotIn("rawvalue1", scan.mask_secrets("authorization=rawvalue1"))

    def test_url_credentials_masked_after_any_scheme_prefix(self):
        out = scan.mask_secrets("jdbc:postgresql://svc:pw12345@db.example.test/app")
        self.assertEqual(out, "jdbc:postgresql://****@db.example.test/app")

    def test_ordinary_words_are_not_treated_as_secret_keys(self):
        for line in ["bypass = True", "compass: north", "max_tokens=512", 'author = "Ann"',
                     'model="gpt-4o"', "passed: 3", "tokens: 12", "see https://example.test/a"]:
            self.assertEqual(scan.mask_secrets(line), line)

    def test_report_files_hide_every_secret_type(self):
        secrets = {
            "sk-proj-Zq8Lw2Xy7Vn4Kd9Tp3Rm6Bh1": 'client = OpenAI(api_key="{}"); m = "gpt-4o"',
            "Q7w8E9r0T1y2U3i4O5p6A7s8D9f0G1h2J3k4L5": 'blob = "{}"; m = "gpt-4o"',
            "abC9xyZ12q": 'h = {{"Authorization": "Bearer {}"}}; m = "gpt-4o"',
            "AKIAIOSFODNN7EXAMPLE": 'aws = "{}"; m = "gpt-4o"',
            "ASIAY34FZKBOKMUTVV7A": 'sts = "{}"; m = "gpt-4o"',
            "hunter2pw": 'db = "postgres://dbadmin:{}@db.example.test:5432/x"; m = "gpt-4o"',
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dBjftJeZ4CVPmB92K27uhbUJU1p1r_wW1g":
                'j = "{}"; m = "gpt-4o"',
            "Tr0ub4dor&3": 'password = "{}"; m = "gpt-4o"',
            "correct horse battery": "password : '{}' ; m = 'gpt-4o'",
            "s3cr3tv4l": "CLIENT_SECRET={} MODEL=gpt-4o",
            "tok_9f8e7d": '{{"token" : "{}", "model": "gpt-4o"}}',
            "k-12345xyz": "x-api-key: {} model: gpt-4o",
            "p4ssw0rdX": "docker run -e DB_PASS={} -e OPENAI_MODEL=gpt-4o img",
        }
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as out:
            write(Path(td) / "s.py", "\n".join(t.format(s) for s, t in secrets.items()) + "\n")
            with contextlib.redirect_stdout(io.StringIO()):
                code = scan.main([td, "--today", "2026-12-16", "--out-dir", out])
            self.assertEqual(code, 1)
            md = (Path(out) / "report.md").read_text(encoding="utf-8")
            js_text = (Path(out) / "report.json").read_text(encoding="utf-8")
            self.assertEqual(json.loads(js_text)["finding_count"], len(secrets))
            for secret in secrets:
                self.assertNotIn(secret, md)
                self.assertNotIn(secret, js_text)
                self.assertNotIn(secret[:8], md)  # at most a short prefix is ever kept

    # ---- UTF-16 text

    def test_regression_utf16_file_with_bom_is_scanned(self):
        # Exact failure: a UTF-16 script was counted as binary and never read.
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "le.ps1").write_bytes('$m = "gpt-4o"\n'.encode("utf-16"))
            (Path(td) / "be.txt").write_bytes(b"\xfe\xff" + 'use gpt-4o\n'.encode("utf-16-be"))
            r = scan.scan_tree(Path(td), [model("gpt-4o")], D("2026-12-16"))
        self.assertEqual(sorted(f.file for f in r.findings), ["be.txt", "le.ps1"])
        self.assertEqual(scan.not_scanned_total(r), 0)

    def test_utf16_without_bom_and_utf32_stay_binary(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "nobom.txt").write_bytes('use gpt-4o\n'.encode("utf-16-le"))
            (Path(td) / "u32.txt").write_bytes('use gpt-4o\n'.encode("utf-32"))
            r = scan.scan_tree(Path(td), [model("gpt-4o")], D("2026-12-16"))
        self.assertEqual(r.findings, [])
        self.assertEqual(r.not_scanned_reasons, {"binary": 2})

    # ---- README accuracy

    def test_every_readme_flag_exists_in_the_cli(self):
        import re
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        # The migration kit section documents migkit.py's own flags; see test_kit_readme_flags.
        readme = readme.split("## Migration kit", 1)[0]
        scan_lines = [ln for ln in readme.splitlines() if "scan.py" in ln or ln.startswith("- `--")]
        flags = set(re.findall(r"(?<![\w-])--[a-z][a-z-]+", "\n".join(scan_lines)))
        self.assertEqual(flags, {"--today", "--data", "--out-dir", "--fail-within",
                                 "--provider", "--ignore-case", "--partner-ids"})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(scan.main(["--help"]), 0)
        for flag in flags:
            self.assertIn(flag, buf.getvalue())

    def test_kit_readme_flags_exist_in_a_kit_command(self):
        import re
        import migkit
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("## Migration kit", readme)
        kit = readme.split("## Migration kit", 1)[1].split("\n## Need help", 1)[0]
        flags = set(re.findall(r"(?<![\w-])--[a-z][a-z-]+", kit))
        self.assertTrue(flags)
        helps = ""
        for command in migkit.COMMANDS:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
                migkit.main([command, "--help"])
            helps += buf.getvalue()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            scan.main(["--help"])
        helps += buf.getvalue() + "--version --help"
        tool = subprocess.run([sys.executable, str(ROOT / "tools" / "azure_data_from_html.py"), "--help"],
                              capture_output=True, text=True, check=True)
        helps += tool.stdout
        missing = sorted(f for f in flags if f not in helps)
        self.assertEqual(missing, [])

    def test_regression_readme_ci_example_passes_on_a_clean_repo(self):
        # Exact failure: the example scanned "." with the scanner checked out inside it,
        # so the scanner's own data file and tests failed every build.
        import re
        import shutil
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        m = re.search(r"run: python3 (\S+) (\S+) --fail-within (\d+) --out-dir (\S+)", readme)
        self.assertIsNotNone(m)
        script, target, days, out_name = m.groups()
        self.assertEqual(script, "scanner/scan.py")
        self.assertNotEqual(target, ".")
        self.assertIn(f"path: {target}", readme)
        self.assertIn("path: scanner", readme)
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            write(ws / target / "app.py", "x = 1\n")
            (ws / "scanner").mkdir()
            for name in ("scan.py", "README.md", "CHANGELOG.md", "LICENSE"):
                shutil.copy(ROOT / name, ws / "scanner" / name)
            shutil.copytree(ROOT / "data", ws / "scanner" / "data")
            shutil.copytree(ROOT / "tests", ws / "scanner" / "tests",
                            ignore=shutil.ignore_patterns("__pycache__"))
            with contextlib.redirect_stdout(io.StringIO()):
                code = scan.main([str(ws / target), "--fail-within", days,
                                  "--out-dir", str(ws / out_name), "--today", "2026-12-16"])
            self.assertEqual(code, 0)
            # The layout the old example used: the scanner inside the scanned folder.
            with contextlib.redirect_stdout(io.StringIO()):
                inside = scan.main([str(ws), "--fail-within", days,
                                    "--out-dir", str(ws / out_name), "--today", "2026-12-16"])
            self.assertEqual(inside, 1)

    def test_readme_warns_about_scanning_the_scanner(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("outside the folder you scan", readme)


def real_models():
    return scan.load_models(scan.DEFAULT_DATA)


OPENAI_URL = "https://developers.openai.com/api/docs/deprecations"
ANTHROPIC_URL = "https://platform.claude.com/docs/en/about-claude/model-deprecations"
GOOGLE_URL = "https://aistudio.google.com/docs/deprecations"


class ProviderDataTests(unittest.TestCase):
    def test_counts_per_provider(self):
        counts: dict[str, int] = {}
        for m in real_models():
            counts[m.provider] = counts.get(m.provider, 0) + 1
        self.assertEqual(counts, {"openai": 173, "anthropic": 23, "google": 58})

    def test_every_entry_is_complete(self):
        for m in real_models():
            self.assertIn(m.provider, scan.PROVIDERS, m.id)
            self.assertTrue(m.replacement, m.id)
            self.assertTrue(m.source_url.startswith("https://"), m.id)
            self.assertEqual(m.fetched, "2026-12-16", m.id)

    def test_source_url_per_provider(self):
        urls: dict[str, set] = {}
        for m in real_models():
            urls.setdefault(m.provider, set()).add(m.source_url)
        self.assertEqual(urls, {"openai": {OPENAI_URL}, "anthropic": {ANTHROPIC_URL},
                                "google": {GOOGLE_URL}})

    def test_every_provider_has_a_fetch_note(self):
        raw = json.loads(scan.DEFAULT_DATA.read_text(encoding="utf-8"))
        self.assertEqual(set(raw["provider_notes"]), set(scan.PROVIDERS))
        for p in scan.PROVIDERS:
            self.assertTrue(raw["provider_notes"][p].strip(), p)
        for p in ("anthropic", "google"):
            self.assertIn("2026-12-16", raw["provider_notes"][p], p)

    def test_anthropic_dated_rows(self):
        by = {m.id: m for m in real_models()}
        opus = by["claude-opus-4-5-20251101"]
        self.assertEqual((opus.shutdown_date, opus.notice_date, opus.replacement),
                         (D("2027-01-22"), "2026-11-23", "claude-opus-5-5"))
        self.assertEqual(by["claude-3-haiku-20240307"].shutdown_date, D("2026-04-20"))
        self.assertEqual(by["claude-2.0"].shutdown_date, D("2025-07-21"))
        self.assertEqual(by["claude-opus-4-5"].shutdown_date, D("2027-01-22"))  # undated alias

    def test_google_dated_rows(self):
        by = {m.id: m for m in real_models()}
        self.assertEqual(by["gemini-4-argon"].shutdown_date, D("2026-12-15"))
        self.assertEqual(by["gemini-2.0-flash-001"].shutdown_date, D("2026-06-01"))
        self.assertEqual(by["gemini-2.0-flash-001"].replacement, "gemini-3.6-flash")
        self.assertEqual(by["embedding-001"].shutdown_date, D("2025-10-30"))
        self.assertIsNone(by["gemini-4-argon"].notice_date)  # the page gives no notice dates

    def test_undated_or_unannounced_models_are_left_out(self):
        ids = {m.id for m in real_models()}
        for mid in ["claude-mythos-preview", "claude-fable-5", "claude-opus-4-8",
                    "gemini-3.5-flash", "gemini-3.7-flash"]:
            self.assertNotIn(mid, ids)

    def test_record_without_provider_loads_as_openai(self):
        obj = {"models": [{"id": "tts-1", "shutdown_date": "2027-01-06", "replacement": "r",
                           "source_url": "u", "fetched": "f"}]}
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "d.json"
            p.write_text(json.dumps(obj), encoding="utf-8")
            self.assertEqual(scan.load_models(p)[0].provider, "openai")

    def test_provider_must_be_text(self):
        obj = {"models": [{"id": "tts-1", "provider": 5, "shutdown_date": "2027-01-06",
                           "replacement": "r", "source_url": "u", "fetched": "f"}]}
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "d.json"
            p.write_text(json.dumps(obj), encoding="utf-8")
            with self.assertRaises(scan.ToolError):
                scan.load_models(p)

    def test_provider_summary_counts_ids_and_urls(self):
        rows = {p["provider"]: p for p in scan.provider_summary(real_models())}
        self.assertEqual(rows["anthropic"]["ids"], 23)
        self.assertEqual(rows["anthropic"]["source_urls"], [ANTHROPIC_URL])
        self.assertEqual(rows["google"]["fetched"], ["2026-12-16"])


class ProviderFindingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "repo"
        write(self.root / "app.py", 'a = "gpt-4o"\nb = "claude-sonnet-4-20250514"\n'
                                    'c = "gemini-2.0-flash-001"\n')

    def tearDown(self):
        self.tmp.cleanup()

    def scan(self):
        return scan.scan_tree(self.root, real_models(), D("2026-12-16"))

    def test_one_finding_per_provider(self):
        r = self.scan()
        self.assertEqual(sorted((f.model_id, f.provider) for f in r.findings), [
            ("claude-sonnet-4-20250514", "anthropic"),
            ("gemini-2.0-flash-001", "google"),
            ("gpt-4o", "openai"),
        ])

    def test_finding_carries_its_provider_source_and_status(self):
        by = {f.model_id: f for f in self.scan().findings}
        self.assertEqual(by["gemini-2.0-flash-001"].source_url, GOOGLE_URL)
        self.assertEqual(by["claude-sonnet-4-20250514"].status, "already retired")
        self.assertEqual(by["gpt-4o"].source_url, OPENAI_URL)

    def test_summary_has_provider(self):
        summary = {g["model_id"]: g["provider"] for g in scan.summarise(self.scan())}
        self.assertEqual(summary, {"gpt-4o": "openai", "claude-sonnet-4-20250514": "anthropic",
                                   "gemini-2.0-flash-001": "google"})

    def test_markdown_header_and_tables_show_provider(self):
        md = scan.render_markdown(self.scan(), scan.DEFAULT_DATA)
        self.assertIn(f"  - anthropic: {ANTHROPIC_URL}, fetched 2026-12-16", md)
        self.assertIn(f"  - google: {GOOGLE_URL}, fetched 2026-12-16", md)
        self.assertIn("| `claude-sonnet-4-20250514` | anthropic |", md)
        self.assertIn("| `gemini-2.0-flash-001` | google |", md)

    def test_json_findings_include_provider(self):
        js = json.loads(scan.render_json(self.scan(), scan.DEFAULT_DATA))
        self.assertEqual({f["provider"] for f in js["findings"]}, {"openai", "anthropic", "google"})


class SnapshotIdTests(unittest.TestCase):
    """A longer ID must never also report the shorter ID it starts with."""

    def setUp(self):
        self.models = real_models()
        self.matcher = scan.build_matcher(self.models)

    def ids(self, line):
        return [m for _, _, m in scan.find_ids(line, self.matcher)]

    def test_every_id_matches_only_itself(self):
        for m in self.models:
            with self.subTest(id=m.id):
                self.assertEqual(self.ids(f'm = "{m.id}"'), [m.id])
                if len(m.id) >= scan.SHORT_ID_LEN and m.id not in scan.LEGACY_SHORT_IDS:
                    self.assertEqual(self.ids(f"use {m.id} now"), [m.id])

    def test_dated_claude_id_and_alias(self):
        self.assertEqual(self.ids('x = "claude-opus-4-5-20251101"'), ["claude-opus-4-5-20251101"])
        self.assertEqual(self.ids('x = "claude-opus-4-5"'), ["claude-opus-4-5"])
        self.assertEqual(self.ids("claude-sonnet-4-5-20250929 claude-sonnet-4-5"),
                         ["claude-sonnet-4-5-20250929", "claude-sonnet-4-5"])
        self.assertEqual(self.ids("claude-opus-4-5-2025"), [])  # not an ID

    def test_gemini_and_embedding_prefixes(self):
        self.assertEqual(self.ids('"gemini-2.0-flash-001"'), ["gemini-2.0-flash-001"])
        self.assertEqual(self.ids('"gemini-2.0-flash"'), ["gemini-2.0-flash"])
        self.assertEqual(self.ids('"gemini-2.5-pro-preview-03-25"'), ["gemini-2.5-pro-preview-03-25"])
        self.assertEqual(self.ids('"gemini-embedding-001"'), ["gemini-embedding-001"])
        self.assertEqual(self.ids("gemini-embedding-001 and embedding-001"),
                         ["gemini-embedding-001", "embedding-001"])

    def test_dotted_ids_are_not_cut_short(self):
        self.assertEqual(self.ids('"claude-2.1"'), ["claude-2.1"])
        self.assertEqual(self.ids("claude-2.0.1"), [])


class ProviderFilterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.repo = self.base / "repo"
        write(self.repo / "app.py", 'a = "gpt-4o"\nb = "claude-sonnet-4-20250514"\n'
                                    'c = "gemini-2.0-flash-001"\n')
        self.out = self.base / "out"

    def tearDown(self):
        self.tmp.cleanup()

    def run_report(self, *extra):
        code, _, err = run_cli(str(self.repo), "--today", "2026-12-16",
                               "--out-dir", str(self.out), *extra)
        js = json.loads((self.out / "report.json").read_text(encoding="utf-8"))
        return code, js, err

    @staticmethod
    def providers_found(js):
        return sorted({f["provider"] for f in js["findings"]})

    def test_default_searches_every_provider(self):
        code, js, _ = self.run_report()
        self.assertEqual(code, 1)
        self.assertEqual(self.providers_found(js), ["anthropic", "google", "openai"])

    def test_each_provider_filter(self):
        for prov in scan.PROVIDERS:
            with self.subTest(provider=prov):
                code, js, _ = self.run_report("--provider", prov)
                self.assertEqual(code, 1)
                self.assertEqual(self.providers_found(js), [prov])
                self.assertEqual(js["finding_count"], 1)

    def test_provider_argument_is_not_case_sensitive(self):
        _, js, _ = self.run_report("--provider", "Google")
        self.assertEqual(self.providers_found(js), ["google"])

    def test_unknown_provider_is_an_error(self):
        code, _, err = run_cli(str(self.repo), "--provider", "mistral", "--out-dir", str(self.out))
        self.assertEqual(code, 2)

    def test_provider_with_no_ids_in_data_is_an_error(self):
        data = self.base / "openai_only.json"
        data.write_text(json.dumps({"models": [{"id": "tts-1", "shutdown_date": "2027-01-06",
                                                "replacement": "r", "source_url": "u",
                                                "fetched": "f"}]}), encoding="utf-8")
        code, _, err = run_cli(str(self.repo), "--data", str(data), "--provider", "google",
                               "--out-dir", str(self.out))
        self.assertEqual(code, 2)
        self.assertIn("no model IDs for provider google", err)

    def test_provider_filter_recorded_in_report_header(self):
        self.run_report("--provider", "anthropic")
        md = (self.out / "report.md").read_text(encoding="utf-8")
        self.assertIn("- Provider filter: anthropic", md)


class IgnoreCaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.root = self.base / "repo"
        write(self.root / "app.py", 'a = "GPT-4O"\nb = "CLAUDE-SONNET-4-20250514"\n'
                                    'c = OPENAI_MODEL=O1\n')
        self.out = self.base / "out"

    def tearDown(self):
        self.tmp.cleanup()

    def test_default_is_case_sensitive(self):
        r = scan.scan_tree(self.root, real_models(), D("2026-12-16"))
        self.assertEqual(r.findings, [])

    def test_ignore_case_maps_matches_to_data_ids(self):
        r = scan.scan_tree(self.root, real_models(), D("2026-12-16"), ignore_case=True)
        self.assertEqual(sorted(f.model_id for f in r.findings),
                         ["claude-sonnet-4-20250514", "gpt-4o", "o1"])
        self.assertEqual({f.snippet for f in r.findings if f.model_id == "gpt-4o"}, {'a = "GPT-4O"'})

    def test_ignore_case_keeps_word_boundaries(self):
        write(self.root / "b.py", 'x = "XGPT-4O-MINI-X"\n')
        r = scan.scan_tree(self.root, real_models(), D("2026-12-16"), ignore_case=True)
        self.assertFalse(any(f.file == "b.py" for f in r.findings))

    def test_ignore_case_snapshot_is_its_own_id(self):
        write(self.root / "c.py", 'k = "GPT-4O-mini-2024-07-18"\n')
        r = scan.scan_tree(self.root, real_models(), D("2026-12-16"), ignore_case=True)
        self.assertEqual([f.model_id for f in r.findings if f.file == "c.py"],
                         ["gpt-4o-mini-2024-07-18"])

    def test_ids_differing_only_by_case_are_an_error_with_the_flag(self):
        models = [model("gpt-4o"), model("GPT-4O")]
        with self.assertRaises(scan.ToolError):
            scan.scan_tree(self.root, models, D("2026-12-16"), ignore_case=True)
        scan.scan_tree(self.root, models, D("2026-12-16"))  # fine without the flag

    def test_cli_flag_and_report_header(self):
        code_default, _, _ = run_cli(str(self.root), "--today", "2026-12-16", "--out-dir", str(self.out))
        self.assertEqual(code_default, 0)
        code_ci, _, _ = run_cli(str(self.root), "--today", "2026-12-16", "--out-dir", str(self.out),
                                "--ignore-case")
        self.assertEqual(code_ci, 1)
        md = (self.out / "report.md").read_text(encoding="utf-8")
        self.assertIn("- Matching: case-insensitive (--ignore-case)", md)


class OpenAIOnlyRegressionTests(unittest.TestCase):
    """An OpenAI-only tree with a schema v1 data file: the JSON keeps every field.
    The one addition is the provider field."""

    FINDING_KEYS = ["file", "line", "snippet", "model_id", "shutdown_date", "days_left",
                    "status", "replacement", "source_url"]
    SUMMARY_KEYS = ["model_id", "shutdown_date", "days_left", "status", "replacement",
                    "occurrences", "files"]
    TOP_KEYS = {"tool_version", "scanned_root", "today", "data_file", "data", "files_scanned",
                "finding_count", "summary", "findings", "not_scanned", "skipped", "errors"}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.repo = self.base / "repo"
        write(self.repo / "app.py", 'MODEL = "tts-1"\nOLD = "gpt-4o"\nOLD2 = "gpt-4o"\n')
        self.data = self.base / "v1.json"
        src = {"schema_version": 1, "provider": "openai", "source_url": OPENAI_URL,
               "fetched": "2026-12-16", "fetch_note": "old note", "models": [
                   {"id": "tts-1", "shutdown_date": "2027-01-06", "notice_date": "2026-10-01",
                    "replacement": "gpt-realtime-2.1-mini", "section": "upcoming",
                    "source_url": OPENAI_URL, "fetched": "2026-12-16"},
                   {"id": "gpt-4o", "shutdown_date": "2027-01-14", "notice_date": "2026-10-14",
                    "replacement": "gpt-6-luna", "section": "upcoming",
                    "source_url": OPENAI_URL, "fetched": "2026-12-16"}]}
        self.data.write_text(json.dumps(src), encoding="utf-8")
        self.out = self.base / "out"

    def tearDown(self):
        self.tmp.cleanup()

    def report(self, *extra):
        code, _, _ = run_cli(str(self.repo), "--data", str(self.data), "--today", "2026-12-16",
                             "--out-dir", str(self.out), *extra)
        return code, json.loads((self.out / "report.json").read_text(encoding="utf-8"))

    def test_findings_keep_old_fields_and_add_provider(self):
        code, js = self.report()
        self.assertEqual(code, 1)
        self.assertEqual(js["finding_count"], 3)
        for f in js["findings"]:
            self.assertEqual(list(f.keys()), self.FINDING_KEYS + ["provider"])
        self.assertEqual(js["findings"][0], {
            "file": "app.py", "line": 1, "snippet": 'MODEL = "tts-1"', "model_id": "tts-1",
            "shutdown_date": "2027-01-06", "days_left": 21, "status": "upcoming",
            "replacement": "gpt-realtime-2.1-mini", "source_url": OPENAI_URL, "provider": "openai",
        })

    def test_summary_keeps_old_fields_and_adds_provider(self):
        _, js = self.report()
        self.assertEqual(list(js["summary"][0].keys()), self.SUMMARY_KEYS + ["provider"])
        self.assertEqual(js["summary"][0]["provider"], "openai")
        self.assertEqual(js["summary"][1]["occurrences"], 2)

    def test_top_level_keys_and_data_section_unchanged(self):
        _, js = self.report()
        self.assertEqual(set(js.keys()), self.TOP_KEYS)
        self.assertEqual(js["data"], {"source_urls": [OPENAI_URL], "fetched": ["2026-12-16"]})

    def test_provider_openai_gives_the_same_findings(self):
        _, default = self.report()
        _, filtered = self.report("--provider", "openai")
        self.assertEqual(default["findings"], filtered["findings"])
        self.assertEqual(default["summary"], filtered["summary"])

    def test_real_data_default_output_for_openai_tree_has_same_findings(self):
        # The full data file with its three providers finds the same OpenAI IDs as before.
        code, _, _ = run_cli(str(self.repo), "--today", "2026-12-16", "--out-dir", str(self.out))
        js = json.loads((self.out / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(code, 1)
        self.assertEqual({f["model_id"] for f in js["findings"]}, {"gpt-4o", "tts-1"})
        self.assertEqual({f["provider"] for f in js["findings"]}, {"openai"})


# ---------------------------------------------------------------- release-gate review

# Read from the pages' own Markdown versions on 2026-12-16 (not from the data file).
# Anthropic: id -> (notice date, retirement date). Google: id -> shutdown date.
ANTHROPIC_PAGE = {
    "claude-opus-4-5-20251101": ("2026-11-23", "2027-01-22"),
    "claude-opus-4-5": ("2026-11-23", "2027-01-22"),
    "claude-sonnet-4-5-20250929": ("2026-09-30", "2026-11-30"),
    "claude-sonnet-4-5": ("2026-09-30", "2026-11-30"),
    "claude-opus-4-1-20250805": ("2026-06-05", "2026-08-05"),
    "claude-sonnet-4-20250514": ("2026-04-14", "2026-06-15"),
    "claude-opus-4-20250514": ("2026-04-14", "2026-06-15"),
    "claude-3-haiku-20240307": ("2026-02-19", "2026-04-20"),
    "claude-3-5-haiku-20241022": ("2025-12-19", "2026-02-19"),
    "claude-3-7-sonnet-20250219": ("2025-10-28", "2026-02-19"),
    "claude-3-5-sonnet-20240620": ("2025-08-13", "2025-10-28"),
    "claude-3-5-sonnet-20241022": ("2025-08-13", "2025-10-28"),
    "claude-3-opus-20240229": ("2025-06-30", "2026-01-05"),
    "claude-2.0": ("2025-01-21", "2025-07-21"),
    "claude-2.1": ("2025-01-21", "2025-07-21"),
    "claude-3-sonnet-20240229": ("2025-01-21", "2025-07-21"),
    "claude-1.0": ("2024-09-04", "2024-11-06"),
    "claude-1.1": ("2024-09-04", "2024-11-06"),
    "claude-1.2": ("2024-09-04", "2024-11-06"),
    "claude-1.3": ("2024-09-04", "2024-11-06"),
    "claude-instant-1.0": ("2024-09-04", "2024-11-06"),
    "claude-instant-1.1": ("2024-09-04", "2024-11-06"),
    "claude-instant-1.2": ("2024-09-04", "2024-11-06"),
}
GOOGLE_PAGE = {
    "gemini-4-argon": "2026-12-15",
    "gemini-3.1-flash-lite": "2027-05-07",
    "gemini-3.1-flash-tts-preview": "2026-12-18",
    "gemini-3-pro-preview": "2026-03-09",
    "gemini-3.1-flash-lite-preview": "2026-05-25",
    "gemini-2.5-pro": "2026-12-01",
    "gemini-2.5-computer-use-preview-10-2025": "2026-07-28",
    "gemini-2.5-pro-preview-03-25": "2025-12-02",
    "gemini-2.5-pro-preview-05-06": "2025-12-02",
    "gemini-2.5-pro-preview-06-05": "2025-12-02",
    "gemini-2.5-flash": "2026-12-01",
    "gemini-2.5-flash-lite-preview-09-2025": "2026-03-31",
    "gemini-2.5-flash-preview-05-20": "2025-11-18",
    "gemini-2.5-flash-preview-09-2025": "2026-02-17",
    "gemini-2.0-flash": "2026-06-01",
    "gemini-2.0-flash-001": "2026-06-01",
    "gemini-2.0-flash-lite": "2026-06-01",
    "gemini-2.0-flash-lite-001": "2026-06-01",
    "gemini-2.0-flash-lite-preview": "2025-12-09",
    "gemini-2.0-flash-lite-preview-02-05": "2025-12-09",
    "gemini-2.5-flash-native-audio-preview-12-2025": "2027-03-31",
    "gemini-live-2.5-flash-preview": "2025-12-09",
    "gemini-2.0-flash-live-001": "2025-12-09",
    "gemini-2.5-flash-preview-tts": "2026-12-18",
    "gemini-2.5-pro-preview-tts": "2026-12-18",
    "gemini-embedding-001": "2028-05-14",
    "gemini-embedding-2-preview": "2026-11-06",
    "text-embedding-004": "2026-01-14",
    "embedding-001": "2025-10-30",
    "embedding-gecko-001": "2025-10-30",
    "gemini-embedding-exp": "2025-10-30",
    "gemini-embedding-exp-03-07": "2025-10-30",
    "gemini-2.5-flash-image": "2027-03-15",
    "gemini-3.1-flash-image-preview": "2026-06-25",
    "gemini-3-pro-image-preview": "2026-06-25",
    "gemini-2.5-flash-image-preview": "2026-01-15",
    "gemini-2.0-flash-preview-image-generation": "2025-11-14",
    "imagen-4.0-generate-001": "2026-08-17",
    "imagen-4.0-ultra-generate-001": "2026-08-17",
    "imagen-4.0-fast-generate-001": "2026-08-17",
    "imagen-4.0-generate-preview-06-06": "2026-02-17",
    "imagen-4.0-ultra-generate-preview-06-06": "2026-02-17",
    "imagen-3.0-generate-002": "2025-11-10",
    "veo-3.1-lite-generate-preview": "2026-10-22",
    "veo-3.1-generate-preview": "2026-10-22",
    "veo-3.1-fast-generate-preview": "2026-10-22",
    "veo-3.0-generate-001": "2026-06-30",
    "veo-3.0-fast-generate-001": "2026-06-30",
    "veo-2.0-generate-001": "2026-06-30",
    "veo-3.0-generate-preview": "2025-11-12",
    "veo-3.0-fast-generate-preview": "2025-11-12",
    "gemini-omni-1.1-flash": "2026-12-10",
    "gemini-omni-flash-preview": "2026-10-22",
    "lyria-realtime-exp": "2026-12-15",
    "gemini-robotics-er-1.6-preview": "2026-08-31",
    "gemini-robotics-er-1.5-preview": "2026-04-30",
    "deep-research-pro-preview-12-2025": "2026-10-23",
    "antigravity-preview-05-2026": "2026-10-05",
}


class PageCheckedDataTests(unittest.TestCase):
    """Every Anthropic and Google row, against tables read from the pages themselves."""

    def test_anthropic_rows_match_the_page(self):
        got = {m.id: (m.notice_date, m.shutdown_date.isoformat())
               for m in real_models() if m.provider == "anthropic"}
        self.assertEqual(got, ANTHROPIC_PAGE)

    def test_google_rows_match_the_page(self):
        rows = [m for m in real_models() if m.provider == "google"]
        self.assertEqual({m.id: m.shutdown_date.isoformat() for m in rows}, GOOGLE_PAGE)
        self.assertTrue(all(m.notice_date is None for m in rows))

    def test_section_agrees_with_the_fetch_date(self):
        for m in real_models():
            if m.provider in ("anthropic", "google"):
                want = "past" if m.shutdown_date < D(m.fetched) else "upcoming"
                self.assertEqual(m.section, want, m.id)

    def test_notes_and_docs_do_not_say_the_data_is_unchecked(self):
        raw = json.loads(scan.DEFAULT_DATA.read_text(encoding="utf-8"))
        texts = [raw["provider_notes"]["anthropic"], raw["provider_notes"]["google"],
                 (ROOT / "README.md").read_text(encoding="utf-8"),
                 (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")]
        for text in texts:
            self.assertNotIn("not yet re-checked", text)
            self.assertNotIn("yet been re-checked", text)
        self.assertIn("earliest possible", raw["provider_notes"]["google"])


class AdversarialMatchingTests(unittest.TestCase):
    """Aliases, longer names, partner-platform spellings, and the two new flags together."""

    def setUp(self):
        self.models = real_models()

    def ids(self, line, ignore_case=False, provider=None):
        models = [m for m in self.models if provider in (None, m.provider)]
        by = {m.id.lower(): m.id for m in models}
        found = scan.find_ids(line, scan.build_matcher(models, ignore_case))
        return [by[mid.lower()] if ignore_case else mid for _, _, mid in found]

    def test_alias_and_dated_id_on_one_line(self):
        self.assertEqual(self.ids('a="claude-opus-4-5"; b="claude-opus-4-5-20251101"'),
                         ["claude-opus-4-5", "claude-opus-4-5-20251101"])

    def test_id_inside_a_longer_name_is_not_reported(self):
        # gemini-2.5-flash-lite is not deprecated; the others are not IDs at all.
        line = ("gemini-2.5-flash-lite gemini-2.5-flash-preview-04-17 claude-opus-4-5-20251101-beta "
                "my-claude-2.1 claude-2.10 gemini-2.0-flash-0019 text-embedding-0040")
        self.assertEqual(self.ids(line), [])
        self.assertEqual(self.ids(line, ignore_case=True), [])

    def test_bedrock_ids_are_not_reported(self):
        line = ("anthropic.claude-3-haiku-20240307-v1:0 us.anthropic.claude-sonnet-4-5-20250929-v1:0 "
                "arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-opus-4-5-20251101-v1:0")
        self.assertEqual(self.ids(line), [])

    def test_vertex_at_ids_match_only_through_an_undated_alias(self):
        self.assertEqual(self.ids("claude-3-haiku@20240307"), [])
        self.assertEqual(self.ids("claude-opus-4-5@20251101 claude-sonnet-4-5@20250929"),
                         ["claude-opus-4-5", "claude-sonnet-4-5"])

    def test_provider_prefixes_and_resource_paths(self):
        self.assertEqual(self.ids("anthropic/claude-3-haiku-20240307 gemini/gemini-2.0-flash"),
                         ["claude-3-haiku-20240307", "gemini-2.0-flash"])
        self.assertEqual(
            self.ids("publishers/google/models/gemini-2.0-flash-001:generateContent models/gemini-2.5-pro"),
            ["gemini-2.0-flash-001", "gemini-2.5-pro"])

    def test_underscore_spellings_are_not_ids(self):
        self.assertEqual(self.ids("claude_opus_4_5 CLAUDE_2_1 gemini-2.5-pro_latest x-gemini-2.5-pro",
                                  ignore_case=True), [])

    def test_provider_filter_on_a_mixed_line(self):
        line = "gpt-4o-mini claude-2.1 gemini-2.5-pro text-embedding-004 text-embedding-ada-002"
        # text-embedding-ada-002 is not on the OpenAI page, so no provider reports it.
        self.assertEqual(self.ids(line, provider="openai"), ["gpt-4o-mini"])
        self.assertEqual(self.ids(line, provider="anthropic"), ["claude-2.1"])
        self.assertEqual(self.ids(line, provider="google"), ["gemini-2.5-pro", "text-embedding-004"])

    def test_ignore_case_with_provider_filter(self):
        line = "CLAUDE-2.1 GEMINI-2.5-PRO GPT-4O-MINI Claude-Opus-4-5-20251101"
        self.assertEqual(self.ids(line, ignore_case=True, provider="anthropic"),
                         ["claude-2.1", "claude-opus-4-5-20251101"])
        self.assertEqual(self.ids(line, provider="anthropic"), [])
        self.assertEqual(self.ids(line, ignore_case=True),
                         ["claude-2.1", "gemini-2.5-pro", "gpt-4o-mini", "claude-opus-4-5-20251101"])

    def test_ignore_case_also_applies_to_quoted_short_ids(self):
        # Documented in the README: a quoted name such as "Ada" is reported with the flag.
        self.assertEqual(self.ids('name = "Ada"'), [])
        self.assertEqual(self.ids('name = "Ada"', ignore_case=True), ["ada"])
        self.assertEqual(self.ids("x = Ada", ignore_case=True), [])

    def test_no_real_ids_differ_only_by_case(self):
        lowered = [m.id.lower() for m in self.models]
        self.assertEqual(len(lowered), len(set(lowered)))


class IgnoreCaseLookAlikeTests(unittest.TestCase):
    """re.IGNORECASE folds a few non-ASCII letters onto ASCII ones. That text is not an ID,
    and it used to end the run with a KeyError."""

    LINES = ('a = "gemini-2.0-fla\u017fh"\n'          # long s
             'b = "claude-\u0131nstant-1.2"\n'         # dotless i
             'c = "CLAUDE-\u0130NSTANT-1.2"\n'         # dotted capital I
             'd = "gpt-4o-mini"\n')

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.root = self.base / "repo"
        write(self.root / "app.py", self.LINES)
        self.out = self.base / "out"

    def tearDown(self):
        self.tmp.cleanup()

    def test_look_alike_letters_are_skipped_not_fatal(self):
        r = scan.scan_tree(self.root, real_models(), D("2026-12-16"), ignore_case=True)
        self.assertEqual([(f.model_id, f.line) for f in r.findings], [("gpt-4o-mini", 4)])

    def test_cli_does_not_crash(self):
        code, out, err = run_cli(str(self.root), "--today", "2026-12-16", "--out-dir", str(self.out),
                                 "--ignore-case")
        self.assertEqual(code, 1)
        self.assertNotIn("Traceback", err)
        js = json.loads((self.out / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(js["finding_count"], 1)

    def test_only_look_alikes_is_a_clean_run(self):
        write(self.root / "app.py", 'a = "gemini-2.0-fla\u017fh"\n')
        code, _, _ = run_cli(str(self.root), "--today", "2026-12-16", "--out-dir", str(self.out),
                             "--ignore-case")
        self.assertEqual(code, 0)


class ReportCaveatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.repo = self.base / "repo"
        write(self.repo / "app.py", 'a = "gpt-4o"\nc = "gemini-2.5-flash-image"\n')
        self.out = self.base / "out"

    def tearDown(self):
        self.tmp.cleanup()

    def markdown(self, *extra):
        run_cli(str(self.repo), "--today", "2026-12-16", "--out-dir", str(self.out), *extra)
        return (self.out / "report.md").read_text(encoding="utf-8")

    def test_google_note_when_google_ids_are_searched(self):
        for extra in ((), ("--provider", "google")):
            md = self.markdown(*extra)
            self.assertIn("Google lists the earliest possible shutdown date", md)
            self.assertIn("not Vertex AI", md)

    def test_no_google_note_for_other_providers(self):
        for prov in ("openai", "anthropic"):
            md = self.markdown("--provider", prov)
            self.assertNotIn("Google lists", md)
            self.assertIn("Partner platforms (Amazon Bedrock, Vertex AI) set their own schedules", md)

    def test_json_source_urls_follow_the_provider_filter(self):
        run_cli(str(self.repo), "--today", "2026-12-16", "--out-dir", str(self.out))
        js = json.loads((self.out / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(js["data"]["source_urls"], sorted([OPENAI_URL, ANTHROPIC_URL, GOOGLE_URL]))
        run_cli(str(self.repo), "--today", "2026-12-16", "--out-dir", str(self.out), "--provider", "openai")
        js = json.loads((self.out / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(js["data"]["source_urls"], [OPENAI_URL])

    def test_readme_states_the_same_caveats(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for phrase in ("earliest possible dates", "Vertex AI has its own schedule",
                       "anthropic.claude-3-haiku-20240307-v1:0", "claude-opus-4-5@20251101",
                       '`"Ada"`', "`data.source_urls` lists the source page of every provider"):
            self.assertIn(phrase, readme)

    def test_readme_names_the_rerouted_gemini_ids(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        ids = {m.id for m in real_models() if m.provider == "google"}
        for mid in ("gemini-4-argon", "gemini-2.5-pro", "gemini-2.5-flash",
                    "gemini-embedding-2-preview", "gemini-omni-1.1-flash"):
            self.assertIn(f"`{mid}`", readme)
            self.assertIn(mid, ids)


PARTNER_NOTE_TEXT = "partner platform spelling: the partner sets its own retirement date"


def partner_findings(text, partner=True, ignore_case=False, name="app.py"):
    """Scan one file of `text` with the real data and return (model_id, note, snippet)."""
    with tempfile.TemporaryDirectory() as td:
        write(Path(td) / name, text)
        r = scan.scan_tree(Path(td), real_models(), D("2026-12-16"),
                           ignore_case=ignore_case, partner_ids=partner)
    return [(f.model_id, f.note, f.snippet) for f in r.findings]


class PartnerIdTests(unittest.TestCase):
    """--partner-ids: Bedrock and Vertex AI spellings of Anthropic IDs."""

    def test_bedrock_plain_spelling(self):
        got = partner_findings('model = "anthropic.claude-3-haiku-20240307-v1:0"\n')
        self.assertEqual([(m, n) for m, n, _ in got], [("claude-3-haiku-20240307", PARTNER_NOTE_TEXT)])

    def test_bedrock_region_prefixes(self):
        for prefix in ("us.", "eu.", "apac.", "global.", "jp.", "au.", "us-gov."):
            got = partner_findings(f'm = "{prefix}anthropic.claude-3-5-haiku-20241022-v1:0"\n')
            self.assertEqual([m for m, _, _ in got], ["claude-3-5-haiku-20241022"], prefix)
            self.assertEqual(got[0][1], PARTNER_NOTE_TEXT, prefix)

    def test_bedrock_inside_arns(self):
        arns = [
            "arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-3-haiku-20240307-v1:0",
            "arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-3-haiku-20240307-v1:0",
        ]
        for arn in arns:
            got = partner_findings(f'profile_arn = "{arn}"\n')
            self.assertEqual([m for m, _, _ in got], ["claude-3-haiku-20240307"], arn)

    def test_vertex_spelling(self):
        got = partner_findings('model = "claude-3-haiku@20240307"\n')
        self.assertEqual([(m, n) for m, n, _ in got], [("claude-3-haiku-20240307", PARTNER_NOTE_TEXT)])

    def test_vertex_undated_alias_with_a_listed_date(self):
        # claude-opus-4-5@20251101 is the dated ID 20251101 of the alias claude-opus-4-5.
        got = partner_findings('m = "claude-opus-4-5@20251101"\n')
        self.assertEqual([(m, n) for m, n, _ in got], [("claude-opus-4-5-20251101", PARTNER_NOTE_TEXT)])

    def test_vertex_undated_alias_with_an_unlisted_date_maps_to_the_alias(self):
        got = partner_findings('m = "claude-opus-4-5@20990101"\n')
        self.assertEqual([(m, n) for m, n, _ in got], [("claude-opus-4-5", PARTNER_NOTE_TEXT)])

    def test_flag_is_off_by_default(self):
        text = ('a = "anthropic.claude-3-haiku-20240307-v1:0"\n'
                'b = "claude-3-haiku@20240307"\n'
                'c = "arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-3-haiku-20240307-v1:0"\n')
        self.assertEqual(partner_findings(text, partner=False), [])
        models = real_models()
        default = scan.build_matcher(models)
        self.assertEqual(scan.find_ids('x = "anthropic.claude-3-haiku-20240307-v1:0"', default), [])
        # The default run keeps the old behaviour: the undated alias before a Vertex date is
        # still reported as the alias, with no note.
        self.assertEqual(
            [(m, n) for m, n, _ in partner_findings('m = "claude-opus-4-5@20251101"\n', partner=False)],
            [("claude-opus-4-5", "")])

    def test_flag_off_cli_report_has_no_partner_text(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            write(base / "repo" / "app.py", 'a = "anthropic.claude-3-haiku-20240307-v1:0"\n')
            out = base / "out"
            code, _, _ = run_cli(str(base / "repo"), "--today", "2026-12-16", "--out-dir", str(out))
            self.assertEqual(code, 0)
            md = (out / "report.md").read_text(encoding="utf-8")
            js = json.loads((out / "report.json").read_text(encoding="utf-8"))
        self.assertNotIn("partner platform spelling", md)
        self.assertNotIn("--partner-ids", md)
        self.assertEqual(js["finding_count"], 0)

    def test_non_listed_partner_spellings_are_not_reported(self):
        text = ('a = "anthropic.claude-9-future-v1:0"\n'
                'b = "claude-9-future@20240307"\n'
                'c = "anthropic.claude-3-haiku-20249999-v1:0"\n'
                'd = "eu.anthropic.claude-7-sonnet-20250101-v1:0"\n')
        self.assertEqual(partner_findings(text, partner=True), [])

    def test_plain_ids_are_unchanged_with_the_flag(self):
        got = partner_findings('a = "gpt-4o"\nb = "claude-3-haiku-20240307"\n', partner=True)
        self.assertEqual(sorted((m, n) for m, n, _ in got),
                         sorted([("gpt-4o", ""), ("claude-3-haiku-20240307", "")]))

    def test_partner_spelling_with_ignore_case(self):
        got = partner_findings('m = "ANTHROPIC.CLAUDE-3-HAIKU-20240307-V1:0"\n', ignore_case=True)
        self.assertEqual([(m, n) for m, n, _ in got], [("claude-3-haiku-20240307", PARTNER_NOTE_TEXT)])

    def test_reports_mark_partner_findings(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            write(base / "repo" / "app.py",
                  'a = "anthropic.claude-3-haiku-20240307-v1:0"\nb = "gpt-4o"\n')
            out = base / "out"
            run_cli(str(base / "repo"), "--today", "2026-12-16", "--out-dir", str(out), "--partner-ids")
            md = (out / "report.md").read_text(encoding="utf-8")
            js = json.loads((out / "report.json").read_text(encoding="utf-8"))
        self.assertIn(f"`claude-3-haiku-20240307` ({PARTNER_NOTE_TEXT})", md)
        self.assertIn("Partner platform spellings: matched (--partner-ids)", md)
        self.assertIn("`gpt-4o`", md)
        partner = [f for f in js["findings"] if f["model_id"] == "claude-3-haiku-20240307"]
        plain = [f for f in js["findings"] if f["model_id"] == "gpt-4o"]
        self.assertEqual(partner[0]["note"], PARTNER_NOTE_TEXT)
        self.assertNotIn("note", plain[0])
        self.assertTrue(any(row.get("note") == PARTNER_NOTE_TEXT for row in js["summary"]))

    def test_flag_never_hides_a_default_finding(self):
        # A partner-shaped token that names no listed Anthropic ID is read as a default run
        # reads it, so the flag only ever adds findings.
        lines = [
            'x = "gpt-4o@20240307"',
            'x = "gemini-2.0-flash@20250101"',
            'x = "foo.gpt-4o@20240307"',
            'x = "x.claude-opus-4-5@20251101"',
            'x = "claude-opus-4-5@latest"',
            'model = "o1@20240307"',
            'x = "claude-2.1@20231121"',
            'x = "anthropic.gpt-4o-v1:0" y = "gpt-4o"',
            'a = "gpt-4o@20240307" b = "anthropic.claude-3-haiku-20240307-v1:0" c = "gpt-4o-mini"',
            'x = "claude-3-haiku-20240307@20240307"',
        ]
        for line in lines:
            for ignore_case in (False, True):
                off = partner_findings(line + "\n", partner=False, ignore_case=ignore_case)
                on = partner_findings(line + "\n", partner=True, ignore_case=ignore_case)
                self.assertGreaterEqual(len(on), len(off), line)
                self.assertTrue(off or line.startswith('x = "anthropic.'), line)
        got = partner_findings('x = "gpt-4o@20240307"\n')
        self.assertEqual([(m, n) for m, n, _ in got], [("gpt-4o", "")])
        got = partner_findings('x = "foo.gpt-4o@20240307"\n')
        self.assertEqual([(m, n) for m, n, _ in got], [("gpt-4o", "")])
        # An unlisted partner spelling next to a listed one: both are read correctly.
        got = partner_findings('a = "gpt-4o@20240307" b = "anthropic.claude-3-haiku-20240307-v1:0"\n')
        self.assertEqual(sorted((m, n) for m, n, _ in got),
                         sorted([("gpt-4o", ""), ("claude-3-haiku-20240307", PARTNER_NOTE_TEXT)]))

    def test_default_and_flag_runs_agree_on_a_mixed_tree(self):
        # Every (file, line) a default run reports is still reported with the flag.
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            shutil.copy(ROOT / "README.md", base / "README.md")
            shutil.copy(ROOT / "CHANGELOG.md", base / "CHANGELOG.md")
            write(base / "extra.py", 'a = "gpt-4o@20240307"\nb = "gemini-2.0-flash@20250101"\n')
            off = scan.scan_tree(base, real_models(), D("2026-12-16"))
            on = scan.scan_tree(base, real_models(), D("2026-12-16"), partner_ids=True)
        self.assertTrue(off.findings)
        count = lambda r: {k: sum(1 for f in r.findings if (f.file, f.line) == k)
                           for k in {(f.file, f.line) for f in r.findings}}
        off_n, on_n = count(off), count(on)
        for key, n in off_n.items():
            self.assertGreaterEqual(on_n.get(key, 0), n, key)
        self.assertTrue(all(f.note == "" for f in off.findings))

    def test_partner_snippet_masks_secrets(self):
        got = partner_findings('api_key="sk-abcdefghijklmnop1234" model="anthropic.claude-3-haiku-20240307-v1:0"\n')
        self.assertEqual(len(got), 1)
        self.assertNotIn("abcdefghijklmnop1234", got[0][2])

    def test_long_unbroken_partner_lines_finish(self):
        text = ("anthropic." * 3000) + "\n" + ("x@" * 3000) + "\n" + ("eu.anthropic.a-" * 1000) + "\n"
        self.assertEqual(partner_findings(text, partner=True), [])


ACTION_YML = ROOT / "action.yml"
CI_YML = ROOT / ".github" / "workflows" / "ci.yml"


def action_run_script():
    """The text of the composite step's run block, dedented to column 0."""
    lines = ACTION_YML.read_text(encoding="utf-8").splitlines()
    start = lines.index("      run: |") + 1
    indent = len(lines[start]) - len(lines[start].lstrip(" "))
    out = []
    for line in lines[start:]:
        if line.strip() and (len(line) - len(line.lstrip(" "))) < indent:
            break
        out.append(line[indent:] if line.strip() else "")
    return "\n".join(out) + "\n"


class ActionTests(unittest.TestCase):
    def action_text(self):
        return ACTION_YML.read_text(encoding="utf-8")

    def test_action_declares_the_inputs_with_defaults(self):
        text = self.action_text()
        for name, default in [("path", '"."'), ("fail-within", '""'), ("provider", '"all"'),
                              ("ignore-case", '"false"'), ("out-dir", '"model-retirement-report"')]:
            self.assertRegex(text, rf"\n  {re.escape(name)}:\n(?:    .*\n)*?    default: {re.escape(default)}\n", name)
        self.assertIn("using: composite", text)
        self.assertIn("findings:", text)
        self.assertIn("report-path:", text)

    def test_readme_lists_every_action_input_and_output(self):
        text = self.action_text()
        inputs = re.findall(r"^  ([a-z-]+):$", text.split("\ninputs:\n", 1)[1].split("\noutputs:\n", 1)[0], re.M)
        outputs = re.findall(r"^  ([a-z-]+):$", text.split("\noutputs:\n", 1)[1].split("\nruns:\n", 1)[0], re.M)
        self.assertEqual(inputs, ["path", "fail-within", "provider", "ignore-case", "out-dir"])
        self.assertEqual(outputs, ["findings", "report-path"])
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for name in inputs + outputs:
            self.assertIn(f"| `{name}` |", readme, name)
        # Every input is passed to the step through env, and only there.
        env_block = text.split("      env:\n", 1)[1].split("      run: |", 1)[0]
        for name in inputs:
            self.assertEqual(text.count("${{ inputs." + name + " }}"), 1, name)
            self.assertIn("${{ inputs." + name + " }}", env_block, name)
        # The only other expressions: the action path and the two output values.
        self.assertEqual(len(re.findall(r"\$\{\{ [a-z]", text)), len(inputs) + 3)

    def test_inputs_never_reach_the_script_text(self):
        script = action_run_script()
        self.assertIn("python3", script)
        self.assertNotIn("${{", script)
        env_block = self.action_text().split("      env:\n", 1)[1].split("      run: |", 1)[0]
        self.assertIn("ACTION_PATH: ${{ github.action_path }}", env_block)
        self.assertIn("INPUT_FAIL_WITHIN: ${{ inputs.fail-within }}", env_block)

    def test_yaml_files_parse(self):
        ruby = shutil.which("ruby")
        if not ruby:
            self.skipTest("ruby is not installed; cannot parse YAML")
        for path in (ACTION_YML, CI_YML):
            proc = subprocess.run([ruby, "-ryaml", "-e", "YAML.load_file(ARGV[0])", str(path)],
                                  capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_ci_runs_the_action_on_clean_and_retiring_samples(self):
        text = CI_YML.read_text(encoding="utf-8")
        self.assertIn("  action:\n", text)
        self.assertIn("uses: ./", text)
        self.assertIn("continue-on-error: true", text)
        self.assertIn("steps.retiring.outcome", text)
        # The checks compare the count exactly, so an empty or non-numeric value fails.
        self.assertIn('if [ "$FINDINGS" != "1" ]; then', text)
        self.assertIn('if [ "$FINDINGS" != "0" ]; then', text)
        self.assertNotIn("-lt 1", text)
        self.assertIn("samples/clean", text)
        self.assertIn("samples/retiring", text)

    # The flags the GitHub runner uses for "shell: bash". With -e, a command that exits
    # non-zero stops the script, so the tests must run the step the same way.
    RUNNER_BASH = ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail"]

    def run_script(self, workspace, path, fail_within="", out_dir="report", provider="all",
                   ignore_case="false", action_path=None, script_dir=None):
        script_dir = Path(script_dir or workspace)
        for name in ("gh-output.txt", "gh-summary.md"):
            (script_dir / name).write_text("", encoding="utf-8")
        env = {
            "PATH": os.environ.get("PATH", ""),
            "GITHUB_WORKSPACE": str(workspace),
            "ACTION_PATH": str(action_path or ROOT),
            "GITHUB_OUTPUT": str(script_dir / "gh-output.txt"),
            "GITHUB_STEP_SUMMARY": str(script_dir / "gh-summary.md"),
            "INPUT_PATH": path,
            "INPUT_FAIL_WITHIN": fail_within,
            "INPUT_PROVIDER": provider,
            "INPUT_IGNORE_CASE": ignore_case,
            "INPUT_OUT_DIR": out_dir,
        }
        script = script_dir / "action-step.sh"
        script.write_text(action_run_script(), encoding="utf-8")
        proc = subprocess.run(self.RUNNER_BASH + [str(script)], env=env, cwd=str(workspace),
                              capture_output=True, text=True)
        return proc

    def test_a_finding_still_writes_outputs_and_summary_under_errexit(self):
        # Regression: the runner's "bash -e" stopped the script at the scanner's exit 1,
        # before the outputs and the job summary were written.
        if not shutil.which("bash"):
            self.skipTest("bash is not installed")
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as side:
            ws = Path(td)
            write(ws / "retiring" / "old.py", 'client.chat(model="gpt-4o-mini")\n')
            proc = self.run_script(ws, "retiring", out_dir="rep", script_dir=side)
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            outputs = (Path(side) / "gh-output.txt").read_text(encoding="utf-8")
            self.assertEqual(outputs, f"findings=1\nreport-path={ws}/rep/report.md\n")
            self.assertIn("gpt-4o-mini", (Path(side) / "gh-summary.md").read_text(encoding="utf-8"))
            self.assertIn("::error::model retirement scan found", proc.stdout)

    def test_hostile_inputs_are_data_not_commands(self):
        if not shutil.which("bash"):
            self.skipTest("bash is not installed")
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as side:
            ws = Path(td)
            write(ws / "retiring" / "old.py", 'client.chat(model="gpt-4o-mini")\n')
            write(ws / "my dir" / "sub" / "old.py", 'client.chat(model="gpt-4o-mini")\n')
            write(ws / "-dash" / "old.py", 'client.chat(model="gpt-4o-mini")\n')
            write(ws / "glob[ab]*" / "old.py", 'client.chat(model="gpt-4o-mini")\n')
            cases = [
                # (path, fail-within, provider, out-dir, expected exit)
                ("my dir/sub", "", "all", "out dir/with space", 1),
                ("-dash", "", "all", "-out", 1),
                ("glob[ab]*", "", "all", "rep", 1),
                ("; echo pwned > pwned", "", "all", "rep", 2),
                ("$(touch pwned)`touch pwned`", "", "all", "rep", 2),
                ("retiring", "", "all; id", "rep", 2),
                ("retiring", "", "all; touch pwned", "rep", 2),
                ("retiring", "abc", "all", "rep", 2),
                ("retiring", "$(touch pwned)", "all", "rep", 2),
                ("retiring", "-5", "all", "rep", 2),
                ("retiring", "--partner-ids", "all", "rep", 2),
                ("retiring", "", "--data=/dev/null", "rep", 2),
                ("retiring", "", "all", "rep$(touch pwned)", 1),
                ("retiring", "0", "all", "rep", 0),
            ]
            for path, fail_within, provider, out_dir, expected in cases:
                label = repr((path, fail_within, provider, out_dir))
                proc = self.run_script(ws, path, fail_within=fail_within, provider=provider,
                                       out_dir=out_dir, script_dir=side)
                self.assertEqual(proc.returncode, expected, label + proc.stdout + proc.stderr)
                outputs = (Path(side) / "gh-output.txt").read_text(encoding="utf-8")
                if expected == 2:
                    self.assertEqual(outputs, "", label)
                else:
                    self.assertEqual(outputs.count("\n"), 2, label)
                    self.assertTrue(outputs.startswith("findings=1\nreport-path=/"), label)
                    self.assertTrue((ws / out_dir / "report.md").is_file(), label)
                self.assertNotIn("uid=", proc.stdout + proc.stderr, label)
            self.assertFalse(list(ws.rglob("pwned")), "an input was run as a command")

    def test_line_breaks_in_inputs_are_refused(self):
        if not shutil.which("bash"):
            self.skipTest("bash is not installed")
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as side:
            ws = Path(td)
            write(ws / "retiring" / "old.py", 'client.chat(model="gpt-4o-mini")\n')
            for kwargs in ({"out_dir": "rep\nfindings=999"}, {"ignore_case": "x\n::add-mask::abc"},
                           {"provider": "all\r"}, {"fail_within": "1\n::error::x"}):
                proc = self.run_script(ws, "retiring", script_dir=side, **kwargs)
                self.assertEqual(proc.returncode, 2, repr(kwargs) + proc.stdout + proc.stderr)
                self.assertIn("must not contain a line break", proc.stdout)
                self.assertNotIn("add-mask", proc.stdout)
                self.assertEqual((Path(side) / "gh-output.txt").read_text(encoding="utf-8"), "")
            proc = self.run_script(ws, "retiring\n", script_dir=side)
            self.assertEqual(proc.returncode, 2)

    def test_ignore_case_input_is_validated(self):
        if not shutil.which("bash"):
            self.skipTest("bash is not installed")
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as side:
            ws = Path(td)
            write(ws / "src" / "app.py", 'client.chat(model="GPT-4O-MINI")\n')
            self.assertEqual(self.run_script(ws, "src", ignore_case="false", script_dir=side).returncode, 0)
            self.assertEqual(self.run_script(ws, "src", ignore_case="TRUE", script_dir=side).returncode, 1)
            self.assertEqual(self.run_script(ws, "src", ignore_case="yes", script_dir=side).returncode, 2)

    def test_self_folder_check_sees_through_links_and_letter_case(self):
        if not shutil.which("bash"):
            self.skipTest("bash is not installed")
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as side:
            ws = Path(td)
            paths = [str(ROOT), str(ROOT.parent), "/"]
            try:
                (ws / "link").symlink_to(ROOT.parent, target_is_directory=True)
                paths += ["link", f"link/{ROOT.name}/tests/.."]
            except OSError:
                pass
            # On a case-insensitive disk, the same folder under another letter case.
            other = ROOT.parent / ROOT.name.swapcase()
            if other != ROOT and other.exists() and other.samefile(ROOT):
                paths.append(str(other))
            for path in paths:
                proc = self.run_script(ws, path, out_dir="rep", script_dir=side)
                self.assertEqual(proc.returncode, 2, path + proc.stdout + proc.stderr)
                self.assertIn("own folder is inside path", proc.stdout, path)
                self.assertFalse((ws / "rep" / "report.md").exists(), path)

    def test_missing_action_folder_is_an_error(self):
        if not shutil.which("bash"):
            self.skipTest("bash is not installed")
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as side:
            ws = Path(td)
            write(ws / "src" / "app.py", "x = 1\n")
            for action_path in (str(ws / "nope"), str(ws / "src")):
                proc = self.run_script(ws, "src", action_path=action_path, script_dir=side)
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertIn("cannot find the action's own folder", proc.stdout)

    def test_a_failed_scan_removes_the_earlier_report(self):
        if not shutil.which("bash"):
            self.skipTest("bash is not installed")
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as side:
            ws = Path(td)
            write(ws / "src" / "app.py", 'client.chat(model="gpt-4o-mini")\n')
            self.assertEqual(self.run_script(ws, "src", out_dir="rep", script_dir=side).returncode, 1)
            self.assertTrue((ws / "rep" / "report.md").is_file())
            proc = self.run_script(ws, "src", out_dir="rep", provider="nope", script_dir=side)
            self.assertEqual(proc.returncode, 2)
            self.assertFalse((ws / "rep" / "report.md").exists())
            self.assertIn("did not finish", (Path(side) / "gh-summary.md").read_text(encoding="utf-8"))

    def test_action_passes_a_clean_sample_and_fails_a_retiring_one(self):
        if not shutil.which("bash"):
            self.skipTest("bash is not installed")
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            write(ws / "clean" / "app.py", 'client.chat(model="some-current-model")\n')
            write(ws / "retiring" / "old.py", 'client.chat(model="gpt-4o-mini")\n')

            clean = self.run_script(ws, "clean", out_dir="clean-report")
            self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
            self.assertIn("findings=0", (ws / "gh-output.txt").read_text(encoding="utf-8"))

            bad = self.run_script(ws, "retiring", out_dir="bad-report")
            self.assertEqual(bad.returncode, 1, bad.stdout + bad.stderr)
            outputs = (ws / "gh-output.txt").read_text(encoding="utf-8")
            self.assertIn("findings=1", outputs)
            self.assertIn("report-path=", outputs)
            summary = (ws / "gh-summary.md").read_text(encoding="utf-8")
            self.assertIn("# Model retirement scan", summary)
            self.assertIn("gpt-4o-mini", summary)

    def test_fail_within_passes_when_nothing_is_due_soon(self):
        if not shutil.which("bash"):
            self.skipTest("bash is not installed")
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            write(ws / "old" / "app.py", 'client.chat(model="gpt-4o-mini")\n')
            proc = self.run_script(ws, "old", fail_within="0", out_dir="gate")
            # gpt-4o-mini is not due within 0 days, so the gate passes, but the finding is still counted.
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("findings=1", (ws / "gh-output.txt").read_text(encoding="utf-8"))

    def test_action_refuses_to_scan_its_own_folder(self):
        if not shutil.which("bash"):
            self.skipTest("bash is not installed")
        # The action folder is the workspace, so path "." contains it. Nothing is written.
        with tempfile.TemporaryDirectory() as td:
            proc = subprocess.run(self.RUNNER_BASH + ["-c", action_run_script()], cwd=str(ROOT),
                                  env={"PATH": os.environ.get("PATH", ""),
                                       "GITHUB_WORKSPACE": str(ROOT),
                                       "ACTION_PATH": str(ROOT),
                                       "INPUT_PATH": ".", "INPUT_OUT_DIR": td},
                                  capture_output=True, text=True)
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertIn("own folder is inside path", proc.stdout + proc.stderr)
            self.assertFalse((Path(td) / "report.md").exists())



class AzurePipelinesTemplateTests(unittest.TestCase):
    TEMPLATE = ROOT / "azure-pipelines" / "model-retirement-scan.yml"

    def _script(self) -> str:
        text = self.TEMPLATE.read_text(encoding="utf-8")
        start = text.index("  - bash: |\n") + len("  - bash: |\n")
        end = text.index("    displayName:")
        return "\n".join(line[6:] if line.startswith("      ") else line
                         for line in text[start:end].splitlines())

    def _run(self, path: str, fail_within: str = "", provider: str = "all"):
        out = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, out, ignore_errors=True)
        env = dict(os.environ, MRS_PATH=path, MRS_FAIL_WITHIN=fail_within,
                   MRS_PROVIDER=provider, MRS_SCANNER_DIR=str(ROOT), MRS_OUT_DIR=out)
        proc = subprocess.run(["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", self._script()],
                              env=env, capture_output=True, text=True, timeout=60)
        return proc, Path(out)

    def _tree(self, line: str) -> str:
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        Path(d, "app.py").write_text(line + "\n", encoding="utf-8")
        return d

    def test_template_exists_and_parameters_only_in_env(self):
        text = self.TEMPLATE.read_text(encoding="utf-8")
        script = self._script()
        self.assertNotIn("${{", script)
        self.assertNotIn("$(", script)
        for name in ("path", "failWithin", "provider", "scannerDir", "outDir"):
            self.assertEqual(text.count("${{ parameters.%s }}" % name), 1, name)

    def test_clean_tree_exits_zero_and_uploads_summary(self):
        proc, out = self._run(self._tree('client.chat(model="some-current-model")'))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((out / "report.md").exists())
        self.assertIn("##vso[task.uploadsummary]", proc.stdout)

    def test_retiring_id_exits_one_and_still_uploads_summary(self):
        proc, out = self._run(self._tree('client.chat(model="gpt-4o-mini")'))
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("##vso[task.uploadsummary]", proc.stdout)

    def test_fail_within_and_provider_are_passed(self):
        tree = self._tree('client.chat(model="gpt-4o-mini")')
        proc, _ = self._run(tree, provider="anthropic")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proc, _ = self._run(tree, fail_within="abc")
        self.assertEqual(proc.returncode, 2)

    def test_hostile_path_is_not_executed(self):
        marker = Path(tempfile.gettempdir()) / "mrs_azure_pwned"
        marker.unlink(missing_ok=True)
        proc, _ = self._run('x; touch "%s"' % marker)
        self.assertEqual(proc.returncode, 2)
        self.assertFalse(marker.exists())

    def test_missing_scanner_dir_exits_two(self):
        out = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, out, ignore_errors=True)
        env = dict(os.environ, MRS_PATH=out, MRS_FAIL_WITHIN="", MRS_PROVIDER="all",
                   MRS_SCANNER_DIR=os.path.join(out, "nope"), MRS_OUT_DIR=out)
        proc = subprocess.run(["bash", "-e", "-c", self._script()], env=env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 2)

    def test_readme_documents_the_template(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("azure-pipelines/model-retirement-scan.yml@mrs", readme)

if __name__ == "__main__":
    unittest.main()
