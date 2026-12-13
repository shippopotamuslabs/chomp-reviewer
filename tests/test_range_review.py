#!/usr/bin/env python3
"""Tests for .forge/range_review.py (CHOMP-85). Stdlib only, local git.

Range filtering: direct (Tier 0/1) landings are the non-merge commits
on the first-parent chain. A merge-only range yields zero findings;
a mixed range yields a filtered diff containing only the direct
landings' changes (never the merged PR branch's). An over-cap range
yields exactly one synthetic Critical finding.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".forge"))
import range_review


def _git(repo, *args):
    subprocess.run(["git", "-C", repo, *args], check=True,
                   capture_output=True, text=True)


def _rev(repo, ref):
    return subprocess.run(["git", "-C", repo, "rev-parse", ref],
                          check=True, capture_output=True,
                          text=True).stdout.strip()


def _commit(repo, files, message):
    for path, content in files.items():
        full = os.path.join(repo, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as fh:
            fh.write(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _rev(repo, "HEAD")


class RangeRepoTest(unittest.TestCase):
    """A at base; D1 direct; P on a PR branch merged by M; D2 direct."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = self.tmp.name
        _git(self.repo, "init", "-q", "-b", "main")
        _git(self.repo, "config", "user.email", "t@example.com")
        _git(self.repo, "config", "user.name", "Test")
        self.a = _commit(self.repo, {"base.txt": "base\n"}, "base (CHOMP-1)")
        self.d1 = _commit(
            self.repo,
            {"direct.txt": "direct one\n",
             "src/lib.rs": "+pub fn handle() {}\n".replace("+pub", "pub")},
            "direct landing one")
        _git(self.repo, "checkout", "-q", "-b", "pr-branch", self.a)
        self.p = _commit(self.repo, {"pr.txt": "from the PR branch\n"},
                         "pr branch commit")
        _git(self.repo, "checkout", "-q", "main")
        _git(self.repo, "merge", "-q", "--no-ff", "pr-branch",
             "-m", "merge pull request #7")
        self.m = _rev(self.repo, "HEAD")
        self.d2 = _commit(self.repo, {"direct2.txt": "direct two\n"},
                          "direct landing two (CHOMP-85)")

    def test_mixed_range_selects_only_direct_landings(self):
        direct, merges = range_review.direct_landings(
            self.repo, self.a, self.d2)
        self.assertEqual([c["sha"] for c in direct], [self.d1, self.d2])
        self.assertEqual([c["sha"] for c in merges], [self.m])

    def test_mixed_range_diff_excludes_merged_pr_changes(self):
        meta, diff_text, findings = range_review.prepare(
            self.repo, self.a, self.d2, 2000)
        self.assertIsNone(findings)  # producers run
        self.assertIn("direct.txt", diff_text)
        self.assertIn("direct2.txt", diff_text)
        self.assertNotIn("from the PR branch", diff_text)
        self.assertNotIn("pr.txt", diff_text)
        self.assertEqual(
            [c["sha"] for c in meta["direct_commits"]], [self.d1, self.d2])
        self.assertEqual(
            [c["sha"] for c in meta["excluded_merge_commits"]], [self.m])
        self.assertFalse(meta["over_cap"])

    def test_merge_only_range_is_empty_with_zero_findings(self):
        meta, diff_text, findings = range_review.prepare(
            self.repo, self.d1, self.m, 2000)
        self.assertEqual(findings, [])
        self.assertEqual(diff_text, "")
        self.assertEqual(meta["direct_commits"], [])
        self.assertEqual(len(meta["excluded_merge_commits"]), 1)

    def test_per_commit_surface_context(self):
        meta, _diff, _findings = range_review.prepare(
            self.repo, self.a, self.d2, 2000)
        by_sha = {c["sha"]: c for c in meta["direct_commits"]}
        self.assertIn("handle",
                      by_sha[self.d1]["surfaces"]["exported_symbols"])
        self.assertEqual(by_sha[self.d2]["files"], ["direct2.txt"])
        self.assertIn("CHOMP-85", by_sha[self.d2]["message"])

    def test_over_cap_emits_single_synthetic_critical(self):
        meta, _diff, findings = range_review.prepare(
            self.repo, self.a, self.d2, 1)
        self.assertTrue(meta["over_cap"])
        self.assertEqual(len(findings), 1)
        finding = findings[0]
        self.assertEqual(finding["severity"], "Critical")
        self.assertEqual(finding["title"], "Range too large to review")
        self.assertIn(self.a, finding["description"])
        self.assertIn(self.d2, finding["description"])
        self.assertIn(f"{meta['changed_lines']:,}", finding["description"])
        # Findings contract shape (agent/src/outputs.rs).
        self.assertEqual(
            set(finding),
            {"file", "line_start", "line_end", "severity", "category",
             "title", "description", "evidence", "fix_focus_areas",
             "recommended_fix"})

    def test_attribution(self):
        meta, _diff, _findings = range_review.prepare(
            self.repo, self.a, self.d2, 2000)
        hit = range_review.attribute_finding({"file": "direct.txt"}, meta)
        self.assertEqual(hit["sha"], self.d1)
        hit = range_review.attribute_finding({"file": "direct2.txt"}, meta)
        self.assertEqual(hit["sha"], self.d2)
        hit = range_review.attribute_finding(
            {"file": "direct.txt", "commit": self.d2[:12]}, meta)
        self.assertEqual(hit["sha"], self.d2)
        hit = range_review.attribute_finding({"file": "unknown"}, meta)
        self.assertEqual(hit["sha"], self.d2)  # fallback: last landing
        self.assertIsNone(range_review.attribute_finding({}, {}))


class MainTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = os.path.join(self.tmp.name, "repo")
        os.makedirs(self.repo)
        _git(self.repo, "init", "-q", "-b", "main")
        _git(self.repo, "config", "user.email", "t@example.com")
        _git(self.repo, "config", "user.name", "Test")
        self.a = _commit(self.repo, {"base.txt": "base\n"}, "base")
        self.d1 = _commit(self.repo, {"x.txt": "1\n2\n3\n4\n5\n"},
                          "direct")

    def _run_main(self, extra, env_extra=None):
        out = os.path.join(self.tmp.name, "out")
        os.makedirs(out, exist_ok=True)
        github_output = os.path.join(out, "github_output.txt")
        env = {"GITHUB_OUTPUT": github_output}
        if env_extra:
            env.update(env_extra)
        with mock.patch.dict(os.environ, env):
            rc = range_review.main([
                "--repo", self.repo, "--base", self.a, "--head", self.d1,
                "--diff-out", os.path.join(out, "mr.diff"),
                "--meta-out", os.path.join(out, "chomp-range.json"),
                "--findings-out", os.path.join(out, "chomp-findings.json"),
            ] + extra)
        outputs = {}
        if os.path.exists(github_output):
            with open(github_output, encoding="utf-8") as fh:
                for line in fh:
                    if "=" in line:
                        k, v = line.strip().split("=", 1)
                        outputs[k] = v
        return rc, out, outputs

    def test_under_cap_writes_diff_and_meta_not_findings(self):
        rc, out, outputs = self._run_main([])
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.exists(os.path.join(out, "mr.diff")))
        with open(os.path.join(out, "chomp-range.json"),
                  encoding="utf-8") as fh:
            meta = json.load(fh)
        self.assertEqual(meta["direct_commits"][0]["sha"], self.d1)
        self.assertFalse(os.path.exists(os.path.join(out, "chomp-findings.json")))
        self.assertEqual(outputs["has_direct"], "yes")
        self.assertEqual(outputs["over_cap"], "no")

    def test_over_cap_writes_synthetic_findings(self):
        rc, out, outputs = self._run_main(["--max-lines", "3"])
        self.assertEqual(rc, 0)
        with open(os.path.join(out, "chomp-findings.json"),
                  encoding="utf-8") as fh:
            findings = json.load(fh)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["severity"], "Critical")
        self.assertEqual(outputs["over_cap"], "yes")

    def test_zero_base_is_rejected(self):
        with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": ""}):
            rc = range_review.main([
                "--repo", self.repo, "--base", "0" * 40,
                "--diff-out", os.path.join(self.tmp.name, "d"),
                "--meta-out", os.path.join(self.tmp.name, "m")])
        self.assertEqual(rc, 2)

    def test_nonpositive_max_lines_is_rejected(self):
        rc = range_review.main([
            "--repo", self.repo, "--base", self.a,
            "--max-lines", "0",
            "--diff-out", os.path.join(self.tmp.name, "d"),
            "--meta-out", os.path.join(self.tmp.name, "m")])
        self.assertEqual(rc, 2)


class ChompignoreRangeTest(unittest.TestCase):
    """CHOMP-94: a base carrying .chompignore filters the range diff."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = self.tmp.name
        _git(self.repo, "init", "-q", "-b", "main")
        _git(self.repo, "config", "user.email", "t@example.com")
        _git(self.repo, "config", "user.name", "Test")
        self.base = _commit(
            self.repo,
            {".chompignore": "**/schemas/**\n", "base.txt": "base\n"},
            "base with .chompignore")
        schema = "".join(f"schema line {i}\n" for i in range(50))
        self.landing = _commit(
            self.repo,
            {"core/data/schemas/8.json": schema,
             "src/lib.rs": "pub fn handle() {}\n"},
            "landing with a generated schema")

    def test_base_chompignore_filters_schema_and_records_meta(self):
        meta, diff_text, findings = range_review.prepare(
            self.repo, self.base, self.landing, 2000)
        self.assertIsNone(findings)  # producers run
        self.assertNotIn("schema line 0", diff_text)
        self.assertIn("chompignore: excluded by pattern '**/schemas/**' "
                      "(50 changed lines omitted)", diff_text)
        self.assertIn("pub fn handle", diff_text)
        self.assertEqual(meta["excluded_files"], [{
            "path": "core/data/schemas/8.json",
            "pattern": "**/schemas/**",
            "changed_lines": 50,
        }])
        # Changed lines are measured on the filtered diff.
        self.assertEqual(meta["changed_lines"], 1)

    def test_no_chompignore_at_base_records_no_exclusions(self):
        meta, _diff, _findings = range_review.prepare(
            self.repo, self.landing, self.landing, 2000)
        self.assertEqual(meta["excluded_files"], [])


if __name__ == "__main__":
    unittest.main()
