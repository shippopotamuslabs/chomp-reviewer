#!/usr/bin/env python3
"""
Chomp verify: on subsequent pushes, check if open Chomp discussions are addressed.

For each open discussion recorded by forge:master, uses the LLM to determine
if the new diff addresses the finding. If ADDRESSED, resolves the discussion.

Usage:
    python3 .forge/verify.py --iid 133 --sha <new_sha> --diff mr.diff

Environment:
    OPENROUTER_API_KEY: API key for OpenRouter
    FORGE_MODEL: model to use (required; Chomp has no default model)
    FORGE_PLATFORM: "github" or "gitlab" (default: github under GitHub
        Actions, gitlab otherwise)
    GitLab: PR_AGENT_GITLAB_TOKEN, CI_API_V4_URL, CI_PROJECT_ID
    GitHub: GITHUB_TOKEN (Forge app installation token), GITHUB_API_URL,
        GITHUB_REPOSITORY — --iid carries the PR number
"""
import argparse
import json
import math
import os
import re
import sys
import urllib.request
import urllib.error
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from openrouter_client import (get_model, call_openrouter_with_tools,
                               get_verify_reasoning_effort,
                               usage_token_count)
import github_backend


def detect_platform():
    """Select the review platform backend from the environment.

    FORGE_PLATFORM wins when set; otherwise runs under GitHub Actions
    (GITHUB_ACTIONS=true) use the GitHub backend and everything else
    keeps the historical GitLab default.
    """
    explicit = os.environ.get("FORGE_PLATFORM", "").strip().lower()
    if explicit in ("github", "gitlab"):
        return explicit
    if os.environ.get("GITHUB_ACTIONS") == "true":
        return "github"
    return "gitlab"


def gitlab_request(method, url, token, data=None, form_data=None, fatal=True):
    """Make a GitLab API request.

    With fatal=True (default) an HTTP error prints and exits, for requests
    the run cannot proceed without (e.g. listing discussions). Pass
    fatal=False for per-item requests where one failure must not abort the
    whole run; the HTTP error is raised as RuntimeError instead.
    """
    headers = {"PRIVATE-TOKEN": token}
    if data is not None:
        data = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    elif form_data is not None:
        data = urllib.parse.urlencode(form_data).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode()
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as e:
        body = e.read().decode()[:1000]
        msg = f"ERROR: GitLab API {method} {url} failed: {e.code} {body}"
        if fatal:
            print(msg, file=sys.stderr)
            sys.exit(1)
        raise RuntimeError(msg)


def get_forge_discussions(api_url, project_id, iid, token):
    """Fetch all discussions, filter to open Chomp-recorded ones."""
    discussions = gitlab_request(
        "GET",
        f"{api_url}/projects/{project_id}/merge_requests/{iid}/discussions?per_page=100",
        token,
    )
    forge_open = []
    for d in discussions:
        # Skip the standalone rollup note (posted via POST /notes): it
        # surfaces in the discussions list as an individual (non-thread)
        # note and is not resolvable. PUT {"resolved": true} on it fails
        # with 403 Forbidden.
        if d.get("individual_note"):
            continue
        notes = d.get("notes", [])
        if not notes:
            continue
        # Skip threads GitLab marks as not resolvable.
        if notes[0].get("resolvable") is False:
            continue
        # Skip resolved discussions
        # Check if any note is not resolved (discussions resolve as a unit)
        # GitLab marks individual notes as resolved; a discussion is resolved if all are
        if all(n.get("resolved", False) for n in notes):
            continue
        # Check for forge marker in the first note
        first_body = notes[0].get("body", "")
        if not any(m in first_body for m in
                   ("chomp:consolidated-review", "forge:consolidated-review")):
            continue
        # Extract finding details from the note
        forge_open.append({
            "id": d.get("id"),
            "notes": notes,
            "body": first_body,
        })
    return forge_open


def resolve_discussion(api_url, project_id, iid, disc_id, token):
    """Resolve one MR discussion via the GitLab API.

    GitLab resolves a thread with PUT on the discussion resource itself:
    PUT /projects/:id/merge_requests/:iid/discussions/:discussion_id
    with {"resolved": true}. There is no .../discussions/:id/resolve
    sub-resource (it 404s).
    """
    # fatal=False: one unresolvable thread (e.g. a 403 for a token
    # without the Developer role) must not abort verification of the
    # remaining discussions; the caller logs the ERROR and continues.
    return gitlab_request(
        "PUT",
        f"{api_url}/projects/{project_id}/merge_requests/{iid}/discussions/{disc_id}",
        token,
        data={"resolved": True},
        fatal=False,
    )


def build_verdict_reply(verdict, reason, sha):
    """Build the inline reply body for a verification verdict.

    Posted as a reply on the original discussion so the outcome is visible
    where the finding was raised, not just in the job log.
    """
    short = (sha or "")[:8] or "unknown"
    if verdict == "ADDRESSED":
        header = f"✅ Chomp verification at `{short}`: **ADDRESSED**"
    else:
        header = f"⏳ Chomp verification at `{short}`: **NOT_ADDRESSED** (still open)"
    reason = (reason or "").strip()
    if reason:
        return f"{header}\n\n{reason}"
    return header


def post_discussion_reply(api_url, project_id, iid, disc_id, token, body):
    """Post a reply note on one MR discussion via the GitLab API.

    Replies inherit the discussion's thread, so the verdict lands inline on
    the original comment. A discussion-notes POST has no /resolve suffix.
    """
    # fatal=False: one unreplyable thread must not abort verification of
    # the remaining discussions; the caller logs the ERROR and continues.
    return gitlab_request(
        "POST",
        f"{api_url}/projects/{project_id}/merge_requests/{iid}/discussions/{disc_id}/notes",
        token,
        data={"body": body},
        fatal=False,
    )


def superseded_by(run_sha, live_sha):
    """True when the live head has moved past the SHA this run targets.

    Queued runs execute minutes after their trigger (workflow concurrency
    queue), so a verify run's --sha routinely names a superseded commit.
    Verdicts computed against it are false noise on the current head —
    the queued run for the newer head performs the real verify. An
    unknown live head (None) never supersedes (CHOMP-58).
    """
    return bool(run_sha) and bool(live_sha) and run_sha != live_sha


def live_head_sha(platform, api_url, project_id, iid, token,
                  gh_api, gh_repo, gh_token):
    """Fetch the MR/PR's live head SHA, or None when it cannot be read."""
    if platform == "github":
        return github_backend.fetch_live_head_sha(
            gh_api, gh_repo, iid, gh_token)
    try:
        mr = gitlab_request(
            "GET",
            f"{api_url}/projects/{project_id}/merge_requests/{iid}",
            token, fatal=False)
    except Exception:
        return None
    return (mr or {}).get("sha") or None


LAST_VERIFIED_RE = re.compile(
    r"<!-- chomp:last-verified sha:[0-9a-f]+ -->\n"
    r"Last verified at `[^`]+`\.\n?")


def apply_rollup_currency(body, sha):
    """Return the rollup body with its currency line set to sha (CHOMP-59).

    The consolidated-review marker line is load-bearing (duplicate
    suppression and verify both find the rollup by it), so it is never
    rewritten: the reviewed SHA stays as provenance and a separate
    last-verified line carries currency. Re-applying replaces the
    previous currency line instead of stacking a new one.
    """
    block = (f"<!-- chomp:last-verified sha:{sha} -->\n"
             f"Last verified at `{(sha or '')[:8]}`.")
    body = LAST_VERIFIED_RE.sub("", body or "")
    lines = body.split("\n")
    for i, line in enumerate(lines):
        if "consolidated-review" in line:
            lines.insert(i + 1, block)
            return "\n".join(lines)
    lines.insert(0, block)
    return "\n".join(lines)


SUPERSEDED_RE = re.compile(
    r"<!-- chomp:superseded sha:[0-9a-f]+ -->\n"
    r"Superseded by a review at `[^`]+`\.\n?")


def mark_rollup_superseded(body, by_sha):
    """Return the rollup body labelled superseded by a newer review.

    For a wholesale replacement (a fresh consolidated review posted for a
    newer head): the old rollup stays readable as history but never reads
    as the current review. Idempotent per by_sha, like the currency line.
    """
    block = (f"<!-- chomp:superseded sha:{by_sha} -->\n"
             f"Superseded by a review at `{(by_sha or '')[:8]}`.")
    body = SUPERSEDED_RE.sub("", body or "")
    lines = body.split("\n")
    for i, line in enumerate(lines):
        if "consolidated-review" in line:
            lines.insert(i + 1, block)
            return "\n".join(lines)
    lines.insert(0, block)
    return "\n".join(lines)


def update_rollup_currency(platform, api_url, project_id, iid, sha, token,
                           gh_api, gh_repo, gh_token):
    """Edit the consolidated rollup so its currency names sha (CHOMP-59).

    Returns True when the edit was needed but failed (the caller counts
    it like a reply failure); False when updated or when there is no
    rollup to update. GitHub edits the issue comment; GitLab edits the
    rollup note.
    """
    try:
        if platform == "github":
            comment = None
            for marker in ("chomp:consolidated-review",
                           "forge:consolidated-review"):
                comment = github_backend.find_marker_comment(
                    gh_api, gh_repo, iid, gh_token, marker)
                if comment:
                    break
            if not comment:
                return False
            new_body = apply_rollup_currency(comment.get("body") or "", sha)
            if new_body == (comment.get("body") or ""):
                return False
            github_backend.update_issue_comment(
                gh_api, gh_repo, comment["id"], gh_token, new_body)
        else:
            notes = gitlab_request(
                "GET",
                f"{api_url}/projects/{project_id}/merge_requests/{iid}"
                f"/notes?per_page=100",
                token, fatal=False)
            note = None
            for candidate in notes or []:
                if any(m in (candidate.get("body") or "") for m in
                       ("chomp:consolidated-review",
                        "forge:consolidated-review")):
                    note = candidate
                    break
            if not note:
                return False
            new_body = apply_rollup_currency(note.get("body") or "", sha)
            if new_body == (note.get("body") or ""):
                return False
            gitlab_request(
                "PUT",
                f"{api_url}/projects/{project_id}/merge_requests/{iid}"
                f"/notes/{note['id']}",
                token, data={"body": new_body}, fatal=False)
        print(f"Rollup currency updated to {sha[:8]}", file=sys.stderr)
        return False
    except Exception as e:
        print(f"ERROR: rollup currency update failed: {e}", file=sys.stderr)
        return True


FOCUS_FILES_RE = re.compile(r"((?:[\w\-.]+/)*[\w\-.]+?\.\w+)\[L?\d+(?:-\d+)?\]")
# Bare path citations inside the Fix Focus Areas section: entries there
# are file paths by construction, with or without the [N-M] suffix the
# bracket pattern requires (CHOMP-100). The lookbehind keeps URL hosts
# (https://example.com/...) from matching as paths, and the extension
# must start with a letter so version strings (v1.0.9) never match.
FOCUS_AREA_PATH_RE = re.compile(
    r"(?<![\w\-./])((?:[\w\-.]+/)*[\w\-.]+\.[A-Za-z]\w{0,5})"
    r"(?:\[L?\d+(?:-\d+)?\])?")
DIFF_BUDGET_CHARS = 30000


def split_diff_sections(diff):
    """Split an assembled mr.diff into (new_path, section) pairs.

    Sections split on 'diff --git' headers; the section keeps its header so
    it stays a valid fragment on its own. Paths come from the b/ side.
    """
    sections = []
    current_path = None
    current_lines = []
    for line in diff.split("\n"):
        if line.startswith("diff --git "):
            if current_path is not None:
                sections.append((current_path, "\n".join(current_lines)))
            parts = line.split(" b/", 1)
            current_path = parts[1] if len(parts) == 2 else line
            current_lines = [line]
        elif current_path is not None:
            current_lines.append(line)
    if current_path is not None:
        sections.append((current_path, "\n".join(current_lines)))
    return sections


def _fix_focus_section(finding_body):
    """Return the text of the finding's ## Fix Focus Areas section.

    The section lives inside the Agent Prompt code block and runs to the
    next same-level heading (## Recommended Fix) or the end of the body.
    """
    marker = "## Fix Focus Areas"
    idx = finding_body.find(marker)
    if idx < 0:
        return ""
    rest = finding_body[idx + len(marker):]
    end = rest.find("\n## ")
    if end >= 0:
        rest = rest[:end]
    return rest


def extract_focus_files(finding_body):
    """Extract repo-relative file paths cited by a finding.

    Findings cite files as `path[N-M]` (Fix Focus Areas) and as
    `[path[LN-M]](url)` (Code links), and — the CHOMP-100 gap — as bare
    paths in the Fix Focus Areas list, the form companion files (the
    test class a test-gap fix lands in) are cited in. Only the file is
    used — cited line numbers go stale after pushes, so hunks are never
    filtered by line. Returns deduplicated paths in first-seen order.
    """
    seen = []
    for match in FOCUS_FILES_RE.finditer(finding_body):
        path = match.group(1).rstrip(".,;:")
        if path not in seen:
            seen.append(path)
    for match in FOCUS_AREA_PATH_RE.finditer(_fix_focus_section(finding_body)):
        path = match.group(1).rstrip(".,;:")
        if path not in seen:
            seen.append(path)
    return seen


def companion_candidates(path):
    """Conventional companion files for a cited path.

    A production file under src/main pairs with its test under src/test
    (same path, Test suffix on the file name) and vice versa. Only
    candidates the current diff actually changes are used (see
    evidence_files), so a companion is evidence a fix exists, never a
    guess at one.
    """
    candidates = []
    if "/src/main/" in path:
        test_path = path.replace("/src/main/", "/src/test/", 1)
        stem, dot, ext = test_path.rpartition(".")
        if dot and not stem.endswith("Test"):
            candidates.append(stem + "Test." + ext)
        candidates.append(test_path)
    elif "/src/test/" in path:
        main_path = path.replace("/src/test/", "/src/main/", 1)
        stem, dot, ext = main_path.rpartition(".")
        if dot and stem.endswith("Test"):
            candidates.append(stem[:-len("Test")] + "." + ext)
        candidates.append(main_path)
    return candidates


MENTIONED_STEM_MIN = 8
MENTIONED_FILES_CAP = 5


def prose_named_files(finding_body, changed_paths):
    """Changed files the finding discusses by class/file name in prose.

    A finding can name a file's class in its description or recommended
    fix without citing the path (CHOMP-100: ChatNotificationDeepLink was
    discussed, never cited, and its fix read as "not changed"). A
    changed file whose name stem appears verbatim in the body is
    evidence for that finding.
    """
    named = []
    for path in changed_paths:
        base = path.rsplit("/", 1)[-1]
        stem = base.rpartition(".")[0]
        if len(stem) < MENTIONED_STEM_MIN:
            continue
        if re.search(r"(?<![\w\-])" + re.escape(stem) + r"(?![\w\-])",
                     finding_body):
            named.append(path)
    return named


def evidence_files(finding_body, diff):
    """Order the files whose current state decides a finding's verdict.

    Cited files first (Fix Focus Areas and Code links, bracketed or
    bare), then conventional companions the current diff changes (the
    test class a test-gap fix lands in), then files the finding names in
    prose that the diff changes. Before CHOMP-100 only bracket-cited
    files were seen, so any fix landing outside that set verified as
    NOT_ADDRESSED forever.
    """
    focus = extract_focus_files(finding_body)
    if not diff:
        return focus
    changed = [p for p, _ in split_diff_sections(diff)]
    changed_set = set(changed)
    ordered = list(focus)
    for path in focus:
        for candidate in companion_candidates(path):
            if candidate in changed_set and candidate not in ordered:
                ordered.append(candidate)
    named = [p for p in prose_named_files(finding_body, changed)
             if p not in ordered]
    ordered.extend(named[:MENTIONED_FILES_CAP])
    return ordered


def truncate_marked(text, budget):
    """Truncate to budget chars with an explicit marker, or return unchanged.

    A silent mid-file cut makes the LLM report "diff does not touch X" for
    files past the cut; the marker keeps that failure honest instead.
    """
    if len(text) <= budget:
        return text
    return (
        text[:budget]
        + f"\n...[diff truncated: showing first {budget} of {len(text)} chars; "
        + "files beyond this point were NOT reviewed]"
    )


FINAL_STATE_BUDGET_CHARS = 12000


def fetch_file_at_ref(api_url, project_id, path, ref, token):
    """Fetch a file's content at a commit via the repository API.

    Returns (status, text) with status "present", "absent" (404: deleted or
    never added — itself a verdict signal), or "unknown" (network/API failure,
    which must never be treated as proof of absence).
    """
    encoded = urllib.parse.quote(path, safe="")
    url = f"{api_url}/projects/{project_id}/repository/files/{encoded}/raw?ref={ref}"
    req = urllib.request.Request(url, headers={"PRIVATE-TOKEN": token})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        return "present", raw
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return "absent", ""
        print(f"  WARNING: file fetch failed for {path}: {e}", file=sys.stderr)
        return "unknown", ""
    except Exception as e:
        print(f"  WARNING: file fetch failed for {path}: {e}", file=sys.stderr)
        return "unknown", ""


def build_final_state_block(api_url, project_id, focus_files, ref, token, fetcher=None):
    """Ground verdicts in the verified commit's actual file state.

    The evidence diff is net vs target, so a fix that removes lines the same
    MR added shows no removal hunk — the LLM then concludes "no removal
    happened" for a fix that is present. The final-state block is ground
    truth for whether cited code still exists; absence here plus a matching
    fix is ADDRESSED even when the diff shows no removal.

    fetcher overrides the file fetch (same (api_url, project, path, ref,
    token) -> (status, text) contract); the GitHub path passes
    github_backend.fetch_file_at_ref, whose project slot carries the repo.
    """
    fetch = fetcher if fetcher is not None else fetch_file_at_ref
    blocks = []
    for path in focus_files:
        status, text = fetch(api_url, project_id, path, ref, token)
        if status == "absent":
            blocks.append(f"### {path}\n[file deleted at {ref}]")
        elif status == "unknown":
            blocks.append(f"### {path}\n[file state unavailable — judge from the diff]")
        else:
            blocks.append(f"### {path}\n{truncate_marked(text, FINAL_STATE_BUDGET_CHARS)}")
    if not blocks:
        return ""
    return (
        f"## Final file state at {ref} (ground truth for whether cited code "
        + "still exists; net diffs hide add-then-remove within the MR)\n"
        + "\n".join(blocks)
    )


def select_diff_for_finding(diff, finding_body):
    """Scope the verification diff to the finding's cited files.

    A flat head-truncation of a large MR diff drops whole files (e.g. every
    domain file when app/ sorts first), and the LLM then verdicts
    NOT_ADDRESSED with "diff does not touch X" for fixes that are present.
    Scoping to the evidence files (cited, companions, prose-named — see
    evidence_files) keeps each verdict's evidence complete.
    Falls back to legacy head-truncation when no files are cited.
    """
    focus = evidence_files(finding_body, diff)
    if focus:
        by_path = {}
        for new_path, section in split_diff_sections(diff):
            by_path.setdefault(new_path, section)
        picked = []
        for path in focus:
            for new_path, section in by_path.items():
                if new_path == path or new_path.endswith("/" + path):
                    picked.append(section)
                    break
        scoped = "\n".join(picked)
        if scoped.strip():
            return truncate_marked(scoped, DIFF_BUDGET_CHARS)
    return truncate_marked(diff, 8000)


FETCH_DIFF_TOOL_NAME = "fetch_diff"
FETCH_DIFF_CALL_CAP = 3
FETCH_DIFF_MAX_ROUNDS = 6
# Batched verify run (CHOMP-116): one call verdicts every open item,
# so the fetch budget is larger than the per-finding cap above.
VERIFY_FETCH_CALL_CAP = 12
VERIFY_FETCH_ABSOLUTE_CAP = 40
VERIFY_FETCH_MAX_ROUNDS = 8

FETCH_DIFF_TOOL = {
    "type": "function",
    "function": {
        "name": FETCH_DIFF_TOOL_NAME,
        "description": (
            "Fetch one file by repo-relative path, in one of two modes. "
            "mode=diff (default): the diff hunks for a file changed in "
            "this PR; only files in the changed-file list can be fetched "
            "this way. mode=content: the file's full content at the PR "
            "head; only cited or changed files may be fetched this way, "
            "including a cited file this PR did not change."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": (
                        "Repo-relative path. For mode=diff, exactly as "
                        "listed in the prompt's changed-file list."
                    ),
                },
                "mode": {
                    "type": "string",
                    "enum": ["diff", "content"],
                    "description": (
                        "diff (default) serves changed-file hunks from "
                        "the PR diff; content serves the file's full "
                        "content at the PR head."
                    ),
                },
            },
            "required": ["path"],
        },
    },
}

FETCH_DIFF_GUIDANCE = (
    "- If the verdict turns on a changed file whose hunks are not already "
    "in the evidence above, call fetch_diff with its path from the "
    "changed-file list instead of judging it unseen."
)


_PATH_TOKEN_SPLIT_RE = re.compile(r"[/._]+")


def _path_tokens(path):
    """Tokenize a repo path for BM25: split on /, ., _ and lowercase."""
    return [t for t in _PATH_TOKEN_SPLIT_RE.split((path or "").lower()) if t]


def rank_paths_bm25(query, paths):
    """Rank candidate paths against a query path with BM25 over tokens.

    Returns [(path, score)] sorted by score descending, path ascending
    for determinism. Zero-overlap candidates score 0.
    """
    docs = [_path_tokens(p) for p in paths]
    n = len(docs)
    if not n:
        return []
    doc_freq = {}
    for doc in docs:
        for token in set(doc):
            doc_freq[token] = doc_freq.get(token, 0) + 1
    avg_len = (sum(len(d) for d in docs) / n) or 1.0
    query_tokens = _path_tokens(query)
    scored = []
    for path, doc in zip(paths, docs):
        term_freq = {}
        for token in doc:
            term_freq[token] = term_freq.get(token, 0) + 1
        score = 0.0
        for token in query_tokens:
            freq = term_freq.get(token, 0)
            if not freq:
                continue
            idf = math.log(1 + (n - doc_freq[token] + 0.5)
                           / (doc_freq[token] + 0.5))
            norm = 1 - 0.75 + 0.75 * len(doc) / avg_len
            score += idf * (freq * 2.5) / (freq + 1.5 * norm)
        scored.append((path, score))
    scored.sort(key=lambda item: (-item[1], item[0]))
    return scored


def is_plausible_path_match(query, matched, paths):
    """True when a BM25 winner plausibly is the file the model meant.

    Requires a shared token that is distinctive within the changed set
    (present in at most half of the changed paths): sharing only
    ubiquitous tokens (src, main, a common extension) is not evidence
    the winner is the intended file.
    """
    shared = set(_path_tokens(query)) & set(_path_tokens(matched))
    if not shared:
        return False
    limit = max(1, len(paths) // 2)
    for token in shared:
        holders = sum(1 for p in paths if token in set(_path_tokens(p)))
        if holders <= limit:
            return True
    return False


class FetchDiffTool:
    """fetch_diff in diff and content modes (CHOMP-116).

    Diff mode keeps the CHOMP-101 closed set (changed files only,
    hunks from the same diff). Content mode serves a file's full
    content at head via the injected fetcher, restricted to the
    changed list plus cited content_paths. Cached per (mode, path);
    every call counts toward the cap; every failure is a soft error.
    """

    def __init__(self, diff, changed_files, cap=FETCH_DIFF_CALL_CAP,
                 content_fetcher=None, content_paths=None):
        self._sections = {}
        for new_path, section in split_diff_sections(diff):
            self._sections.setdefault(new_path, section)
        self._changed = list(changed_files)
        self._allowed_content = list(dict.fromkeys(
            self._changed + list(content_paths or [])))
        self._allowed_content_set = set(self._allowed_content)
        self._cap = cap
        self._content_fetcher = content_fetcher
        self._cache = {}
        self.calls = 0
        self.served = []
        self.fallbacks = []
        self.misses = []

    def __call__(self, name, arguments):
        if name != FETCH_DIFF_TOOL_NAME:
            return (f"ERROR: unknown tool {name!r}; the only tool is "
                    f"{FETCH_DIFF_TOOL_NAME}.")
        self.calls += 1
        if self.calls > self._cap:
            return (f"ERROR: {FETCH_DIFF_TOOL_NAME} call limit "
                    f"({self._cap}) reached for this finding. Judge from "
                    "the evidence already shown.")
        arguments = arguments or {}
        mode = arguments.get("mode", "diff")
        requested = arguments.get("path")
        if not isinstance(requested, str) or not requested.strip():
            return ("ERROR: fetch_diff needs a non-empty 'path' argument: "
                    "the repo-relative path of a changed file, as listed "
                    "in the prompt.")
        requested = requested.strip()
        if mode == "content":
            return self._serve_content(requested)
        if mode != "diff":
            return (f"ERROR: fetch_diff mode must be 'diff' or "
                    f"'content', got {mode!r}.")
        matched = self._exact_match(requested)
        if matched is not None:
            self.served.append(matched)
            return self._cached(("diff", matched),
                                lambda: self._serve(matched))
        ranked = rank_paths_bm25(requested, self._changed)
        if ranked and ranked[0][1] > 0 and is_plausible_path_match(
                requested, ranked[0][0], self._changed):
            matched = ranked[0][0]
            self.served.append(matched)
            self.fallbacks.append((requested, matched))
            notice = (f"[fetch_diff: no exact match for {requested!r}; "
                      f"closest changed file is {matched!r} — showing its "
                      f"diff]\n")
            return notice + self._cached(
                ("diff", matched), lambda: self._serve(matched))
        self.misses.append(requested)
        closest = ", ".join(path for path, _ in ranked[:3]) or "(none)"
        return (f"ERROR: {requested!r} is not a file changed in this PR, "
                "and no changed file is a close match. Closest "
                f"candidates: {closest}. Retry with an exact path from "
                "the changed-file list in the prompt, or judge from the "
                "evidence shown.")

    def _cached(self, key, producer):
        if key not in self._cache:
            self._cache[key] = producer()
        return self._cache[key]

    def _serve_content(self, requested):
        if requested.startswith("/") or ".." in requested.split("/"):
            return (f"ERROR: {requested!r} is not a repo-relative path; "
                    "fetch_diff mode=content needs a path inside the "
                    "repo (no leading '/', no '..' segments).")
        if self._content_fetcher is None:
            return ("ERROR: fetch_diff mode=content is unavailable in "
                    "this run (no content fetcher configured). Judge "
                    "from the diff shown.")
        allowed = self._allowed_content
        prefix = ""
        resolved = None
        if requested in self._allowed_content_set:
            resolved = requested
        else:
            suffix = [p for p in allowed
                      if p.endswith("/" + requested)]
            if len(suffix) == 1:
                resolved = suffix[0]
                prefix = (f"[fetch_diff: resolved {requested!r} to "
                          f"{resolved!r}]\n")
            else:
                ranked = rank_paths_bm25(requested, allowed)
                if ranked and ranked[0][1] > 0 and is_plausible_path_match(
                        requested, ranked[0][0], allowed):
                    resolved = ranked[0][0]
                    self.fallbacks.append((requested, resolved))
                    prefix = (f"[fetch_diff: no exact match for "
                              f"{requested!r}; closest cited or changed "
                              f"file is {resolved!r} — showing its "
                              f"content]\n")
                else:
                    self.misses.append(requested)
                    closest = ", ".join(p for p, _ in ranked[:3]) or "(none)"
                    return (f"ERROR: {requested!r} is not a cited or "
                            "changed file, and no cited or changed file "
                            "is a close match. Closest candidates: "
                            f"{closest}. Retry with an exact cited or "
                            "changed-file path from the prompt, or "
                            "judge from the evidence shown.")
        result = self._cached(("content", resolved),
                              lambda: self._fetch_content(resolved))
        return prefix + result

    def _fetch_content(self, resolved):
        status, text = self._content_fetcher(resolved)
        if status == "present":
            self.served.append(resolved)
            return truncate_marked(text or "", FINAL_STATE_BUDGET_CHARS)
        if status == "absent":
            self.served.append(resolved)
            return "[file absent at head]"
        return (f"ERROR: file state unavailable for {resolved!r} "
                "— judge from the diff shown.")

    def _exact_match(self, requested):
        """Exact changed path, or a unique suffix (partial-path) match."""
        if requested in self._sections:
            return requested
        suffix = [p for p in self._changed
                  if p.endswith("/" + requested)]
        if len(suffix) == 1:
            return suffix[0]
        return None

    def _serve(self, path):
        return truncate_marked(self._sections[path], DIFF_BUDGET_CHARS)

    def usage_summary(self):
        """One log line of fetch usage, recorded per verdict (CHOMP-101)."""
        return (f"fetch_diff usage: calls={self.calls} "
                f"served={self.served} fallbacks={self.fallbacks} "
                f"misses={self.misses}")


def run_verdict_call(api_key, model, prompt, diff, changed_files):
    """One verdict call with the fetch_diff pressure valve (CHOMP-101).

    The model starts from the assembled evidence; fetch_diff lets it
    pull hunks for a changed file the evidence set missed. Fetch usage
    is logged per verdict so a rising fetch rate reads as assembly
    feedback in the job log, not anecdote.
    """
    tool = FetchDiffTool(diff, changed_files)
    response = call_openrouter_with_tools(
        api_key, model, prompt, [FETCH_DIFF_TOOL], tool,
        max_tool_rounds=FETCH_DIFF_MAX_ROUNDS)
    if tool.calls:
        print(f"  {tool.usage_summary()}", file=sys.stderr)
    return response


def run_batched_verdict_call(api_key, model, prompt, diff, changed_files,
                             content_fetcher=None, reasoning_effort=None,
                             usage_sink=None, content_paths=None,
                             fetch_cap=None):
    """The one batched verdict call for a push (CHOMP-116)."""
    tool = FetchDiffTool(diff, changed_files,
                         cap=VERIFY_FETCH_CALL_CAP
                         if fetch_cap is None else fetch_cap,
                         content_fetcher=content_fetcher,
                         content_paths=content_paths)
    response = call_openrouter_with_tools(
        api_key, model, prompt, [FETCH_DIFF_TOOL], tool,
        max_tool_rounds=VERIFY_FETCH_MAX_ROUNDS,
        reasoning_effort=reasoning_effort, usage_sink=usage_sink)
    if tool.calls:
        print(f"  {tool.usage_summary()}", file=sys.stderr)
    return response


def summarize_verification_usage(entries):
    """Sum per-request usage entries into per-push totals (CHOMP-116)."""
    entries = entries or []

    def _sum(key):
        total = 0
        for entry in entries:
            value = entry.get(key) if isinstance(entry, dict) else None
            total += usage_token_count(value)
        return total

    prompt_tokens = _sum("prompt_tokens")
    cached_tokens = _sum("cached_tokens")
    cache_hit_percent = (round(cached_tokens / prompt_tokens * 100, 1)
                         if prompt_tokens else 0.0)
    return {"requests": len(entries),
            "prompt_tokens": prompt_tokens,
            "completion_tokens": _sum("completion_tokens"),
            "total_tokens": _sum("total_tokens"),
            "cached_tokens": cached_tokens,
            "cache_hit_percent": cache_hit_percent}


def format_verification_usage(totals):
    """One job-log line with every verification usage total (CHOMP-116)."""
    return ("Verification usage (CHOMP-116): "
            f"requests={totals['requests']} "
            f"prompt_tokens={totals['prompt_tokens']} "
            f"completion_tokens={totals['completion_tokens']} "
            f"total_tokens={totals['total_tokens']} "
            f"cached_tokens={totals['cached_tokens']} "
            f"cache_hit={totals['cache_hit_percent']:.1f}%")


def log_verification_usage(usage_entries):
    """Log totals to stderr and append the step summary (CHOMP-116).

    Never raises and never changes the exit code: a step-summary
    write failure is a WARNING only.
    """
    totals = summarize_verification_usage(usage_entries)
    print(format_verification_usage(totals), file=sys.stderr)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY") or ""
    if not summary_path:
        return
    percent = totals["cache_hit_percent"]
    section = (
        "\n### Verification usage (CHOMP-116)\n\n"
        f"- Requests: {totals['requests']}\n"
        f"- Prompt tokens: {totals['prompt_tokens']}\n"
        f"- Completion tokens: {totals['completion_tokens']}\n"
        f"- Total tokens: {totals['total_tokens']}\n"
        f"- Cached tokens (cache hits): {totals['cached_tokens']} "
        f"({percent:.1f}% of prompt tokens)\n")
    try:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(section)
    except OSError as e:
        print(f"WARNING: could not append verification usage to "
              f"$GITHUB_STEP_SUMMARY: {e}", file=sys.stderr)


VERDICT_EVIDENCE_GUIDANCE = """- The evidence shows the finding's cited files, their conventional companions, and the files the finding names; the changed-files list names every file this PR changes. A changed file whose content is not shown must not be described as unchanged or unmodified — judge only from what is shown.
- A value built by interpolation or concatenation from a named constant (for example "...{${SomeConstant}}") derives from that constant; it is not a hardcoded literal."""


def build_verify_prompt(finding_body, diff, changed_files=None):
    """Build the verification prompt for the LLM."""
    manifest = ""
    if changed_files:
        manifest = ("\n\n## Files changed in this PR (names only)\n"
                    + "\n".join(f"- {p}" for p in changed_files))
    return f"""You are verifying whether a code review finding has been addressed by a new diff.

## Finding (from the review discussion)
{finding_body}

## Diff under review (MR changes scoped to this finding's files)
{diff}{manifest}

## Task
Determine if the finding has been ADDRESSED by the changes in the diff.

- ADDRESSED: The diff clearly fixes the issue described in the finding. The problematic code pattern is gone, or the recommended fix has been applied.
- NOT_ADDRESSED: The diff does not fix the issue, the issue is still present, or you cannot determine from the diff alone.
- The diff is net vs target: code the MR added and then removed shows NO removal hunk. The final-state section is ground truth for whether cited code still exists — absence there plus the recommended fix elsewhere is ADDRESSED, even when the diff shows no removal.
{VERDICT_EVIDENCE_GUIDANCE}
{FETCH_DIFF_GUIDANCE}

Line overlap alone is NOT sufficient — you must verify the semantic fix. For example, if the finding was "missing null check on line 42" and the diff touches line 42 but doesn't add a null check, it is NOT_ADDRESSED.

Respond with ONLY a JSON object:
{{"verdict": "ADDRESSED", "reason": "brief explanation"}}
or
{{"verdict": "NOT_ADDRESSED", "reason": "brief explanation"}}"""


CONFORMANCE_OPEN_STATUSES = ("not evident", "contradicted")

CONFORMANCE_CRITERION_RE = re.compile(r"^-\s*\[([^\]]+)\]\s*(.*?)\s*$")
CONFORMANCE_EVIDENCE_RE = re.compile(r"\(evidence:\s*(.*)\)\s*$")


def parse_conformance_criteria(rollup_body):
    """Parse the ## Ticket conformance section from a rollup comment body.

    Returns (overall, criteria). overall is None when the rollup carries
    no conformance section (the caller no-ops). Each criterion is
    {"status", "criterion", "evidence"}, mirroring the lines
    conformance_section_lines in master.py renders:
    "- [status] criterion (evidence: ...)".
    """
    if not rollup_body or "## Ticket conformance" not in rollup_body:
        return None, []
    section = rollup_body.split("## Ticket conformance", 1)[1]
    overall = ""
    match = re.search(r"^Overall:\s*(.+?)\s*$", section, re.MULTILINE)
    if match:
        overall = match.group(1).strip()
    criteria = []
    for line in section.splitlines():
        match = CONFORMANCE_CRITERION_RE.match(line.strip())
        if not match:
            continue
        rest = match.group(2).strip()
        evidence = ""
        ev = CONFORMANCE_EVIDENCE_RE.search(rest)
        if ev:
            evidence = ev.group(1).strip()
            rest = rest[:ev.start()].strip()
        criteria.append({
            "status": match.group(1).strip(),
            "criterion": rest,
            "evidence": evidence,
        })
    return overall, criteria


def open_conformance_criteria(criteria):
    """Select criteria still needing work: not evident or contradicted."""
    return [c for c in criteria
            if c.get("status", "").strip() in CONFORMANCE_OPEN_STATUSES]


def build_conformance_prompt(criterion_text, evidence, changed_files=None):
    """Build the re-check prompt for one conformance criterion."""
    manifest = ""
    if changed_files:
        manifest = ("\n\n## Files changed in this PR (names only)\n"
                    + "\n".join(f"- {p}" for p in changed_files))
    return f"""You are re-checking whether a ticket conformance criterion is now addressed by new changes.

## Criterion (from the review's Ticket conformance section)
{criterion_text}

## Diff under review (changes scoped to this criterion's files)
{evidence}{manifest}

## Task
Determine if the criterion is now ADDRESSED by the changes in the evidence.

- ADDRESSED: The evidence clearly shows the criterion's requirement is now met. The previously missing behavior exists, or the contradicted claim is now true of the code.
- NOT_ADDRESSED: The requirement is still not met, the code still contradicts it, or you cannot determine this from the evidence alone.
- The diff is net vs target: code the MR added and then removed shows NO removal hunk. The final-state section is ground truth for whether cited code still exists — absence there plus the required behavior elsewhere is ADDRESSED, even when the diff shows no removal.
{VERDICT_EVIDENCE_GUIDANCE}
{FETCH_DIFF_GUIDANCE}

Respond with ONLY a JSON object:
{{"verdict": "ADDRESSED", "reason": "brief explanation"}}
or
{{"verdict": "NOT_ADDRESSED", "reason": "brief explanation"}}"""


def parse_verdict_response(response):
    """Strip fences and parse an LLM verdict JSON object.

    Anything unparseable is NOT_ADDRESSED (mirrors the discussion loop's
    invalid-JSON handling); only an exact "ADDRESSED" verdict counts.
    """
    text = (response or "").strip()
    if text.startswith("```"):
        lines = text.split("\n")
        if lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        result = json.loads(text)
        if not isinstance(result, dict):
            raise ValueError("verdict is not a JSON object")
        verdict = result.get("verdict", "NOT_ADDRESSED")
        reason = result.get("reason", "")
    except (ValueError, AttributeError):
        return "NOT_ADDRESSED", "LLM returned invalid JSON"
    if verdict != "ADDRESSED":
        verdict = "NOT_ADDRESSED"
    return verdict, reason


BATCHED_EVIDENCE_GUIDANCE = """- No diff hunks or file contents are shown initially; only the finding bodies and the changed-file names are shown. Before verdicting an item, fetch mode=diff for a changed file the body names in prose and for a conventional companion of a cited file (the src/test counterpart of a src/main file, and vice versa) when the verdict turns on it.
- A value built by interpolation or concatenation from a named constant (for example "...{${SomeConstant}}") derives from that constant; it is not a hardcoded literal."""

BATCHED_FETCH_GUIDANCE = (
    "- Use fetch_diff to pull evidence you have not been shown. "
    "mode=diff (default) serves the hunks of a file in the changed-file "
    "list below. mode=content serves a file's full content at the PR "
    "head and serves only cited or changed files, including a cited "
    "file this PR did not change.\n"
    "- Before verdicting an item whose cited code's presence is in "
    "question, fetch mode=content for the cited file. A changed file "
    "whose content no fetch has shown must not be described as "
    "unchanged or unmodified — judge it from fetches, never claim an "
    "unshown file is unchanged."
)


def build_batched_verify_prompt(items, changed_files):
    """Batched prompt (CHOMP-116): stable rules first, items last.

    Item bodies are verbatim — never truncated (CHOMP-100).
    """
    manifest = ""
    if changed_files:
        manifest = ("\n\n## Files changed in this PR (names only)\n"
                    + "\n".join(f"- {p}" for p in changed_files))
    sections = "\n\n".join(
        f"### Finding {item['id']}\n{item['body']}" for item in items)
    return f"""You are verifying whether open code review findings have been addressed by a new diff. You will verdict every finding below in one response.

## Task
For each finding, determine whether it has been ADDRESSED by the changes on the PR head.

- ADDRESSED: the cited problem is fixed — the problematic code pattern is gone, or the recommended fix has been applied.
- NOT_ADDRESSED: the problem is still present, or you cannot determine from the evidence alone.
- Line overlap alone is NOT sufficient — verify the semantic fix. If the finding was "missing null check" and the code touches that line without adding a null check, it is NOT_ADDRESSED.
- The diff is net vs target: code the MR added and then removed shows NO removal hunk. A file's final state (fetch_diff mode=content) is ground truth for whether cited code still exists — absence in the final state plus the fix present elsewhere is ADDRESSED, even when the diff shows no removal.
{BATCHED_EVIDENCE_GUIDANCE}
{BATCHED_FETCH_GUIDANCE}

## Output
Respond with ONLY a JSON object with exactly one entry per finding ID below, echoing each ID exactly:
{{"verdicts": [{{"id": "...", "verdict": "ADDRESSED", "reason": "brief explanation"}}]}}{manifest}

## Findings to verdict
{sections}"""


def _strip_code_fences(text):
    text = (text or "").strip()
    if text.startswith("```"):
        lines = text.split("\n")
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


def parse_batched_verdicts(response, expected_ids):
    """Parse batched verdicts; never raises.

    Returns (found, missing) with missing in expected order. Only an
    exact ADDRESSED counts; unknown IDs ignored; first entry wins.
    """
    expected = list(expected_ids)
    try:
        result = json.loads(_strip_code_fences(response))
        entries = result.get("verdicts") if isinstance(result, dict) else None
        if not isinstance(entries, list):
            raise ValueError("verdicts is not a list")
    except Exception:
        return {}, expected
    wanted = set(expected)
    found = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        entry_id = entry.get("id")
        if entry_id is None:
            continue
        entry_id = str(entry_id)
        if entry_id not in wanted or entry_id in found:
            continue
        verdict = ("ADDRESSED" if entry.get("verdict") == "ADDRESSED"
                   else "NOT_ADDRESSED")
        reason = entry.get("reason")
        found[entry_id] = (verdict, reason if isinstance(reason, str) else "")
    missing = [i for i in expected if i not in found]
    return found, missing


def build_conformance_recheck_body(sha, results):
    """Build the single re-check summary comment.

    results entries carry {"criterion", "status", "verdict", "reason"}.
    Addressed criteria are marked resolved in text; still-open ones stay
    listed. Never a merge gate.
    """
    short = (sha or "")[:8] or "unknown"
    lines = [f"Chomp conformance re-check at `{short}`", ""]
    for r in results:
        reason = (r.get("reason") or "").strip()
        suffix = f" — {reason}" if reason else ""
        if r.get("verdict") == "ADDRESSED":
            lines.append(
                f"- ✅ RESOLVED [{r.get('status')}] {r.get('criterion')}{suffix}")
        else:
            lines.append(
                f"- ⏳ STILL OPEN [{r.get('status')}] {r.get('criterion')}{suffix}")
    return "\n".join(lines)


def get_rollup_body_gitlab(api_url, project_id, iid, token):
    """Return the rollup note body carrying ## Ticket conformance, or None.

    fatal=False: a listing failure raises RuntimeError for the caller to
    treat as a fail-soft skip, never an abort.
    """
    notes = gitlab_request(
        "GET",
        f"{api_url}/projects/{project_id}/merge_requests/{iid}/notes?per_page=100",
        token,
        fatal=False,
    )
    for note in notes or []:
        body = (note or {}).get("body") or ""
        if "## Ticket conformance" in body:
            return body
    return None


def load_pending_conformance_criteria(platform, api_url, project_id, iid,
                                      token, gh_api, gh_repo, gh_token):
    """Load open conformance criteria; [] when none (fail-soft)."""
    try:
        if platform == "github":
            comment = github_backend.find_marker_comment(
                gh_api, gh_repo, iid, gh_token, "## Ticket conformance")
            rollup_body = (comment or {}).get("body") if comment else None
        else:
            rollup_body = get_rollup_body_gitlab(api_url, project_id, iid, token)
    except Exception as e:
        print(f"  WARNING: conformance rollup fetch failed: {e}",
              file=sys.stderr)
        return []
    overall, criteria = parse_conformance_criteria(rollup_body or "")
    if overall is None:
        print("No Ticket conformance section; skipping conformance re-check.",
              file=sys.stderr)
        return []
    if overall == "no linked ticket":
        print("No linked ticket; skipping conformance re-check.",
              file=sys.stderr)
        return []
    pending = open_conformance_criteria(criteria)
    if not pending:
        print("No open conformance criteria; nothing to re-check.",
              file=sys.stderr)
    return pending


def post_conformance_recheck(platform, api_url, project_id, iid, sha, token,
                             gh_api, gh_repo, gh_token, results, dry_run):
    """Post the one conformance re-check summary; True on post failure."""
    body = build_conformance_recheck_body(sha, results)
    if dry_run:
        print(f"Would post conformance re-check:\n{body}", file=sys.stderr)
        return False
    try:
        if platform == "github":
            github_backend.github_request(
                "POST", f"{gh_api}/repos/{gh_repo}/issues/{iid}/comments",
                gh_token, data={"body": body}, fatal=False)
        else:
            gitlab_request(
                "POST",
                f"{api_url}/projects/{project_id}/merge_requests/{iid}/notes",
                token, data={"body": body}, fatal=False)
        print(f"Posted conformance re-check for {len(results)} criteria.",
              file=sys.stderr)
    except Exception as e:
        print(f"ERROR: conformance re-check post failed: {e}", file=sys.stderr)
        return True
    return False


def verify_conformance_recheck(platform, api_url, project_id, iid, sha, diff,
                               token, gh_api, gh_repo, gh_token,
                               api_key, model, dry_run):
    """Re-evaluate open conformance criteria against the new diff.

    Criteria live in the rollup comment, not in resolvable threads, so the
    outcome is posted as ONE summary comment: a new PR conversation
    comment on GitHub (issue comments have no replies, so replying on the
    rollup is impossible) and a new MR note on GitLab (the rollup is an
    individual, non-resolvable note that verify deliberately skips). The
    rollup itself is never resolved. Fail-soft per criterion: an LLM
    failure logs ERROR and skips that criterion; only a failed summary
    post returns True (the caller exits 1, mirroring reply_failed).
    """
    pending = load_pending_conformance_criteria(
        platform, api_url, project_id, iid, token, gh_api, gh_repo, gh_token)
    if not pending:
        return False

    print(f"Re-checking {len(pending)} open conformance criteria...",
          file=sys.stderr)
    changed_files = [p for p, _ in split_diff_sections(diff)]
    results = []
    for criterion in pending:
        text = criterion["criterion"]
        if criterion.get("evidence"):
            text = f"{text} (evidence: {criterion['evidence']})"
        evidence = select_diff_for_finding(diff, text)
        if platform == "github":
            final_state = build_final_state_block(
                gh_api, gh_repo, evidence_files(text, diff), sha, gh_token,
                fetcher=github_backend.fetch_file_at_ref,
            )
        else:
            final_state = build_final_state_block(
                api_url, project_id, evidence_files(text, diff), sha, token,
            )
        if final_state:
            evidence = evidence + "\n\n" + final_state
        prompt = build_conformance_prompt(text, evidence,
                                          changed_files=changed_files)
        try:
            response = run_verdict_call(api_key, model, prompt, diff,
                                        changed_files)
        except Exception as e:
            print(f"  ERROR: conformance LLM call failed for "
                  f"{criterion['criterion'][:80]}: {e}", file=sys.stderr)
            continue
        verdict, reason = parse_verdict_response(response)
        print(f"  Criterion verdict: {verdict} — {criterion['criterion'][:80]}",
              file=sys.stderr)
        results.append({
            "criterion": criterion["criterion"],
            "status": criterion["status"],
            "verdict": verdict,
            "reason": reason,
        })

    if not results:
        print("Conformance re-check produced no verdicts; nothing to post.",
              file=sys.stderr)
        return False
    return post_conformance_recheck(
        platform, api_url, project_id, iid, sha, token, gh_api, gh_repo,
        gh_token, results, dry_run)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--iid", required=True, help="MR internal ID")
    parser.add_argument("--sha", required=True, help="New MR head SHA")
    parser.add_argument("--diff", required=True, help="Path to diff file (new changes)")
    parser.add_argument("--prompt-dir", default=".forge/prompts")
    parser.add_argument("--dry-run", action="store_true", help="Don't resolve, just report")
    args = parser.parse_args()

    platform = detect_platform()

    api_key = os.environ.get("OPENROUTER_API_KEY")
    gitlab_token = os.environ.get("PR_AGENT_GITLAB_TOKEN")
    api_url = os.environ.get("CI_API_V4_URL", "https://gitlab.com/api/v4")
    project_id = os.environ.get("CI_PROJECT_ID")
    gh_api, gh_repo, gh_token = github_backend.gh_env()

    if not api_key:
        print("ERROR: OPENROUTER_API_KEY not set", file=sys.stderr)
        sys.exit(1)
    if platform == "github":
        if not gh_token and not args.dry_run:
            print("ERROR: GITHUB_TOKEN not set", file=sys.stderr)
            sys.exit(1)
        if not gh_repo:
            print("ERROR: GITHUB_REPOSITORY not set", file=sys.stderr)
            sys.exit(1)
    else:
        if not gitlab_token and not args.dry_run:
            print("ERROR: PR_AGENT_GITLAB_TOKEN not set", file=sys.stderr)
            sys.exit(1)
        if not project_id:
            print("ERROR: CI_PROJECT_ID not set", file=sys.stderr)
            sys.exit(1)

    model = get_model()

    with open(args.diff) as f:
        diff = f.read()

    if not diff.strip():
        print("No diff content; nothing to verify.", file=sys.stderr)
        return

    # Live-head guard (CHOMP-58): a queued run executes minutes after its
    # trigger, behind earlier runs. If head has moved past this run's
    # SHA, every verdict it could post would judge a superseded commit —
    # post nothing; the queued run for the live head verifies for real.
    if not args.dry_run:
        live_sha = live_head_sha(platform, api_url, project_id, args.iid,
                                 gitlab_token, gh_api, gh_repo, gh_token)
        if superseded_by(args.sha, live_sha):
            print(f"Superseded: this run targets {args.sha[:8]} but live "
                  f"head is {live_sha[:8]}; posting nothing, the run for "
                  f"the live head will verify.", file=sys.stderr)
            return

    # Get open Forge discussions (GitHub: review threads)
    if platform == "github":
        discussions = github_backend.get_forge_review_threads(
            gh_api, gh_repo, args.iid, gh_token)
    else:
        discussions = get_forge_discussions(api_url, project_id, args.iid, gitlab_token)
    print(f"Found {len(discussions)} open Chomp discussions", file=sys.stderr)

    if not discussions:
        print("No open Chomp discussions to verify.", file=sys.stderr)

    addressed = 0
    not_addressed = 0
    resolve_failed = 0
    reply_failed = 0

    changed_files = [p for p, _ in split_diff_sections(diff)]

    # One batched call for all open items (CHOMP-116): findings with
    # full bodies plus criteria as conformance:<index>.
    pending_criteria = load_pending_conformance_criteria(
        platform, api_url, project_id, args.iid, gitlab_token,
        gh_api, gh_repo, gh_token)
    items = [{"id": str(d["id"]), "body": d["body"]} for d in discussions]
    for idx, criterion in enumerate(pending_criteria):
        text = criterion["criterion"]
        if criterion.get("evidence"):
            text = f"{text} (evidence: {criterion['evidence']})"
        items.append({"id": f"conformance:{idx}", "body": text})

    found = {}
    batched_failed = False
    if items:
        if platform == "github":
            def content_fetcher(path):
                return github_backend.fetch_file_at_ref(
                    gh_api, gh_repo, path, args.sha, gh_token)
        else:
            def content_fetcher(path):
                return fetch_file_at_ref(api_url, project_id, path,
                                         args.sha, gitlab_token)
        prompt = build_batched_verify_prompt(items, changed_files)
        cited_paths = []
        for item in items:
            for path in evidence_files(item["body"], diff):
                if path not in cited_paths:
                    cited_paths.append(path)
        fetch_cap = min(VERIFY_FETCH_ABSOLUTE_CAP,
                        max(VERIFY_FETCH_CALL_CAP, 2 * len(items)))
        # Lazy: only a run that calls the model needs the effort.
        effort = get_verify_reasoning_effort()
        usage_entries = []
        try:
            response = run_batched_verdict_call(
                api_key, model, prompt, diff, changed_files,
                content_fetcher, effort, usage_sink=usage_entries,
                content_paths=cited_paths, fetch_cap=fetch_cap)
        except Exception as e:
            # Parity with the old per-item handling: log, leave every
            # item open, post nothing, and do not exit 1 for this alone.
            batched_failed = True
            print(f"  ERROR: batched LLM call failed: {e}",
                  file=sys.stderr)
        # CHOMP-116: usage already spent counts even when the call
        # raised part-way; logging never changes the exit code.
        log_verification_usage(usage_entries)
        if not batched_failed:
            found, missing = parse_batched_verdicts(
                response, [i["id"] for i in items])
            for missing_id in missing:
                print(f"  WARNING: no verdict returned for {missing_id}; "
                      "leaving it open", file=sys.stderr)

    if batched_failed:
        not_addressed += len(discussions)
    else:
        for disc in discussions:
            disc_id = disc["id"]
            entry = found.get(str(disc_id))
            if entry is None:
                not_addressed += 1
                continue
            verdict, reason = entry
            print(f"  Verdict for {disc_id}: {verdict} — {reason}",
                  file=sys.stderr)
            # Reply while the discussion is still open, before resolving.
            if not args.dry_run:
                try:
                    if platform == "github":
                        github_backend.reply_to_review_comment(
                            gh_api, gh_repo, args.iid, gh_token,
                            disc["comment_id"],
                            build_verdict_reply(verdict, reason, args.sha))
                    else:
                        post_discussion_reply(
                            api_url, project_id, args.iid, disc_id,
                            gitlab_token,
                            build_verdict_reply(verdict, reason, args.sha))
                    print(f"  Replied to discussion {disc_id}",
                          file=sys.stderr)
                except Exception as e:
                    reply_failed += 1
                    print(f"  ERROR: Failed to reply to discussion "
                          f"{disc_id}: {e}", file=sys.stderr)
            if verdict == "ADDRESSED":
                addressed += 1
                if not args.dry_run:
                    try:
                        if platform == "github":
                            github_backend.resolve_review_thread(
                                gh_api, gh_token, disc_id)
                        else:
                            resolve_discussion(api_url, project_id,
                                               args.iid, disc_id,
                                               gitlab_token)
                        print(f"  Resolved discussion {disc_id}",
                              file=sys.stderr)
                    except Exception as e:
                        resolve_failed += 1
                        print(f"  ERROR: Failed to resolve discussion "
                              f"{disc_id}: {e}", file=sys.stderr)
            else:
                not_addressed += 1

    if discussions:
        print(f"Verification complete: {addressed} addressed, {not_addressed} still open", file=sys.stderr)
    if reply_failed:
        print(f"ERROR: {reply_failed} discussion replies could not be posted", file=sys.stderr)
    if resolve_failed:
        print(f"ERROR: {resolve_failed} discussions could not be resolved", file=sys.stderr)

    # Rollup currency (CHOMP-59): this run re-checked the open findings
    # against args.sha, so the consolidated comment's last-verified line
    # now names it. Only when at least one discussion was verified — a
    # run that verified nothing must not claim a re-check happened.
    currency_failed = False
    finding_found = any(str(d["id"]) in found for d in discussions)
    if (discussions and finding_found and not batched_failed
            and not args.dry_run):
        currency_failed = update_rollup_currency(
            platform, api_url, project_id, args.iid, args.sha,
            gitlab_token, gh_api, gh_repo, gh_token)

    conformance_post_failed = False
    if not batched_failed and pending_criteria:
        results = []
        for idx, criterion in enumerate(pending_criteria):
            entry = found.get(f"conformance:{idx}")
            if entry is None:
                continue
            verdict, reason = entry
            print(f"  Criterion verdict: {verdict} — "
                  f"{criterion['criterion'][:80]}", file=sys.stderr)
            results.append({
                "criterion": criterion["criterion"],
                "status": criterion["status"],
                "verdict": verdict,
                "reason": reason,
            })
        if results:
            conformance_post_failed = post_conformance_recheck(
                platform, api_url, project_id, args.iid, args.sha,
                gitlab_token, gh_api, gh_repo, gh_token, results,
                args.dry_run)
    if conformance_post_failed:
        print("ERROR: conformance re-check could not be posted", file=sys.stderr)
    if reply_failed or resolve_failed or conformance_post_failed \
            or currency_failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
