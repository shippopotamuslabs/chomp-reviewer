#!/usr/bin/env python3
"""Workflow wiring tests for the CHOMP-106 @chomp fresh review.

An @chomp mention in a PR comment routes (in the CALLER workflow) to
the reusable workflow with force_review="true" and pr_number set.
Inside the reusable workflow: a Resolve PR context step supplies every
PR field later steps need (issue_comment events carry no pull_request
payload) and refuses closed/merged PRs; the marker checks additionally
output review_needed / fresh; producers gate on review_needed; the
size gate supersedes when fresh; and the Master step's fresh branch
verifies the previous review's findings, collects the still-open ones
with carryover.py, and posts the fresh review with
--supersede --carried-over.

Run:  python3 -m unittest discover -s tests -v
"""
import os
import re
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
WORKFLOW = os.path.join(HERE, "..", ".github", "workflows", "chomp-review.yml")
README = os.path.join(HERE, "..", "README.md")


def _read(path):
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def _steps(text):
    """Split the jobs: review steps into (name, body) pairs, stdlib-only."""
    chunks = re.split(r"(?m)^      - name: ", text)
    named = []
    for chunk in chunks[1:]:
        name, _, body = chunk.partition("\n")
        named.append((name.strip(), body))
    return named


def _input_block(text, name):
    _, _, tail = text.partition("\n      %s:" % name)
    lines = []
    for line in tail.splitlines()[1:]:
        if re.match(r"^      \S", line):
            break
        lines.append(line)
    return "\n".join(lines)


class FreshReviewInputsTest(unittest.TestCase):
    def test_force_review_and_pr_number_inputs_declared(self):
        text = _read(WORKFLOW)
        for name in ("force_review", "pr_number"):
            block = _input_block(text, name)
            self.assertIn("type: string", block, name)
            self.assertIn('default: ""', block, name)

    def test_concurrency_uses_resolved_pr_number(self):
        text = _read(WORKFLOW)
        self.assertIn(
            "group: chomp-review-${{ github.repository }}-"
            "${{ inputs.pr_number || github.event.pull_request.number }}",
            text)


class ResolvePrContextTest(unittest.TestCase):
    def test_prctx_step_shape(self):
        steps = dict(_steps(_read(WORKFLOW)))
        self.assertIn("Resolve PR context", steps)
        body = steps["Resolve PR context"]
        self.assertIn("id: prctx", body)
        self.assertIn("GITHUB_EVENT_PATH", body)
        self.assertIn("get_pull_request", body,
                      "pr_number input path must fetch the PR via "
                      "github_backend.get_pull_request")
        self.assertIn('PR_NUMBER_INPUT: ${{ inputs.pr_number }}', body)
        self.assertIn('pr.get("state") != "open"', body)
        self.assertIn("not open; a fresh", body,
                      "a non-open PR must fail the step with a clear error")
        for output in ("number", "head_sha", "head_ref", "base_ref",
                       "base_sha", "title", "body"):
            self.assertIn('"%s"' % output, body)

    def test_prctx_runs_after_app_token_before_pr_checkout(self):
        names = [n for n, _ in _steps(_read(WORKFLOW))]
        prctx = names.index("Resolve PR context")
        self.assertGreater(prctx, names.index("Mint Chomp app token"))
        self.assertLess(prctx, names.index("Check out the pull request head"))
        # The scripts checkout must precede it: get_pull_request lives
        # in .forge/github_backend.py.
        self.assertGreater(prctx, names.index("Check out Chomp scripts"))

    def test_no_event_pull_request_refs_outside_concurrency(self):
        text = _read(WORKFLOW)
        for line in text.splitlines():
            if "github.event.pull_request" in line:
                self.assertTrue(
                    line.lstrip().startswith("group:"),
                    "event pull_request reference outside the concurrency "
                    "expression: %s" % line.strip())

    def test_later_steps_consume_prctx_outputs(self):
        steps = dict(_steps(_read(WORKFLOW)))
        checkout = steps["Check out the pull request head"]
        self.assertIn("ref: ${{ steps.prctx.outputs.head_sha }}", checkout)
        ticket = steps["Fetch linked ticket context"]
        self.assertIn("TICKET_BRANCH: ${{ steps.prctx.outputs.head_ref }}",
                      ticket)
        self.assertIn("TICKET_TITLE: ${{ steps.prctx.outputs.title }}", ticket)
        self.assertIn("TICKET_BODY: ${{ steps.prctx.outputs.body }}", ticket)
        chomp = steps["Chomp review (2.0 producers + synthesis)"]
        self.assertIn("/pull/${{ steps.prctx.outputs.number }}", chomp)
        self.assertIn("BASE_REF: ${{ steps.prctx.outputs.base_ref }}", chomp)


class MarkerOutputsTest(unittest.TestCase):
    def test_both_marker_steps_emit_review_needed_and_fresh(self):
        steps = _steps(_read(WORKFLOW))
        for name, body in steps:
            if name in ("Check for an existing consolidated review",
                        "Re-check for an existing consolidated review"):
                self.assertIn("FORCE_REVIEW: ${{ inputs.force_review }}",
                              body, name)
                self.assertIn('"review_needed=%s', body, name)
                self.assertIn('"fresh=%s', body, name)
                self.assertIn('os.environ.get("FORCE_REVIEW") == "true"',
                              body, name)

    def test_producer_gates_use_review_needed_not_exists(self):
        text = _read(WORKFLOW)
        self.assertNotIn("steps.marker.outputs.exists", text)
        gated = [b for n, b in _steps(text)
                 if "steps.marker.outputs.review_needed == 'yes'" in b]
        self.assertGreaterEqual(len(gated), 9,
                                "size gate + 2.0 steps + producers must "
                                "all gate on review_needed")


class SizeGateFreshTest(unittest.TestCase):
    def test_size_gate_supersedes_when_fresh(self):
        steps = dict(_steps(_read(WORKFLOW)))
        body = steps["Enforce the PR size limit"]
        self.assertIn("steps.marker.outputs.review_needed == 'yes'", body)
        self.assertIn('steps.marker.outputs.fresh', body)
        self.assertIn('SUPERSEDE="--supersede"', body)
        self.assertIn('$SUPERSEDE', body)


class MasterFreshBranchTest(unittest.TestCase):
    def _master(self):
        steps = dict(_steps(_read(WORKFLOW)))
        return steps["Master — post the consolidated review (verify on re-push)"]

    def test_master_branches_on_recheck_env(self):
        body = self._master()
        self.assertIn("FRESH: ${{ steps.marker_recheck.outputs.fresh }}", body)
        self.assertIn("EXISTS: ${{ steps.marker_recheck.outputs.exists }}",
                      body)
        self.assertIn('if [ "$FRESH" = "yes" ]', body)
        self.assertIn('elif [ "$EXISTS" = "yes" ]', body)

    def test_fresh_branch_verifies_collects_then_supersedes(self):
        body = self._master()
        fresh = body.split('if [ "$FRESH" = "yes" ]', 1)[1] \
                    .split('elif [ "$EXISTS" = "yes" ]', 1)[0]
        verify_at = fresh.index("python3 .forge/verify.py")
        carry_at = fresh.index("python3 .forge/carryover.py")
        master_at = fresh.index("python3 .forge/master.py")
        self.assertLess(verify_at, carry_at)
        self.assertLess(carry_at, master_at)
        self.assertIn('|| echo "::warning::Carry-over verification failed',
                      fresh, "verify failure must warn and continue")
        self.assertIn('--out carried-over.json', fresh)
        self.assertEqual(
            fresh.count("--supersede --carried-over carried-over.json"), 2,
            "both the agent=on and 1.x fresh branches supersede with "
            "the carried-over list")

    def test_non_fresh_branches_unchanged(self):
        body = self._master()
        rest = body.split('elif [ "$EXISTS" = "yes" ]', 1)[1]
        self.assertIn("python3 .forge/verify.py", rest)
        self.assertIn("--final-findings chomp-findings.json", rest)
        self.assertNotIn("--supersede", rest)


class CallerSnippetTest(unittest.TestCase):
    """The @chomp caller job is documented in both the README example
    and the reusable workflow's header comment, in each doc's style."""

    def _assert_snippet(self, text, tag):
        self.assertIn("chomp-fresh-review:", text)
        self.assertIn("issue_comment:", text)
        self.assertIn("types: [created]", text)
        self.assertIn("github.event_name == 'issue_comment'", text)
        self.assertIn("github.event.issue.pull_request", text)
        self.assertIn("github.event.issue.state == 'open'", text)
        self.assertIn("contains(github.event.comment.body, '@chomp')", text)
        self.assertIn(
            'contains(fromJSON(\'["OWNER", "MEMBER", "COLLABORATOR"]\'), '
            'github.event.comment.author_association)', text)
        self.assertIn('force_review: "true"', text)
        self.assertIn("pr_number: ${{ github.event.issue.number }}", text)
        self.assertIn("if: github.event_name == 'pull_request'", text)
        self.assertIn(
            "uses: shippopotamuslabs/chomp-reviewer/.github/workflows/"
            "chomp-review.yml@%s" % tag, text)

    def test_readme_caller_snippet(self):
        self._assert_snippet(_read(README), "v2.1.0")

    def test_workflow_header_caller_snippet(self):
        self._assert_snippet(_read(WORKFLOW), "<tag>")


if __name__ == "__main__":
    unittest.main()
