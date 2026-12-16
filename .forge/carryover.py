#!/usr/bin/env python3
"""
Chomp carry-over collection (CHOMP-106): list the previous review's
still-open findings for a fresh review's rollup.

An @chomp mention requests a fresh full review. Before the new review
posts, the workflow runs verify.py so the previous review's open
findings are re-verified against the current head (ADDRESSED threads
resolve; the rest stay open). This script then collects the threads
that are STILL open — after that verification pass — so master.py can
name them in the new rollup's "Carried over from the previous review"
section. Old findings are never silently dropped: they remain in
their original threads and keep gating until addressed.

Usage:
    python3 .forge/carryover.py --iid 133 --out carried-over.json

Writes a JSON list of {"severity", "title", "path", "line"} dicts.
Exits 0 with an empty list when no Chomp threads are open.

Environment:
    FORGE_PLATFORM: "github" or "gitlab" (default: github under GitHub
        Actions, gitlab otherwise)
    GitLab: PR_AGENT_GITLAB_TOKEN, CI_API_V4_URL, CI_PROJECT_ID
    GitHub: GITHUB_TOKEN, GITHUB_API_URL, GITHUB_REPOSITORY — --iid
        carries the PR number

Stdlib only, like the rest of .forge/.
"""
import argparse
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import github_backend

# The inline finding heading master.py's build_inline writes:
# "{badge} — {title} <code>{category}</code>", where the badge is one
# of master's severity badges (🔴 Critical, 🟣 High, 🟡 Medium,
# ⚪ Low). The category <code> tail is not part of the title.
BADGE_RE = re.compile(
    r"^(?:🔴|🟣|🟡|⚪)\s+(Critical|High|Medium|Low)\s+—\s+(.+?)\s*$")
CODE_TAIL_RE = re.compile(r"\s*<code>.*</code>\s*$")

FALLBACK_SEVERITY = "Low"
FALLBACK_TITLE = "Untitled finding"


def parse_finding_heading(body):
    """Extract (severity, title) from a finding comment body.

    Scans for the first badge line master writes. An unparseable body
    degrades to the fallback severity/title instead of failing: a
    carried-over entry with a plain name still keeps the finding
    visible in the new rollup, which is the point of the carry-over.
    """
    for raw in (body or "").splitlines():
        m = BADGE_RE.match(raw.strip())
        if m:
            title = CODE_TAIL_RE.sub("", m.group(2)).strip()
            return m.group(1), title or FALLBACK_TITLE
    return FALLBACK_SEVERITY, FALLBACK_TITLE


def _thread_location(disc):
    """Return (body, path, line) for one open-thread dict.

    Accepts both platform shapes: GitHub review threads from
    github_backend.get_forge_review_threads ({"body", "comments":
    [{path, line, originalLine, ...}]}) and GitLab discussions from
    verify.get_forge_discussions ({"body", "notes": [{body,
    position: {new_path, new_line, ...}}]}).
    """
    body = disc.get("body") or ""
    path = ""
    line = None
    comments = disc.get("comments") or []
    if comments and isinstance(comments[0], dict):
        first = comments[0]
        if not body:
            body = first.get("body") or ""
        path = first.get("path") or ""
        line = first.get("line") or first.get("originalLine")
    notes = disc.get("notes") or []
    if notes and isinstance(notes[0], dict):
        first = notes[0]
        if not body:
            body = first.get("body") or ""
        position = first.get("position") or {}
        path = path or position.get("new_path") or position.get("old_path") or ""
        if line is None:
            line = position.get("new_line") or position.get("old_line")
    return body, path, line


def extract_carried_over(discussions):
    """Build the carried-over list from open Chomp threads/discussions.

    Pure: no API access, so tests drive it with fixture-shaped dicts.
    One entry per thread, in the order given.
    """
    carried = []
    for disc in discussions or []:
        if not isinstance(disc, dict):
            continue
        body, path, line = _thread_location(disc)
        severity, title = parse_finding_heading(body)
        carried.append({
            "severity": severity,
            "title": title,
            "path": path,
            "line": line,
        })
    return carried


def detect_platform():
    """Select the platform backend from the environment.

    Same rule as verify.py: FORGE_PLATFORM wins; otherwise GitHub
    Actions runs use GitHub and everything else keeps the GitLab
    default.
    """
    explicit = os.environ.get("FORGE_PLATFORM", "").strip().lower()
    if explicit in ("github", "gitlab"):
        return explicit
    if os.environ.get("GITHUB_ACTIONS") == "true":
        return "github"
    return "gitlab"


def collect_open_threads(platform, iid):
    """Fetch the PR/MR's still-open Chomp finding threads."""
    if platform == "github":
        api_url, repo, token = github_backend.gh_env()
        return github_backend.get_forge_review_threads(
            api_url, repo, iid, token)
    # Imported lazily: verify.py pulls in the OpenRouter client, which
    # the GitHub path never needs.
    import verify
    api_url = os.environ.get("CI_API_V4_URL", "https://gitlab.com/api/v4")
    project_id = os.environ.get("CI_PROJECT_ID")
    token = os.environ.get("PR_AGENT_GITLAB_TOKEN")
    return verify.get_forge_discussions(api_url, project_id, iid, token)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--iid", required=True,
                        help="MR internal ID (GitHub: PR number)")
    parser.add_argument("--out", required=True,
                        help="Path to write the carried-over JSON list")
    args = parser.parse_args(argv)

    platform = detect_platform()
    discussions = collect_open_threads(platform, args.iid)
    carried = extract_carried_over(discussions)
    with open(args.out, "w") as f:
        json.dump(carried, f, indent=2)
    print(f"Carried over {len(carried)} still-open finding(s) "
          f"to {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
