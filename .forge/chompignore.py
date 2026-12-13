#!/usr/bin/env python3
"""
Per-repo review exclusions: the `.chompignore` file (CHOMP-94).

A consumer repository may carry a `.chompignore` file at its root
listing paths Chomp should not spend review on: generated files whose
diff is pure noise (a regenerated Room schema JSON, a lockfile-class
artifact, snapshot goldens). Enclave PR #336 is the case that forced
this: 3,005 changed lines against the 2,000-line size limit, 2,908 of
them one generated schema file, 97 lines of real change underneath.
The size gate refused the PR outright and no review ran at all.

This module is the single choke point. The review workflow runs it
immediately after fetching the PR diff, before the size gate and
every producer, and it rewrites mr.diff in place: an excluded file's
section keeps its header block, loses its hunks, and gains one marker
line naming the pattern and the number of omitted lines. Everything
downstream (size gate, Thermos, PR-Agent, the 2.0 engine, master,
verify) consumes the filtered diff unchanged. The 2.0 engine reads
the marker line back out of the section header (agent/src/snapshot.rs)
and notes the exclusion in its openings instead of embedding the
file's contents; the file itself stays in the checkout, so a lens can
still fetch it with read_file when it actually matters. Excluded from
the push, not from reach.

The patterns come from the pull request's BASE ref, never the head:
a PR must not be able to weaken its own review configuration. The
workflow passes the base SHA; this script fetches `.chompignore` at
that ref through the GitHub contents API. No `.chompignore` on the
base means no exclusions and the diff passes through untouched.

Supported pattern subset (gitignore-style, one pattern per line):

  - Blank lines and lines starting with `#` are skipped.
  - `*` matches any run of characters except `/`; `?` matches one
    character except `/`.
  - `**` as a whole path segment matches zero or more path segments
    (`**/schemas/**`, `docs/**`, `**/generated/*.json`).
  - A pattern with no slash matches the basename at any depth
    (`8.json` excludes every `8.json` in the tree). A pattern like
    this that names a directory also excludes everything under it.
  - A pattern with a slash (including a leading `/`, which is
    stripped) matches from the repository root.
  - A trailing `/` makes the pattern a directory pattern: it matches
    everything under a directory it names (`schemas/`, `docs/gen/`).
  - A leading `!` negates a pattern, re-including a path an earlier
    pattern excluded. The last matching pattern wins.

Not supported: backslash-escaped `#`/`!` at line start, character
classes (`[a-z]`), and `**` inside a segment (`a**b`). Patterns are
matched against repo-relative paths with `/` separators.

Usage:
    python3 .forge/chompignore.py --diff mr.diff --base-ref <sha>

Environment (GitHub): GITHUB_TOKEN, GITHUB_API_URL, GITHUB_REPOSITORY
(read via github_backend.gh_env()). When GITHUB_STEP_SUMMARY is set,
the exclusion summary is appended to it as well.

Exit codes: 0 = diff filtered (or nothing to exclude); 2 = bad
arguments or an unreadable diff.

Stdlib only, like the rest of .forge/.
"""
import argparse
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import github_backend

MARKER_PREFIX = "chompignore: excluded by pattern '"


class Pattern:
    """One parsed .chompignore line."""

    __slots__ = ("raw", "negated", "dir_only", "anchored", "core", "_regex")

    def __init__(self, raw, negated, dir_only, anchored, core):
        self.raw = raw
        self.negated = negated
        self.dir_only = dir_only
        self.anchored = anchored
        self.core = core
        self._regex = re.compile(_pattern_regex(core)) if anchored else None

    def matches(self, path):
        parts = path.split("/")
        if self.anchored:
            # Full-path match, or a match on any ancestor directory
            # (a pattern naming a directory excludes its contents).
            candidates = [path] + ["/".join(parts[:i])
                                   for i in range(1, len(parts))]
            return any(self._regex.fullmatch(c) for c in candidates)
        # Basename match at any depth. A directory pattern only looks
        # at directory components; a plain pattern also matches when
        # any directory component carries the name (directory match
        # excludes everything under it).
        names = parts[:-1] if self.dir_only else parts
        segment = re.compile(_segment_regex(self.core))
        return any(segment.fullmatch(name) for name in names)


def _segment_regex(segment):
    """Regex for one path segment: `*` and `?` never cross `/`."""
    out = []
    for ch in segment:
        if ch == "*":
            out.append("[^/]*")
        elif ch == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(ch))
    return "".join(out)


def _pattern_regex(core):
    """Regex for a root-anchored pattern, `**` segments included."""
    out = []
    i = 0
    while i < len(core):
        if core.startswith("/**/", i):
            out.append("/(?:[^/]+/)*")
            i += 4
        elif core.startswith("**/", i):
            out.append("(?:[^/]+/)*")
            i += 3
        elif core.startswith("/**", i) and i + 3 == len(core):
            out.append("(?:/.*)?")
            i += 3
        elif core == "**":
            out.append(".*")
            i += 2
        elif core[i] == "*":
            out.append("[^/]*")
            i += 1
        elif core[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(core[i]))
            i += 1
    return "".join(out)


def parse_patterns(text):
    """Parse .chompignore text into a list of Pattern, in file order."""
    patterns = []
    for line in (text or "").splitlines():
        raw = line.strip()
        if not raw or raw.startswith("#"):
            continue
        negated = raw.startswith("!")
        body = raw[1:] if negated else raw
        dir_only = body.endswith("/")
        if dir_only:
            body = body[:-1]
        anchored = "/" in body
        if body.startswith("/"):
            body = body[1:]
        if not body:
            continue
        patterns.append(Pattern(raw, negated, dir_only, anchored, body))
    return patterns


def _ensure_patterns(patterns):
    """Accept pattern text, raw pattern strings, or Pattern objects."""
    if patterns is None:
        return []
    if isinstance(patterns, str):
        return parse_patterns(patterns)
    ensured = []
    for item in patterns:
        if isinstance(item, Pattern):
            ensured.append(item)
        else:
            ensured.extend(parse_patterns(str(item)))
    return ensured


def match_pattern(patterns, path):
    """The pattern string excluding `path`, or None.

    Every pattern is tried in order; the last one that matches
    decides, so a later `!` negation re-includes a path.
    """
    path = (path or "").strip().lstrip("/")
    if not path:
        return None
    winner = None
    for pattern in _ensure_patterns(patterns):
        if pattern.matches(path):
            winner = pattern
    if winner is None or winner.negated:
        return None
    return winner.raw


# ---------------------------------------------------------------------------
# Diff filtering
# ---------------------------------------------------------------------------

def split_diff_sections(diff_text):
    """Split a unified diff into per-file sections.

    Each section starts at a `diff --git ` line and runs to the next
    one. Any text before the first header is its own leading section.
    Sections keep their original line endings, so joining the output
    reproduces the input byte for byte.
    """
    sections = []
    current = []
    for line in diff_text.splitlines(keepends=True):
        if line.startswith("diff --git ") and current:
            sections.append("".join(current))
            current = []
        current.append(line)
    if current:
        sections.append("".join(current))
    return sections


def _unquote_path(raw):
    raw = raw.strip()
    if len(raw) >= 2 and raw.startswith('"') and raw.endswith('"'):
        try:
            return raw[1:-1].encode("utf-8").decode("unicode_escape")
        except (UnicodeDecodeError, UnicodeEncodeError):
            return raw[1:-1]
    return raw


def _diff_git_paths(header_line):
    """(a_path, b_path) from a `diff --git ` line, or (None, None)."""
    rest = header_line[len("diff --git "):].strip()
    if rest.startswith('"'):
        end = rest.find('"', 1)
        if end > 0:
            a_raw = rest[:end + 1]
            b_raw = rest[end + 1:].strip()
            a = _unquote_path(a_raw)
            b = _unquote_path(b_raw)
            return (a[2:] if a.startswith("a/") else a,
                    b[2:] if b.startswith("b/") else b)
    marker = " b/"
    idx = rest.rfind(marker)
    if idx >= 0:
        a = rest[:idx]
        b = rest[idx + 1:]
        return (a[2:] if a.startswith("a/") else a,
                b[2:] if b.startswith("b/") else b)
    return None, None


def section_path(section_text):
    """The repo-relative path a diff section changes.

    The b-side path normally; the a-side for a deletion (b-side is
    /dev/null); the rename target for a rename.
    """
    lines = section_text.splitlines()
    if not lines or not lines[0].startswith("diff --git "):
        return None
    a_path, b_path = _diff_git_paths(lines[0])
    rename_to = None
    for line in lines[1:]:
        if line.startswith("@@"):
            break
        if line.startswith("rename to "):
            rename_to = _unquote_path(line[len("rename to "):])
        elif line.startswith("--- "):
            value = _unquote_path(line[4:])
            if value != "/dev/null":
                a_path = value[2:] if value.startswith("a/") else value
        elif line.startswith("+++ "):
            value = _unquote_path(line[4:])
            if value != "/dev/null":
                b_path = value[2:] if value.startswith("b/") else value
            else:
                b_path = None
    if rename_to:
        return rename_to
    return b_path or a_path


def count_changed_lines(section_text):
    """Changed lines in one section: size_gate.measure_diff's rule
    (hunk state decides; +++/--- headers never count), per section."""
    changed = 0
    in_hunk = False
    for line in section_text.splitlines():
        if line.startswith("@@"):
            in_hunk = True
        elif in_hunk and line[:1] in ("+", "-"):
            changed += 1
    return changed


def filter_diff(diff_text, patterns):
    """Filter excluded file sections out of a unified diff.

    Returns (filtered_text, excluded): excluded is a list of
    {path, pattern, changed_lines} in diff order. An excluded section
    keeps every header-block line (all lines before its first `@@`
    hunk header), drops the hunks, and gains the marker line at the
    end of the header block. Non-excluded sections pass through
    byte-identical; a diff with no matching patterns returns the
    input unchanged and an empty list.
    """
    parsed = _ensure_patterns(patterns)
    if not parsed or not diff_text:
        return diff_text, []
    out = []
    excluded = []
    for section in split_diff_sections(diff_text):
        path = section_path(section)
        pattern = match_pattern(parsed, path) if path else None
        if pattern is None:
            out.append(section)
            continue
        changed = count_changed_lines(section)
        lines = section.splitlines(keepends=True)
        header = []
        for line in lines:
            if line.startswith("@@"):
                break
            header.append(line)
        text = "".join(header)
        if text and not text.endswith("\n"):
            text += "\n"
        text += (f"{MARKER_PREFIX}{pattern}' "
                 f"({changed} changed lines omitted)\n")
        out.append(text)
        excluded.append({
            "path": path,
            "pattern": pattern,
            "changed_lines": changed,
        })
    if not excluded:
        return diff_text, []
    return "".join(out), excluded


# ---------------------------------------------------------------------------
# CLI: fetch the base ref's .chompignore and filter mr.diff in place
# ---------------------------------------------------------------------------

def fetch_base_patterns(base_ref):
    """Patterns from `.chompignore` at `base_ref`, or [] when absent.

    github_backend.fetch_file_at_ref never exits fatally: it returns
    ("absent", "") on a 404 and ("unknown", "") on other failures, so
    a missing file is simply no exclusions.
    """
    api_url, repo, token = github_backend.gh_env()
    status, text = github_backend.fetch_file_at_ref(
        api_url, repo, ".chompignore", base_ref, token)
    if status != "present":
        print(f"No .chompignore at base ref {base_ref} "
              f"(status: {status}); no exclusions applied.")
        return []
    return parse_patterns(text)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--diff", required=True, help="Path to the PR diff (mr.diff)")
    parser.add_argument("--base-ref", required=True,
                        help="Base SHA or ref the .chompignore is read from")
    args = parser.parse_args(argv)

    try:
        with open(args.diff, "r", encoding="utf-8", errors="replace") as fh:
            diff_text = fh.read()
    except OSError as e:
        print(f"ERROR: could not read diff {args.diff}: {e}", file=sys.stderr)
        return 2

    patterns = fetch_base_patterns(args.base_ref)
    if not patterns:
        return 0
    filtered, excluded = filter_diff(diff_text, patterns)
    if not excluded:
        print(".chompignore present at base ref; no changed file matches.")
        return 0

    try:
        with open(args.diff, "w", encoding="utf-8") as fh:
            fh.write(filtered)
    except OSError as e:
        print(f"ERROR: could not rewrite diff {args.diff}: {e}", file=sys.stderr)
        return 2

    total = sum(entry["changed_lines"] for entry in excluded)
    lines = [
        f"chompignore: excluded {entry['path']} by pattern "
        f"'{entry['pattern']}' ({entry['changed_lines']} changed lines omitted)"
        for entry in excluded
    ]
    lines.append(
        f"chompignore: {len(excluded)} file(s) excluded, "
        f"{total} changed lines omitted.")
    for line in lines:
        print(line)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
