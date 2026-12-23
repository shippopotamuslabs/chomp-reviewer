#!/usr/bin/env python3
"""Regression tests for .forge/verify.py diff parsing helpers.

Bug context: verify once passed a head-truncated diff to the LLM,
silently dropping whole files from large MRs (Stratum MR168). The
batched verifier (CHOMP-116) now shows no hunks initially and pulls
them via fetch_diff, so the live helpers pinned here are focus-file
extraction (cited files feed the content-mode allowed set via
evidence_files), diff-section splitting, and marked truncation.

Run:  python3 -m unittest discover -s tests -v
"""
import importlib.util
import os
import unittest


def _load_verify():
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(here, "..", ".forge", "verify.py")
    spec = importlib.util.spec_from_file_location("verify", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


verify = _load_verify()

FORK = "core/domain/src/main/kotlin/com/stratum/domain/lift/ForkEquipmentUseCase.kt"
VM = "app/src/main/java/com/stratum/liftconfig/LiftIncrementsViewModel.kt"


def _section(path, body):
    return f"diff --git a/{path} b/{path}\n{body}"


class ExtractFocusFilesTest(unittest.TestCase):
    def test_parses_fix_focus_areas_and_code_links(self):
        body = (
            "## Fix Focus Areas - " + FORK + "[22-33] - " + VM + "[425-433] ##\n"
            "Code [" + VM + "[L425-433]](https://example.com/blob/x#L425-433)"
        )
        self.assertEqual(verify.extract_focus_files(body), [FORK, VM])

    def test_dedupes_and_ignores_non_paths(self):
        body = (
            "Fix Focus Areas - " + FORK + "[22-33] - " + FORK + "[22-33]. "
            "See v1.0.9 (2026-09-23) and note [3] for context."
        )
        self.assertEqual(verify.extract_focus_files(body), [FORK])

    def test_empty_when_nothing_cited(self):
        self.assertEqual(verify.extract_focus_files("No files here, just prose."), [])

    def test_parses_single_directory_paths(self):
        # FRG-48: the pattern used to require two directory components, so
        # a citation like scripts/play-upload-internal.py[96-130] extracted
        # nothing and the finding verified against a head-truncated diff.
        body = (
            "## Fix Focus Areas - scripts/play-upload-internal.py[96-130] ##\n"
            "Code [scripts/play-upload-internal.py[L96-L134]](https://example.com/blob/x#L96-L134)"
        )
        self.assertEqual(
            verify.extract_focus_files(body), ["scripts/play-upload-internal.py"])

    def test_parses_one_slash_and_root_level_paths(self):
        body = (
            "Fix Focus Areas - app/build.gradle.kts[175-200] - README.md[1-5]"
        )
        self.assertEqual(
            verify.extract_focus_files(body),
            ["app/build.gradle.kts", "README.md"])


class SplitDiffSectionsTest(unittest.TestCase):
    def test_splits_on_headers_keyed_by_new_path(self):
        doc = _section(FORK, "@@ -1 +1 @@\n-old\n+new") + "\n" + _section(VM, "@@ -2 +2 @@\n-x\n+y")
        sections = verify.split_diff_sections(doc)
        self.assertEqual([p for p, _ in sections], [FORK, VM])
        self.assertTrue(sections[0][1].startswith("diff --git "))
        self.assertIn("+new", sections[0][1])
        self.assertIn("+y", sections[1][1])


class TruncateMarkedTest(unittest.TestCase):
    def test_passthrough_under_budget(self):
        self.assertEqual(verify.truncate_marked("short", 8000), "short")

    def test_marks_truncation_explicitly(self):
        out = verify.truncate_marked("y" * 100, 10)
        self.assertTrue(out.startswith("y" * 10))
        self.assertIn("NOT reviewed", out)


if __name__ == "__main__":
    unittest.main()
