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
import json
import os
import re
import subprocess
import sys
import tempfile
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
        self.assertIn('FORCE_REVIEW: ${{ inputs.force_review }}', body)
        self.assertIn('os.environ.get("FORCE_REVIEW") == "true"', body,
                      "the provenance check must bind on forced reviews")
        self.assertIn('head.get("repo")', body)
        self.assertIn('base.get("repo")', body)
        self.assertIn("head_repo != base_repo", body,
                      "a forced review must compare head and base repos")
        self.assertIn("never runs on a fork head", body)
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
                if line.lstrip().startswith("#"):
                    continue  # the header's caller example is a comment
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
    """The caller shape is documented in both the README example and
    the reusable workflow's header comment, in each doc's style: a
    secret-free guard job that vets the @chomp mention, and ONE review
    job for both triggers, so the pin lives in exactly one place."""

    def _assert_snippet(self, text, ref):
        self.assertIn("chomp-guard:", text)
        self.assertNotIn("chomp-fresh-review:", text)
        self.assertEqual(
            text.count("chomp-review.yml@"), 1,
            "the caller must carry exactly one reusable-workflow pin")
        self.assertIn(
            "uses: shippopotamuslabs/chomp-reviewer/.github/workflows/"
            "chomp-review.yml@%s" % ref, text)
        # Guard: event gate, bot exclusion, association allowlist,
        # anchored command, fork refusal - all before any secret.
        self.assertIn("if: github.event_name == 'issue_comment'", text)
        self.assertIn("COMMENTER_TYPE: ${{ github.event.comment.user.type }}",
                      text)
        self.assertIn('os.environ.get("COMMENTER_TYPE") == "Bot"', text)
        self.assertIn('"OWNER", "MEMBER", "COLLABORATOR"', text)
        self.assertIn('re.match(r"@chomp\\b", body)', text)
        self.assertIn("the PR head lives in", text)
        self.assertIn("never runs on a fork head", text)
        # Single review job: folded guard covering both triggers,
        # force/pr_number derived from the event.
        self.assertIn("needs: chomp-guard", text)
        self.assertIn("if: >-", text)
        self.assertIn("always() &&", text)
        self.assertIn("github.event_name == 'pull_request' ||", text)
        self.assertIn("needs.chomp-guard.outputs.fresh == 'true'", text)
        self.assertIn(
            "force_review: ${{ github.event_name == 'issue_comment' "
            "&& 'true' || '' }}", text)
        self.assertIn(
            "group: chomp-review-${{ github.event.pull_request.number "
            "|| github.event.issue.number }}", text)
        self.assertIn(
            "cancel-in-progress: ${{ github.event_name == "
            "'issue_comment' }}", text)
        self.assertIn("pr_number: ${{ github.event.issue.number }}", text)
        # CHOMP-110 regression: the caller concurrency block must not
        # carry a queue property. GitHub rejects queue: max combined
        # with cancel-in-progress: true as a workflow validation
        # error, and the expression above evaluates to true exactly
        # on issue_comment - an approved @chomp run (enclave run
        # 50660064915) failed at job scheduling, the review job was
        # never created, and @chomp fresh reviews never worked live.
        # FIFO queuing belongs to the reusable workflow's own job
        # group (cancel-in-progress: false + queue: max).
        job_at = text.index("chomp-review:")
        block_start = text.index("concurrency:", job_at)
        block_end = text.index("uses:", block_start)
        block = text[block_start:block_end]
        self.assertIn("cancel-in-progress:", block)
        self.assertNotIn(
            "queue:", block,
            "caller concurrency must not set queue: GitHub rejects "
            "queue: max with cancel-in-progress: true (CHOMP-110)")

    def test_readme_caller_snippet(self):
        self._assert_snippet(_read(README), "<sha> # v2.8.1")

    def test_workflow_header_caller_snippet(self):
        self._assert_snippet(_read(WORKFLOW), "<sha> # vX.Y.Z")


def _prctx_script():
    steps = dict(_steps(_read(WORKFLOW)))
    body = steps["Resolve PR context"]
    script = body.split("<<'PY'", 1)[1]
    script = script.split("\n          PY", 1)[0]
    lines = [ln[10:] if ln.startswith("          ") else ln
             for ln in script.splitlines()]
    return "\n".join(lines) + "\n"


def _run_prctx(tmp, pr, force_review):
    event_path = os.path.join(tmp, "event.json")
    with open(event_path, "w", encoding="utf-8") as fh:
        json.dump({"pull_request": pr}, fh)
    out_path = os.path.join(tmp, "outputs.txt")
    script_path = os.path.join(tmp, "prctx.py")
    with open(script_path, "w", encoding="utf-8") as fh:
        fh.write(_prctx_script())
    env = dict(os.environ)
    env.update({
        "GITHUB_EVENT_PATH": event_path,
        "GITHUB_OUTPUT": out_path,
        "PR_NUMBER_INPUT": "",
        "FORCE_REVIEW": force_review,
    })
    proc = subprocess.run(
        [sys.executable, script_path],
        capture_output=True, text=True, cwd=tmp, env=env)
    outputs = ""
    if os.path.exists(out_path):
        with open(out_path, encoding="utf-8") as fh:
            outputs = fh.read()
    return proc, outputs


def _pr(head_repo):
    return {
        "number": 7,
        "state": "open",
        "title": "t",
        "body": "b",
        "head": {"sha": "abc123", "ref": "feature",
                 "repo": {"full_name": head_repo} if head_repo else None},
        "base": {"sha": "def456", "ref": "main",
                 "repo": {"full_name": "shippopotamuslabs/enclave"}},
    }


class ResolvePrContextProvenanceExecTest(unittest.TestCase):
    """Execute the prctx step's Python: a forced review must refuse a
    fork head (and a deleted fork) and accept a same-repo head; an
    unforced run is not provenance-gated."""

    def test_forced_review_refuses_fork_head(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, outputs = _run_prctx(tmp, _pr("attacker/enclave"), "true")
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("never runs on a fork head", proc.stdout)
            self.assertNotIn("head_sha", outputs)

    def test_forced_review_refuses_deleted_fork(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, _ = _run_prctx(tmp, _pr(None), "true")
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)

    def test_forced_review_accepts_same_repo_head(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, outputs = _run_prctx(
                tmp, _pr("shippopotamuslabs/enclave"), "true")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("head_sha=abc123", outputs)

    def test_unforced_run_is_not_provenance_gated(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, outputs = _run_prctx(tmp, _pr("attacker/enclave"), "")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("head_sha=abc123", outputs)


if __name__ == "__main__":
    unittest.main()
