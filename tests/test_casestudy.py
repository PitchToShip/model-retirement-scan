"""The committed case study stays consistent with its saved patch."""
import pathlib
import re
import unittest

DOCS = pathlib.Path(__file__).resolve().parent.parent / "docs"
DOC = DOCS / "case-study-ai-essay-evaluator-2026-12.md"
PATCH = DOCS / "case-study-ai-essay-evaluator.patch"


class CaseStudyTests(unittest.TestCase):
    def test_files_exist(self):
        self.assertTrue(DOC.is_file())
        self.assertTrue(PATCH.is_file())

    def test_patch_is_embedded_in_the_document(self):
        patch = PATCH.read_text(encoding="utf-8").strip()
        self.assertTrue(patch.startswith("diff --git "))
        self.assertIn(patch, DOC.read_text(encoding="utf-8"))

    def test_patch_only_touches_the_default_model_lines(self):
        changed = [l for l in PATCH.read_text(encoding="utf-8").splitlines()
                   if l[:1] in "+-" and not l.startswith(("+++", "---"))]
        self.assertEqual(len(changed), 6)
        self.assertTrue(all("gpt-4o-mini" in l or "gpt-6-luna" in l for l in changed))

    def test_document_states_the_limits(self):
        text = DOC.read_text(encoding="utf-8")
        self.assertIn("was not contacted", text)
        self.assertRegex(text, r"commit\b|Commit")
        self.assertRegex(text, r"[0-9a-f]{40}")
        self.assertIn("124 passed", text)
        self.assertIsNone(re.search(r"sav(e|ing)s? (you )?\d", text))


if __name__ == "__main__":
    unittest.main()
