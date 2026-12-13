#!/usr/bin/env python3
"""Range preparation for post-merge range review (CHOMP-85).

Stdlib only. Given a caller-repo checkout and a pushed range
base..head, this script:

  - selects the direct (Tier 0/1) landings in range: the non-merge
    commits on the first-parent chain from head back to base.
    Merge commits (already reviewed pre-land as Tier 2 PRs) and the
    branch commits they brought in are excluded, so a reviewed PR
    is never reviewed again post-merge.
  - builds the filtered diff the producers consume: the per-commit
    diff of each direct landing, concatenated in range order. A
    single-landing push therefore produces exactly that commit's
    diff; a mixed range produces only the direct landings' diffs.
  - measures the filtered diff with the CHOMP-61 size gate rule
    (size_gate.measure_diff). Over the limit it emits exactly one
    synthetic Critical finding ("range too large to review") in
    the findings contract shape, instead of silently skipping.
  - writes the range metadata sidecar (chomp-range.json): the
    direct landings with per-commit surface context from the
    digest summarizer (exported symbols, state surfaces,
    persistence/rules surfaces, goldens), the excluded merges,
    and the measurements. The Linear filer (CHOMP-86) consumes it.
  - writes an empty findings artifact when the filtered range is
    empty, so a merge-only push succeeds with zero findings.

Under the limit and non-empty, no findings file is written here:
the producer pipeline owns chomp-findings.json in the workflow.

When GITHUB_OUTPUT is set, appends has_direct=yes|no,
direct_count=N and over_cap=yes|no step outputs.

Usage:
  range_review.py --repo REPO --base B --head H \
      --diff-out mr.diff --meta-out chomp-range.json \
      [--findings-out chomp-findings.json] [--max-lines 2000]

Exit codes: 0 = range prepared; 2 = bad range or unreadable repo.
"""

import argparse
import fnmatch
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import chompignore
import digest
import size_gate

ZERO_SHA = "0" * 40


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", repo, *args],
        capture_output=True, text=True, check=True,
    ).stdout


def resolve_commit(repo, ref):
    return _git(repo, "rev-parse", "--verify", ref + "^{commit}").strip()


def list_first_parent_commits(repo, base, head):
    """Commits on the first-parent chain of base..head, oldest first.

    Each entry: {sha, parents, subject}. Branch commits merged in
    through a second parent never appear here.
    """
    out = _git(repo, "log", "--reverse", "--first-parent",
               "--format=%H%x09%P%x09%s", base + ".." + head)
    commits = []
    for line in out.splitlines():
        if "\t" not in line:
            continue
        sha, parents, subject = line.split("\t", 2)
        commits.append({
            "sha": sha.strip(),
            "parents": parents.split() if parents.strip() else [],
            "subject": subject.strip(),
        })
    return commits


def direct_landings(repo, base, head):
    """(direct, merges): non-merge first-parent commits, and the
    merge commits excluded from the filtered range."""
    chain = list_first_parent_commits(repo, base, head)
    direct = [c for c in chain if len(c["parents"]) < 2]
    merges = [c for c in chain if len(c["parents"]) >= 2]
    return direct, merges


def commit_parent(repo, sha):
    out = subprocess.run(
        ["git", "-C", repo, "rev-parse", "--verify", sha + "^"],
        capture_output=True, text=True)
    if out.returncode != 0:
        return None
    return out.stdout.strip() or None


def commit_files(repo, sha):
    parent = commit_parent(repo, sha)
    if parent:
        out = _git(repo, "diff", "--name-only", parent, sha)
    else:
        out = _git(repo, "diff-tree", "--no-commit-id", "--name-only",
                   "-r", "--root", sha)
    return [ln.strip() for ln in out.splitlines() if ln.strip()]


def commit_diff(repo, sha):
    return _git(repo, "show", "--format=", "--no-ext-diff", sha)


def commit_message(repo, sha):
    return _git(repo, "show", "-s", "--format=%B", sha).strip()


def _matches(path, patterns):
    return any(fnmatch.fnmatch(path, pat) for pat in patterns)


def summarize_commit(repo, sha):
    """Per-commit surface context from the digest summarizer."""
    diff_text = commit_diff(repo, sha)
    exported, state_surfaces = digest.summarize_diff(diff_text)
    files = commit_files(repo, sha)
    return {
        "files": files,
        "surfaces": {
            "exported_symbols": exported,
            "state_surfaces": state_surfaces,
            "persistence_surfaces": [
                f for f in files if _matches(f, digest.PERSISTENCE_PATTERNS)],
            "goldens": [
                f for f in files if _matches(f, digest.GOLDEN_PATTERNS)],
        },
    }, diff_text


def _join_diffs(diff_texts):
    parts = []
    for diff_text in diff_texts:
        if diff_text:
            parts.append(diff_text if diff_text.endswith("\n") else diff_text + "\n")
    return "".join(parts)


def build_filtered_diff(repo, commits):
    return _join_diffs(commit_diff(repo, c["sha"]) for c in commits)


def synthetic_size_finding(base, head, changed_lines, file_count, max_lines):
    """The single Critical finding for an over-cap range, in the
    findings contract shape (agent/src/outputs.rs Finding)."""
    files = "1 file" if file_count == 1 else f"{file_count} files"
    return {
        "file": "",
        "line_start": 0,
        "line_end": 0,
        "severity": "Critical",
        "category": "Size limit",
        "title": "Range too large to review",
        "description": (
            f"Range {base}..{head} changes {changed_lines:,} lines across "
            f"{files}, exceeding the {max_lines:,} changed-line review limit, "
            "so no per-line review ran for this range. Split the direct "
            "landings so each push stays at or under the limit and each "
            "one gets a full review."),
        "evidence": (
            "Filtered direct-landing diff measured with "
            "size_gate.measure_diff (added + deleted hunk lines) by "
            ".forge/range_review.py."),
        "fix_focus_areas": [],
        "recommended_fix": (
            "Re-push the range in smaller pieces at or under the limit, "
            "or split the landing so each push stays reviewable."),
    }


def load_base_patterns(repo, base_sha):
    """The .chompignore patterns at the range base commit (CHOMP-94).

    Read from the base, never from a landing in the range: a commit
    must not be able to weaken the review configuration that governs
    it. An absent file (or an unreadable one) means no patterns.
    """
    out = subprocess.run(
        ["git", "-C", repo, "show", base_sha + ":.chompignore"],
        capture_output=True, text=True)
    if out.returncode != 0:
        return []
    return chompignore.parse_patterns(out.stdout)


def prepare(repo, base, head, max_lines):
    """Prepare a range. Returns (meta, diff_text, findings_or_None).

    findings_or_None is [] for an empty filtered range, [synthetic]
    when over the size cap, and None when the producers should run.
    """
    head_sha = resolve_commit(repo, head)
    base_sha = resolve_commit(repo, base)
    direct, merges = direct_landings(repo, base_sha, head_sha)

    patterns = load_base_patterns(repo, base_sha)

    direct_commits = []
    diff_parts = []
    excluded_files = []
    for commit in direct:
        summary, diff_text = summarize_commit(repo, commit["sha"])
        if patterns:
            diff_text, excluded = chompignore.filter_diff(diff_text, patterns)
            excluded_files.extend(excluded)
        diff_parts.append(diff_text)
        direct_commits.append({
            "sha": commit["sha"],
            "subject": commit["subject"],
            "message": commit_message(repo, commit["sha"]),
            "files": summary["files"],
            "surfaces": summary["surfaces"],
        })

    diff_text = _join_diffs(diff_parts)
    changed_lines, file_count = size_gate.measure_diff(diff_text)
    over_cap = bool(direct) and changed_lines > max_lines

    meta = {
        "base": base_sha,
        "head": head_sha,
        "direct_commits": direct_commits,
        "excluded_merge_commits": [
            {"sha": m["sha"], "subject": m["subject"]} for m in merges],
        "changed_lines": changed_lines,
        "file_count": file_count,
        "max_diff_lines": max_lines,
        "over_cap": over_cap,
        "excluded_files": excluded_files,
    }
    if not direct:
        return meta, diff_text, []
    if over_cap:
        return meta, diff_text, [synthetic_size_finding(
            base_sha, head_sha, changed_lines, file_count, max_lines)]
    return meta, diff_text, None


def attribute_finding(finding, meta):
    """The landed commit a finding belongs to, from range metadata.

    Precedence: an explicit commit sha on the finding; else the
    most recent direct landing touching the finding's file (the
    newest change to that file in range); else the last direct
    landing in range. Returns the commit dict or None.
    """
    commits = (meta or {}).get("direct_commits") or []
    if not commits:
        return None
    if isinstance(finding, dict):
        for key in ("commit", "commit_sha", "landing_sha", "sha"):
            value = finding.get(key)
            if isinstance(value, str) and value.strip():
                value = value.strip()
                for commit in commits:
                    if commit.get("sha") == value or commit.get("sha", "").startswith(value):
                        return commit
        file = finding.get("file") or ""
        if file:
            touching = [c for c in commits if file in (c.get("files") or [])]
            if touching:
                return touching[-1]
    return commits[-1]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=".")
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--max-lines", type=int, default=size_gate.DEFAULT_MAX_LINES)
    parser.add_argument("--diff-out", required=True)
    parser.add_argument("--meta-out", required=True)
    parser.add_argument("--findings-out", default="")
    args = parser.parse_args(argv)

    if args.max_lines <= 0:
        print("ERROR: --max-lines must be a positive line count, "
              f"got {args.max_lines}.", file=sys.stderr)
        return 2
    if args.base == ZERO_SHA:
        print(f"ERROR: --base must not be the zero sha ({ZERO_SHA}); "
              "the caller must pass a real range base.", file=sys.stderr)
        return 2
    try:
        meta, diff_text, findings = prepare(
            args.repo, args.base, args.head, args.max_lines)
    except (subprocess.CalledProcessError, OSError) as e:
        detail = getattr(e, "stderr", "") or str(e)
        print(f"ERROR: could not prepare range {args.base}..{args.head}: "
              f"{detail.strip()}", file=sys.stderr)
        return 2

    with open(args.diff_out, "w", encoding="utf-8") as fh:
        fh.write(diff_text)
    with open(args.meta_out, "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=2)
        fh.write("\n")
    if findings is not None and args.findings_out:
        with open(args.findings_out, "w", encoding="utf-8") as fh:
            json.dump(findings, fh, indent=2)
            fh.write("\n")

    direct_count = len(meta["direct_commits"])
    print(f"Range {meta['base']}..{meta['head']}: {direct_count} direct "
          f"landing(s), {len(meta['excluded_merge_commits'])} merge(s) "
          f"excluded, {meta['changed_lines']:,} changed lines across "
          f"{meta['file_count']} file(s) (limit {meta['max_diff_lines']:,}).")
    if findings is not None:
        print(f"Wrote {len(findings)} finding(s) to {args.findings_out or '(no findings file)'}.")

    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a", encoding="utf-8") as fh:
            fh.write(f"has_direct={'yes' if direct_count else 'no'}\n")
            fh.write(f"direct_count={direct_count}\n")
            fh.write(f"over_cap={'yes' if meta['over_cap'] else 'no'}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
