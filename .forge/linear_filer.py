#!/usr/bin/env python3
"""Range-review finding -> Linear ticket filer (CHOMP-86).

Stdlib only. Consumes the range-review artifacts (findings JSON in
the PR-flow shape plus the chomp-range.json metadata sidecar from
.forge/range_review.py) and files one Linear ticket per finding:

  - Priority: Critical->Urgent (1), High->High (2),
    Medium->Medium (3), Low->Low (4).
  - Placement: the consumer repo's Linear team, resolved from the
    --team input (team key, name, or id) at runtime. Nothing about
    a specific team is hard-coded here.
  - Dedup: fingerprint = landing SHA + file + check/rule ID,
    carried in a machine-readable marker line as the first line
    of the ticket body. Before creating, the target team is
    searched (any state) for that fingerprint; a hit is skipped
    and counted. Re-runs and overlapping ranges never double-file.
  - Body: the finding verbatim (check/rule, file and line,
    explanation, evidence, suggested fix), the landing commit
    SHA + subject, the range reviewed, and the per-commit surface
    context from the digest summarizer. When the landing commit
    names a ticket, that ticket is named in the body and linked
    as related.
  - Failure: a Linear API failure aborts loudly (exit 1) after
    writing the run summary with whatever was already filed;
    the landing and main are never touched. Partial filing is
    safe to re-run because of dedup (and related-link creation
    is re-ensured on a dedup hit, healing a failed link attempt).

This filer supersedes Enclave's digest_tickets.py for review
findings. Removing that script is the Enclave caller switch
(ENC-532); until then the two must not both be wired to the same
landings, or overlapping tickets will be filed.

GraphQL usage follows the established CI precedent
(agentflow_linear.py in Enclave's .github/scripts): raw API key
in Authorization (no Bearer prefix), issues filtered by team,
issueCreate mutation. Related linking uses issueRelationCreate
with type "related".

Usage:
  linear_filer.py --findings chomp-findings.json \\
      --range-meta chomp-range.json --team ENC \\
      [--out-json filer-summary.json] [--dry-run]

LINEAR_API_KEY comes from the environment. Exit codes: 0 = filed
(or dry-run rendered); 1 = Linear API failure (partial progress
in the summary); 2 = bad input or configuration.
"""

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import range_review
import ticket as ticket_mod

LINEAR_API_URL = "https://api.linear.app/graphql"

# Chomp severity -> Linear priority (0=None, 1=Urgent, 2=High,
# 3=Medium, 4=Low). Unknown severities degrade to Low, the same
# default master's severity badge uses.
SEVERITY_PRIORITY = {
    "Critical": 1,
    "High": 2,
    "Medium": 3,
    "Low": 4,
}
SEVERITY_ORDER = {"Critical": 0, "High": 1, "Medium": 2, "Low": 3}

MARKER_PREFIX = "chomp-finding"

_RULE_KEYS = ("check_id", "check", "rule_id", "rule", "checkId", "ruleId")


def priority_for(severity):
    return SEVERITY_PRIORITY.get(severity or "", 4)


def slugify(text, max_len=80):
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return slug[:max_len].strip("-") or "finding"


def rule_id(finding):
    """Check/rule identifier for a finding.

    An explicit check/rule field wins; otherwise the finding's
    category + title slug (the findings contract carries no rule
    id field — category and title are its stable identifiers).
    """
    if isinstance(finding, dict):
        for key in _RULE_KEYS:
            value = finding.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        parts = [finding.get("category") or "", finding.get("title") or ""]
        joined = " ".join(p for p in parts if p).strip()
        if joined:
            return slugify(joined)
    return "finding"


def fingerprint_token(landing_sha, file_path, rule):
    """Searchable dedup token: landing SHA + file + rule, slugified.

    The components are long enough that truncation cannot collide
    across distinct landings (the full 40-char SHA always leads).
    """
    return "%s-%s-%s-%s" % (
        MARKER_PREFIX,
        (landing_sha or "unknown").lower(),
        slugify(file_path or "range", max_len=60),
        slugify(rule, max_len=60),
    )


def marker_line(token, landing_sha, file_path, rule):
    return ("<!-- %s fingerprint=%s landing=%s file=%s rule=%s -->"
            % (MARKER_PREFIX, token, landing_sha or "unknown",
               file_path or "(range)", rule))


def related_ticket_keys(commit):
    """Linear ticket keys named by a landing commit (subject/body)."""
    if not commit:
        return []
    text = "\n".join([commit.get("subject") or "",
                      commit.get("message") or ""])
    found = ticket_mod.extract_from_source("commits", text,
                                           provider_hint="linear")
    return [t["key"] for t in found]


def sort_findings(findings):
    return sorted(
        findings,
        key=lambda f: (
            SEVERITY_ORDER.get((f or {}).get("severity") or "", 3),
            (f or {}).get("file") or "",
            (f or {}).get("title") or "",
        ))


def _bullet_list(values):
    values = [v for v in (values or []) if v]
    if not values:
        return ["- (none detected)"]
    return ["- `%s`" % v for v in values]


def build_ticket(finding, commit, meta, related_keys):
    """(title, description, priority, token) for one finding."""
    meta = meta or {}
    file_path = finding.get("file") or ""
    line_start = finding.get("line_start") or 0
    line_end = finding.get("line_end") or line_start
    severity = finding.get("severity") or "Low"
    rule = rule_id(finding)
    landing_sha = ""
    if commit:
        landing_sha = commit.get("sha") or ""
    if not landing_sha:
        landing_sha = meta.get("head") or "unknown"
    token = fingerprint_token(landing_sha, file_path, rule)

    title = "Chomp range review: %s - %s" % (
        severity, finding.get("title") or rule)
    if file_path:
        title += " (%s)" % file_path
    title = title[:240].strip()

    if file_path:
        if line_start and line_end and line_end != line_start:
            location = "%s:%s-%s" % (file_path, line_start, line_end)
        elif line_start:
            location = "%s:%s" % (file_path, line_start)
        else:
            location = file_path
    else:
        location = "(whole range)"

    lines = [
        marker_line(token, landing_sha, file_path, rule),
        "",
        "Chomp post-merge range review finding on a direct landing. "
        "Filed by the range-review filer; fix forward by the normal "
        "tier rules.",
        "",
        "## Finding",
        "",
        "- Severity: %s (Linear priority %d)" % (severity, priority_for(severity)),
        "- Check/rule: %s" % rule,
        "- Category: %s" % (finding.get("category") or "(none)"),
        "- File: %s" % location,
        "- Title: %s" % (finding.get("title") or "(untitled)"),
        "",
        "### Explanation (verbatim)",
        "",
        finding.get("description") or "(no description)",
        "",
        "### Evidence (verbatim)",
        "",
        finding.get("evidence") or "(no evidence recorded)",
    ]
    focus = finding.get("fix_focus_areas") or []
    if focus:
        lines += ["", "### Fix focus areas (verbatim)", ""]
        lines += ["- `%s`" % a for a in focus if a]
    lines += [
        "",
        "### Suggested fix (verbatim)",
        "",
        finding.get("recommended_fix") or "(no fix suggested)",
        "",
        "## Landing",
        "",
    ]
    if commit:
        lines.append("- Commit `%s` - %s" % (
            commit.get("sha") or landing_sha, commit.get("subject") or ""))
    else:
        lines.append("- Commit `%s` (unattributed; range head)" % landing_sha)
    lines.append("- Range reviewed: `%s..%s`" % (
        meta.get("base") or "(unknown)", meta.get("head") or landing_sha))
    if related_keys:
        lines.append("- Related landed ticket(s): %s (linked as related)"
                     % ", ".join(related_keys))
    else:
        lines.append("- Related landed ticket(s): (none named by the landing commit)")

    lines += ["", "## Surface context for this commit", "",
              "From the deterministic digest summarizer for the landing commit:"]
    surfaces = (commit or {}).get("surfaces") or {}
    for heading, key in (
            ("Exported symbols changed", "exported_symbols"),
            ("State surfaces touched", "state_surfaces"),
            ("Persistence / rules surfaces touched", "persistence_surfaces"),
            ("Goldens re-recorded", "goldens")):
        lines += ["", "### %s" % heading]
        lines += _bullet_list(surfaces.get(key))
    lines.append("")
    return title, "\n".join(lines), priority_for(severity), token


class LinearClient:
    """Minimal Linear GraphQL client (Enclave agentflow precedent).

    request_fn(query, variables) -> data dict is injectable for
    tests; the default posts to the Linear GraphQL endpoint with
    the raw API key Authorization header.
    """

    def __init__(self, api_key, request_fn=None):
        self.api_key = api_key
        self.request_fn = request_fn

    def graphql(self, query, variables=None):
        if self.request_fn is not None:
            data = self.request_fn(query, variables or {})
            if isinstance(data, dict) and data.get("errors"):
                raise RuntimeError("Linear GraphQL errors: %s" % data["errors"])
            return data
        return self._post(query, variables or {})

    def _post(self, query, variables):
        payload = json.dumps(
            {"query": query, "variables": variables}).encode()
        req = urllib.request.Request(LINEAR_API_URL, data=payload,
                                     method="POST")
        req.add_header("Authorization", self.api_key)
        req.add_header("Content-Type", "application/json")
        req.add_header("User-Agent", "chomp-reviewer")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:500]
            raise RuntimeError(
                "Linear API HTTP %s on %s: %s" % (e.code, LINEAR_API_URL, body))
        if data.get("errors"):
            raise RuntimeError("Linear GraphQL errors: %s" % data["errors"])
        return data.get("data") or {}

    def resolve_team(self, team_ref):
        """Resolve a team key/name/id input to {id, key, name}."""
        data = self.graphql(
            "query { teams(first: 100) { nodes { id key name } } }")
        nodes = ((data.get("teams") or {}).get("nodes")) or []
        wanted = (team_ref or "").strip().lower()
        for node in nodes:
            if wanted in ((node.get("id") or "").lower(),
                          (node.get("key") or "").lower(),
                          (node.get("name") or "").lower()):
                return node
        raise RuntimeError(
            "Linear team %r not found (tried id, key, and name)" % team_ref)

    def find_by_fingerprint(self, team_id, token):
        """Any-state ticket in the team carrying this fingerprint."""
        data = self.graphql(
            "query($teamId: String!, $token: String!) { "
            "issues(filter: {team: {id: {eq: $teamId}}, "
            "description: {contains: $token}}, first: 50) "
            "{ nodes { id identifier url title description } } }",
            {"teamId": team_id, "token": token})
        nodes = ((data.get("issues") or {}).get("nodes")) or []
        marker = "fingerprint=%s" % token
        for node in nodes:
            if marker in (node.get("description") or ""):
                return node
        return None

    def issue_uuid(self, team_id, identifier):
        m = re.match(r"^([A-Za-z][A-Za-z0-9]*)-(\d+)$", identifier or "")
        if not m:
            return None
        data = self.graphql(
            "query($num: Float!, $teamId: String!) { "
            "issues(filter: {number: {eq: $num}, "
            "team: {id: {eq: $teamId}}}, first: 1) "
            "{ nodes { id identifier } } }",
            {"num": float(m.group(2)), "teamId": team_id})
        nodes = ((data.get("issues") or {}).get("nodes")) or []
        for node in nodes:
            if (node.get("identifier") or "").upper() == identifier.upper():
                return node.get("id")
        return None

    def related_identifiers(self, issue_id):
        data = self.graphql(
            "query($id: String!) { issue(id: $id) { "
            "relations { nodes { relatedIssue { identifier } } } "
            "inverseRelations { nodes { issue { identifier } } } } }",
            {"id": issue_id})
        issue = data.get("issue") or {}
        found = set()
        for node in ((issue.get("relations") or {}).get("nodes")) or []:
            ident = ((node.get("relatedIssue") or {}).get("identifier"))
            if ident:
                found.add(ident)
        for node in ((issue.get("inverseRelations") or {}).get("nodes")) or []:
            ident = ((node.get("issue") or {}).get("identifier"))
            if ident:
                found.add(ident)
        return found

    def create_issue(self, team_id, title, description, priority):
        data = self.graphql(
            "mutation($input: IssueCreateInput!) { "
            "issueCreate(input: $input) { success "
            "issue { id identifier url } } }",
            {"input": {"teamId": team_id, "title": title,
                       "description": description, "priority": priority}})
        created = (data.get("issueCreate") or {}).get("issue") or {}
        if not created.get("identifier"):
            raise RuntimeError("Linear issueCreate returned no issue: %s" % data)
        return created

    def create_relation(self, issue_id, related_id):
        data = self.graphql(
            "mutation($input: IssueRelationCreateInput!) { "
            "issueRelationCreate(input: $input) { success } }",
            {"input": {"issueId": issue_id, "relatedIssueId": related_id,
                       "type": "related"}})
        if not (data.get("issueRelationCreate") or {}).get("success"):
            raise RuntimeError("Linear issueRelationCreate failed: %s" % data)


def _ensure_relations(client, team_id, issue_node, related_keys, summary):
    """Link related landed tickets that are not linked yet.

    Unresolvable keys are recorded as warnings (named in the body
    regardless); a failed relation mutation raises so the step
    fails loudly and a re-run heals it via the dedup path.
    """
    if not related_keys:
        return
    issue_id = issue_node.get("id")
    existing = client.related_identifiers(issue_id)
    for key in related_keys:
        if key in existing:
            continue
        related_id = client.issue_uuid(team_id, key)
        if not related_id:
            summary["warnings"].append(
                "related ticket %s not found in target team; "
                "named in body but not linked" % key)
            continue
        client.create_relation(issue_id, related_id)


def file_findings(findings, meta, client, team_ref, dry_run=False,
                  summary=None):
    """File one ticket per finding. Returns the run summary dict.

    The summary dict is mutated in place as filing progresses, so
    a caller that passes one in can write the partial progress
    when an API failure raises (partial filing is safe to re-run
    because of dedup).
    """
    if summary is None:
        summary = {}
    summary.update({
        "findings": len(findings),
        "created": [],
        "skipped": [],
        "warnings": [],
        "team": None,
    })
    ordered = sort_findings(findings)

    if dry_run:
        payloads = []
        for finding in ordered:
            commit = range_review.attribute_finding(finding, meta)
            title, _body, priority, token = build_ticket(
                finding, commit, meta, related_ticket_keys(commit))
            payloads.append({"title": title, "priority": priority,
                             "fingerprint": token,
                             "landing_sha": (commit or {}).get("sha")})
        summary["dry_run_payloads"] = payloads
        return summary

    team = client.resolve_team(team_ref)
    summary["team"] = {"id": team.get("id"), "key": team.get("key"),
                       "name": team.get("name")}
    team_id = team.get("id")

    for finding in ordered:
        commit = range_review.attribute_finding(finding, meta)
        related_keys = related_ticket_keys(commit)
        title, body, priority, token = build_ticket(
            finding, commit, meta, related_keys)
        existing = client.find_by_fingerprint(team_id, token)
        if existing:
            _ensure_relations(client, team_id, existing, related_keys, summary)
            summary["skipped"].append({
                "identifier": existing.get("identifier"),
                "fingerprint": token,
            })
            continue
        created = client.create_issue(team_id, title, body, priority)
        summary["created"].append({
            "identifier": created.get("identifier"),
            "url": created.get("url"),
            "fingerprint": token,
            "priority": priority,
            "severity": finding.get("severity") or "Low",
        })
        _ensure_relations(client, team_id, created, related_keys, summary)
    return summary


def _load_findings(path):
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if isinstance(data, dict) and isinstance(data.get("findings"), list):
        data = data["findings"]
    if not isinstance(data, list) or not all(
            isinstance(item, dict) for item in data):
        raise ValueError(
            "findings artifact must be a JSON array of objects "
            "(or an object with a findings array)")
    return data


def _write_summary(path, summary):
    if path:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(summary, fh, indent=2)
            fh.write("\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--findings", required=True,
                        help="chomp-findings.json artifact")
    parser.add_argument("--range-meta", required=True,
                        help="chomp-range.json metadata sidecar")
    parser.add_argument("--team", required=True,
                        help="Target Linear team key, name, or id")
    parser.add_argument("--out-json", default="",
                        help="Run summary JSON (written on success and failure)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Render payloads without calling Linear")
    args = parser.parse_args(argv)

    try:
        findings = _load_findings(args.findings)
        with open(args.range_meta, encoding="utf-8") as fh:
            meta = json.load(fh)
        if not isinstance(meta, dict):
            raise ValueError("range metadata must be a JSON object")
    except (OSError, ValueError) as e:
        print("ERROR: could not load filer inputs: %s" % e, file=sys.stderr)
        return 2

    if args.dry_run:
        summary = file_findings(findings, meta, client=None,
                                team_ref=args.team, dry_run=True)
        _write_summary(args.out_json, summary)
        print("dry-run: %d finding(s) would file to team %r"
              % (len(findings), args.team))
        return 0

    api_key = os.environ.get("LINEAR_API_KEY", "")
    if not api_key:
        print("ERROR: LINEAR_API_KEY not set; refusing to lose range "
              "findings silently", file=sys.stderr)
        return 2

    client = LinearClient(api_key)
    summary = {}
    try:
        summary = file_findings(findings, meta, client, args.team,
                                summary=summary)
    except Exception as e:
        summary["error"] = str(e)
        _write_summary(args.out_json, summary)
        print("ERROR: filing range findings failed: %s" % e, file=sys.stderr)
        return 1
    _write_summary(args.out_json, summary)
    for warning in summary["warnings"]:
        print("WARNING: %s" % warning, file=sys.stderr)
    print("findings %d, created %d, skipped-dedup %d (team %s)"
          % (len(findings), len(summary["created"]),
             len(summary["skipped"]),
             (summary["team"] or {}).get("key") or args.team))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())