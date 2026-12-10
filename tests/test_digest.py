#!/usr/bin/env python3
"""Tests for .forge/digest.py (CHOMP-82). Stdlib only, no network."""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".forge"))
import digest


class SummarizeDiffTest(unittest.TestCase):
    def test_exported_and_state_detected(self):
        diff = (
            "+++ b/feature/x/Foo.kt\n"
            "+fun doThing() { }\n"
            "+data class FooUiState(val x: Int)\n"
            "-private fun helper() { }\n"
            "+pub fn handle()\n"
        )
        exported, states = digest.summarize_diff(diff)
        self.assertIn("doThing", exported)
        self.assertIn("FooUiState", states)

    def test_private_not_exported(self):
        exported, _ = digest.summarize_diff("+++ b/x.kt\n-private fun helper() {}\n")
        self.assertEqual(exported, [])


class AuditSampleTest(unittest.TestCase):
    def commits(self, n):
        return [{"sha": f"{i:040x}", "subject": f"c{i}"} for i in range(n)]

    def test_deterministic_same_head(self):
        commits = self.commits(20)
        a = digest.audit_sample(commits, "head123")
        b = digest.audit_sample(commits, "head123")
        self.assertEqual([c["sha"] for c in a], [c["sha"] for c in b])

    def test_size_is_seven_percent_at_least_one(self):
        self.assertEqual(len(digest.audit_sample(self.commits(20), "h")), 2)
        self.assertEqual(len(digest.audit_sample(self.commits(3), "h")), 1)
        self.assertEqual(digest.audit_sample([], "h"), [])


class MarkerTest(unittest.TestCase):
    def test_marker_constant(self):
        self.assertEqual(digest.MARKER, "chomp:digest")


if __name__ == "__main__":
    unittest.main()