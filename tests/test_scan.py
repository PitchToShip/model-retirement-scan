"""Tests for scan.py. Run with: python3 -m unittest discover -s tests -v"""
from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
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
        by = {m.id: m for m in scan.load_models(scan.DEFAULT_DATA)}
        self.assertEqual(len(by), 173)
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
        r = scan.ScanResult(root="/x", today=D("2026-12-16"))
        with tempfile.TemporaryDirectory() as td:
            write(Path(td) / "a.py", "m = 'gpt-4o'\n")
            r = scan.scan_tree(Path(td), [model("gpt-4o")], D("2026-12-16"))
        r.data_sources = ["https://developers.openai.com/api/docs/deprecations"]
        r.data_fetched = ["2026-12-16"]
        header = "\n".join(scan.render_markdown(r, Path("data.json")).splitlines()[:12])
        self.assertIn("https://developers.openai.com/api/docs/deprecations", header)
        self.assertIn("2026-12-16", header)

    def test_real_data_source_in_json_report(self):
        models = scan.load_models(scan.DEFAULT_DATA)
        with tempfile.TemporaryDirectory() as td:
            write(Path(td) / "a.py", "m = 'gpt-4o'\n")
            r = scan.scan_tree(Path(td), models, D("2026-12-16"))
        js = json.loads(scan.render_json(r, scan.DEFAULT_DATA))
        self.assertEqual(js["data"]["source_urls"], ["https://developers.openai.com/api/docs/deprecations"])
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
        scan_lines = [ln for ln in readme.splitlines() if "scan.py" in ln or ln.startswith("- `--")]
        flags = set(re.findall(r"(?<![\w-])--[a-z][a-z-]+", "\n".join(scan_lines)))
        self.assertEqual(flags, {"--today", "--data", "--out-dir", "--fail-within"})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(scan.main(["--help"]), 0)
        for flag in flags:
            self.assertIn(flag, buf.getvalue())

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


if __name__ == "__main__":
    unittest.main()
