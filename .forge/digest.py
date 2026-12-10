#!/usr/bin/env python3
"""Post-merge behavioral digest over a range of landed commits (CHOMP-82).

Deterministic, stdlib only. Given a git range base..head in a checked
out caller repo, emits one consolidated markdown digest:

  - landed commits in range
  - exported symbols added/removed (Kotlin non-private declarations,
    Rust `pub` items)
  - state surfaces touched (sealed/enum/state declarations)
  - persistence and rules surfaces touched (schemas, migrations,
    *.rules, submission paths)
  - screenshot goldens re-recorded
  - a deterministic audit sample: 7% of the landings in range
    (at least 1), chosen by hashing each commit sha with the head
    sha as seed — same range and head always pick the same sample,
    so a re-run posts the same digest rather than a new sample.

With --post-to-issue N the digest is posted to that issue reusing the
consolidated-review marker machinery (github_backend.find_marker_comment
/ update_issue_comment / post_issue_comment): a re-run updates the
existing `chomp:digest` comment on the tracking issue instead of
spamming a new one per run, mirroring the PR rollup behavior.

Usage:
  digest.py --repo . --base <sha> --head <sha> [--out digest.md]
            [--post-to-issue NUMBER]
"""

import argparse
import fnmatch
import hashlib
import math
import os
import re
import subprocess
import sys

MARKER = "chomp:digest"

PERSISTENCE_PATTERNS = (
    "**/schemas/**",
    "**/*Migrations*",
    "**/*Database*",
    "**/*.rules",
    "**/migrations/**",
)
GOLDEN_PATTERNS = (
    "**/src/screenshotTestDebug/reference/**",
    "**/goldens/**",
)

KOTLIN_EXPORTED_RE = re.compile(
    r"^[+-][ ]{0,4}(?:public\s+|internal\s+|protected\s+)?"
    r"(?:open\s+|abstract\s+|final\s+|data\s+|sealed\s+|enum\s+|"
    r"value\s+|external\s+)*"
    r"(class|interface|object|fun|val|var|typealias)\s+([A-Za-z_]\w*)"
)
RUST_EXPORTED_RE = re.compile(
    r"^[+-]\s*pub\s+(?:const\s+)?(fn|struct|enum|trait|type|static)\s+([A-Za-z_]\w*)"
)
STATE_RE = re.compile(
    r"^[+-][ ]{0,4}(?:sealed\s+)?(?:enum\s+)?(?:class|interface|"
    r"object|data\s+class)\s+([A-Za-z_]*State[A-Za-z_0-9]*)\b"
    r"|^[+-]pub\s+enum\s+([A-Za-z_]\w*)"
    r"|^[+-](?:sealed\s+class|enum\s+class)\s+([A-Za-z_]\w*)"
)


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", repo, *args],
        capture_output=True, text=True, check=True,
    ).stdout


def list_commits(repo, base, head):
    out = _git(repo, "log", "--reverse", "--format=%H%x09%s", f"{base}..{head}")
    commits = []
    for line in out.splitlines():
        if "\t" in line:
            sha, subject = line.split("\t", 1)
            commits.append({"sha": sha.strip(), "subject": subject.strip()})
    return commits


def changed_files(repo, base, head):
    out = _git(repo, "diff", "--name-only", f"{base}..{head}")
    return [ln.strip() for ln in out.splitlines() if ln.strip()]


def range_diff(repo, base, head):
    return _git(repo, "diff", f"{base}..{head}")


def _matches(path, patterns):
    return any(fnmatch.fnmatch(path, pat) for pat in patterns)


def summarize_diff(diff_text):
    exported = []
    state_surfaces = []
    current_file = None
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:].strip()
            continue
        if current_file and ("/src/test/" in current_file or "/test" in current_file):
            continue
        if not line.startswith(("+", "-")) or line.startswith(("+++", "---")):
            continue
        m = STATE_RE.match(line)
        if m:
            name = next(g for g in m.groups() if g)
            if name not in state_surfaces:
                state_surfaces.append(name)
            # a state declaration is also an exported symbol; fall through
        m = KOTLIN_EXPORTED_RE.match(line)
        if m and "private" not in line:
            exported.append(m.group(2))
            continue
        m = RUST_EXPORTED_RE.match(line)
        if m:
            exported.append(m.group(2))
            continue
    return sorted(set(exported)), state_surfaces


def audit_sample(commits, head, fraction=0.07):
    """Deterministic 5-10% sample: hash-ranked by sha with head seed."""
    if not commits:
        return []
    size = min(len(commits), max(1, math.ceil(len(commits) * fraction)))
    ranked = sorted(
        commits,
        key=lambda c: hashlib.sha256(f"{head}:{c['sha']}".encode()).hexdigest(),
    )
    chosen = {c["sha"] for c in ranked[:size]}
    return [c for c in commits if c["sha"] in chosen]


def build_digest(repo, base, head):
    commits = list_commits(repo, base, head)
    files = changed_files(repo, base, head)
    exported, state_surfaces = summarize_diff(range_diff(repo, base, head))
    persistence = [f for f in files if _matches(f, PERSISTENCE_PATTERNS)]
    goldens = [f for f in files if _matches(f, GOLDEN_PATTERNS)]
    sample = audit_sample(commits, head)

    lines = [
        f"<!-- {MARKER} range={base}..{head} -->",
        "## Chomp digest — landed commits",
        "",
        f"Range `{base}..{head}`: {len(commits)} landing(s), "
        f"{len(files)} changed file(s).",
        "",
        "### Landed commits",
    ]
    lines += [f"- `{c['sha'][:12]}` {c['subject']}" for c in commits] or ["- (none)"]
    lines += ["", "### Exported symbols changed"]
    lines += [f"- `{s}`" for s in exported] or ["- (none detected)"]
    lines += ["", "### State surfaces touched"]
    lines += [f"- `{s}`" for s in state_surfaces] or ["- (none detected)"]
    lines += ["", "### Persistence / rules surfaces touched"]
    lines += [f"- `{f}`" for f in persistence] or ["- (none)"]
    lines += ["", "### Goldens re-recorded"]
    lines += [f"- `{f}`" for f in goldens] or ["- (none)"]
    lines += [
        "",
        f"### Audit sample ({len(sample)} of {len(commits)}, deterministic)",
    ]
    lines += [f"- `{c['sha'][:12]}` {c['subject']}" for c in sample] or ["- (none)"]
    lines += [
        "",
        "Digest is deterministic for this range. Findings on Tier 0/1 "
        "landings become fix-forward tickets linked to the landed ticket.",
    ]
    return "\n".join(lines) + "\n"


def post_digest(issue_number, body):
    """Post or update the digest comment on the tracking issue."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import github_backend as gh

    api, repo, token = gh.gh_env()
    existing = gh.find_marker_comment(api, repo, issue_number, token, MARKER)
    if existing:
        gh.update_issue_comment(api, repo, existing["id"], token, body)
        print(f"Updated digest comment {existing['id']} on issue #{issue_number}")
    else:
        gh.post_issue_comment(api, repo, issue_number, token, body)
        print(f"Posted digest comment on issue #{issue_number}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=".")
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--out", default="")
    parser.add_argument("--post-to-issue", type=int, default=0)
    args = parser.parse_args(argv)

    body = build_digest(args.repo, args.base, args.head)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(body)
    else:
        sys.stdout.write(body)
    if args.post_to_issue:
        post_digest(args.post_to_issue, body)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())