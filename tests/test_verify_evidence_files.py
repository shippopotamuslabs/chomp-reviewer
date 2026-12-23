#!/usr/bin/env python3
"""Regression tests for CHOMP-100: verify-on-repush evidence assembly.

Bug: verify built the verifier's evidence only from files cited in the
`path[N-M]` bracket form. Companion files cited bare in Fix Focus Areas
(the test class a test-gap fix lands in, Enclave PR #403), conventional
companions never cited at all (Enclave PR #413), and files a finding
names in prose but never cites (ChatNotificationDeepLink, Enclave
PR #414) contributed neither diff sections nor final-state content, so
their fixes verified as NOT_ADDRESSED forever — with the verifier
narrating the absence as "no changes shown to X" / "X was not changed".

Fix: evidence_files() orders cited files (bracketed or bare), then
conventional companions the current diff changes, then prose-named
files the diff changes; the prompt carries the PR's changed-file list
and guidance against asserting an unshown file is unchanged.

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

PROD = ("core/application/src/main/kotlin/com/browntowndev/enclave/"
        "application/usecase/download/CheckModelEligibilityUseCase.kt")
TEST = ("core/application/src/test/kotlin/com/browntowndev/enclave/"
        "application/usecase/download/CheckModelEligibilityUseCaseTest.kt")


def _section(path, body):
    return f"diff --git a/{path} b/{path}\n{body}"


def _agent_prompt_body(focus_lines, description="A finding."):
    return (
        "Medium finding.\n\n"
        "<details>\n<summary><strong>Agent Prompt</strong></summary>\n\n```\n"
        f"## Issue description\n{description}\n\n"
        "## Fix Focus Areas\n" + "\n".join(focus_lines) + "\n\n"
        "## Recommended Fix\nDo the thing.\n```\n\n</details>"
    )


class BareCitationTest(unittest.TestCase):
    def test_bare_test_file_in_fix_focus_areas_is_extracted(self):
        # Enclave PR #403's actual citation shape: production file
        # bracketed, companion test file bare.
        body = _agent_prompt_body([f"- {PROD}[44-45]", f"- {TEST}"])
        self.assertEqual(verify.extract_focus_files(body), [PROD, TEST])

    def test_section_pass_ignores_prose_and_versions(self):
        body = (
            "See v1.0.9 (2026-09-23) and note [3] for context.\n"
            + _agent_prompt_body([f"- {PROD}[44-45]"])
            + "\nCode [x](https://example.com/blob/y) for reference."
        )
        self.assertEqual(verify.extract_focus_files(body), [PROD])

    def test_bracket_citations_outside_section_still_found(self):
        body = "Fix it in " + PROD + "[1-2] please."
        self.assertEqual(verify.extract_focus_files(body), [PROD])


class CompanionCandidatesTest(unittest.TestCase):
    def test_main_pairs_with_test_suffixed_test_file(self):
        cands = verify.companion_candidates(PROD)
        self.assertEqual(cands[0], TEST)

    def test_test_pairs_back_with_main_file(self):
        cands = verify.companion_candidates(TEST)
        self.assertEqual(cands[0], PROD)

    def test_unrelated_path_has_no_companions(self):
        self.assertEqual(verify.companion_candidates("README.md"), [])


class EvidenceFilesTest(unittest.TestCase):
    def test_companion_included_only_when_diff_changes_it(self):
        body = _agent_prompt_body([f"- {PROD}[44-45]"])
        diff = "\n".join([
            _section(PROD, "@@ -1 +1 @@\n+x"),
            _section(TEST, "@@ -1,0 +1,40 @@\n+class T {}"),
        ])
        self.assertEqual(verify.evidence_files(body, diff), [PROD, TEST])
        diff_prod_only = _section(PROD, "@@ -1 +1 @@\n+x")
        self.assertEqual(verify.evidence_files(body, diff_prod_only), [PROD])

    def test_prose_named_changed_file_is_included(self):
        # Enclave PR #414: ChatNotificationDeepLink discussed, never cited.
        dl = ("app/src/main/kotlin/com/browntowndev/enclave/presentation/"
              "navigation/ChatNotificationDeepLink.kt")
        nav = ("app/src/main/kotlin/com/browntowndev/enclave/presentation/"
               "navigation/ChatNavGraph.kt")
        body = _agent_prompt_body(
            [f"- {nav}[26-46]"],
            description="The deep-link pattern ChatNotificationDeepLink."
                        "URI_PATTERN still hardcodes the literal.")
        diff = "\n".join([
            _section(nav, "@@ -1 +1 @@\n+x"),
            _section(dl, '@@ -1 +1 @@\n+const val URI_PATTERN = '
                         '"enclave://chat/{${ChatNavArgs.CHAT_ID}}"'),
        ])
        self.assertEqual(verify.evidence_files(body, diff), [nav, dl])

    def test_short_stems_are_not_prose_matches(self):
        routes = ("app/src/main/kotlin/com/browntowndev/enclave/presentation/"
                  "navigation/Routes.kt")
        body = _agent_prompt_body([f"- {PROD}[1-2]"],
                                  description="Routes are wrong.")
        diff = "\n".join([
            _section(PROD, "@@ -1 +1 @@\n+x"),
            _section(routes, "@@ -1 +1 @@\n+y"),
        ])
        self.assertNotIn(routes, verify.evidence_files(body, diff))

    def test_focus_areas_past_prompt_truncation_still_count(self):
        # The Agent Prompt repeats the description, so citations sit near
        # the end of long bodies; evidence must come from the full body,
        # not the 4000-char prompt truncation.
        body = _agent_prompt_body(
            [f"- {PROD}[44-45]", f"- {TEST}"],
            description="Long. " * 900)
        self.assertGreater(len(body), 4000)
        diff = "\n".join([
            _section(PROD, "@@ -1 +1 @@\n+x"),
            _section(TEST, "@@ -1,0 +1,9 @@\n+class T {}"),
        ])
        self.assertEqual(verify.evidence_files(body, diff), [PROD, TEST])


class CitedUnionIntegrationTest(unittest.TestCase):
    # main() builds the content-mode allowed set from evidence_files()
    # over every item body; bare citations and companions must land in
    # that union.
    def test_bare_cited_test_file_in_union(self):
        body = _agent_prompt_body([f"- {PROD}[44-45]", f"- {TEST}"])
        diff = "\n".join([
            _section(PROD, "@@ -1 +1 @@\n+prod"),
            _section(TEST, "@@ -1,0 +1,77 @@\n+    @Test fun included() {}"),
        ])
        self.assertEqual(verify.evidence_files(body, diff), [PROD, TEST])

    def test_companion_in_union(self):
        body = _agent_prompt_body([f"- {PROD}[44-45]"])
        diff = "\n".join([
            _section(PROD, "@@ -1 +1 @@\n+prod"),
            _section(TEST, "@@ -1,0 +1,40 @@\n+class CompanionTest {}"),
        ])
        self.assertEqual(verify.evidence_files(body, diff), [PROD, TEST])


class VerifyPromptTest(unittest.TestCase):
    def test_manifest_and_guidance_present_when_changed_files_given(self):
        prompt = verify.build_batched_verify_prompt(
            [{"id": "d1", "body": "finding"}], [PROD, TEST])
        self.assertIn("## Files changed in this PR (names only)", prompt)
        self.assertIn(f"- {TEST}", prompt)
        self.assertIn("must not be described as unchanged", prompt)
        self.assertIn("not a hardcoded literal", prompt)

    def test_no_manifest_by_default(self):
        prompt = verify.build_batched_verify_prompt(
            [{"id": "d1", "body": "finding"}], [])
        self.assertNotIn("Files changed in this PR", prompt)
        # Guidance is unconditional.
        self.assertIn("must not be described as unchanged", prompt)


if __name__ == "__main__":
    unittest.main()
