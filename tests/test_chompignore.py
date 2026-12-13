"""Tests for .forge/chompignore.py (CHOMP-94).

The matcher covers the documented gitignore subset; filter_diff
covers the mr.diff rewrite the whole review pipeline consumes; the
end-to-end case replays Enclave PR #336's shape (one ~2,900-line
generated Room schema plus ~97 lines of code) through the size gate.
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", ".forge"))

import chompignore
import size_gate

SCHEMA_PATH = ("core/infrastructure/data/schemas/"
               "com.browntowndev.enclave.core.infrastructure.data.local."
               "EnclaveDatabase/8.json")


def added_file_diff(path, lines):
    body = "".join(f"+line {i}\n" for i in range(lines))
    return (f"diff --git a/{path} b/{path}\n"
            f"new file mode 100644\n"
            f"index 0000000..1111111\n"
            f"--- /dev/null\n"
            f"+++ b/{path}\n"
            f"@@ -0,0 +1,{lines} @@\n"
            f"{body}")


def modified_file_diff(path, changed, context=1):
    hunks = "".join(f"+added {i}\n" for i in range(changed))
    return (f"diff --git a/{path} b/{path}\n"
            f"index 1111111..2222222 100644\n"
            f"--- a/{path}\n"
            f"+++ b/{path}\n"
            f"@@ -1,{context} +1,{context + changed} @@\n"
            f" context\n"
            f"{hunks}")


class MatchPatternTests(unittest.TestCase):
    def patterns(self, text):
        return chompignore.parse_patterns(text)

    def test_basename_matches_at_any_depth(self):
        pats = self.patterns("8.json\n")
        self.assertEqual(
            chompignore.match_pattern(pats, "a/b/c/8.json"), "8.json")
        self.assertIsNone(chompignore.match_pattern(pats, "a/b/9.json"))

    def test_rooted_pattern_matches_from_repo_root_only(self):
        pats = self.patterns("/docs/generated/output.md\n")
        self.assertEqual(
            chompignore.match_pattern(pats, "docs/generated/output.md"),
            "/docs/generated/output.md")
        self.assertIsNone(
            chompignore.match_pattern(pats, "x/docs/generated/output.md"))

    def test_slash_pattern_is_root_anchored(self):
        pats = self.patterns("docs/generated/*.md\n")
        self.assertEqual(
            chompignore.match_pattern(pats, "docs/generated/a.md"),
            "docs/generated/*.md")
        self.assertIsNone(
            chompignore.match_pattern(pats, "docs/other/a.md"))
        self.assertIsNone(
            chompignore.match_pattern(pats, "docs/generated/sub/a.md"))

    def test_double_star_schemas_matches_enclave_schema_path(self):
        pats = self.patterns("**/schemas/**\n")
        self.assertEqual(
            chompignore.match_pattern(pats, SCHEMA_PATH), "**/schemas/**")
        self.assertIsNone(
            chompignore.match_pattern(pats, "core/data/Database.kt"))

    def test_trailing_slash_directory_pattern(self):
        pats = self.patterns("schemas/\n")
        self.assertEqual(
            chompignore.match_pattern(pats, SCHEMA_PATH), "schemas/")
        self.assertIsNone(
            chompignore.match_pattern(pats, "core/schemas.kt"))
        rooted = self.patterns("core/infrastructure/data/schemas/\n")
        self.assertEqual(
            chompignore.match_pattern(rooted, SCHEMA_PATH),
            "core/infrastructure/data/schemas/")

    def test_negation_reincludes_a_file(self):
        pats = self.patterns("**/schemas/**\n!**/schemas/keep.json\n")
        self.assertEqual(
            chompignore.match_pattern(pats, SCHEMA_PATH), "**/schemas/**")
        self.assertIsNone(chompignore.match_pattern(
            pats, "core/data/schemas/keep.json"))

    def test_last_matching_pattern_wins(self):
        pats = self.patterns("*.json\n!keep.json\nkeep.json\n")
        self.assertEqual(
            chompignore.match_pattern(pats, "keep.json"), "keep.json")

    def test_comments_and_blank_lines_are_skipped(self):
        pats = self.patterns("# a comment\n\n   \n*.json\n# trailing\n")
        self.assertEqual(len(pats), 1)
        self.assertEqual(
            chompignore.match_pattern(pats, "x/y.json"), "*.json")

    def test_question_mark_and_directory_name_match(self):
        pats = self.patterns("file?.txt\ngenerated\n")
        self.assertEqual(
            chompignore.match_pattern(pats, "a/file1.txt"), "file?.txt")
        self.assertIsNone(chompignore.match_pattern(pats, "a/file12.txt"))
        # A slash-less pattern naming a directory excludes its contents.
        self.assertEqual(
            chompignore.match_pattern(pats, "a/generated/deep/x.rs"),
            "generated")


class FilterDiffTests(unittest.TestCase):
    def test_excluded_added_file_keeps_header_and_marker_loses_hunks(self):
        diff = added_file_diff(SCHEMA_PATH, 5)
        filtered, excluded = chompignore.filter_diff(
            diff, chompignore.parse_patterns("**/schemas/**\n"))
        self.assertIn("diff --git ", filtered)
        self.assertIn("new file mode 100644", filtered)
        self.assertIn(f"+++ b/{SCHEMA_PATH}", filtered)
        self.assertIn(
            "chompignore: excluded by pattern '**/schemas/**' "
            "(5 changed lines omitted)", filtered)
        self.assertNotIn("@@", filtered)
        self.assertNotIn("+line 0", filtered)
        self.assertEqual(excluded, [{
            "path": SCHEMA_PATH,
            "pattern": "**/schemas/**",
            "changed_lines": 5,
        }])

    def test_non_excluded_sections_pass_through_byte_identical(self):
        code = modified_file_diff("src/main.kt", 3)
        schema = added_file_diff(SCHEMA_PATH, 4)
        diff = code + schema
        filtered, excluded = chompignore.filter_diff(
            diff, chompignore.parse_patterns("**/schemas/**\n"))
        self.assertTrue(filtered.startswith(code))
        self.assertEqual(len(excluded), 1)
        unchanged, none_excluded = chompignore.filter_diff(
            diff, chompignore.parse_patterns("*.nomatch\n"))
        self.assertEqual(unchanged, diff)
        self.assertEqual(none_excluded, [])

    def test_no_patterns_returns_input_unchanged(self):
        diff = modified_file_diff("src/main.kt", 2)
        filtered, excluded = chompignore.filter_diff(diff, [])
        self.assertEqual(filtered, diff)
        self.assertEqual(excluded, [])

    def test_rename_section_resolves_the_new_path(self):
        diff = ("diff --git a/old/schemas/8.json b/new/schemas/8.json\n"
                "similarity index 90%\n"
                "rename from old/schemas/8.json\n"
                "rename to new/schemas/8.json\n"
                "@@ -1 +1 @@\n"
                "-old\n"
                "+new\n")
        self.assertEqual(chompignore.section_path(diff), "new/schemas/8.json")
        filtered, excluded = chompignore.filter_diff(
            diff, chompignore.parse_patterns("**/schemas/**\n"))
        self.assertEqual(excluded[0]["path"], "new/schemas/8.json")
        self.assertEqual(excluded[0]["changed_lines"], 2)
        self.assertIn("rename to new/schemas/8.json", filtered)

    def test_deleted_section_resolves_the_a_side_path(self):
        diff = ("diff --git a/core/data/schemas/7.json b/core/data/schemas/7.json\n"
                "deleted file mode 100644\n"
                "index 1111111..0000000\n"
                "--- a/core/data/schemas/7.json\n"
                "+++ /dev/null\n"
                "@@ -1,2 +0,0 @@\n"
                "-gone\n"
                "-gone2\n")
        self.assertEqual(
            chompignore.section_path(diff), "core/data/schemas/7.json")
        filtered, excluded = chompignore.filter_diff(
            diff, chompignore.parse_patterns("**/schemas/**\n"))
        self.assertEqual(excluded[0]["changed_lines"], 2)
        self.assertNotIn("-gone", filtered)

    def test_changed_line_accounting_per_section(self):
        code = modified_file_diff("src/a.kt", 7)
        schema = added_file_diff(SCHEMA_PATH, 11)
        diff = code + schema
        _, excluded = chompignore.filter_diff(
            diff, chompignore.parse_patterns("**/schemas/**\n"))
        self.assertEqual(excluded[0]["changed_lines"], 11)
        self.assertEqual(chompignore.count_changed_lines(code), 7)


class EndToEndSizeGateTests(unittest.TestCase):
    def test_pr336_shape_measures_over_limit_before_and_under_after(self):
        # Enclave PR #336: a 2,908-line generated schema add plus five
        # code files totalling 97 changed lines (89 added, 8 deleted).
        parts = [added_file_diff(SCHEMA_PATH, 2908)]
        for i, count in enumerate([40, 25, 15, 9]):
            parts.append(modified_file_diff(f"src/File{i}.kt", count))
        deletions = ("diff --git a/src/Old.kt b/src/Old.kt\n"
                     "index 1111111..2222222 100644\n"
                     "--- a/src/Old.kt\n"
                     "+++ b/src/Old.kt\n"
                     "@@ -1,8 +1,0 @@\n"
                     + "".join(f"-old {i}\n" for i in range(8)))
        parts.append(deletions)
        diff = "".join(parts)

        before, files_before = size_gate.measure_diff(diff)
        self.assertEqual(before, 3005)
        self.assertEqual(files_before, 6)
        self.assertGreater(before, size_gate.DEFAULT_MAX_LINES)

        filtered, excluded = chompignore.filter_diff(
            diff, chompignore.parse_patterns("**/schemas/**\n"))
        after, files_after = size_gate.measure_diff(filtered)
        self.assertEqual(after, 97)
        self.assertEqual(files_after, 6)
        self.assertLessEqual(after, size_gate.DEFAULT_MAX_LINES)
        self.assertEqual(excluded[0]["changed_lines"], 2908)


if __name__ == "__main__":
    unittest.main()
