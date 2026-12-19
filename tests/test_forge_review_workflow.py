#!/usr/bin/env python3
"""Regression tests for the FRG-5 wiring in .github/workflows/chomp-review.yml
(renamed from forge-review.yml in the Chomp rename, CHOMP-56).

FRG-5 wires PR-Agent's ticket context into the Forge GitHub workflow:
an optional LINEAR_API_KEY secret (declared, and forwarded to the PR-Agent
producer step only) plus pr_reviewer.check_pr_additional_content enabled via
dynaconf env override. The producer stays silent and fail-soft.

Verified against the pinned pr-agent 0.49.0 source (wheel inspect):
- The package contains no "linear" reference: LINEAR_API_KEY is not a key
  pr-agent reads; forwarding is future-proof and a no-op when absent.
- check_pr_additional_content appears only in pr-agent's help docs; no .py
  module or configuration.toml default reads it. Setting
  PR_REVIEWER__CHECK_PR_ADDITIONAL_CONTENT follows the same dynaconf
  SECTION__KEY env convention the workflow already uses (CONFIG__MODEL,
  OPENROUTER__KEY), so a pr-agent version that honors the flag picks it up.
- In --diff-file plain-diff mode the handler cannot resolve tickets:
  PlainDiffGitProvider.get_pr_title() returns "Local diff review",
  get_pr_description_full()/get_pr_branch()/get_commit_messages() return "",
  so ticket extraction has no title/description/branch to work from. The
  narrow fallback (secret forwarding + flag, no PR-context guessing) is
  therefore the whole of this change; no invented env keys are passed.

Run:  python3 -m unittest discover -s tests -v
"""
import os
import re
import subprocess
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


class ForgeReviewWorkflowTest(unittest.TestCase):
    def test_linear_api_key_declared_optional(self):
        text = _read(WORKFLOW)
        decl = re.search(
            r"(?m)^    secrets:\n(?:^ {6,}.*\n)*?"
            r"^      LINEAR_API_KEY:\n^        required: false\n",
            text,
        )
        self.assertIsNotNone(
            decl, "workflow_call.secrets must declare LINEAR_API_KEY with required: false"
        )

    def test_pr_agent_step_forwards_secret_and_flag(self):
        steps = _steps(_read(WORKFLOW))
        producer = [b for n, b in steps if n.startswith("PR-Agent producer")]
        self.assertEqual(len(producer), 1, "expected exactly one PR-Agent producer step")
        body = producer[0]
        self.assertIn("LINEAR_API_KEY: ${{ secrets.LINEAR_API_KEY }}", body)
        self.assertIn('PR_REVIEWER__CHECK_PR_ADDITIONAL_CONTENT: "true"', body)

    def test_linear_secret_forwarded_to_pr_agent_and_ticket_steps(self):
        # FRG-6b: the ticket step also receives LINEAR_API_KEY (consumer
        # key for the Linear GraphQL fetch); no other step may hold it.
        steps = _steps(_read(WORKFLOW))
        holders = [n for n, b in steps if "secrets.LINEAR_API_KEY" in b]
        self.assertEqual(
            holders,
            ["Fetch linked ticket context",
             "PR-Agent producer (silent, plain-diff)"],
            "LINEAR_API_KEY must be forwarded only to the ticket and "
            "PR-Agent producer steps",
        )

    def test_producer_stays_silent_plain_diff_fail_soft(self):
        text = _read(WORKFLOW)
        # fallback() shape preserved exactly.
        self.assertIn(
            "          fallback() {\n"
            '            echo "::warning::$1"\n'
            "            printf '## PR Reviewer Guide\\n\\n(%s)\\n' \"$1\" > ../forge/pr-agent-findings.md\n"
            "          }",
            text,
        )
        # Still plain-diff mode, still pinned unmodified install, still soft exits.
        self.assertIn("--diff-file=../forge/mr.diff", text)
        self.assertIn('"pr-agent[github]==${{ inputs.pr_agent_version }}"', text)
        steps = _steps(_read(WORKFLOW))
        body = [b for n, b in steps if n.startswith("PR-Agent producer")][0]
        self.assertEqual(body.count("exit 0"), 2, "both fallback paths must stay fail-soft")

    def test_readme_documents_optional_secret(self):
        text = _read(README)
        self.assertIn("LINEAR_API_KEY", text)
        self.assertIn("CHECK_PR_ADDITIONAL_CONTENT", text)

    def test_job_level_concurrency_serializes_per_pr(self):
        # FRG-11: the review job serializes runs per caller-repo PR so
        # concurrent pushes cannot post duplicate consolidated reviews.
        # Extract the job block so a stray copy elsewhere cannot pass.
        text = _read(WORKFLOW)
        m = re.search(r"(?m)^  review:\n(.*?)(?=^    steps:\n)", text,
                      re.DOTALL)
        self.assertIsNotNone(m, "jobs.review block must exist")
        job_head = m.group(1)
        conc = re.search(
            r"(?m)^    concurrency:\n"
            r"^      group: chomp-review-\$\{\{ github\.repository \}\}"
            r"-\$\{\{ inputs\.pr_number \|\| github\.event\.pull_request\.number \}\}\n"
            r"^      cancel-in-progress: false\n"
            r"^      queue: max\n",
            job_head,
        )
        self.assertIsNotNone(
            conc, "jobs.review must carry the per-PR concurrency block")

    def test_chomp_agent_flag_defaults_off(self):
        """The 2.0 flag is opt-in: the effective default is "off", which
        pins byte-for-byte 1.x behavior. Post-rename the primary input
        is chomp_agent (default "" = unset); the resolver falls back to
        forge_agent (default "off") when chomp_agent is unset, and a
        chomp_agent value always wins when set."""
        text = _read(WORKFLOW)
        _, _, tail = text.partition("\n      chomp_agent:")
        block, _, _ = tail.partition("\n      forge_ref:")
        self.assertIn("type: string", block)
        self.assertIn('default: ""', block)
        _, _, tail = text.partition("\n      forge_agent:")
        block, _, _ = tail.partition("\n    secrets:")
        self.assertIn("type: string", block)
        self.assertIn('default: "off"', block)
        steps = dict(_steps(text))
        resolver = steps["Resolve Chomp inputs"]
        self.assertIn('agent=${CHOMP_AGENT:-$FORGE_AGENT}', resolver)
        self.assertIn(
            'ref="${CHOMP_REF:-${FORGE_REF:-$OWN_WORKFLOW_SHA}}"', resolver)
        self.assertIn('app_id=${CHOMP_APP_ID:-$FORGE_APP_ID}', resolver)

    def test_two_dot_zero_steps_run_only_behind_the_flag(self):
        """Fetch, toolchain, cache, build, and chomp steps are all
        marker-gated and flag-gated; producers keep running for off
        and shadow, and chomp fails visibly except in shadow."""
        steps = dict(_steps(_read(WORKFLOW)))
        for name in (
            "Fetch base branch for the contract channel",
            "Install Rust toolchain",
            "Restore chomp build cache",
            "Build chomp (release)",
            "Chomp review (2.0 producers + synthesis)",
        ):
            body = steps[name]
            self.assertIn(
                "steps.marker.outputs.review_needed == 'yes'", body, name)
            self.assertIn("steps.cfg.outputs.agent != 'off'", body, name)
        for name in (
            "PR-Agent producer (silent, plain-diff)",
            "Thermos correctness lens",
            "Thermos structure lens",
        ):
            body = steps[name]
            self.assertIn("steps.cfg.outputs.agent == 'off'", body, name)
            self.assertIn("steps.cfg.outputs.agent == 'shadow'", body, name)
        chomp = steps["Chomp review (2.0 producers + synthesis)"]
        self.assertIn("continue-on-error: ${{ steps.cfg.outputs.agent == 'shadow' }}", chomp)

    def test_master_posts_chomp_outputs_when_flag_on(self):
        """The Master step keeps its name and re-check routing, and
        branches to the post-only mode when the flag is on."""
        steps = dict(_steps(_read(WORKFLOW)))
        names = list(steps)
        idx_recheck = names.index("Re-check for an existing consolidated review")
        self.assertTrue(names[idx_recheck + 1].startswith("Master"))
        master_body = steps[names[idx_recheck + 1]]
        self.assertIn("${{ steps.cfg.outputs.agent }}", master_body)
        self.assertIn("--final-findings chomp-findings.json", master_body)
        self.assertIn("--decisions chomp-decisions.json", master_body)

    def test_shadow_upload_records_but_never_posts(self):
        """Shadow mode uploads chomp's outputs as artifacts on every
        outcome; nothing else references the chomp files."""
        steps = dict(_steps(_read(WORKFLOW)))
        upload = steps["Upload Chomp 2.0 shadow outputs"]
        self.assertIn("if: always() && steps.cfg.outputs.agent == 'shadow'", upload)
        self.assertIn("forge/chomp-findings.json", upload)
        self.assertIn("forge/chomp-decisions.json", upload)

    def test_decision_log_uploaded_on_every_run(self):
        """CHOMP-81: the decision log's per-producer stage records are
        the troubleshooting evidence for a review, so they upload on
        every run — not only in shadow mode. Runs that never produce
        the file (verify mode, 1.x) are covered by ignore."""
        steps = dict(_steps(_read(WORKFLOW)))
        upload = steps["Upload Chomp decision log"]
        self.assertIn("if: always()", upload)
        if_line = next(l for l in upload.splitlines() if "if:" in l)
        self.assertNotIn("shadow", if_line,
                         "the upload must not be gated to shadow mode")
        self.assertIn("name: chomp-decisions", upload)
        self.assertIn("forge/chomp-decisions.json", upload)
        self.assertIn("if-no-files-found: ignore", upload)

    def test_marker_steps_pass_env_pr_number_to_both_lookups(self):
        # Regression (v2.1.1): the dual-marker inline snippets once passed
        # a bare `number` variable to the legacy-marker lookup; it only
        # evaluated when no chomp-marker review existed, which is every
        # fresh PR, so the marker check crashed with NameError.
        steps = _steps(_read(WORKFLOW))
        for name, body in steps:
            if "consolidated review" in name and "Check" in name or "Re-check" in name:
                self.assertNotIn(", number, token", body, name)
                self.assertEqual(
                    body.count('os.environ["PR_NUMBER"]'), 2, name)

    def test_marker_recheck_step_order_and_routing(self):
        # FRG-11: a marker re-check immediately before Master routes the
        # queued run to verify; producers keep gating on the first check.
        steps = _steps(_read(WORKFLOW))
        names = [n for n, _ in steps]
        self.assertEqual(names.count(
            "Re-check for an existing consolidated review"), 1,
            "expected exactly one marker re-check step")
        idx_recheck = names.index(
            "Re-check for an existing consolidated review")
        self.assertEqual(
            names[idx_recheck - 1], "Thermos structure lens",
            "re-check must run after the Thermos structure lens")
        self.assertTrue(
            names[idx_recheck + 1].startswith("Master"),
            "re-check must sit immediately before the Master step")
        recheck_id = [b for n, b in steps
                      if n == "Re-check for an existing consolidated review"][0]
        self.assertIn("id: marker_recheck", recheck_id)
        self.assertIn("chomp:consolidated-review", recheck_id)
        self.assertIn("forge:consolidated-review", recheck_id,
                      "re-check must also recognize pre-rename reviews")
        self.assertIn("GITHUB_OUTPUT", recheck_id)
        self.assertIn('"exists=%s', recheck_id)
        self.assertIn('"yes" if found else "no"', recheck_id)
        self.assertNotIn("LINEAR_API_KEY", recheck_id)
        master_body = [b for n, b in steps if n.startswith("Master")][0]
        self.assertIn("steps.marker_recheck.outputs.exists", master_body)
        self.assertNotIn("steps.marker.outputs.exists", master_body)
        for n, b in steps:
            if n.startswith(("PR-Agent producer", "Thermos correctness",
                             "Thermos structure")):
                self.assertIn("steps.marker.outputs.review_needed", b,
                              "%s must still gate on the first marker check"
                              % n)


class ScriptsRefFallbackTest(unittest.TestCase):
    """CHOMP-102: the scripts checkout ref resolves chomp_ref, then
    forge_ref, then the workflow's own invoked commit - never an
    unpinned main. forge_ref used to default to "main", so a caller
    that pinned `uses:` by tag but omitted chomp_ref silently ran
    scripts from main; the two-spot pin that prevented it was itself
    the desync hazard Chomp flagged on Stratum PR #203."""

    def _input_block(self, text, name):
        _, _, tail = text.partition("\n      %s:" % name)
        lines = []
        for line in tail.splitlines()[1:]:
            if re.match(r"^      \S", line):
                break
            lines.append(line)
        return "\n".join(lines)

    def test_forge_ref_default_is_empty_not_main(self):
        block = self._input_block(_read(WORKFLOW), "forge_ref")
        self.assertIn('default: ""', block)
        self.assertNotIn('default: "main"', block)

    def test_ref_input_descriptions_document_own_ref_fallback(self):
        text = _read(WORKFLOW)
        for name in ("chomp_ref", "forge_ref"):
            self.assertIn(
                "own pinned commit", self._input_block(text, name), name)

    def test_resolver_feeds_job_workflow_sha_as_last_resort(self):
        steps = dict(_steps(_read(WORKFLOW)))
        resolver = steps["Resolve Chomp inputs"]
        # job.workflow_sha, not a github-context property: in a called
        # workflow the github context belongs to the caller, while the
        # job context names the workflow file that defines the job.
        self.assertIn("OWN_WORKFLOW_SHA: ${{ job.workflow_sha }}", resolver)
        self.assertIn(
            'ref="${CHOMP_REF:-${FORGE_REF:-$OWN_WORKFLOW_SHA}}"', resolver)
        self.assertIn("Chomp scripts checkout ref: $ref", resolver)

    def test_scripts_checkout_consumes_resolved_ref(self):
        steps = dict(_steps(_read(WORKFLOW)))
        checkout = steps["Check out Chomp scripts"]
        self.assertIn("ref: ${{ steps.cfg.outputs.ref }}", checkout)
        self.assertIn(
            "repository: shippopotamuslabs/chomp-reviewer", checkout)

    def test_fallback_chain_precedence_by_evaluation(self):
        # Evaluate the exact expansion the workflow ships, under bash:
        # an explicit chomp_ref wins, then an explicit forge_ref, then
        # the workflow's own commit when both inputs are empty.
        text = _read(WORKFLOW)
        m = re.search(
            r"\$\{CHOMP_REF:-\$\{FORGE_REF:-\$OWN_WORKFLOW_SHA\}\}", text)
        self.assertIsNotNone(m, "resolver fallback chain not found")
        expr = m.group(0)
        cases = [
            ({"CHOMP_REF": "vX", "FORGE_REF": "vY",
              "OWN_WORKFLOW_SHA": "ownsha"}, "vX"),
            ({"CHOMP_REF": "", "FORGE_REF": "vY",
              "OWN_WORKFLOW_SHA": "ownsha"}, "vY"),
            ({"CHOMP_REF": "", "FORGE_REF": "",
              "OWN_WORKFLOW_SHA": "ownsha"}, "ownsha"),
        ]
        for extra, expected in cases:
            env = {"PATH": os.environ["PATH"]}
            env.update(extra)
            out = subprocess.run(
                ["bash", "-c", 'printf %s "' + expr + '"'],
                env=env, capture_output=True, text=True)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual(out.stdout, expected, extra)


class SizeGateWorkflowTest(unittest.TestCase):
    """CHOMP-61: the size gate refuses oversized PRs deterministically.

    The max_diff_lines input carries the cap (default 2000 changed
    lines); one marker-gated step runs size_gate.py after the diff is
    fetched and before every producer, so an oversized PR posts its
    size verdict and fails without anything reaching synthesis.
    """

    def test_max_diff_lines_input_defaults_to_2000(self):
        text = _read(WORKFLOW)
        _, _, tail = text.partition("\n      max_diff_lines:")
        block, _, _ = tail.partition("\n      forge_agent:")
        self.assertIn("type: string", block)
        self.assertIn('default: "2000"', block)

    def test_size_gate_step_shape(self):
        steps = _steps(_read(WORKFLOW))
        gates = [b for n, b in steps if n == "Enforce the PR size limit"]
        self.assertEqual(len(gates), 1, "expected exactly one size gate step")
        body = gates[0]
        self.assertIn("steps.marker.outputs.review_needed == 'yes'", body)
        self.assertIn("python3 .forge/size_gate.py", body)
        self.assertIn('--max-lines "$MAX_DIFF_LINES"', body)
        self.assertIn("MAX_DIFF_LINES: ${{ inputs.max_diff_lines }}", body)
        self.assertIn('PR_NUMBER: ${{ steps.prctx.outputs.number }}', body)
        self.assertIn('HEAD_SHA: ${{ steps.prctx.outputs.head_sha }}', body)

    def test_size_gate_runs_after_marker_check_before_producers(self):
        names = [n for n, _ in _steps(_read(WORKFLOW))]
        gate = names.index("Enforce the PR size limit")
        self.assertGreater(
            gate, names.index("Check for an existing consolidated review"))
        for later in (
            "Fetch base branch for the contract channel",
            "Chomp review (2.0 producers + synthesis)",
            "PR-Agent producer (silent, plain-diff)",
            "Thermos correctness lens",
            "Thermos structure lens",
        ):
            self.assertLess(gate, names.index(later), later)
        master = next(i for i, n in enumerate(names) if n.startswith("Master"))
        self.assertLess(gate, master)

    def test_readme_documents_max_diff_lines(self):
        self.assertIn("max_diff_lines", _read(README))


class ChompignoreWorkflowTest(unittest.TestCase):
    """CHOMP-94: .chompignore filtering runs on mr.diff right after
    the fetch, before the size gate and every producer, and reads its
    patterns from the PR's base sha, never the head."""

    def test_chompignore_step_shape(self):
        steps = _steps(_read(WORKFLOW))
        found = [b for n, b in steps if n == "Apply .chompignore exclusions"]
        self.assertEqual(len(found), 1, "expected exactly one chompignore step")
        body = found[0]
        self.assertIn("python3 .forge/chompignore.py", body)
        self.assertIn('--base-ref "$BASE_REF"', body)
        self.assertIn(
            "BASE_REF: ${{ steps.prctx.outputs.base_sha }}", body)
        self.assertIn(
            "GITHUB_TOKEN: ${{ steps.app-token.outputs.token }}", body)
        self.assertNotIn("pull_request.head.sha", body)

    def test_chompignore_runs_after_fetch_before_size_gate(self):
        names = [n for n, _ in _steps(_read(WORKFLOW))]
        step = names.index("Apply .chompignore exclusions")
        self.assertGreater(step, names.index("Fetch PR diff"))
        self.assertLess(step, names.index("Enforce the PR size limit"))
        self.assertLess(
            step, names.index("Check for an existing consolidated review"))


class RuntimeModelConfigWorkflowTest(unittest.TestCase):
    """CHOMP-105: the model and reasoning effort resolve at runtime -
    caller input, else the CHOMP_MODEL / CHOMP_REASONING_EFFORT
    Actions variables, else each transport's code default - so a
    model swap is a GitHub settings change, not a release."""

    def test_reasoning_effort_input_declared(self):
        text = _read(WORKFLOW)
        decl = re.search(
            r"(?m)^      reasoning_effort:\n(?:^ {8,}.*\n)+?^        default: \"\"$",
            text,
        )
        self.assertIsNotNone(
            decl, "workflow_call.inputs must declare reasoning_effort (default empty)")

    def test_resolve_step_applies_input_then_variable_precedence(self):
        steps = _steps(_read(WORKFLOW))
        found = [b for n, b in steps if n == "Resolve Chomp inputs"]
        self.assertEqual(len(found), 1)
        body = found[0]
        self.assertIn("MODEL_INPUT: ${{ inputs.model }}", body)
        self.assertIn("MODEL_VAR: ${{ vars.CHOMP_MODEL }}", body)
        self.assertIn("REASONING_INPUT: ${{ inputs.reasoning_effort }}", body)
        self.assertIn("REASONING_VAR: ${{ vars.CHOMP_REASONING_EFFORT }}", body)
        self.assertIn('resolved_model="${MODEL_INPUT:-$MODEL_VAR}"', body)
        self.assertIn('echo "model=$resolved_model"', body)
        # CHOMP-107: an empty resolution fails the step before any
        # model step runs; there is no code default behind it.
        self.assertIn('if [ -z "$resolved_model" ]; then', body)
        self.assertIn("No model configured", body)
        self.assertIn(
            'echo "reasoning_effort=${REASONING_INPUT:-$REASONING_VAR}"', body)

    def test_every_model_step_consumes_the_resolved_outputs(self):
        text = _read(WORKFLOW)
        self.assertNotIn("inputs.model", text.replace(
            "MODEL_INPUT: ${{ inputs.model }}", ""))
        holders = [n for n, b in _steps(text)
                   if "steps.cfg.outputs.model" in b]
        self.assertEqual(
            holders,
            ["Chomp review (2.0 producers + synthesis)",
             "PR-Agent producer (silent, plain-diff)",
             "Thermos correctness lens",
             "Thermos structure lens",
             "Master — post the consolidated review (verify on re-push)"])
        for name in holders:
            body = dict(_steps(text))[name]
            self.assertIn(
                "CHOMP_REASONING_EFFORT: ${{ steps.cfg.outputs.reasoning_effort }}",
                body, name)

    def test_pr_agent_step_uses_resolved_effort_not_hardcoded_max(self):
        steps = _steps(_read(WORKFLOW))
        producer = [b for n, b in steps if n.startswith("PR-Agent producer")]
        self.assertEqual(len(producer), 1)
        body = producer[0]
        self.assertIn('REASONING_EFFORT="${CHOMP_REASONING_EFFORT:-max}"', body)
        self.assertIn('CONFIG__REASONING_EFFORT="$REASONING_EFFORT"', body)
        self.assertIn('OPENROUTER__REASONING_EFFORT="$REASONING_EFFORT"', body)
        self.assertNotIn('CONFIG__REASONING_EFFORT="max"', body)


if __name__ == "__main__":
    unittest.main()
