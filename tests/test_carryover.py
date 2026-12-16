#!/usr/bin/env python3
"""Tests for .forge/carryover.py (CHOMP-106).

A fresh (@chomp) review carries the previous review's still-open
findings into the new rollup. carryover.py collects them from the open
Chomp threads: severity and title come from the finding comment's
badge line (the shape master.build_inline writes), path/line from the
thread's first comment. Unparseable bodies degrade to a fallback
entry instead of failing — a plainly named entry still keeps the
finding visible, which is the point of the carry-over.

Run:  python3 -m unittest discover -s tests -v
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


carryover = _load("carryover")


def _inline_body(badge_line):
    """A finding comment body in the shape master.build_inline writes."""
    return ("<!-- chomp:consolidated-review sha:abc123 -->\n"
            + badge_line + "\n\nDescription text.\n")


def _github_thread(body, path="src/app.py", line=42, original_line=40):
    return {
        "id": "THREAD1",
        "comment_id": 11,
        "body": body,
        "comments": [{
            "databaseId": 11, "body": body, "path": path,
            "line": line, "originalLine": original_line,
        }],
    }


def _gitlab_discussion(body, new_path="src/app.py", new_line=42):
    return {
        "id": "disc1",
        "body": body,
        "notes": [{
            "body": body,
            "position": {"new_path": new_path, "new_line": new_line,
                         "old_path": new_path, "old_line": None},
        }],
    }


class ParseFindingHeadingTest(unittest.TestCase):
    def test_each_severity_badge_parses(self):
        cases = [
            ("🔴 Critical — Boom <code>🐞 Bug</code>", "Critical", "Boom"),
            ("🟣 High — Bad thing <code>🔒 Security</code>", "High", "Bad thing"),
            ("🟡 Medium — Meh <code>≡ Correctness</code>", "Medium", "Meh"),
            ("⚪ Low — Nit <code>🏗️ Maintainability</code>", "Low", "Nit"),
        ]
        for line, severity, title in cases:
            got_sev, got_title = carryover.parse_finding_heading(
                _inline_body(line))
            self.assertEqual((got_sev, got_title), (severity, title), line)

    def test_title_without_category_tail(self):
        sev, title = carryover.parse_finding_heading(
            _inline_body("🟡 Medium — Plain title"))
        self.assertEqual((sev, title), ("Medium", "Plain title"))

    def test_unparseable_body_falls_back(self):
        sev, title = carryover.parse_finding_heading("no badge here\nat all")
        self.assertEqual((sev, title), ("Low", "Untitled finding"))

    def test_empty_body_falls_back(self):
        self.assertEqual(carryover.parse_finding_heading(""),
                         ("Low", "Untitled finding"))
        self.assertEqual(carryover.parse_finding_heading(None),
                         ("Low", "Untitled finding"))


class ExtractCarriedOverTest(unittest.TestCase):
    def test_github_thread_carries_path_and_line(self):
        body = _inline_body("🟣 High — Race on write <code>🐞 Bug</code>")
        out = carryover.extract_carried_over([_github_thread(body)])
        self.assertEqual(out, [{
            "severity": "High", "title": "Race on write",
            "path": "src/app.py", "line": 42,
        }])

    def test_github_thread_falls_back_to_original_line(self):
        body = _inline_body("⚪ Low — Nit <code>🧪 Test gap</code>")
        thread = _github_thread(body, line=None, original_line=17)
        out = carryover.extract_carried_over([thread])
        self.assertEqual(out[0]["line"], 17)

    def test_gitlab_discussion_carries_position(self):
        body = _inline_body("🔴 Critical — Leak <code>🔒 Security</code>")
        out = carryover.extract_carried_over(
            [_gitlab_discussion(body, new_path="lib/x.py", new_line=9)])
        self.assertEqual(out, [{
            "severity": "Critical", "title": "Leak",
            "path": "lib/x.py", "line": 9,
        }])

    def test_unparseable_thread_still_carried_with_fallback(self):
        out = carryover.extract_carried_over(
            [_github_thread("a comment with no badge line")])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["severity"], "Low")
        self.assertEqual(out[0]["title"], "Untitled finding")
        self.assertEqual(out[0]["path"], "src/app.py")

    def test_empty_input_gives_empty_list(self):
        self.assertEqual(carryover.extract_carried_over([]), [])
        self.assertEqual(carryover.extract_carried_over(None), [])

    def test_order_preserved_across_threads(self):
        threads = [
            _github_thread(_inline_body("🟡 Medium — First <code>🐞 Bug</code>")),
            _github_thread(_inline_body("🔴 Critical — Second <code>🐞 Bug</code>")),
        ]
        out = carryover.extract_carried_over(threads)
        self.assertEqual([e["title"] for e in out], ["First", "Second"])


if __name__ == "__main__":
    unittest.main()
