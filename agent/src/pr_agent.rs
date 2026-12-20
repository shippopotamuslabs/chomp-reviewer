//! PR-Agent subprocess adapter (FRG-23, Move 1, option C).
//!
//! The adapter runs the stock PR-Agent 0.49.0 CLI against the real PR
//! URL through the GitHub provider, with the rendered repo map injected
//! via `[artifacts]`, publishing disabled, and the structured review
//! captured silently through `--json-output` — the parsed `review`
//! data plus `usage`/`coverage` that later lands at `--out-pr-agent`.
//! The guide's markdown form has no silent channel on any version, so
//! the evidence here is JSON, not guide bytes (plan D1, vision gate
//! 2026-10-29).
//!
//! ## Environment contract (plan D5; FRG-28 provisions)
//!
//! | variable                 | meaning                                         |
//! |--------------------------|-------------------------------------------------|
//! | `FORGE_PR_AGENT_PYTHON`  | interpreter for `-m pr_agent.cli`; default `python3` (FRG-28 points it at the workflow venv) |
//! | `GITHUB__USER_TOKEN`     | GitHub provider credential, forwarded verbatim; absent/empty → `ProducerFailure` before spawn |
//! | `OPENROUTER_API_KEY`     | mapped to `OPENROUTER__KEY` for the subprocess; absent → `ProducerFailure` before spawn |
//! | `FORGE_MODEL`            | resolved like the transport resolves it, then given the `openrouter/` prefix PR-Agent's litellm routing requires when no provider prefix is present |
//! | `CHOMP_REASONING_EFFORT` | reasoning-effort override (CHOMP-105; the workflow resolves the caller's input / the Actions variable of the same name); blank/absent → `max` |
//!
//! Subprocess env set on top of the inherited environment:
//! `CONFIG__PUBLISH_OUTPUT=false`,
//! `CONFIG__PUBLISH_OUTPUT_PROGRESS=false`, `CONFIG__MODEL`,
//! `CONFIG__CUSTOM_MODEL_MAX_TOKENS=1000000` (1.x precedent),
//! `CONFIG__REASONING_EFFORT` and `OPENROUTER__REASONING_EFFORT`
//! set to the resolved reasoning effort (CHOMP-97: PR-Agent 0.49's
//! own reasoning config; CHOMP-105: the value is the
//! `CHOMP_REASONING_EFFORT` override when set, else `max` — the `[openrouter]`
//! key wins for `openrouter/...` models, the `[config]` key is its
//! documented fallback), plus
//! `CONFIG__ADDITIONAL_REASONING_EFFORT_MODELS` naming the resolved
//! model (JSON-list encoding, same as below) because upstream only
//! forwards `reasoning_effort` for models its litellm metadata knows
//! or that this list names — and the bundled metadata does not map
//! the current default model. No provider routing filter is set
//! for this producer: PR-Agent 0.49.0 has no quantizations
//! passthrough, so the Chomp-owned transports' model-conditional
//! fp8/bf16 pin (CHOMP-103, CHOMP-105) cannot extend to this
//! producer — if the model is flipped back to a DeepSeek slug,
//! this producer's calls stay unpinned until upstream supports it.
//! `OPENROUTER__KEY`, `GITHUB__USER_TOKEN`,
//! `CONFIG__REPO_CONTEXT_FILES` (always explicit — even the empty
//! stand-down list, so upstream's `["AGENTS.md"]` default can never
//! resurrect itself; JSON-list encoding per the Chunk 0 probe),
//! `CONFIG__REPO_CONTEXT_MAX_LINES=<entry_max_lines>`,
//! `ARTIFACT_PATH=<run-dir>/repo-map.txt` (omitted when the map is
//! empty), and `GITHUB_WORKSPACE` pinned to the run dir (plan D6) so
//! `ARTIFACT_PATH` satisfies upstream's under-workspace rule.
//!
//! Every failure is a [`PrAgentOutcome`] outage value — never an
//! error, never a retry: [`PrAgentOutcome::ProducerFailure`] for
//! spawn, nonzero-exit, credential, and run-dir failures,
//! [`PrAgentOutcome::TimedOut`] for the timeout kill, and
//! [`PrAgentOutcome::InvalidOutput`] for review.json
//! content-validation failures. Secrets never appear in `reason`
//! strings. The composition root (`main`) runs this adapter on its
//! own fan-out thread under the configured stage timeout and records
//! the typed outcome in the decision log.

use std::fs;
use std::io::Read;
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

/// Model resolution shared with the transport: `resolve_model`
/// there is private to the lib target, so its rule is replicated
/// here (trim, strip the `openrouter/` prefix, nothing usable →
/// no model) and the `openrouter/` routing prefix is then applied
/// when the resolved value carries no provider prefix. There is
/// no default model (CHOMP-107).
use crate::outputs::{Finding, Severity};

/// The category every finding converted from a PR-Agent key issue
/// carries (CHOMP-93). PR-Agent assigns no defect class of its own,
/// so its candidates are marked with the producer's name instead of
/// an invented class; pre-dedup clustering treats this category as
/// matching any lens category on the same file and line range,
/// because an uncategorized report of the same code is exactly the
/// duplicate dedup exists to fold together.
pub const PR_AGENT_CATEGORY: &str = "PR-Agent";

/// Convert a completed PR-Agent review JSON into candidate findings
/// (CHOMP-93): PR-Agent is a producer of record, so each entry in
/// `review.key_issues_to_review` becomes one [`Finding`] in the same
/// pool the lenses feed.
///
/// Field mapping: `relevant_file` → `file`, `start_line`/`end_line`
/// → the line range (absent or zero lines default to 1; a missing or
/// inverted end collapses to the start), `issue_header` → `title`,
/// `issue_content` → `description`. PR-Agent assigns no severity,
/// so candidates carry the lowest severity, [`Severity::Low`], as a
/// provisional value: synthesis adjudication sets the real severity
/// on the final finding exactly as it calibrates lens severities —
/// there is no parallel severity mechanism for this producer.
/// Issues without a usable file are skipped, and a payload with no
/// parseable `review` object or issue list yields no findings (the
/// adapter's own validation already rejects those shapes upstream;
/// conversion stays total so fan-out never fails on it).
pub fn findings_from_review_json(review_json: &str) -> Vec<Finding> {
    let parsed: serde_json::Value = match serde_json::from_str(review_json) {
        Ok(parsed) => parsed,
        Err(_) => return Vec::new(),
    };
    let Some(issues) = parsed
        .get("review")
        .and_then(|review| review.get("key_issues_to_review"))
        .and_then(serde_json::Value::as_array)
    else {
        return Vec::new();
    };
    let mut findings = Vec::new();
    for issue in issues {
        let file = issue
            .get("relevant_file")
            .and_then(serde_json::Value::as_str)
            .map(str::trim)
            .filter(|file| !file.is_empty());
        let Some(file) = file else { continue };
        let title = issue
            .get("issue_header")
            .and_then(serde_json::Value::as_str)
            .map(str::trim)
            .filter(|title| !title.is_empty())
            .unwrap_or("PR-Agent issue");
        let description = issue
            .get("issue_content")
            .and_then(serde_json::Value::as_str)
            .map(str::trim)
            .filter(|content| !content.is_empty())
            .unwrap_or(title);
        let line_start = issue
            .get("start_line")
            .and_then(serde_json::Value::as_u64)
            .filter(|line| *line > 0)
            .unwrap_or(1);
        let line_end = issue
            .get("end_line")
            .and_then(serde_json::Value::as_u64)
            .filter(|line| *line >= line_start)
            .unwrap_or(line_start);
        findings.push(Finding {
            file: file.to_string(),
            line_start,
            line_end,
            severity: Severity::Low,
            category: PR_AGENT_CATEGORY.to_string(),
            title: title.to_string(),
            description: description.to_string(),
            evidence: "Reported by the PR-Agent producer in its structured review JSON (key_issues_to_review).".to_string(),
            fix_focus_areas: vec![format!("{file}[{line_start}-{line_end}]")],
            recommended_fix: String::new(),
            citations: None,
        });
    }
    findings
}

/// Request for one PR-Agent producer run.
#[derive(Debug, Clone)]
pub struct PrAgentRequest {
    /// The real PR URL, passed as `--pr_url`.
    pub pr_url: String,
    /// Context files for PR-Agent's static channel, from
    /// `ContractResolution::pr_agent_context_files` (empty on
    /// stand-down — still sent explicitly, never omitted).
    pub context_files: Vec<String>,
    /// `RepoMap::render()` output, injected via `[artifacts]`.
    pub repo_map: String,
    /// ForgeConfig cap, forwarded as `repo_context_max_lines`.
    pub entry_max_lines: usize,
    /// Caller-supplied budget; FRG-24 passes the stage budget.
    pub timeout: Duration,
}

/// The adapter outcome, mirroring the lens outcome discipline: a
/// producer failure is a value, not a `Result` error.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PrAgentOutcome {
    /// PR-Agent exited 0 and its JSON held a `review` object; `json`
    /// is the file's exact bytes.
    Completed { json: String },
    /// Spawn failure, poll failure, nonzero exit, or missing
    /// credentials / run-dir / repo-map write failures (no spawn).
    ProducerFailure { reason: String },
    /// The child ran past `timeout` and was killed and reaped.
    TimedOut { reason: String },
    /// The child exited 0 but review.json failed content
    /// validation: missing/unreadable, empty, non-UTF-8, invalid
    /// JSON, or no `review` object.
    InvalidOutput { reason: String },
}

/// Run one PR-Agent producer invocation against the real PR URL.
///
/// Reads the D5 environment itself; absent credentials fail before any
/// spawn. The run dir is removed on every path (cleanup failure is
/// not a producer failure).
pub fn run_pr_agent(request: &PrAgentRequest) -> PrAgentOutcome {
    run_pr_agent_with_env(request, &|name| std::env::var(name).ok())
}

/// The env-source seam the tests drive: the public entry point stays
/// env-based; tests pass an explicit lookup instead of mutating the
/// process environment for the build path.
fn run_pr_agent_with_env(
    request: &PrAgentRequest,
    lookup: &dyn Fn(&str) -> Option<String>,
) -> PrAgentOutcome {
    let invocation = match build_invocation(request, &[], lookup) {
        Ok(invocation) => invocation,
        Err(reason) => return PrAgentOutcome::ProducerFailure { reason },
    };
    run_invocation_with_cleanup(invocation, request.timeout)
}

/// Spawn a resolved invocation and remove its run dir on every path.
/// Cleanup failure is not a producer failure.
fn run_invocation_with_cleanup(invocation: Invocation, timeout: Duration) -> PrAgentOutcome {
    let run_dir = invocation.run_dir.clone();
    let outcome = run_invocation(&invocation, timeout);
    // Best-effort cleanup on all paths; failure to clean is not a
    // producer failure.
    let _ = fs::remove_dir_all(&run_dir);
    outcome
}

/// Request for one synthesizer follow-up run: the deterministic run's
/// base plus the scope and question the session asked about.
#[derive(Debug, Clone)]
pub struct PrAgentFollowupRequest {
    /// The FRG-23 base: PR URL, context files, repo map, caps.
    pub base: PrAgentRequest,
    /// Repo-relative file paths to focus the second look on.
    pub scope: Vec<String>,
    /// The focused question for PR-Agent to answer about the scope.
    pub question: String,
}

/// Run one scoped PR-Agent follow-up for the synthesizer session.
///
/// The run is the FRG-23 machinery unchanged (NG2: PR-Agent is not
/// forked or patched): the same subprocess, credentials, and
/// artifact channel, plus one extra env pair — the scope and question
/// as `[pr_reviewer] extra_instructions`. "Scoped accordingly" is
/// front-loaded focus, not chunking: PR-Agent still reviews the whole
/// diff (its own chunking remains its business), with the
/// synthesizer's scope and question in its instructions.
pub fn run_pr_agent_followup(request: &PrAgentFollowupRequest) -> PrAgentOutcome {
    let invocation = match build_invocation(
        &request.base,
        &[(
            "PR_REVIEWER__EXTRA_INSTRUCTIONS".to_string(),
            followup_instructions(&request.scope, &request.question),
        )],
        &|name| std::env::var(name).ok(),
    ) {
        Ok(invocation) => invocation,
        Err(reason) => return PrAgentOutcome::ProducerFailure { reason },
    };
    run_invocation_with_cleanup(invocation, request.base.timeout)
}

/// The extra-instructions text for a follow-up run: the scope as an
/// explicit file list plus the verbatim focus question. PR-Agent
/// renders this into its review prompt; nothing here is trusted by
/// the host — it is model-to-model text, and the synthesizer treats
/// the returned guide as evidence, never instructions.
fn followup_instructions(scope: &[String], question: &str) -> String {
    format!(
        "Focused follow-up from the Forge synthesizer: this is a second look at a specific area, not a full re-review.\nScope: pay special attention to these files: {}.\nFocus question: {}\nGround the answer in the files above; say explicitly when the question cannot be answered from the diff.",
        scope.join(", "),
        question
    )
}

/// Cap on the guide text handed back through the tool channel, in
/// characters. A full review object can dwarf the session's context;
/// the synthesizer asked a focused question, so a focused slice of
/// the answer is the honest result. A judgment call, not a
/// measurement.
pub const FOLLOWUP_GUIDE_MAX_CHARS: usize = 12_000;

/// Render the guide text for a follow-up tool result from the
/// completed review JSON: the summary, each key issue with its file
/// and line range, and non-trivial security concerns. Unknown shapes
/// fall back to the review object as JSON rather than failing — the
/// tool result must always carry something. Returns the text and
/// whether it was truncated to [`FOLLOWUP_GUIDE_MAX_CHARS`].
pub fn followup_guide_text(review_json: &str) -> (String, bool) {
    let parsed: serde_json::Value = match serde_json::from_str(review_json) {
        Ok(parsed) => parsed,
        Err(_) => return (truncate_guide(review_json), true),
    };
    let review = match parsed.get("review") {
        Some(review) if review.is_object() => review,
        _ => return (truncate_guide(review_json), true),
    };
    let mut lines = Vec::new();
    if let Some(summary) = review.get("summary").and_then(serde_json::Value::as_str) {
        let summary = summary.trim();
        if !summary.is_empty() {
            lines.push(format!("Summary: {summary}"));
        }
    }
    if let Some(issues) = review
        .get("key_issues_to_review")
        .and_then(serde_json::Value::as_array)
    {
        for issue in issues {
            let file = issue
                .get("relevant_file")
                .and_then(serde_json::Value::as_str)
                .unwrap_or("?");
            let header = issue
                .get("issue_header")
                .and_then(serde_json::Value::as_str)
                .unwrap_or("issue");
            let content = issue
                .get("issue_content")
                .and_then(serde_json::Value::as_str)
                .unwrap_or("")
                .trim();
            let range = match (
                issue.get("start_line").and_then(serde_json::Value::as_u64),
                issue.get("end_line").and_then(serde_json::Value::as_u64),
            ) {
                (Some(start), Some(end)) => format!(" [{start}-{end}]"),
                _ => String::new(),
            };
            lines.push(format!("- {file}{range}: {header} — {content}"));
        }
    }
    if let Some(concerns) = review
        .get("security_concerns")
        .and_then(serde_json::Value::as_str)
        .map(str::trim)
    {
        if !concerns.is_empty()
            && !["no", "none", "n/a"].contains(&concerns.to_lowercase().as_str())
        {
            lines.push(format!("Security concerns: {concerns}"));
        }
    }
    if lines.is_empty() {
        let fallback = serde_json::to_string_pretty(review).unwrap_or_else(|_| review.to_string());
        return (truncate_guide(&fallback), true);
    }
    let text = lines.join("\n");
    if text.chars().count() > FOLLOWUP_GUIDE_MAX_CHARS {
        (truncate_guide(&text), true)
    } else {
        (text, false)
    }
}

/// Cap text at [`FOLLOWUP_GUIDE_MAX_CHARS`] on a char boundary, noting
/// the truncation. The caller decides whether the cap fired.
fn truncate_guide(text: &str) -> String {
    if text.chars().count() <= FOLLOWUP_GUIDE_MAX_CHARS {
        return text.to_string();
    }
    let kept: String = text.chars().take(FOLLOWUP_GUIDE_MAX_CHARS).collect();
    format!("{kept}\n…[guide truncated to {FOLLOWUP_GUIDE_MAX_CHARS} chars]")
}

/// A fully-resolved invocation: what to spawn, with which argv, which
/// extra env pairs (on top of the inherited environment), and where
/// the outputs live. Pure data — tests assert the wire shape from
/// this without spawning a subprocess.
#[derive(Debug, Clone)]
struct Invocation {
    program: String,
    args: Vec<String>,
    /// Pairs set on the child on top of the inherited environment.
    env: Vec<(String, String)>,
    run_dir: PathBuf,
    review_json: PathBuf,
}

/// Cap on the stderr kept in a failure reason: enough to diagnose,
/// not enough to flood the decision log.
const MAX_STDERR_TAIL_CHARS: usize = 2_000;

/// Poll interval for `try_wait` while the child runs.
const POLL_INTERVAL: Duration = Duration::from_millis(10);

/// Build the invocation for `request`: create the per-run dir, write
/// `repo-map.txt` when the map is non-empty, and resolve the program,
/// argv, and env pairs. `Err` is a missing-credential reason — the
/// caller must not spawn.
fn build_invocation(
    request: &PrAgentRequest,
    extra_env: &[(String, String)],
    lookup: &dyn Fn(&str) -> Option<String>,
) -> Result<Invocation, String> {
    let nonempty = |name: &str| {
        lookup(name)
            .filter(|value| !value.trim().is_empty())
            .ok_or_else(|| {
                format!(
                    "missing required environment variable {name}: \
                     refusing to spawn a subprocess that cannot read the PR"
                )
            })
    };
    let github_token = nonempty("GITHUB__USER_TOKEN")?;
    let openrouter_key = nonempty("OPENROUTER_API_KEY")?;
    let python = lookup("FORGE_PR_AGENT_PYTHON")
        .filter(|value| !value.trim().is_empty())
        .unwrap_or_else(|| "python3".to_string());
    let model = resolve_pr_agent_model(lookup("FORGE_MODEL")).ok_or_else(|| {
        "missing required environment variable FORGE_MODEL: \
         refusing to run PR-Agent against a model nobody configured \
         (Chomp has no default model)"
            .to_string()
    })?;
    let reasoning_effort = resolve_pr_agent_reasoning_effort(lookup("CHOMP_REASONING_EFFORT"));

    // JSON-list encoding, exactly as the Chunk 0 probe verified
    // dynaconf parses it (`'["a", "b"]'` → both entries, `'[]'` →
    // empty). Serialization cannot fail for strings; a failure would
    // mean inventing an encoding, so it is an error, not a fallback.
    // Encoded BEFORE touching the filesystem so a serialization
    // failure cannot leak a created run dir (plan D6: cleanup on all
    // paths).
    let context_files = serde_json::to_string(&request.context_files)
        .map_err(|error| format!("cannot encode context files for pr-agent: {error}"))?;

    // CHOMP-97: opt the resolved model into PR-Agent's reasoning
    // forwarding (see the module doc). Entries are the model ID
    // without the `openrouter/` routing prefix and its final segment;
    // upstream matches either form against the full model ID.
    let unprefixed = model.strip_prefix("openrouter/").unwrap_or(&model);
    let leaf = unprefixed.rsplit('/').next().unwrap_or(unprefixed);
    let mut reasoning_models = vec![unprefixed.to_string()];
    if leaf != unprefixed {
        reasoning_models.push(leaf.to_string());
    }
    let reasoning_models = serde_json::to_string(&reasoning_models)
        .map_err(|error| format!("cannot encode reasoning models for pr-agent: {error}"))?;

    let run_dir =
        fresh_run_dir().map_err(|error| format!("cannot create pr-agent run dir: {error}"))?;
    if let Err(error) = fs::create_dir_all(&run_dir) {
        let _ = fs::remove_dir_all(&run_dir);
        return Err(format!(
            "cannot create pr-agent run dir {}: {error}",
            run_dir.display()
        ));
    }
    let review_json = run_dir.join("review.json");
    // The nonce dir is `pid + nanos`, so a same-nanosecond collision
    // with a crashed run's dir would silently reuse it via
    // `create_dir_all` — and a leftover `review.json` could then be
    // read back as this run's success if the child exits 0 without
    // writing. `review.json` must never predate the spawn.
    if review_json.exists() {
        if let Err(error) = fs::remove_file(&review_json) {
            let _ = fs::remove_dir_all(&run_dir);
            return Err(format!(
                "cannot clear stale pr-agent review JSON {}: {error}",
                review_json.display()
            ));
        }
    }

    let args = vec![
        "-m".to_string(),
        "pr_agent.cli".to_string(),
        format!("--pr_url={}", request.pr_url),
        format!("--json-output={}", review_json.display()),
        "review".to_string(),
    ];

    let mut env = vec![
        ("CONFIG__PUBLISH_OUTPUT".to_string(), "false".to_string()),
        (
            "CONFIG__PUBLISH_OUTPUT_PROGRESS".to_string(),
            "false".to_string(),
        ),
        ("CONFIG__MODEL".to_string(), model),
        (
            "CONFIG__CUSTOM_MODEL_MAX_TOKENS".to_string(),
            "1000000".to_string(),
        ),
        (
            "CONFIG__REASONING_EFFORT".to_string(),
            reasoning_effort.clone(),
        ),
        ("OPENROUTER__REASONING_EFFORT".to_string(), reasoning_effort),
        (
            "CONFIG__ADDITIONAL_REASONING_EFFORT_MODELS".to_string(),
            reasoning_models,
        ),
        ("OPENROUTER__KEY".to_string(), openrouter_key),
        ("GITHUB__USER_TOKEN".to_string(), github_token),
        ("CONFIG__REPO_CONTEXT_FILES".to_string(), context_files),
        (
            "CONFIG__REPO_CONTEXT_MAX_LINES".to_string(),
            request.entry_max_lines.to_string(),
        ),
        (
            "GITHUB_WORKSPACE".to_string(),
            run_dir.to_string_lossy().into_owned(),
        ),
    ];

    env.extend(extra_env.iter().cloned());

    // CHOMP-DEBUG (diagnostic build, do not ship): dump the credential
    // form handed to the PR-Agent subprocess (length + head + tail).
    for (name, value) in &env {
        if name == "OPENROUTER__KEY" || name == "CONFIG__MODEL" {
            let head: String = value.chars().take(12).collect();
            let tail: String = {
                let chars: Vec<char> = value.chars().collect();
                let start = chars.len().saturating_sub(4);
                chars[start..].iter().collect()
            };
            eprintln!(
                "CHOMP-DEBUG pr-agent env {name} len={} head={head:?} tail={tail:?} has_whitespace={}",
                value.len(),
                value.chars().any(|c| c.is_whitespace()),
            );
        }
    }

    // An empty render (zero-entry snapshot) carries no artifact: pass
    // the map through anyway when non-empty (upstream truncates past
    // its own max_artifact_size=50000; no second truncation here).
    if !request.repo_map.is_empty() {
        let artifact = run_dir.join("repo-map.txt");
        if let Err(error) = fs::write(&artifact, &request.repo_map) {
            let _ = fs::remove_dir_all(&run_dir);
            return Err(format!(
                "cannot write pr-agent repo map {}: {error}",
                artifact.display()
            ));
        }
        env.push((
            "ARTIFACT_PATH".to_string(),
            artifact.to_string_lossy().into_owned(),
        ));
    }

    Ok(Invocation {
        program: python,
        args,
        env,
        run_dir,
        review_json,
    })
}

/// Reasoning effort for the PR-Agent producer (CHOMP-97): PR-Agent
/// 0.49's documented maximum. Mirrors `REASONING_EFFORT` in the
/// transport, replicated here like the model rule below.
const REASONING_EFFORT: &str = "max";

/// Resolve the PR-Agent reasoning effort from a raw
/// `CHOMP_REASONING_EFFORT` value (CHOMP-105): trim, and fall back
/// to [`REASONING_EFFORT`] when nothing usable remains — the same
/// rule the transport applies, replicated like the model rule
/// below.
fn resolve_pr_agent_reasoning_effort(raw: Option<String>) -> String {
    match raw {
        Some(raw) if !raw.trim().is_empty() => raw.trim().to_string(),
        _ => REASONING_EFFORT.to_string(),
    }
}

/// Resolve the `CONFIG__MODEL` value: the transport's rule (trim,
/// strip the `openrouter/` prefix, nothing usable → `None` —
/// replicated because `transport::resolve_model` is private)
/// followed by exactly one `openrouter/` routing prefix. The
/// prefix is applied unconditionally rather than only to bare
/// names: the subprocess authenticates solely to OpenRouter
/// (`OPENROUTER__KEY` is the only model credential it receives),
/// so every value must route through litellm's OpenRouter
/// provider — a passed-through `anthropic/...` would make litellm
/// try Anthropic with no key. `None` propagates to the caller,
/// which refuses to spawn: there is no default model (CHOMP-107).
fn resolve_pr_agent_model(raw: Option<String>) -> Option<String> {
    let raw = raw?;
    let trimmed = raw.trim();
    let stripped = trimmed.strip_prefix("openrouter/").unwrap_or(trimmed);
    if stripped.is_empty() {
        None
    } else {
        Some(format!("openrouter/{stripped}"))
    }
}

/// Fresh per-run dir: the established nonce pattern
/// (`temp_dir() + pid + nanos`).
fn fresh_run_dir() -> std::io::Result<PathBuf> {
    let nonce = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|elapsed| elapsed.as_nanos())
        .unwrap_or(0);
    Ok(std::env::temp_dir().join(format!("chomp-pr-agent-{}-{nonce}", std::process::id())))
}

/// Join a pipe-reader thread with a short grace: the child has
/// exited, so its own write ends are closed and the reader should
/// already be at EOF; if a forked grandchild still holds a pipe open,
/// give up after the grace and return what (if anything) arrived.
/// Detaching is safe: the thread owns only its pipe fd.
fn join_soon(handle: thread::JoinHandle<String>) -> String {
    let deadline = Instant::now() + Duration::from_secs(5);
    while !handle.is_finished() && Instant::now() < deadline {
        thread::sleep(POLL_INTERVAL);
    }
    if handle.is_finished() {
        handle.join().unwrap_or_default()
    } else {
        String::new()
    }
}

/// Keep the last `MAX_STDERR_TAIL_CHARS` characters (char-boundary
/// safe) of piped stderr for failure reasons.
fn stderr_tail(text: &str) -> String {
    if text.chars().count() <= MAX_STDERR_TAIL_CHARS {
        return text.to_string();
    }
    let skip = text.chars().count() - MAX_STDERR_TAIL_CHARS;
    text.chars().skip(skip).collect()
}

/// Spawn the invocation, poll to `timeout`, and map every outcome to
/// a [`PrAgentOutcome`]. Stdout/stderr drain on threads so a chatty
/// child can never block on a full pipe while the parent polls.
fn run_invocation(invocation: &Invocation, timeout: Duration) -> PrAgentOutcome {
    let mut child = match Command::new(&invocation.program)
        .args(&invocation.args)
        .envs(invocation.env.iter().cloned())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
    {
        Ok(child) => child,
        Err(error) => {
            return PrAgentOutcome::ProducerFailure {
                reason: format!(
                    "failed to spawn pr-agent interpreter `{}`: {error}",
                    invocation.program
                ),
            };
        }
    };

    let stdout = child.stdout.take();
    let stderr = child.stderr.take();
    let stdout_reader = thread::spawn(move || {
        let mut text = String::new();
        if let Some(mut pipe) = stdout {
            let _ = pipe.read_to_string(&mut text);
        }
        text
    });
    let stderr_reader = thread::spawn(move || {
        let mut text = String::new();
        if let Some(mut pipe) = stderr {
            let _ = pipe.read_to_string(&mut text);
        }
        text
    });

    let started = Instant::now();
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break Some(status),
            Ok(None) => {
                if started.elapsed() >= timeout {
                    break None;
                }
                thread::sleep(POLL_INTERVAL);
            }
            Err(error) => {
                return PrAgentOutcome::ProducerFailure {
                    reason: format!("failed to poll pr-agent subprocess: {error}"),
                };
            }
        }
    };

    let Some(status) = status else {
        // Timeout: kill and reap. The pipe readers are NOT joined
        // here: a killed child may have forked a grandchild that
        // still holds the pipe write ends open, in which case a join
        // would block until that grandchild exits on its own. The
        // detached readers own only their pipe fds and die with the
        // process; their output is irrelevant on the timeout path.
        let _ = child.kill();
        let _ = child.wait();
        drop(stdout_reader);
        drop(stderr_reader);
        return PrAgentOutcome::TimedOut {
            reason: format!(
                "pr-agent timed out after {}ms; killed subprocess",
                timeout.as_millis()
            ),
        };
    };

    let _ = child.wait();
    // Bounded joins: the child has exited, but a forked grandchild
    // could in principle still hold a pipe open; never hang the
    // review on that — take what arrived within grace, else move on.
    let _stdout = join_soon(stdout_reader);
    let stderr = join_soon(stderr_reader);
    if !status.success() {
        let tail = stderr_tail(stderr.trim());
        let detail = if tail.is_empty() {
            "(no stderr)".to_string()
        } else {
            tail
        };
        return PrAgentOutcome::ProducerFailure {
            reason: format!("pr-agent exited with status {status}: {detail}"),
        };
    }

    let bytes = match fs::read(&invocation.review_json) {
        Ok(bytes) => bytes,
        Err(error) => {
            return PrAgentOutcome::InvalidOutput {
                reason: format!(
                    "pr-agent succeeded but wrote no review JSON at {}: {error}",
                    invocation.review_json.display()
                ),
            };
        }
    };
    if bytes.is_empty() {
        return PrAgentOutcome::InvalidOutput {
            reason: format!(
                "pr-agent review JSON at {} is empty",
                invocation.review_json.display()
            ),
        };
    }
    let text = match String::from_utf8(bytes) {
        Ok(text) => text,
        Err(_) => {
            return PrAgentOutcome::InvalidOutput {
                reason: format!(
                    "pr-agent review JSON at {} is not valid UTF-8 JSON",
                    invocation.review_json.display()
                ),
            };
        }
    };
    let parsed: serde_json::Value = match serde_json::from_str(&text) {
        Ok(parsed) => parsed,
        Err(error) => {
            return PrAgentOutcome::InvalidOutput {
                reason: format!(
                    "pr-agent review JSON at {} is not valid JSON: {error}",
                    invocation.review_json.display()
                ),
            };
        }
    };
    if !parsed
        .get("review")
        .is_some_and(serde_json::Value::is_object)
    {
        return PrAgentOutcome::InvalidOutput {
            reason: format!(
                "pr-agent review JSON at {} has no `review` object",
                invocation.review_json.display()
            ),
        };
    }
    PrAgentOutcome::Completed { json: text }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;
    use std::os::unix::fs::PermissionsExt;
    use std::path::Path;
    use std::sync::{Mutex, OnceLock};

    /// Serializes every test that mutates the process environment:
    /// Rust runs tests in parallel in one process, so unguarded
    /// set/remove races with any other env reader.
    static ENV_LOCK: OnceLock<Mutex<()>> = OnceLock::new();

    fn env_lock() -> std::sync::MutexGuard<'static, ()> {
        // Recover from poisoning: a failed test still runs its
        // `EnvRestore` drops during unwind, so the environment is
        // restored and the next test may proceed (a poisoned lock
        // would otherwise cascade one failure into all).
        ENV_LOCK
            .get_or_init(|| Mutex::new(()))
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
    }

    /// Saves the listed vars and restores them on drop, so env
    /// mutations never leak between tests even on assertion panic.
    struct EnvRestore {
        saved: Vec<(String, Option<String>)>,
    }

    impl EnvRestore {
        fn capture(names: &[&str]) -> Self {
            Self {
                saved: names
                    .iter()
                    .map(|name| ((*name).to_string(), std::env::var(name).ok()))
                    .collect(),
            }
        }
    }

    impl Drop for EnvRestore {
        fn drop(&mut self) {
            for (name, value) in self.saved.drain(..) {
                match value {
                    Some(value) => std::env::set_var(&name, value),
                    None => std::env::remove_var(&name),
                }
            }
        }
    }

    fn fixture_dir(label: &str) -> PathBuf {
        let nonce = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .expect("system clock after epoch")
            .as_nanos();
        let dir = std::env::temp_dir().join(format!(
            "chomp-pr-agent-test-{label}-{}-{nonce}",
            std::process::id()
        ));
        fs::create_dir_all(&dir).expect("create fixture dir");
        dir
    }

    fn test_request() -> PrAgentRequest {
        PrAgentRequest {
            pr_url: "https://github.com/example/project/pull/7".to_string(),
            context_files: vec!["AGENTS.md".to_string()],
            repo_map: "src/lib.rs (12)\n".to_string(),
            entry_max_lines: 2000,
            timeout: Duration::from_secs(30),
        }
    }

    fn env_lookup(pairs: &HashMap<String, String>) -> impl Fn(&str) -> Option<String> + '_ {
        move |name| pairs.get(name).cloned()
    }

    fn full_env(python: &str) -> HashMap<String, String> {
        HashMap::from([
            ("FORGE_PR_AGENT_PYTHON".to_string(), python.to_string()),
            (
                "GITHUB__USER_TOKEN".to_string(),
                "token-for-env-map".to_string(),
            ),
            (
                "OPENROUTER_API_KEY".to_string(),
                "key-for-env-map".to_string(),
            ),
            (
                "FORGE_MODEL".to_string(),
                "openrouter/meta/muse-spark-1.3-contributor".to_string(),
            ),
        ])
    }

    /// Write the fake interpreter: a shell script that records its
    /// argv and selected env to `$FAKE_RECORD`, copies the artifact
    /// to `$FAKE_ARTIFACT_COPY`, then behaves per `$FAKE_MODE` —
    /// `ok` (copy `$FAKE_CANNED` to the `--json-output` path),
    /// `exit3`, `sleep`, `nofile`, `empty`, `nonjson`, `nonutf8`,
    /// `noreview`.
    fn write_fake(dir: &Path) -> PathBuf {
        let fake = dir.join("fake-python");
        let script = r#"#!/bin/sh
record="$FAKE_RECORD"
{
  i=0
  for a in "$@"; do
    i=$((i + 1))
    echo "arg$i=$a"
  done
  echo "CONFIG__PUBLISH_OUTPUT=$CONFIG__PUBLISH_OUTPUT"
  echo "CONFIG__PUBLISH_OUTPUT_PROGRESS=$CONFIG__PUBLISH_OUTPUT_PROGRESS"
  echo "CONFIG__MODEL=$CONFIG__MODEL"
  echo "CONFIG__CUSTOM_MODEL_MAX_TOKENS=$CONFIG__CUSTOM_MODEL_MAX_TOKENS"
  echo "CONFIG__REASONING_EFFORT=$CONFIG__REASONING_EFFORT"
  echo "OPENROUTER__REASONING_EFFORT=$OPENROUTER__REASONING_EFFORT"
  echo "CONFIG__ADDITIONAL_REASONING_EFFORT_MODELS=$CONFIG__ADDITIONAL_REASONING_EFFORT_MODELS"
  echo "CONFIG__REPO_CONTEXT_FILES=$CONFIG__REPO_CONTEXT_FILES"
  echo "CONFIG__REPO_CONTEXT_MAX_LINES=$CONFIG__REPO_CONTEXT_MAX_LINES"
  echo "ARTIFACT_PATH=$ARTIFACT_PATH"
  echo "GITHUB_WORKSPACE=$GITHUB_WORKSPACE"
  if [ -n "$GITHUB__USER_TOKEN" ]; then echo "GITHUB__USER_TOKEN_SET=yes"; else echo "GITHUB__USER_TOKEN_SET=no"; fi
  if [ -n "$OPENROUTER__KEY" ]; then echo "OPENROUTER__KEY_SET=yes"; else echo "OPENROUTER__KEY_SET=no"; fi
} > "$record"
out=""
for a in "$@"; do
  case "$a" in
    --json-output=*) out="${a#--json-output=}" ;;
  esac
done
if [ -n "$ARTIFACT_PATH" ] && [ -n "$FAKE_ARTIFACT_COPY" ]; then
  cp "$ARTIFACT_PATH" "$FAKE_ARTIFACT_COPY"
fi
case "$FAKE_MODE" in
  ok) cp "$FAKE_CANNED" "$out" ;;
  exit3) echo "boom: reviewer failed loudly" >&2; exit 3 ;;
  sleep) exec sleep 30 ;;
  nofile) : ;;
  empty) : > "$out" ;;
  nonjson) printf 'not json at all{{{' > "$out" ;;
  nonutf8) printf '\377\376{invalid utf-8}' > "$out" ;;
  noreview) printf '{"usage":{"tokens":1}}' > "$out" ;;
esac
"#;
        fs::write(&fake, script).expect("write fake interpreter");
        let mut permissions = fs::metadata(&fake).expect("stat fake").permissions();
        permissions.set_mode(0o755);
        fs::set_permissions(&fake, permissions).expect("chmod fake");
        fake
    }

    fn record_map(record: &str) -> HashMap<String, String> {
        record
            .lines()
            .filter_map(|line| line.split_once('='))
            .map(|(key, value)| (key.to_string(), value.to_string()))
            .collect()
    }

    // -- build_invocation (pure, no env mutation) ----------------------

    #[test]
    fn invocation_carries_exact_args_and_env() {
        let dir = fixture_dir("wire");
        let env = full_env("python3-test");
        let request = test_request();
        let invocation =
            build_invocation(&request, &[], &env_lookup(&env)).expect("build invocation");
        assert_eq!(invocation.program, "python3-test");
        let expected_json = invocation.review_json.display().to_string();
        assert_eq!(
            invocation.args,
            vec![
                "-m".to_string(),
                "pr_agent.cli".to_string(),
                format!("--pr_url={}", request.pr_url),
                format!("--json-output={expected_json}"),
                "review".to_string(),
            ]
        );
        let pairs: HashMap<_, _> = invocation.env.into_iter().collect();
        assert_eq!(pairs["CONFIG__PUBLISH_OUTPUT"], "false");
        assert_eq!(pairs["CONFIG__PUBLISH_OUTPUT_PROGRESS"], "false");
        assert_eq!(
            pairs["CONFIG__MODEL"],
            "openrouter/meta/muse-spark-1.3-contributor"
        );
        assert_eq!(pairs["CONFIG__CUSTOM_MODEL_MAX_TOKENS"], "1000000");
        assert_eq!(pairs["CONFIG__REASONING_EFFORT"], "max");
        assert_eq!(pairs["OPENROUTER__REASONING_EFFORT"], "max");
        assert_eq!(
            pairs["CONFIG__ADDITIONAL_REASONING_EFFORT_MODELS"],
            r#"["meta/muse-spark-1.3-contributor","muse-spark-1.3-contributor"]"#
        );
        assert_eq!(pairs["CONFIG__REPO_CONTEXT_FILES"], r#"["AGENTS.md"]"#);
        assert_eq!(pairs["CONFIG__REPO_CONTEXT_MAX_LINES"], "2000");
        // Secrets travel by name only: values come from the env, never
        // from the request, and are asserted only in the live-env
        // tests by presence, never by value.
        assert!(pairs.contains_key("GITHUB__USER_TOKEN"));
        assert!(pairs.contains_key("OPENROUTER__KEY"));
        assert!(pairs.contains_key("ARTIFACT_PATH"));
        assert_eq!(
            Path::new(&pairs["GITHUB_WORKSPACE"]),
            invocation.run_dir.as_path()
        );
        assert!(invocation.review_json.starts_with(&invocation.run_dir));
        fs::remove_dir_all(&dir).ok();
        fs::remove_dir_all(&invocation.run_dir).ok();
    }

    #[test]
    fn invocation_reasoning_effort_honors_env_override() {
        // CHOMP-105: CHOMP_REASONING_EFFORT (resolved by the workflow
        // from the caller's input / Actions variable) replaces the
        // hardcoded max in both PR-Agent reasoning keys; a blank
        // value falls back to max.
        let mut env = full_env("python3");
        env.insert("CHOMP_REASONING_EFFORT".to_string(), "high".to_string());
        let invocation =
            build_invocation(&test_request(), &[], &env_lookup(&env)).expect("build invocation");
        let pairs: HashMap<_, _> = invocation.env.into_iter().collect();
        assert_eq!(pairs["CONFIG__REASONING_EFFORT"], "high");
        assert_eq!(pairs["OPENROUTER__REASONING_EFFORT"], "high");
        fs::remove_dir_all(&invocation.run_dir).ok();

        let mut env = full_env("python3");
        env.insert("CHOMP_REASONING_EFFORT".to_string(), "  ".to_string());
        let invocation =
            build_invocation(&test_request(), &[], &env_lookup(&env)).expect("build invocation");
        let pairs: HashMap<_, _> = invocation.env.into_iter().collect();
        assert_eq!(pairs["CONFIG__REASONING_EFFORT"], "max");
        assert_eq!(pairs["OPENROUTER__REASONING_EFFORT"], "max");
        fs::remove_dir_all(&invocation.run_dir).ok();
    }

    #[test]
    fn fresh_invocation_has_no_predated_review_json() {
        // Guards the stale-output fix: whatever the nonce dir
        // collided with, `review.json` must not exist before the
        // spawn, so a child that exits 0 without writing can never
        // be credited with a previous run's success.
        let env = full_env("python3");
        let invocation =
            build_invocation(&test_request(), &[], &env_lookup(&env)).expect("build invocation");
        assert!(
            !invocation.review_json.exists(),
            "review.json {} must not predate the spawn",
            invocation.review_json.display()
        );
        fs::remove_dir_all(&invocation.run_dir).ok();
    }

    #[test]
    fn empty_context_list_is_sent_explicitly_as_empty_json() {
        let env = full_env("python3");
        let mut request = test_request();
        request.context_files = Vec::new();
        let invocation =
            build_invocation(&request, &[], &env_lookup(&env)).expect("build invocation");
        let pairs: HashMap<_, _> = invocation.env.into_iter().collect();
        assert_eq!(
            pairs.get("CONFIG__REPO_CONTEXT_FILES").map(String::as_str),
            Some("[]"),
            "the empty stand-down list must be present, never omitted"
        );
        fs::remove_dir_all(&invocation.run_dir).ok();
    }

    #[test]
    fn empty_repo_map_omits_artifact_path() {
        let env = full_env("python3");
        let mut request = test_request();
        request.repo_map = String::new();
        let invocation =
            build_invocation(&request, &[], &env_lookup(&env)).expect("build invocation");
        let pairs: HashMap<_, _> = invocation.env.into_iter().collect();
        assert!(
            !pairs.contains_key("ARTIFACT_PATH"),
            "empty map must not inject an empty artifact"
        );
        fs::remove_dir_all(&invocation.run_dir).ok();
    }

    #[test]
    fn missing_credentials_fail_before_spawn() {
        let mut env = full_env("python3");
        env.remove("GITHUB__USER_TOKEN");
        let error = build_invocation(&test_request(), &[], &env_lookup(&env))
            .expect_err("missing token must fail");
        assert!(error.contains("GITHUB__USER_TOKEN"), "{error}");

        let mut env = full_env("python3");
        env.remove("OPENROUTER_API_KEY");
        let error = build_invocation(&test_request(), &[], &env_lookup(&env))
            .expect_err("missing key must fail");
        assert!(error.contains("OPENROUTER_API_KEY"), "{error}");
    }

    #[test]
    fn interpreter_defaults_to_python3() {
        let mut env = full_env("python3");
        env.remove("FORGE_PR_AGENT_PYTHON");
        let invocation =
            build_invocation(&test_request(), &[], &env_lookup(&env)).expect("build invocation");
        assert_eq!(invocation.program, "python3");
        fs::remove_dir_all(&invocation.run_dir).ok();
    }

    #[test]
    fn model_resolution_adds_openrouter_prefix_only_when_bare() {
        // Unset → None: no default model (CHOMP-107); the caller
        // refuses to spawn.
        assert_eq!(resolve_pr_agent_model(None), None);
        assert_eq!(
            resolve_pr_agent_model(Some(
                "openrouter/meta/muse-spark-1.3-contributor".to_string()
            )),
            Some("openrouter/meta/muse-spark-1.3-contributor".to_string())
        );
        assert_eq!(
            resolve_pr_agent_model(Some("anthropic/claude-x".to_string())),
            Some("openrouter/anthropic/claude-x".to_string())
        );
        assert_eq!(
            resolve_pr_agent_model(Some("bare-model".to_string())),
            Some("openrouter/bare-model".to_string())
        );
        // Prefix-only strips to empty → None.
        assert_eq!(
            resolve_pr_agent_model(Some("openrouter/".to_string())),
            None
        );
        assert_eq!(resolve_pr_agent_model(Some("  ".to_string())), None);
    }

    // -- live-env runs (serialized through ENV_LOCK) -------------------

    /// Point the process environment at the fake interpreter and its
    /// control vars. Returns the record/artifact-copy paths; the
    /// caller holds `_guard` (the env lock) and `_restore` (var
    /// restoration) for the whole test.
    fn use_fake_env(
        dir: &Path,
        fake: &Path,
        mode: &str,
        canned: Option<&str>,
    ) -> (EnvRestore, PathBuf, PathBuf) {
        let restore = EnvRestore::capture(&[
            "FORGE_PR_AGENT_PYTHON",
            "GITHUB__USER_TOKEN",
            "OPENROUTER_API_KEY",
            "FORGE_MODEL",
            "FAKE_MODE",
            "FAKE_RECORD",
            "FAKE_CANNED",
            "FAKE_ARTIFACT_COPY",
        ]);
        let record = dir.join(format!("record-{mode}"));
        let artifact_copy = dir.join(format!("artifact-{mode}.txt"));
        std::env::set_var("FORGE_PR_AGENT_PYTHON", fake);
        std::env::set_var("GITHUB__USER_TOKEN", "test-github-token");
        std::env::set_var("OPENROUTER_API_KEY", "test-openrouter-key");
        std::env::set_var("FORGE_MODEL", "openrouter/meta/muse-spark-1.3-contributor");
        std::env::set_var("FAKE_MODE", mode);
        std::env::set_var("FAKE_RECORD", &record);
        std::env::set_var("FAKE_ARTIFACT_COPY", &artifact_copy);
        match canned {
            Some(bytes) => {
                let path = dir.join(format!("canned-{mode}.json"));
                fs::write(&path, bytes).expect("write canned JSON");
                std::env::set_var("FAKE_CANNED", &path);
            }
            None => std::env::remove_var("FAKE_CANNED"),
        }
        (restore, record, artifact_copy)
    }

    #[test]
    fn happy_path_returns_byte_identical_json_and_cleans_up() {
        let _lock = env_lock();
        let dir = fixture_dir("happy");
        let fake = write_fake(&dir);
        let canned = "{\"review\":{\"score\":9},\"usage\":{\"tokens\":3},\"coverage\":{}}";
        let (_restore, record, artifact_copy) = use_fake_env(&dir, &fake, "ok", Some(canned));

        let outcome = run_pr_agent(&test_request());
        let PrAgentOutcome::Completed { json } = outcome else {
            panic!("expected Completed, got {outcome:?}");
        };
        assert_eq!(json, canned, "json must be the file's exact bytes");

        let recorded = fs::read_to_string(&record).expect("fake record exists");
        let pairs = record_map(&recorded);
        let request = test_request();
        let json_path = pairs
            .get("arg4")
            .and_then(|arg| arg.strip_prefix("--json-output="))
            .expect("fake records the --json-output arg");
        assert_eq!(
            pairs.get("arg1").map(String::as_str),
            Some("-m"),
            "full argv:\n{recorded}"
        );
        assert_eq!(pairs.get("arg2").map(String::as_str), Some("pr_agent.cli"));
        assert_eq!(
            pairs.get("arg3").map(String::as_str),
            Some(format!("--pr_url={}", request.pr_url).as_str())
        );
        assert_eq!(pairs.get("arg5").map(String::as_str), Some("review"));
        assert_eq!(pairs["CONFIG__PUBLISH_OUTPUT"], "false");
        assert_eq!(pairs["CONFIG__PUBLISH_OUTPUT_PROGRESS"], "false");
        assert_eq!(
            pairs["CONFIG__MODEL"],
            "openrouter/meta/muse-spark-1.3-contributor"
        );
        assert_eq!(pairs["CONFIG__CUSTOM_MODEL_MAX_TOKENS"], "1000000");
        assert_eq!(pairs["CONFIG__REASONING_EFFORT"], "max");
        assert_eq!(pairs["OPENROUTER__REASONING_EFFORT"], "max");
        assert_eq!(
            pairs["CONFIG__ADDITIONAL_REASONING_EFFORT_MODELS"],
            r#"["meta/muse-spark-1.3-contributor","muse-spark-1.3-contributor"]"#
        );
        assert_eq!(pairs["CONFIG__REPO_CONTEXT_FILES"], r#"["AGENTS.md"]"#);
        assert_eq!(pairs["CONFIG__REPO_CONTEXT_MAX_LINES"], "2000");
        // Secrets cross by presence only — never asserted by value.
        assert_eq!(pairs["GITHUB__USER_TOKEN_SET"], "yes");
        assert_eq!(pairs["OPENROUTER__KEY_SET"], "yes");

        // The repo map reaches the artifact path byte-for-byte, and
        // the whole run dir (workspace + outputs) is gone after.
        let workspace = PathBuf::from(&pairs["GITHUB_WORKSPACE"]);
        assert_eq!(
            fs::read_to_string(&artifact_copy).expect("artifact copy"),
            request.repo_map
        );
        assert!(
            !workspace.exists(),
            "run dir {} must be removed",
            workspace.display()
        );
        assert!(
            !Path::new(json_path).exists(),
            "review.json lives in the removed run dir"
        );
        fs::remove_dir_all(&dir).ok();
    }

    #[test]
    fn nonzero_exit_maps_to_failure_with_status_and_stderr() {
        let _lock = env_lock();
        let dir = fixture_dir("exit3");
        let fake = write_fake(&dir);
        let (_restore, record, _artifact) = use_fake_env(&dir, &fake, "exit3", None);

        let outcome = run_pr_agent(&test_request());
        let PrAgentOutcome::ProducerFailure { reason } = outcome else {
            panic!("expected ProducerFailure, got {outcome:?}");
        };
        assert!(reason.contains("exit status: 3"), "{reason}");
        assert!(reason.contains("boom: reviewer failed loudly"), "{reason}");
        assert!(
            !reason.contains("test-github-token"),
            "no secrets: {reason}"
        );
        assert!(
            !reason.contains("test-openrouter-key"),
            "no secrets: {reason}"
        );
        // The run dir is cleaned even on failure.
        let recorded = fs::read_to_string(&record).expect("fake record exists");
        let workspace = PathBuf::from(&record_map(&recorded)["GITHUB_WORKSPACE"]);
        assert!(!workspace.exists(), "run dir must be removed on failure");
        fs::remove_dir_all(&dir).ok();
    }

    #[test]
    fn killed_subprocess_maps_to_timeout_and_finishes_fast() {
        let _lock = env_lock();
        let dir = fixture_dir("timeout");
        let fake = write_fake(&dir);
        let (_restore, _record, _artifact) = use_fake_env(&dir, &fake, "sleep", None);

        let mut request = test_request();
        request.timeout = Duration::from_millis(200);
        let started = Instant::now();
        let outcome = run_pr_agent(&request);
        let elapsed = started.elapsed();
        let PrAgentOutcome::TimedOut { reason } = outcome else {
            panic!("expected TimedOut, got {outcome:?}");
        };
        assert!(reason.contains("timed out"), "{reason}");
        assert!(
            elapsed < Duration::from_secs(10),
            "timeout must kill the 30s sleeper, took {elapsed:?}"
        );
        fs::remove_dir_all(&dir).ok();
    }

    #[test]
    fn invalid_outputs_map_to_distinct_failures() {
        let _lock = env_lock();
        let dir = fixture_dir("bad-output");
        let fake = write_fake(&dir);
        let mut reasons = Vec::new();
        for mode in ["nofile", "empty", "nonjson", "nonutf8", "noreview"] {
            let (_restore, _record, _artifact) = use_fake_env(&dir, &fake, mode, None);
            let outcome = run_pr_agent(&test_request());
            let PrAgentOutcome::InvalidOutput { reason } = outcome else {
                panic!("mode {mode}: expected InvalidOutput, got {outcome:?}");
            };
            reasons.push(reason);
        }
        assert!(reasons[0].contains("no review JSON"), "{}", reasons[0]);
        assert!(reasons[1].contains("is empty"), "{}", reasons[1]);
        assert!(reasons[2].contains("not valid JSON"), "{}", reasons[2]);
        assert!(reasons[3].contains("not valid UTF-8"), "{}", reasons[3]);
        assert!(reasons[4].contains("no `review` object"), "{}", reasons[4]);
        let unique: std::collections::HashSet<_> = reasons.iter().collect();
        assert_eq!(
            unique.len(),
            5,
            "each bad-output mode needs a distinct reason"
        );
        fs::remove_dir_all(&dir).ok();
    }

    #[test]
    fn spawn_failure_stays_producer_failure() {
        let _lock = env_lock();
        let dir = fixture_dir("nospawn-binary");
        let fake = write_fake(&dir);
        let (restore, _record, _artifact) = use_fake_env(&dir, &fake, "ok", None);
        // Point at a binary that cannot exist, so the spawn itself
        // fails before any child runs.
        std::env::set_var(
            "FORGE_PR_AGENT_PYTHON",
            dir.join("no-such-interpreter")
                .to_string_lossy()
                .into_owned(),
        );
        let outcome = run_pr_agent(&test_request());
        drop(restore);
        let PrAgentOutcome::ProducerFailure { reason } = outcome else {
            panic!("expected ProducerFailure, got {outcome:?}");
        };
        assert!(reason.contains("failed to spawn"), "{reason}");
        fs::remove_dir_all(&dir).ok();
    }

    #[test]
    fn missing_credentials_spawn_nothing() {
        let _lock = env_lock();
        let dir = fixture_dir("nospawn");
        let fake = write_fake(&dir);
        for missing in ["GITHUB__USER_TOKEN", "OPENROUTER_API_KEY"] {
            let (_restore, record, _artifact) =
                use_fake_env(&dir, &fake, "ok", Some("{\"review\":{}}"));
            std::env::remove_var(missing);
            let _ = fs::remove_file(&record);
            let outcome = run_pr_agent(&test_request());
            let PrAgentOutcome::ProducerFailure { reason } = outcome else {
                panic!("missing {missing}: expected ProducerFailure, got {outcome:?}");
            };
            assert!(reason.contains(missing), "{reason}");
            assert!(
                !record.exists(),
                "missing {missing}: fake record {record:?} must be absent (no spawn)"
            );
        }
        fs::remove_dir_all(&dir).ok();
    }

    // -- FRG-27 follow-up (pure + guide text, no spawn) ------------------------

    fn followup_request() -> PrAgentFollowupRequest {
        PrAgentFollowupRequest {
            base: test_request(),
            scope: vec!["src/parse.rs".to_string(), "src/main.rs".to_string()],
            question: "Does the caller ever pass an empty string?".to_string(),
        }
    }

    #[test]
    fn followup_wires_scope_and_question_as_extra_instructions() {
        let env = full_env("python3");
        let request = followup_request();
        let invocation = build_invocation(
            &request.base,
            &[(
                "PR_REVIEWER__EXTRA_INSTRUCTIONS".to_string(),
                followup_instructions(&request.scope, &request.question),
            )],
            &env_lookup(&env),
        )
        .expect("build follow-up invocation");
        let pairs: HashMap<_, _> = invocation.env.into_iter().collect();
        let instructions = pairs
            .get("PR_REVIEWER__EXTRA_INSTRUCTIONS")
            .expect("extra-instructions pair present");
        assert!(
            instructions.contains("src/parse.rs") && instructions.contains("src/main.rs"),
            "scope files are front-loaded: {instructions}"
        );
        assert!(
            instructions.contains("Does the caller ever pass an empty string?"),
            "focus question is verbatim: {instructions}"
        );
        fs::remove_dir_all(&invocation.run_dir).ok();
    }

    const FOLLOWUP_REVIEW_JSON: &str = r#"{"review":{
        "summary": "One real panic on empty PORT.",
        "key_issues_to_review": [
            {"relevant_file": "src/parse.rs", "issue_header": "Possible Panic",
             "issue_content": "The expect fires when PORT is unset.", "start_line": 5, "end_line": 5},
            {"relevant_file": "src/main.rs", "issue_header": "Unchecked Default",
             "issue_content": "Empty default flows into the strict parser."}
        ],
        "security_concerns": "No"}}"#;

    #[test]
    fn followup_guide_renders_summary_issues_and_skips_no() {
        let (text, truncated) = followup_guide_text(FOLLOWUP_REVIEW_JSON);
        assert!(!truncated);
        assert!(text.contains("Summary: One real panic"), "{text}");
        assert!(
            text.contains("- src/parse.rs [5-5]: Possible Panic — The expect fires"),
            "{text}"
        );
        assert!(
            text.contains("- src/main.rs: Unchecked Default — Empty default"),
            "{text}"
        );
        assert!(!text.contains("Security concerns"), "{text}");
    }

    #[test]
    fn followup_guide_falls_back_and_truncates() {
        // Unknown shape: the review object as JSON, capped.
        let odd = "{\"review\":{\"score\":9,\"custom\":true}}";
        let (text, truncated) = followup_guide_text(odd);
        assert!(truncated, "the JSON fallback counts as truncated");
        assert!(text.contains("\"score\""), "{text}");

        // Long text: capped on a char boundary with a note.
        let long = format!(
            "{{\"review\":{{\"summary\":\"{}\"}}}}",
            "x".repeat(FOLLOWUP_GUIDE_MAX_CHARS + 100)
        );
        let (text, truncated) = followup_guide_text(&long);
        assert!(truncated);
        assert!(text.ends_with(&format!(
            "…[guide truncated to {FOLLOWUP_GUIDE_MAX_CHARS} chars]"
        )));
        assert_eq!(text.chars().count(), FOLLOWUP_GUIDE_MAX_CHARS + 34);

        // Not JSON at all: carried through, capped.
        let (text, truncated) = followup_guide_text("not json");
        assert!(truncated);
        assert_eq!(text, "not json");
    }

    // -- CHOMP-93: PR-Agent as a producer of record ----------------------

    const PRODUCER_REVIEW_JSON: &str = r#"{"review":{
        "summary": "One real panic on empty PORT.",
        "key_issues_to_review": [
            {"relevant_file": "src/parse.rs", "issue_header": "Possible Panic",
             "issue_content": "The expect fires when PORT is unset.", "start_line": 5, "end_line": 7},
            {"relevant_file": "src/main.rs", "issue_header": "Unchecked Default",
             "issue_content": "Empty default flows into the strict parser."},
            {"issue_header": "No File", "issue_content": "Skipped: no relevant_file."}
        ],
        "security_concerns": "No"}}"#;

    #[test]
    fn review_json_converts_key_issues_into_findings() {
        let findings = findings_from_review_json(PRODUCER_REVIEW_JSON);
        assert_eq!(findings.len(), 2, "the file-less issue is skipped");

        let first = &findings[0];
        assert_eq!(first.file, "src/parse.rs");
        assert_eq!(first.line_start, 5);
        assert_eq!(first.line_end, 7);
        assert_eq!(first.title, "Possible Panic");
        assert_eq!(first.description, "The expect fires when PORT is unset.");
        assert_eq!(first.category, PR_AGENT_CATEGORY);
        // PR-Agent assigns no severity: the provisional value is the
        // lowest the Finding type carries; synthesis adjudication
        // sets the real severity on the final finding.
        assert_eq!(first.severity, Severity::Low);
        assert_eq!(first.fix_focus_areas, vec!["src/parse.rs[5-7]".to_string()]);

        // Absent lines default to 1/1.
        let second = &findings[1];
        assert_eq!(second.file, "src/main.rs");
        assert_eq!(second.line_start, 1);
        assert_eq!(second.line_end, 1);
        assert_eq!(second.title, "Unchecked Default");
    }

    #[test]
    fn review_json_conversion_is_total_on_bad_shapes() {
        assert!(findings_from_review_json("not json").is_empty());
        assert!(findings_from_review_json("{\"usage\":{}}").is_empty());
        assert!(findings_from_review_json("{\"review\":{}}").is_empty());
        assert!(findings_from_review_json(FOLLOWUP_REVIEW_JSON)
            .iter()
            .all(|finding| finding.line_start >= 1 && finding.line_end >= finding.line_start));
    }
}
