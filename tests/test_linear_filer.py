#!/usr/bin/env python3
"""Tests for .forge/linear_filer.py (CHOMP-86). Stdlib only, stubbed Linear.

Covers the priority mapping table, fingerprint construction, dedup
hit/miss against a stub GraphQL transport, related-ticket linking,
and partial-failure re-run safety (a failed run re-files nothing it
already created).
"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".forge"))
import linear_filer

SHA_A = "a" * 40
SHA_B = "b" * 40
TEAM = {"id": "team-enc-uuid", "key": "ENC", "name": "Enclave"}

META = {
    "base": "0" * 40,
    "head": SHA_B,
    "direct_commits": [
        {"sha": SHA_A, "subject": "fix auth (ENC-123)",
         "message": "fix auth\n\nFixes ENC-123\n",
         "files": ["src/app.py"],
         "surfaces": {"exported_symbols": ["handle"],
                      "state_surfaces": [],
                      "persistence_surfaces": ["db/schema.sql"],
                      "goldens": []}},
        {"sha": SHA_B, "subject": "tidy helper",
         "message": "tidy helper\n",
         "files": ["src/other.py"],
         "surfaces": {"exported_symbols": [],
                      "state_surfaces": [],
                      "persistence_surfaces": [],
                      "goldens": []}},
    ],
}

FINDINGS = [
    {"file": "src/app.py", "line_start": 10, "line_end": 12,
     "severity": "Critical", "category": "Security",
     "title": "Default admin password",
     "description": "Falls back to a hard-coded password.",
     "evidence": "os.environ.get(\"ADMIN_PASSWORD\", \"admin\")",
     "fix_focus_areas": ["src/app.py[10-12]"],
     "recommended_fix": "Fail closed when unset."},
    {"file": "src/other.py", "line_start": 3, "line_end": 3,
     "severity": "Low", "category": "Correctness",
     "title": "Minor nit",
     "description": "A naming nit.", "evidence": "line 3",
     "fix_focus_areas": [], "recommended_fix": "Rename it."},
]


class FakeLinear:
    """GraphQL transport stub with the real client on top."""

    def __init__(self):
        self.issues = [{
            "id": "uuid-enc-123", "identifier": "ENC-123",
            "number": 123, "team_id": TEAM["id"],
            "title": "auth fix", "description": "landed ticket",
            "related": set(),
        }]
        self.counter = 900
        self.fail_creates_after = None  # raise on the Nth create (1-based)
        self.creates = 0

    def __call__(self, query, variables):
        if "teams(first" in query:
            return {"teams": {"nodes": [TEAM]}}
        if "issueCreate" in query:
            self.creates += 1
            if (self.fail_creates_after is not None
                    and self.creates > self.fail_creates_after):
                raise RuntimeError("Linear API HTTP 500 (stub)")
            inp = variables["input"]
            self.counter += 1
            issue = {
                "id": "uuid-new-%d" % self.counter,
                "identifier": "ENC-%d" % self.counter,
                "number": self.counter, "team_id": inp["teamId"],
                "title": inp["title"], "description": inp["description"],
                "priority": inp["priority"], "related": set(),
                "url": "https://linear.example/ENC-%d" % self.counter,
            }
            self.issues.append(issue)
            return {"issueCreate": {"success": True, "issue": {
                "id": issue["id"], "identifier": issue["identifier"],
                "url": issue["url"]}}}
        if "issueRelationCreate" in query:
            inp = variables["input"]
            src = self._by_id(inp["issueId"])
            dst = self._by_id(inp["relatedIssueId"])
            assert inp["type"] == "related"
            src["related"].add(dst["identifier"])
            dst["related"].add(src["identifier"])
            return {"issueRelationCreate": {"success": True}}
        if "inverseRelations" in query:
            issue = self._by_id(variables["id"])
            return {"issue": {
                "relations": {"nodes": [
                    {"relatedIssue": {"identifier": r}}
                    for r in issue["related"]]},
                "inverseRelations": {"nodes": []}}}
        if "issues(filter" in query:
            if "token" in variables:
                nodes = [i for i in self.issues
                         if i["team_id"] == variables["teamId"]
                         and variables["token"] in i["description"]]
            else:
                nodes = [i for i in self.issues
                         if i["team_id"] == variables["teamId"]
                         and i["number"] == int(variables["num"])]
            return {"issues": {"nodes": [
                {"id": i["id"], "identifier": i["identifier"],
                 "url": i.get("url"), "title": i["title"],
                 "description": i["description"]} for i in nodes]}}
        raise AssertionError("unexpected query: %s" % query[:80])

    def _by_id(self, issue_id):
        for issue in self.issues:
            if issue["id"] == issue_id:
                return issue
        raise AssertionError("unknown issue id %s" % issue_id)

    def client(self):
        return linear_filer.LinearClient("test-key", request_fn=self)


class MappingTest(unittest.TestCase):
    def test_priority_table(self):
        self.assertEqual(linear_filer.priority_for("Critical"), 1)
        self.assertEqual(linear_filer.priority_for("High"), 2)
        self.assertEqual(linear_filer.priority_for("Medium"), 3)
        self.assertEqual(linear_filer.priority_for("Low"), 4)
        self.assertEqual(linear_filer.priority_for("Bogus"), 4)
        self.assertEqual(linear_filer.priority_for(None), 4)

    def test_rule_id(self):
        self.assertEqual(
            linear_filer.rule_id({"check": "auth/default-creds"}),
            "auth/default-creds")
        self.assertEqual(
            linear_filer.rule_id(
                {"category": "Security", "title": "Default admin password"}),
            "security-default-admin-password")
        self.assertEqual(linear_filer.rule_id({}), "finding")

    def test_fingerprint_token(self):
        token = linear_filer.fingerprint_token(
            SHA_A, "src/app.py", "security-default-admin-password")
        self.assertTrue(token.startswith("chomp-finding-" + SHA_A))
        self.assertIn("src-app-py", token)
        self.assertIn("security-default-admin-password", token)
        other = linear_filer.fingerprint_token(
            SHA_B, "src/app.py", "security-default-admin-password")
        self.assertNotEqual(token, other)
        empty_file = linear_filer.fingerprint_token(SHA_A, "", "range-too-large")
        self.assertIn("range", empty_file)


class BuildTicketTest(unittest.TestCase):
    def test_body_contents(self):
        commit = META["direct_commits"][0]
        title, body, priority, token = linear_filer.build_ticket(
            FINDINGS[0], commit, META, ["ENC-123"])
        self.assertEqual(priority, 1)  # Critical -> Urgent
        self.assertIn("Default admin password", title)
        first_line = body.splitlines()[0]
        self.assertIn("fingerprint=%s" % token, first_line)
        self.assertIn("landing=%s" % SHA_A, first_line)
        # Finding verbatim.
        self.assertIn("Falls back to a hard-coded password.", body)
        self.assertIn('os.environ.get("ADMIN_PASSWORD", "admin")', body)
        self.assertIn("Fail closed when unset.", body)
        self.assertIn("src/app.py:10-12", body)
        # Landing, range, related, surfaces.
        self.assertIn(SHA_A, body)
        self.assertIn("fix auth (ENC-123)", body)
        self.assertIn("Range reviewed:", body)
        self.assertIn("ENC-123", body)
        self.assertIn("`handle`", body)
        self.assertIn("db/schema.sql", body)


class FilingTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeLinear()
        self.client = self.fake.client()

    def test_one_ticket_per_finding_at_mapped_priority(self):
        summary = linear_filer.file_findings(
            FINDINGS, META, self.client, "ENC")
        self.assertEqual(len(summary["created"]), 2)
        by_priority = {c["priority"]: c for c in summary["created"]}
        self.assertEqual(by_priority[1]["severity"], "Critical")
        self.assertEqual(by_priority[4]["severity"], "Low")
        self.assertEqual(summary["team"]["key"], "ENC")
        # The Critical finding's ticket links ENC-123 as related.
        critical = [i for i in self.fake.issues
                    if i.get("priority") == 1][0]
        self.assertIn("ENC-123", critical["related"])
        self.assertEqual(len(self.fake.issues), 3)  # seed + 2

    def test_team_resolved_by_name_and_id(self):
        for ref in ("Enclave", "team-enc-uuid", "enc"):
            fake = FakeLinear()
            summary = linear_filer.file_findings(
                FINDINGS[:1], META, fake.client(), ref)
            self.assertEqual(summary["team"]["key"], "ENC")

    def test_unknown_team_fails_loudly(self):
        with self.assertRaises(RuntimeError):
            linear_filer.file_findings(FINDINGS, META, self.client, "NOPE")

    def test_rerun_creates_zero_additional_tickets(self):
        first = linear_filer.file_findings(FINDINGS, META, self.client, "ENC")
        self.assertEqual(len(first["created"]), 2)
        second = linear_filer.file_findings(FINDINGS, META, self.client, "ENC")
        self.assertEqual(second["created"], [])
        self.assertEqual(len(second["skipped"]), 2)
        self.assertEqual(len(self.fake.issues), 3)

    def test_dedup_hit_heals_missing_relation(self):
        # Pre-create the Critical ticket by hand (no relation), then
        # file: the dedup path must add the related link.
        commit = META["direct_commits"][0]
        _t, body, _p, _tok = linear_filer.build_ticket(
            FINDINGS[0], commit, META, ["ENC-123"])
        seeded = {"id": "uuid-seeded", "identifier": "ENC-901",
                  "number": 901, "team_id": TEAM["id"], "title": "dup",
                  "description": body, "related": set()}
        self.fake.issues.append(seeded)
        summary = linear_filer.file_findings(
            FINDINGS[:1], META, self.client, "ENC")
        self.assertEqual(len(summary["skipped"]), 1)
        self.assertIn("ENC-123", seeded["related"])

    def test_partial_failure_rerun_is_safe(self):
        self.fake.fail_creates_after = 1  # first create ok, second boom
        summary = {}
        with self.assertRaises(RuntimeError):
            linear_filer.file_findings(
                FINDINGS, META, self.client, "ENC", summary=summary)
        self.assertEqual(len(summary["created"]), 1)
        self.assertEqual(len(self.fake.issues), 2)  # seed + 1 created
        self.fake.fail_creates_after = None
        rerun = linear_filer.file_findings(
            FINDINGS, META, self.fake.client(), "ENC")
        self.assertEqual(len(rerun["created"]), 1)
        self.assertEqual(len(rerun["skipped"]), 1)
        self.assertEqual(len(self.fake.issues), 3)

    def test_dry_run_needs_no_client(self):
        summary = linear_filer.file_findings(
            FINDINGS, META, client=None, team_ref="ENC", dry_run=True)
        self.assertEqual(len(summary["dry_run_payloads"]), 2)
        priorities = {p["priority"] for p in summary["dry_run_payloads"]}
        self.assertEqual(priorities, {1, 4})


class QueryShapeTest(unittest.TestCase):
    def test_team_filter_variables_are_id_type(self):
        # Regression (CHOMP-86 drill): Linear's team filter expects
        # ID for $teamId; String! is rejected with HTTP 400
        # GRAPHQL_VALIDATION_FAILED in position expecting type "ID".
        fake = FakeLinear()
        queries = []

        def recording(query, variables):
            queries.append(query)
            return fake(query, variables)

        client = linear_filer.LinearClient("test-key",
                                           request_fn=recording)
        linear_filer.file_findings(FINDINGS, META, client, "ENC")
        team_queries = [q for q in queries if "$teamId" in q]
        self.assertTrue(team_queries)
        for q in team_queries:
            self.assertIn("$teamId: ID!", q)
            self.assertNotIn("$teamId: String!", q)


class MainTest(unittest.TestCase):
    def _write_inputs(self, directory, findings):
        findings_path = os.path.join(directory, "chomp-findings.json")
        meta_path = os.path.join(directory, "chomp-range.json")
        with open(findings_path, "w", encoding="utf-8") as fh:
            json.dump(findings, fh)
        with open(meta_path, "w", encoding="utf-8") as fh:
            json.dump(META, fh)
        return findings_path, meta_path

    def test_missing_key_is_config_error(self):
        with tempfile.TemporaryDirectory() as d:
            fp, mp = self._write_inputs(d, FINDINGS)
            with mock.patch.dict(os.environ, {}, clear=True):
                rc = linear_filer.main([
                    "--findings", fp, "--range-meta", mp, "--team", "ENC"])
            self.assertEqual(rc, 2)

    def test_bad_findings_shape_is_config_error(self):
        with tempfile.TemporaryDirectory() as d:
            fp, mp = self._write_inputs(d, {"nope": 1})
            rc = linear_filer.main([
                "--findings", fp, "--range-meta", mp, "--team", "ENC",
                "--dry-run"])
            self.assertEqual(rc, 2)

    def test_dry_run_writes_summary(self):
        with tempfile.TemporaryDirectory() as d:
            fp, mp = self._write_inputs(d, {"findings": FINDINGS})
            out = os.path.join(d, "summary.json")
            rc = linear_filer.main([
                "--findings", fp, "--range-meta", mp, "--team", "ENC",
                "--dry-run", "--out-json", out])
            self.assertEqual(rc, 0)
            with open(out, encoding="utf-8") as fh:
                summary = json.load(fh)
            self.assertEqual(summary["findings"], 2)


if __name__ == "__main__":
    unittest.main()