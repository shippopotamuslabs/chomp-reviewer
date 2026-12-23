#!/usr/bin/env python3
"""Regression tests for .forge/verify.py conformance re-check (FRG-7b).

On re-push, open conformance criteria ("not evident" / "contradicted")
from the rollup comment are verdicts in the one batched call (see
tests/test_verify_batched.py for that coverage); main then posts ONE
summary comment via post_conformance_recheck with addressed criteria
marked resolved in text. These tests pin the two live helpers main
uses directly: load_pending_conformance_criteria and
post_conformance_recheck (plus the body builder).

Run:  python3 -m unittest discover -s tests -v
"""
import importlib.util
import os
import unittest
from unittest import mock


def _load_verify():
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(here, "..", ".forge", "verify.py")
    spec = importlib.util.spec_from_file_location("verify_conformance", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


verify = _load_verify()

ROLLUP = """<!-- forge:consolidated-review sha:abc123 -->
## PR Reviewer Guide LOREM

summary here

## Ticket conformance

Resolved ticket(s): FRG-7 "Verify loop" (http://example.com/FRG-7)

Overall: partial

- [addressed] The pipeline blocks merge on failure (evidence: src/forge/pipe.py[10-20])
- [not evident] The loop re-checks criteria on re-push (evidence: src/forge/loop.py[1-9])
- [contradicted] All criteria report success (evidence: src/forge/report.py[3-7])

Unrelated changes:

- misc cleanup
"""


class ParseConformanceCriteriaTest(unittest.TestCase):
    def test_parses_overall_and_all_statuses(self):
        overall, criteria = verify.parse_conformance_criteria(ROLLUP)
        self.assertEqual(overall, "partial")
        self.assertEqual(len(criteria), 3)
        by_status = {c["status"]: c for c in criteria}
        self.assertIn("addressed", by_status)
        self.assertIn("not evident", by_status)
        self.assertIn("contradicted", by_status)
        self.assertEqual(
            by_status["not evident"]["criterion"],
            "The loop re-checks criteria on re-push",
        )
        self.assertEqual(
            by_status["not evident"]["evidence"], "src/forge/loop.py[1-9]")
        # The "Unrelated changes" bullets carry no [status] and are ignored.
        self.assertNotIn("misc cleanup",
                         [c["criterion"] for c in criteria])

    def test_no_section_returns_none(self):
        overall, criteria = verify.parse_conformance_criteria(
            "just a review without the section")
        self.assertIsNone(overall)
        self.assertEqual(criteria, [])

    def test_empty_body_returns_none(self):
        self.assertEqual(verify.parse_conformance_criteria(""), (None, []))

    def test_only_open_statuses_selected(self):
        _, criteria = verify.parse_conformance_criteria(ROLLUP)
        pending = verify.open_conformance_criteria(criteria)
        self.assertEqual(
            sorted(c["status"] for c in pending),
            ["contradicted", "not evident"],
        )


def _load_kwargs(**overrides):
    kwargs = dict(
        platform="gitlab",
        api_url="https://example.com/api",
        project_id="1",
        iid="133",
        token="tok",
        gh_api="https://api.github.com",
        gh_repo="o/r",
        gh_token="ghtok",
    )
    kwargs.update(overrides)
    return kwargs


class LoadPendingConformanceCriteriaTest(unittest.TestCase):
    def test_gitlab_rollup_returns_open_criteria_only(self):
        with mock.patch.object(verify, "gitlab_request",
                               return_value=[{"body": ROLLUP}]):
            pending = verify.load_pending_conformance_criteria(
                **_load_kwargs())
        self.assertEqual([c["status"] for c in pending],
                         ["not evident", "contradicted"])
        self.assertEqual(pending[0]["criterion"],
                         "The loop re-checks criteria on re-push")
        self.assertEqual(pending[0]["evidence"], "src/forge/loop.py[1-9]")

    def test_no_section_returns_empty(self):
        with mock.patch.object(verify, "gitlab_request",
                               return_value=[{"body": "no conformance"}]):
            self.assertEqual(
                verify.load_pending_conformance_criteria(**_load_kwargs()),
                [])

    def test_no_linked_ticket_returns_empty(self):
        rollup = ROLLUP.replace("Overall: partial", "Overall: no linked ticket")
        with mock.patch.object(verify, "gitlab_request",
                               return_value=[{"body": rollup}]):
            self.assertEqual(
                verify.load_pending_conformance_criteria(**_load_kwargs()),
                [])

    def test_all_addressed_returns_empty(self):
        rollup = (ROLLUP.replace("[not evident]", "[addressed]")
                  .replace("[contradicted]", "[addressed]"))
        with mock.patch.object(verify, "gitlab_request",
                               return_value=[{"body": rollup}]):
            self.assertEqual(
                verify.load_pending_conformance_criteria(**_load_kwargs()),
                [])

    def test_github_rollup_returns_open_criteria(self):
        with mock.patch.object(verify.github_backend,
                               "find_marker_comment",
                               return_value={"body": ROLLUP}):
            pending = verify.load_pending_conformance_criteria(
                **_load_kwargs(platform="github"))
        self.assertEqual(len(pending), 2)


RESULTS = [
    {"criterion": "The loop re-checks criteria on re-push",
     "status": "not evident", "verdict": "ADDRESSED",
     "reason": "loop now re-checks"},
    {"criterion": "All criteria report success",
     "status": "contradicted", "verdict": "NOT_ADDRESSED",
     "reason": "report still wrong"},
]


def _post_kwargs(**overrides):
    kwargs = dict(
        platform="gitlab",
        api_url="https://example.com/api",
        project_id="1",
        iid="133",
        sha="newsha9000",
        token="tok",
        gh_api="https://api.github.com",
        gh_repo="o/r",
        gh_token="ghtok",
        results=RESULTS,
        dry_run=False,
    )
    kwargs.update(overrides)
    return kwargs


class BuildConformanceRecheckBodyTest(unittest.TestCase):
    def test_addressed_resolved_open_still_listed(self):
        body = verify.build_conformance_recheck_body("newsha9000", RESULTS)
        self.assertIn("Chomp conformance re-check at `newsha90`", body)
        self.assertIn("RESOLVED [not evident]", body)
        self.assertIn("STILL OPEN [contradicted]", body)
        self.assertIn("loop now re-checks", body)


class PostConformanceRecheckTest(unittest.TestCase):
    def test_gitlab_posts_one_summary_comment(self):
        posted = []
        with mock.patch.object(
                verify, "gitlab_request",
                side_effect=lambda method, url, token, **kw: (
                    posted.append(kw.get("data")) or {})):
            failed = verify.post_conformance_recheck(**_post_kwargs())
        self.assertFalse(failed)
        self.assertEqual(len(posted), 1)
        self.assertIn("RESOLVED [not evident]", posted[0]["body"])
        self.assertIn("STILL OPEN [contradicted]", posted[0]["body"])

    def test_github_posts_one_issue_comment(self):
        posted = []
        with mock.patch.object(
                verify.github_backend, "github_request",
                side_effect=lambda *a, **k: posted.append(
                    k.get("data")) or {}):
            failed = verify.post_conformance_recheck(
                **_post_kwargs(platform="github"))
        self.assertFalse(failed)
        self.assertEqual(len(posted), 1)
        self.assertIn("Chomp conformance re-check", posted[0]["body"])

    def test_dry_run_reports_without_posting(self):
        with mock.patch.object(verify, "gitlab_request") as gl:
            failed = verify.post_conformance_recheck(
                **_post_kwargs(dry_run=True))
        self.assertFalse(failed)
        gl.assert_not_called()

    def test_post_failure_returns_true(self):
        with mock.patch.object(verify, "gitlab_request",
                               side_effect=RuntimeError("403 Forbidden")):
            failed = verify.post_conformance_recheck(**_post_kwargs())
        self.assertTrue(failed)


if __name__ == "__main__":
    unittest.main()
