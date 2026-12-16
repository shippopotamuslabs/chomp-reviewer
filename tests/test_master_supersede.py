#!/usr/bin/env python3
"""Supersede + carried-over tests for master.py (CHOMP-106).

A fresh (@chomp) review replaces the previous consolidated review in
place: with supersede set, post_review_github / post_review_gitlab
UPDATE the existing marker comment/note with the new rollup instead of
raising DuplicateReviewPost, and inline findings post normally. The
new rollup names the previous review's still-open findings in a
"Carried over from the previous review" section; severity counts stay
the new review's own. Without supersede or carried_over, behavior and
output are byte-identical to before.

All API access is stubbed; no network. Follows the stub style of
tests/test_master_duplicate_guard.py.
"""
import importlib.util
import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))


def _load(name):
    path = os.path.join(HERE, "..", ".forge", "%s.py" % name)
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


master = _load("master")

API = "https://api.github.com"
REPO = "shippopotamuslabs/stratum"

DIFF = """diff --git a/src/app.py b/src/app.py
--- a/src/app.py
+++ b/src/app.py
@@ -1,3 +1,3 @@
 line1
-old2
+new2
 line3
"""

FINDINGS = [{
    "file": "src/app.py", "line_start": 2, "line_end": 2,
    "severity": "Medium", "category": "Bug", "title": "New finding",
    "description": "D", "evidence": "E",
    "fix_focus_areas": ["src/app.py[2-2]"],
    "recommended_fix": "R", "sources": ["thermos-a"],
}]

CARRIED = [
    {"severity": "High", "title": "Old race", "path": "src/app.py", "line": 7},
    {"severity": "Low", "title": "Old nit", "path": "src/util.py", "line": None},
]


class BuildRollupCarriedOverTest(unittest.TestCase):
    def test_carried_over_section_renders_and_counts_unchanged(self):
        body = master.build_rollup(
            "abc123", "Summary.", FINDINGS, REPO,
            blob_base="https://github.com/%s/blob" % REPO,
            carried_over=CARRIED)
        self.assertIn("## Carried over from the previous review", body)
        self.assertIn("re-verified against this head", body)
        self.assertIn("still open", body)
        self.assertIn("original review threads", body)
        self.assertIn("- 🟣 High — Old race (src/app.py:7)", body)
        self.assertIn("- ⚪ Low — Old nit (src/util.py)", body)
        # Counts describe the new review's findings only: the carried
        # High must not inflate them.
        self.assertIn("<code>🟡 Medium (1)</code>", body)
        self.assertIn("<code>🟣 High (0)</code>", body)

    def test_no_carried_over_is_byte_identical(self):
        plain = master.build_rollup("abc123", "Summary.", FINDINGS, REPO)
        self.assertEqual(
            plain,
            master.build_rollup("abc123", "Summary.", FINDINGS, REPO,
                                carried_over=None))
        self.assertEqual(
            plain,
            master.build_rollup("abc123", "Summary.", FINDINGS, REPO,
                                carried_over=[]))
        self.assertNotIn("Carried over", plain)


class PostReviewGithubSupersedeTest(unittest.TestCase):
    def _stub(self, existing):
        orig = (master.github_backend.find_marker_comment,
                master.github_backend.post_issue_comment,
                master.github_backend.update_issue_comment,
                master.github_backend.post_review_comment_attempt)
        calls = {"post": [], "update": [], "attempt": []}

        def fake_find(api_url, repo, number, token, marker):
            return existing if marker == "chomp:consolidated-review" else None

        def fake_post(api_url, repo, number, token, body):
            calls["post"].append(body)
            return {"id": 555}

        def fake_update(api_url, repo, comment_id, token, body):
            calls["update"].append((comment_id, body))
            return {"id": comment_id}

        def fake_attempt(api_url, repo, number, token, body, commit_id,
                         attempt):
            calls["attempt"].append(attempt)
            return {"id": 777}

        master.github_backend.find_marker_comment = fake_find
        master.github_backend.post_issue_comment = fake_post
        master.github_backend.update_issue_comment = fake_update
        master.github_backend.post_review_comment_attempt = fake_attempt
        return orig, calls

    def _restore(self, orig):
        (master.github_backend.find_marker_comment,
         master.github_backend.post_issue_comment,
         master.github_backend.update_issue_comment,
         master.github_backend.post_review_comment_attempt) = orig

    def test_supersede_updates_existing_comment_and_posts_inline(self):
        orig, calls = self._stub({"id": 999})
        try:
            recorded, failed = master.post_review_github(
                API, REPO, "7", "TOK", "abc123", "Summary.", FINDINGS, DIFF,
                supersede=True, carried_over=CARRIED)
        finally:
            self._restore(orig)
        self.assertEqual(calls["post"], [],
                         "supersede must not post a second rollup comment")
        self.assertEqual(len(calls["update"]), 1)
        comment_id, body = calls["update"][0]
        self.assertEqual(comment_id, 999)
        self.assertIn("chomp:consolidated-review", body)
        self.assertIn("## Carried over from the previous review", body)
        self.assertEqual(failed, [])
        self.assertEqual(recorded[0]["id"], 777,
                         "inline findings still post on a supersede")

    def test_no_supersede_still_raises(self):
        orig, calls = self._stub({"id": 999})
        try:
            with self.assertRaises(master.DuplicateReviewPost) as ctx:
                master.post_review_github(
                    API, REPO, "7", "TOK", "abc123", "Summary.",
                    FINDINGS, DIFF)
        finally:
            self._restore(orig)
        self.assertEqual(ctx.exception.existing_id, 999)
        self.assertEqual(calls["update"], [])
        self.assertEqual(calls["post"], [])


class PostReviewGitlabSupersedeTest(unittest.TestCase):
    def _stub_gitlab(self, notes):
        calls = []
        orig = master.gitlab_request
        orig_inline = master.post_inline_attempt

        def fake_inline(api_url, project_id, iid, token, body, attempt,
                        base_sha, head_sha, start_sha):
            return {"id": 222}

        master.post_inline_attempt = fake_inline

        def fake(method, url, token, data=None):
            calls.append((method, url, data))
            if method == "GET" and url.endswith("/projects/1"):
                return {"path_with_namespace": "o/r"}
            if method == "GET" and "/merge_requests/2" in url \
                    and "/notes" not in url:
                return {"diff_refs": {"base_sha": "b", "head_sha": "h",
                                      "start_sha": "s"}}
            if method == "GET" and url.endswith("/notes?per_page=100"):
                return notes
            if method == "PUT" and "/notes/" in url:
                return {"id": 999}
            if method == "POST" and url.endswith("/notes"):
                return {"id": 111}
            if method == "POST" and "/discussions" in url:
                return {"id": 222}
            raise AssertionError("unexpected gitlab_request %s %s"
                                 % (method, url))

        master.gitlab_request = fake
        return (orig, orig_inline), calls

    def test_supersede_puts_existing_note_and_posts_inline(self):
        orig, calls = self._stub_gitlab(
            [{"id": 999, "body": "<!-- chomp:consolidated-review -->"}])
        try:
            recorded, failed = master.post_review_gitlab(
                "http://g/api/v4", "1", "2", "TOK", "sha9",
                "Summary.", FINDINGS, DIFF,
                supersede=True, carried_over=CARRIED)
        finally:
            master.gitlab_request, master.post_inline_attempt = orig
        puts = [c for c in calls if c[0] == "PUT"]
        self.assertEqual(len(puts), 1)
        self.assertTrue(puts[0][1].endswith("/notes/999"), puts[0][1])
        self.assertIn("## Carried over from the previous review",
                      puts[0][2]["body"])
        rollup_posts = [c for c in calls
                        if c[0] == "POST" and c[1].endswith("/notes")]
        self.assertEqual(rollup_posts, [],
                         "supersede must not post a second rollup note")
        self.assertEqual(failed, [])
        self.assertEqual(recorded[0]["id"], 222)

    def test_no_supersede_still_raises(self):
        orig, calls = self._stub_gitlab(
            [{"id": 999, "body": "<!-- chomp:consolidated-review -->"}])
        try:
            with self.assertRaises(master.DuplicateReviewPost):
                master.post_review_gitlab(
                    "http://g/api/v4", "1", "2", "TOK", "sha9",
                    "Summary.", FINDINGS, DIFF)
        finally:
            master.gitlab_request, master.post_inline_attempt = orig
        self.assertEqual([c for c in calls if c[0] == "PUT"], [])


if __name__ == "__main__":
    unittest.main()
