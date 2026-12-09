#!/usr/bin/env python3
"""Workflow-shape tests for .github/workflows/chomp-range-review.yml (CHOMP-85).

Stdlib-only text assertions, following test_forge_review_workflow.py: the
reusable workflow must take base/head/chomp_ref with explicit secrets
(never secrets: inherit), check out caller (full history) plus Chomp
scripts, filter via .forge/range_review.py, run the binary producers
only for a non-empty under-cap filtered range, upload the findings
artifact, serialize per repo, and post nothing to GitHub.
"""
import os
import re
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
WORKFLOW = os.path.join(HERE, "..", ".github", "workflows",
                        "chomp-range-review.yml")


def _read():
    with open(WORKFLOW, encoding="utf-8") as fh:
        return fh.read()


class RangeReviewWorkflowTest(unittest.TestCase):
    def test_range_inputs(self):
        text = _read()
        self.assertRegex(
            text,
            r"(?ms)^      base:\n.*?^        required: true$\n")
        self.assertIn("      head:\n", text)
        self.assertIn('default: "v2.5.0"', text)
        self.assertIn("Legacy alias of chomp_ref", text)

    def test_explicit_secrets_only(self):
        text = _read()
        self.assertIsNone(
            re.search(r"(?m)^\s*secrets:\s*inherit\s*$", text),
            "reusable workflow must never use secrets: inherit")
        self.assertIn("      OPENROUTER_API_KEY:\n        required: true\n",
                      text)
        self.assertIn("CHOMP_APP_PRIVATE_KEY:", text)
        self.assertIn("FORGE_APP_PRIVATE_KEY:", text)

    def test_no_github_posting_anywhere(self):
        text = _read()
        for forbidden in ("master.py", "verify.py", "post_issue_comment",
                          "find_marker_comment", "issues: write",
                          "pull-requests: write"):
            self.assertNotIn(forbidden, text)
        self.assertIn("    permissions:\n      contents: read\n", text)

    def test_serialized_per_repo_fifo(self):
        text = _read()
        self.assertIn(
            "      group: chomp-range-review-${{ github.repository }}\n"
            "      cancel-in-progress: false\n"
            "      queue: max\n", text)

    def test_two_checkout_pattern(self):
        text = _read()
        self.assertIn("          ref: ${{ steps.cfg.outputs.head }}\n"
                      "          fetch-depth: 0\n"
                      "          path: repo\n", text)
        self.assertIn("          repository: shippopotamuslabs/chomp-reviewer\n"
                      "          ref: ${{ steps.cfg.outputs.ref }}\n"
                      "          path: forge\n", text)

    def test_prepare_step_feeds_filtered_range(self):
        text = _read()
        self.assertIn("python3 .forge/range_review.py --repo ../repo", text)
        self.assertIn('--base "$RANGE_BASE" --head "$RANGE_HEAD"', text)
        self.assertIn('--max-lines "$MAX_DIFF_LINES"', text)
        self.assertIn('default: "2000"', text)  # CHOMP-61 cap default

    def test_producers_gated_on_direct_under_cap_range(self):
        text = _read()
        cond = ("if: steps.range.outputs.has_direct == 'yes' && "
                "steps.range.outputs.over_cap != 'yes'")
        # Rust toolchain, cache/build, and the review step gate alike.
        self.assertGreaterEqual(text.count(cond), 3)
        self.assertIn("./agent/target/release/chomp review", text)
        self.assertIn("--diff mr.diff", text)
        self.assertIn("--out-findings chomp-findings.json", text)
        self.assertIn("/commit/${HEAD_SHA}", text)

    def test_filer_job_wiring(self):
        text = _read()
        # linear_team input + optional LINEAR_API_KEY secret.
        self.assertIn("      linear_team:\n", text)
        self.assertIn("      LINEAR_API_KEY:\n        required: false\n", text)
        # file-tickets job: gated on team + review success, needs review.
        self.assertIn("  file-tickets:\n", text)
        self.assertIn("    needs: review\n", text)
        self.assertIn(
            "    if: inputs.linear_team != '' && needs.review.result == 'success'\n",
            text)
        # Downloads the review artifact and runs the stdlib filer
        # with the team from inputs (never hard-coded).
        self.assertIn("          name: chomp-range-review\n", text)
        self.assertIn("python3 .forge/linear_filer.py", text)
        self.assertIn('--team "$LINEAR_TEAM"', text)
        self.assertIn("LINEAR_TEAM: ${{ inputs.linear_team }}", text)
        self.assertIn("          name: chomp-range-filer-summary\n", text)
        # No team is hard-coded anywhere in the workflow.
        for team in ("ENC", "Enclave"):
            self.assertNotIn("linear_team: " + team, text)

    def test_findings_artifact_uploaded(self):
        text = _read()
        self.assertIn("          name: chomp-range-review\n", text)
        self.assertIn("            forge/chomp-findings.json\n", text)
        self.assertIn("            forge/chomp-range.json\n", text)


if __name__ == "__main__":
    unittest.main()