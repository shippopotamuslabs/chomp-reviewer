# Changelog

## v2.8.3 (2026-12-20)

Fix: a resolved review thread no longer bypasses re-verification (CHOMP-109). On cloud-agent-compute PR #111, five findings were verified NOT_ADDRESSED, their threads were resolved by hand, and the fix push then verified nothing: `get_forge_review_threads` in `.forge/github_backend.py` dropped every resolved thread, so the run passed while the threads' latest verdicts still said NOT_ADDRESSED and the merge gate stayed stuck. Thread selection now parses each marked thread's verdict replies (the latest verdict header wins; a merely quoted header counts for nothing): open threads are collected as before, a resolved thread is collected again when its latest verdict is NOT_ADDRESSED or it was never verified, and a resolved thread whose latest verdict is ADDRESSED stays final and is not re-verified. A fix push on such a PR now earns its ADDRESSED verdicts with no manual reopening, and the @chomp fresh-review carry-over, which reads the same thread list after its verification pass, sees the same set. Regression tests reproduce the PR #111 shape and pin the addressed, open, and non-Chomp cases.

Consumer action: bump the `uses:` pin to the v2.8.3 commit SHA (trailing comment `# v2.8.3`).

## v2.8.2 (2026-12-19)

Fix: OpenRouter calls now attribute to the right place (CHOMP-107). The shared client in `.forge/openrouter_client.py` still sent the 1.x era `HTTP-Referer` naming the retired GitLab Stratum project, and OpenRouter labels activity by the referer domain, so every review — all of which run on GitHub Actions — appeared in the OpenRouter activity feed as "Gitlab". The referer now names this repo on GitHub. A regression test pins the attribution headers on the wire.

Fix: there is no default model anymore, anywhere (CHOMP-107). Until now an unconfigured run silently substituted a hard-coded slug at every layer: `get_model()` in the Python client, `DEFAULT_MODEL` in the Rust transport and the PR-Agent adapter, a shell fallback in the reusable workflow's PR-Agent step, and a variable default plus shell fallback in the GitLab template. On Dec 18 a caller pinned with no model configured reviewed on the substituted DeepSeek default and burned about $20 of OpenRouter credit on producers dying against a per-response output cap. Every fallback is removed. The workflow's Resolve step fails the run when the model input and the `CHOMP_MODEL` variable are both empty; each transport (`get_model()`, `OpenRouterTransport::from_env`, the PR-Agent invocation builder) refuses an unset or blank `FORGE_MODEL` with an error naming the missing configuration, before any OpenRouter call is made. One deliberate exception in shape, not in spirit: master's post-only path makes no model call, so it no longer resolves (or demands) a model at all. The reasoning effort keeps its code default; only the model fails closed. Callers that configure a model — an explicit `model` input or the `CHOMP_MODEL` variable at repo or org level — see no change.

Consumer action: bump the `uses:` pin to the v2.8.2 commit SHA (trailing comment `# v2.8.2`). Before or with the bump, confirm the caller actually configures a model (a `model` input or the `CHOMP_MODEL` Actions variable, org-level counts): under this release an unconfigured caller fails its review runs loudly instead of reviewing on a substituted model.

## v2.8.1 (2026-12-17)

Fix: a forced (@chomp) fresh review can no longer be aimed at a fork PR head, and the caller shape collapses back to one review job (CHOMP-106, from Chomp's own review of the v2.8.0 consumer PRs). The v2.8.0 caller gated the secret-bearing fresh-review job on the commenter's author association and the PR being open, but never on where the PR head lives: a maintainer's routine `@chomp` on a fork PR would have run the review, with the caller repo's secrets, over untrusted content. Two layers now refuse. In the reusable workflow, the Resolve PR context step fails a forced run whose head repo differs from the base repo (a deleted fork, which reports no head repo, is refused too); unforced runs are unchanged, so ordinary reviews of fork PRs still work. In the caller, a new secret-free `chomp-guard` job vets the mention before the review job can start: the comment must be on an open PR, from a human (bot senders are excluded, so no bot comment that quotes the trigger can self-fire a review), from an owner, member, or collaborator, and must start with the `@chomp` command (anchored, with a word boundary, so `@chomping` or a mid-sentence mention no longer fires); the guard then resolves the PR through the API and approves only a same-repo head. The review job runs the comment path only on the guard's approval.

The caller also returns to a single `chomp-review` job for both triggers, restoring the one-place pin invariant the two-job shape broke: one `uses:`, one secrets block, `force_review` and `pr_number` derived from the event, and the multi-part condition in folded multi-line form. And the pin itself is now the release's full commit SHA with a trailing `# vX.Y.Z` comment, not the mutable tag, since the called workflow receives the repo's secrets. Repeated mentions were already serialized by the reusable workflow's per-PR concurrency group, which keys on `pr_number` for comment runs; the collapsed caller relies on that rather than adding a second, divergent group.

Consumer action: bump the `uses:` pin to the v2.8.1 commit SHA (trailing comment `# v2.8.1`) AND adopt the v2.8.1 caller shape (the `chomp-guard` job and the single collapsed `chomp-review` job) from the README example.

## v2.8.0 (2026-12-17)

Feature: an `@chomp` mention in a PR comment requests a fresh full review on the PR's current head (CHOMP-106). Until now Chomp's mode selection was one-way: once a consolidated review existed, every later run verified the original findings, and a PR that changed radically after its first review (the motivating case was Enclave PR #490, whose design was replaced wholesale mid-flight) could never be re-reviewed from scratch. The caller workflow gains an `issue_comment` path: a second job, gated on the comment being on an open PR, containing `@chomp`, and coming from an author whose association is OWNER, MEMBER, or COLLABORATOR (anyone else's mention is ignored, so third parties cannot spend model budget), calls the reusable workflow with two new inputs, `force_review` and `pr_number`. Because an `issue_comment` event carries no `pull_request` payload, the reusable workflow resolves the PR context (number, head/base refs and SHAs, title, body) from the event when present or from the API when `pr_number` is given, and refuses to run on a closed or merged PR. With `force_review` set, the marker step's mode decision treats the run as a fresh review: the size gate applies as on a first review (its verdict supersedes the old consolidated comment rather than posting a second one), and the producers run against the current head.

The load-bearing rule is carry-over: a fresh review never silently drops the previous review's open findings, and none are left for manual resolution. The Master step first runs the existing verification pass against the new head — findings now addressed get their verdicts posted and their threads resolved by Chomp — then a new `.forge/carryover.py` snapshots the findings still open, and the fresh review's consolidated comment replaces the old one in place (`master.py --supersede`, which updates the existing marker comment instead of raising the duplicate-post guard) with a "Carried over from the previous review" section listing them. Carried-over findings stay open in their original threads and keep gating the merge until they are addressed; the new review becomes the verification baseline, so subsequent pushes verify against it (and against any carried-over threads still open) exactly as before. A `@chomp` mention on a PR with no prior review is simply a normal full review.

Consumer action: bump the `uses:` pin to v2.8.0 AND adopt the new caller shape (the `issue_comment` trigger, the `if: github.event_name == 'pull_request'` guard on the existing job, and the `chomp-fresh-review` job) from the README example — the pin bump alone does not enable @chomp.

## v2.7.9 (2026-12-15)

Change: the review model and the reasoning effort are runtime-configurable (CHOMP-105). Three model swaps in a week (Spark → Ember → DeepSeek → Ember) each cost a full release chain — a code change across two transports plus PR-Agent, a chomp-reviewer release, and five consumer pin-bump PRs — for what is an operational setting. The reusable workflow now resolves the effective model as: the caller's `model` input, else the `CHOMP_MODEL` GitHub Actions variable, else the code default; and the reasoning effort the same way, via a new `reasoning_effort` input, else the `CHOMP_REASONING_EFFORT` variable, else the code default (`max`). In a reusable workflow the `vars` context resolves against the caller repo, and an organization-level variable reaches every consumer, so one org-settings edit retargets all five repos at once. The resolved effort is plumbed as the `CHOMP_REASONING_EFFORT` environment variable into both transports (`.forge/openrouter_client.py` reads it at call time; `agent/src/transport.rs` resolves it when rendering) and into PR-Agent's env generation (`agent/src/pr_agent.rs`), with the existing constants as fallback, so with nothing set the behavior is identical to v2.7.8. The range-review workflow resolves the same way. This release also makes the CHOMP-103 fp8/bf16 provider pin model-conditional: payloads for a DeepSeek slug carry `provider.quantizations: ["fp8", "bf16"]` again, and every other model routes unfiltered (the unconditional pin CHOMP-104 removed would zero out Ember's "unknown"-quantization endpoints). A variable flip back to DeepSeek therefore restores the fp4 protection automatically; PR-Agent's calls remain unpinned on such a flip, as PR-Agent 0.49 has no quantizations passthrough. The output cap stays in code: it is derived from the model, so a variable swap to a model with a different output maximum still needs a code check. README documents the variables, the precedence, and the coupling. The immediate payoff: when OpenRouter lights up paid endpoints for `meta/muse-ember-1.1`, the flip from the free slug is a `CHOMP_MODEL` edit, not a release.

Consumer action: bump the `uses:` pin to v2.7.9. Callers still carrying a `chomp_ref` input may drop it on this bump, as the v2.7.6 own-ref fallback makes the `uses:` ref the single source of the version.

## v2.7.8 (2026-12-15)

Change: the default model swaps back from DeepSeek V4.1 Flash 1214 to Muse Ember 1.1 — `meta/muse-ember-1.1:free` — in both transports, the workflow and template defaults, PR-Agent's model resolution, and the docs (CHOMP-104). Sean's call, on cost: DeepSeek burns far too many tokens per review (a handful of reviews cost $1.36 in the OpenRouter logs, and one PR-Agent review used 136,000 output tokens), while Ember was much more token-efficient across the v2.3.0–v2.6.1 era. The paid slug (`meta/muse-ember-1.1`) still has zero endpoints on OpenRouter, so the free slug is the only callable 1.1 route (Google and Meta endpoints, $0 during the free week); the free promo ends Dec 15, 2026 at 11:59 PM PT, and if the free endpoints go dark or paid endpoints light up afterward, a follow-up slug flip will be needed. The output cap follows the model, per the standing rule: 384,000 (DeepSeek's maximum) becomes 524,288, Ember 1.1's output maximum on its Google endpoint (the Meta endpoint lists a higher cap, so 524,288 is the value both accept). Reasoning effort stays at `max`; Ember lists `reasoning`/`reasoning_effort` among its supported parameters. The CHOMP-103 provider pin is removed in the same change, from both transports and their tests: Ember's endpoints report quantization `unknown`, so the fp8/bf16 filter would leave zero eligible endpoints and fail every request. The pin was a DeepSeek-routing fix; Ember is served first-party at native precision and needs no filter. PR-Agent needs no change — it resolves the same default model, and the quantizations passthrough it never had is now moot.

Consumer action: bump the `uses:` pin to v2.7.8. Callers still carrying a `chomp_ref` input may drop it on this bump, as the v2.7.6 own-ref fallback makes the `uses:` ref the single source of the version.

## v2.7.7 (2026-12-15)

Change: every OpenRouter request Chomp sends for its DeepSeek model now pins provider routing to fp8/bf16 quantizations — `"provider": {"quantizations": ["fp8", "bf16"]}` (CHOMP-103). DeepSeek V4.1 Flash 1214's dense trunk is released in native FP8, so fp8 is the native-precision tier and bf16 (an upcast of the same weights, no quality gain) is the fallback pool if no fp8 endpoint is available. Until now Chomp set no quantization filter, so OpenRouter's price-weighted routing could land a review on an fp4/mxfp4 endpoint — which down-quantizes the FP8 trunk and trades review quality for a few cents — or on an unknown-precision endpoint, and live reviews were in fact landing on fp4. Both Chomp-owned transports carry the pin as a named constant beside the existing reasoning/max-tokens constants: the Python client (`.forge/openrouter_client.py`, both the plain and the tool-call payload builders) and the Rust transport (`agent/src/transport.rs`, `render_request_body`), each with regression tests asserting the rendered payload. One producer is NOT covered: PR-Agent 0.49.0 offers no supported way to pass provider quantizations — its `[openrouter]` config section supports only `provider_only`, `provider_order`, `allow_fallbacks`, `reasoning_effort`, `reasoning_max_tokens` and `max_tokens`, its litellm handler only writes `extra_body.provider.only` / `.order`, and the generic `LITELLM.EXTRA_BODY` escape hatch is allowlisted to `processing_mode`, `service_tier` and `chat_template_kwargs`, so a `provider` key is rejected. The gap is recorded on CHOMP-103 and in the adapter's module docs, deliberately not worked around; PR-Agent's calls stay unpinned until upstream adds a quantizations key.

Consumer action: bump the `uses:` pin to v2.7.7. Callers still carrying a `chomp_ref` input may drop it on this bump, as the v2.7.6 own-ref fallback makes the `uses:` ref the single source of the version.

## v2.7.6 (2026-12-15)

Fix: a caller that pinned the reusable workflow by tag in `uses:` but omitted the `chomp_ref` input silently ran its scripts from unpinned `main` (CHOMP-102). The scripts ref resolved `chomp_ref` → `forge_ref`, and `forge_ref` defaulted to `main`, so the duplicated pin consumers carry was load-bearing: drop the input and the scripts checkout desynced from the invoked workflow. The duplication was itself the hazard — Chomp's Medium on Stratum PR #203: Renovate's github-actions manager can bump the `uses:` ref and strand the `chomp_ref` copy, or the reverse. The resolve chain is now `chomp_ref` → `forge_ref` → the workflow's own invoked commit, taken from `job.workflow_sha`: for a job defined in a reusable workflow that property is the commit SHA of the workflow file that defines the job, and GitHub's contexts reference documents exactly this pattern for a reusable workflow checking out its own source. The `github` context cannot serve here — in a called workflow it belongs to the caller, and `github.workflow_ref` names the caller's workflow file. `forge_ref`'s default changes from `main` to empty so the chain can reach the own commit; an explicitly provided `chomp_ref` or `forge_ref` resolves exactly as before. The resolve step also logs the resolved ref, so the scripts version a run used is visible in the job log. Regression coverage asserts the input defaults and descriptions, the resolver wiring, and the chain's precedence by evaluating the shipped expansion under bash. The digest and range-review workflows are unchanged: their `chomp_ref` defaults pin a release tag rather than falling back to `main`, so they never carried this defect.

Consumer action: bump the `uses:` pin to v2.7.6. Callers may then remove the `chomp_ref` input, leaving the `uses:` ref as the single source of the version; callers that keep the input should keep both spots on the same tag, as before.

## v2.7.5 (2026-12-15)

Change: the verify-on-repush model gets exactly one tool, `fetch_diff` (CHOMP-101). Verification stays a static-evidence, single-prompt pass; the tool is a pressure valve for the residue CHOMP-100 left: the prompt now carries the PR's changed-file list, so the verifier could see THAT a file changed but not WHAT changed in it when the file fell outside the evidence set. `fetch_diff` takes one file name and returns that file's hunks from the full PR diff the run already fetched — no new network reads, always the head being judged. The closed set is enforced in the tool, not by prompt: only files on the changed-file list can be served, and any other name is refused. Failures are soft errors in Chomp's convention (a bad name returns a retryable error result; the run always completes with a verdict): on an exact-match miss, a BM25 ranking over the changed-file paths (tokenized on /, ., _) returns the best candidate's diff labeled with the path actually matched, provided the match shares a distinctive token with the request; otherwise the error lists the closest candidates. Calls are capped at 3 per finding, a final tool-less request forces a text verdict when the round budget runs out, and fetch usage is logged per verdict so a rising fetch rate reads as evidence-assembly feedback in the job log. The conformance re-check, which shares the evidence assembly and verdict call, gets the same tool and the same changed-file manifest. The OpenRouter client gains a tool-call round trip (`call_openrouter_with_tools`); handler exceptions and unparseable tool arguments become error results there, so a bad tool call can never kill a run. Verdict format is unchanged.

Consumer action: bump both pins to v2.7.5 together.

## v2.7.4 (2026-12-15)

Fix: verify-on-repush no longer produces false NOT_ADDRESSED verdicts for fixes that land outside a finding's bracket-cited file (CHOMP-100). The verifier's evidence — the scoped diff and the final-state grounding — was assembled solely from files cited in the `path[N-M]` bracket form. Companion files cited bare in Fix Focus Areas (the test class a test-gap fix lands in, Enclave PR #403), conventional companions never cited at all (Enclave PR #413, where the cited production file's src/test counterpart carried the fix), and files a finding names in prose but never cites (ChatNotificationDeepLink in Enclave PR #414, whose fix the verifier reported as "not changed") contributed no evidence, so the verdict froze on the anchored file's original change across every re-push. Evidence assembly now orders cited files (bracketed or bare), then conventional companions the current diff actually changes (src/main ↔ src/test with the Test suffix), then prose-named files the diff changes; evidence is extracted from the full finding body rather than the 4000-char prompt truncation, which could amputate the Fix Focus Areas section of a long finding; and the verification prompt now carries the PR's changed-file list plus guidance that an unshown changed file must not be described as unchanged, and that a value interpolated from a named constant is derived, not a hardcoded literal. The diff itself was never stale — it is fetched whole at the live head on every run — the scoping was the frozen part.

Consumer action: bump both pins to v2.7.4 together.

## v2.7.3 (2026-12-14)

Fix: the synthesis and lens output parsers now tolerate a markdown code fence or a prose preamble around the model's JSON envelope (CHOMP-99). Both parsers fed the model's final text straight to `serde_json`; under v2.7.2, 7 of 12 consumer pin-PR runs failed with "synthesis output is not the synthesis envelope: expected value at line 1 column 1" after all four producers had completed with zero findings, and the shippopotamus-labs-site pin failed 4 of 4 runs and could not merge. A serde probe shows empty content produces a different error ("EOF while parsing a value at line 1 column 0"), while a fence or preamble produces exactly the observed one: DeepSeek V4.1 Flash 1214 at max reasoning wraps its JSON despite the prompt's "Return ONLY the JSON object" instruction, and the CHOMP-98 budget-exhaustion hypothesis is dead (the failures persisted at the raised 384K output cap). The new text-to-JSON step unwraps a code fence when one is present and extracts the first balanced JSON object; envelope validation after extraction is unchanged (unknown keys and every reconciliation rule still reject exactly as before). A parse failure now also records a bounded, redacted excerpt of the raw model output (first 500 chars, through the same secret redaction as tool results) plus the final response's finish reason in the decision log, so any remaining failure of this kind is diagnosable from the artifact. Token usage is not recorded: the `agent_core` model-response port does not expose it.

Consumer action: bump both pins to v2.7.3 together.

## v2.7.2 (2026-12-14)

Change: Chomp's token budgets now match the default model's actual limits (CHOMP-98). The session context window rises from 200,000 to 1,000,000 tokens — DeepSeek V4.1 Flash 1214's context window — in both the lens sessions (`agent/src/sessions.rs`) and the synthesis session (`agent/src/synthesis.rs`); the 200,000 figure was a leftover from the previous model era (PR-Agent already ran with a 1,000,000 custom-model token setting). The per-call output cap rises from 16,000 to 384,000 tokens — the model's documented output maximum — in the Rust transport and the Python client default. The cap was probe-verified against OpenRouter before shipping: a production-shaped request (max reasoning effort, CHOMP-97) with `max_tokens: 384000` is accepted (HTTP 200); `max_tokens: 1000000` also returned HTTP 200 from the serving provider, but it exceeds the model's documented output maximum, so it is not a real output budget and was not shipped. Motivation: during the v2.7.1 rollout, 2 of 7 runs failed at synthesis with "synthesis output is not the synthesis envelope" after all four producers had completed — at max reasoning effort, a synthesis call could spend its entire 16,000-token budget on reasoning and return empty content.

Consumer action: bump both pins to v2.7.2 together.

## v2.7.1 (2026-12-14)

Change: every Chomp model call now requests maximum reasoning effort (CHOMP-97). Both transports send OpenRouter's unified `reasoning: {"effort": "max"}` parameter — the Rust agent as a named constant beside its other sampling constants, the Python client (Thermos, master, verify) as the matching payload field. Until now neither transport sent any reasoning parameter, so the DeepSeek V4.1 Flash 1214 default ran at the provider default effort (`high` per OpenRouter's model metadata, which lists `max` among the model's supported efforts). A pre-release smoke test confirmed the parameter is honored rather than ignored: on a fixed prompt, reported reasoning tokens rose monotonically with the requested effort (max 309, default 271, low 215). The PR-Agent producer is set to max through PR-Agent 0.49's own reasoning config, passed by the 2.0 adapter and the 1.x workflow step as dynaconf env (`CONFIG__REASONING_EFFORT` / `OPENROUTER__REASONING_EFFORT`, the `[openrouter]` key winning for OpenRouter models), together with `CONFIG__ADDITIONAL_REASONING_EFFORT_MODELS` naming the resolved model — upstream forwards `reasoning_effort` only for models its litellm metadata knows or that list names, and the bundled metadata does not map the 1214 checkpoint. Maximum reasoning spends more of each call's output budget on thinking; the 16,000-token cap is unchanged.

Consumer action: bump both pins to v2.7.1 together.

## v2.7.0 (2026-12-14)

Change: the default review model is now DeepSeek V4.1 Flash 1214 (`deepseek/deepseek-v4.1-flash-1214` on OpenRouter), replacing Muse Ember 1.1 (`meta/muse-ember-1.1:free`) (CHOMP-96). The 1214 checkpoint, released 2026-12-14, is a large agent-work step over its 1017 predecessor: Terminal Bench 4.1: 61.1 (from 39.2) and OSWorld V2.1: 83.3, with parallel tool calls. The Ember free week ends 2026-12-15 and OpenRouter still serves no paid Ember 1.1 endpoint, so the follow-up release the v2.3.0 entry expected (naming the paid Ember slug when it lands) is superseded by this switch. List pricing is $0.15 input / $0.003 cached input / $0.60 output per 1M tokens with a 1M context window; at Chomp's input-heavy, cache-friendly profile the cost lands comparable to paid Ember. A minimal completion call to the new slug was smoke-tested on OpenRouter before the swap. `FORGE_MODEL` and the workflow `model` input override the default exactly as before.

Consumer action: bump both pins to v2.7.0 together.

## v2.6.1 (2026-12-13)

Fix: a transient OpenRouter failure no longer aborts a verify pass mid-run (CHOMP-95). The shared client caught every API failure and exited the process, which bypassed verify's per-discussion error handling: on enclave#332, two successive pushes each verdicted only a prefix of the 11 open threads (3, then 4) and every later thread got no verdict at all, while the run's errors were hidden by the workflow step's continue-on-error. The client now raises RuntimeError on failure — verify skips the one failed thread and continues with the rest — and retries HTTP 429 responses with exponential backoff (2s doubling, 60s cap, honoring Retry-After, 5 attempts) before raising. The producer callers (Thermos, master) still fail the step on a raise exactly as they did on exit, so their fail-soft workflow behavior is unchanged.

Consumer action: bump both pins to v2.6.1 together.

## v2.6.0 (2026-12-13)

Feature: per-repo review exclusions via a `.chompignore` file at the consumer repo's root (CHOMP-94). The case that forced it: Enclave PR #336, a Room migration whose regenerated schema JSON (`8.json`, 2,908 lines) put the PR at 3,005 changed lines against the 2,000-line size limit, so the size gate refused it and no review ran at all; the actual change was 97 lines. A consumer repo can now list gitignore-style patterns (one per line; `*`, `?`, `**` segments, root-anchored and basename patterns, trailing-`/` directory patterns, `!` negation with last match wins) for generated files whose diff is pure noise. The review workflow reads the patterns from the pull request's BASE sha, never the head, so a PR cannot weaken its own review configuration, and filters `mr.diff` immediately after fetching it: an excluded file's section keeps its header block, drops its hunks, and gains a marker line naming the pattern and the omitted line count. That filtered diff is the single choke point, so the size gate, both Thermos lenses, PR-Agent, the 2.0 engine, master, and verify all see the same exclusions. The 2.0 engine parses the marker (`ChangedFile.excluded_by`) and notes the exclusion in lens openings instead of embedding the file's contents; the file stays in the checkout, so a lens can still fetch it with `read_file` when it matters. Range review applies the same filter, reading `.chompignore` from the range's base commit and recording exclusions in its metadata. With `**/schemas/**` in Enclave's `.chompignore`, PR #336 measures 97 changed lines instead of 3,005 and reviews normally.

Consumer action: bump both pins to v2.6.0 together. To use exclusions, add a `.chompignore` to your repo root; it takes effect for PRs opened after it lands on your main branch.

## v2.5.3 (2026-12-13)

Fix: the repository map in lens and synthesis openings is now directory structure only (CHOMP-92). The map previously rode in every opening as one `path (size)` line per file in the repo; on an Enclave-sized tree that rendered to over 500,000 characters, so openings started at the session engine's prompt ceiling and the first model turn pushed every lens into the pipeline compaction failure (`producer_outage` on all three lenses, verified on Enclave PR #322 under v2.5.2). Openings now carry the module-level directory structure (directories to depth 3, each with its recursive file count, 7,243 characters on the same Enclave tree), the full file listing only for directories containing changed files, and an explicit note that the session's `list_dir` tool explores anything deeper on demand. The full per-file render remains where it is used as a file for the PR-Agent subprocess, not as prompt text.

Change: PR-Agent is now a producer of record (CHOMP-93). Its structured review results (`review.key_issues_to_review`) are converted at fan-out into candidate findings tagged with PR-Agent provenance, recorded with a real findings count in the decision log, and adjudicated by synthesis in the same pool as the Thermos lens findings, deduped against them (an overlap on the same file and lines merges into one finding carrying both provenances). Before, PR-Agent's output reached synthesis only as evidence and reconciliation barred any finding sourced only from it, so an issue it spotted alone could never be reported. PR-Agent assigns no severity; synthesis assigns severity during adjudication, as it does for merged lens findings.

Consumer action: bump both pins to v2.5.3 together.

## v2.5.2 (2026-12-12)

Fix: reviews no longer fail on changes with large diffs (CHOMP-90). v2.5.1 (CHOMP-89) bounded the changed-file contents embedded in the lens opening context, but the change's diff itself still rode in the opening context unbounded, so a change with a large enough diff pushed the assembled prompt past the session engine's prompt ceiling and every lens failed before its first model call; range reviews kept dying with the oversized-context failure after v2.5.1. The diff now rides under its own budget (32,000 characters per file section, 320,000 across the change): sections over the cap are truncated, and sections past the spent budget are replaced with an omission note recording that the changed-file contents and the session's `read_file` tool carry the file.

Consumer action: bump both pins to v2.5.2 together.

## v2.5.1 (2026-12-11)

Fix: reviews no longer fail outright on many-file changes (CHOMP-89). The lens opening context embedded the full contents of every changed file with no size bound, so a change touching enough or large enough files pushed the assembled prompt past the session engine's prompt ceiling and every lens failed before its first model call; the run died with `all review producers failed` and produced no review. Five Enclave landings lost their range reviews this way on 2026-12-10/11. File contents in the opening context now ride under a size budget (32,000 characters per file, 320,000 across the change) with truncation and omission notes recorded in the context; the diff and the session's `read_file` tool carry the rest.

Fix: a failed producer's recorded reason now prints to stderr as the run collects it, and the all-producers-failed error carries each stage's failure mode and reason. The job log shows the underlying error (provider status and body, timeout, compaction failure) directly; before, it showed only the mode label and the reason sat in the decision-log artifact.

Consumer action: bump both pins to v2.5.1 together.

## v2.5.0 (2026-12-10)

Feature: range-review mode (CHOMP-85). New reusable workflow `.github/workflows/chomp-range-review.yml` callable from a consumer's push-to-main CI runs the normal Chomp review (agent producers + synthesis) over a pushed range, filtered to direct landings: non-merge commits on the first-parent chain, with merge commits and the PR branches they brought in excluded (`.forge/range_review.py`). Output is the findings artifact only (`chomp-range-review` run artifact: `chomp-findings.json`, `chomp-decisions.json`, plus a `chomp-range.json` metadata sidecar with per-commit digest surface context); nothing is posted to GitHub. A merge-only range succeeds with zero findings. The CHOMP-61 size rule (default 2000 changed lines) applies to the filtered range; an over-cap range emits exactly one synthetic Critical finding ("range too large to review") instead of skipping silently.

Feature: finding-to-ticket filer (CHOMP-86). When a caller passes the `linear_team` input and `LINEAR_API_KEY` secret, a second job in the same workflow files one Linear ticket per finding (`.forge/linear_filer.py`, stdlib only) in that team at severity-mapped priority (Critical to Urgent, High to High, Medium to Medium, Low to Low), deduped by a fingerprint marker (landing SHA + file + check/rule) searched in any state before creating, with the finding verbatim, landing commit, range, and per-commit digest surface context in the body, and the landed ticket linked as related when the landing commit names one. The summary is uploaded as the `chomp-range-filer-summary` artifact.

Consumer action: none required yet. The Enclave caller switch to range review lands separately (ENC-532); the digest mode (v2.4.0) stays live until then.

## v2.4.0 (2026-12-09)

Feature: digest mode (CHOMP-82). New reusable workflow `.github/workflows/chomp-digest.yml` triggered by callers on push/schedule digests a range of landed commits deterministically via `.forge/digest.py`: landed commits, exported symbols changed, state surfaces touched, persistence/rules surfaces, goldens re-recorded, and a deterministic 7% audit sample (hash-ranked by head sha). Posts to or updates the `chomp:digest` comment on a tracking issue through the consolidated-review marker machinery (`find_marker_comment` / update / post), and uploads `digest.md` as an artifact. No change to pull_request review/verification behavior.

Consumer action: bump both pins to v2.4.0 together, then add a digest caller (example in the workflow header) if you want the post-merge position.

## v2.3.1 (2026-12-08)

Feature: the reusable workflow now uploads the Chomp decision log (`chomp-decisions.json`) as a run artifact on every run, not only in shadow mode (CHOMP-81). The log carries the per-producer stage records — completed, stood down, or failed, with finding counts and timings — plus the synthesis entries, which are the troubleshooting evidence when a review's summary is in question (Enclave PR #79 posted a zero-finding summary whose wording suggested no producer had supplied findings, and no kept record could settle which producers actually ran). Verify-mode and 1.x runs never produce the file; the upload ignores its absence.

Consumer action: bump both pins to v2.3.1 together to pick up the artifact.

## v2.3.0 (2026-12-08)

Change: the default review model is now Muse Ember 1.1 (`meta/muse-ember-1.1:free` on OpenRouter), replacing Muse Spark 1.3 Contributor (CHOMP-80). Ember 1.1 scores higher on the Artificial Analysis Intelligence Index (41 vs 37) and the Coding Agent Index (46), and its list pricing ($0.07 input / $0.002 cached / $0.35 output per 1M tokens, flat at all prompt lengths) lands similar-to-cheaper than Contributor Spark ($0.10 / $0.002 / $0.20) on Chomp's input-heavy sessions. Leaving the Contributor tier also ends Meta training on review prompts and diffs. `FORGE_MODEL` and the workflow `model` input override the default exactly as before.

The default names the launch `:free` variant because OpenRouter serves no paid Ember 1.1 endpoint yet; the free promotion runs until 2026-12-15. Expect a follow-up release naming the paid slug when it lands.

Consumer action: bump both pins to v2.3.0 together.

## v2.2.0 (2026-11-06)

Feature: the reusable workflow refuses oversized PRs deterministically (CHOMP-61). A new `max_diff_lines` workflow input (default 2000) caps the diff Chomp will review, in changed lines (additions + deletions) measured on the fetched diff. A PR over the limit gets the consolidated review posted with a single size verdict — its changed-line and file counts against the limit, and an instruction to break it up — and the chomp-review job fails with that verdict as the reason. No producers run and nothing reaches synthesis, where an oversized diff previously died with a context-compaction failure and posted nothing (stratum PR #96, 13,419 changed lines, 2026-11-06). PRs at or under the limit review exactly as before, and verify-mode re-pushes skip the gate.

Consumer action: none required. Callers who want a different cap pass `max_diff_lines` when they next bump pins.

## v2.1.2 (2026-11-01)

Fix: queued runs acted on their trigger SHA instead of the live head (CHOMP-58). The reusable workflow serializes runs per PR, so a verify run executes minutes after its trigger; it fetched final-state files at the stale trigger SHA and posted NOT_ADDRESSED verdicts for findings already fixed on the current head, and the first review could post already stale. Verify and master now fetch the live head before posting anything: a superseded run posts nothing, logs the superseding SHA, and exits as a no-op — the queued run for the live head does the real work. An unreadable live head never supersedes. The same guard covers the GitLab path.

The consolidated rollup now carries currency (CHOMP-59): after a verify pass, the rollup gains a `Last verified at` line naming the head the open findings were re-checked against. The marker line keeps the originally reviewed SHA; duplicate suppression and marker recognition are unchanged.

Consumer action: bump both pins to v2.1.2 together.

## v2.1.1 (2026-10-30)

Fix: the reusable workflow's two inline marker-check steps passed an
undefined `number` variable to the legacy-marker lookup. Python's `or`
short-circuit hid it whenever a chomp-marker review already existed;
on every fresh PR the lookup evaluated and the step crashed with
NameError, failing the review job before any producer ran. Both steps
now pass the PR number from the environment to both lookups, with a
regression test pinning the snippet shape.

## v2.1.0 (2026-10-30)

- Rename: Forge Reviewer is now **Chomp Reviewer**. The GitHub App, this repo (`shippopotamuslabs/chomp-reviewer`), and the Linear team (CHOMP) were renamed first; this release renames everything the code controls.
  - Posted text: verification verdicts and conformance re-checks post as Chomp; the OpenRouter `X-Title` and the HTTP `User-Agent` follow.
  - Identity markers: new reviews carry `chomp:consolidated-review` and `chomp:anchor`. Recognition accepts BOTH the chomp and legacy forge markers everywhere it matters - duplicate suppression in master, verify's thread collection on GitHub and GitLab, the reusable workflow's marker steps, and the GitLab template's review-once check - so reviews posted before the rename keep verifying and never double-post.
  - Reusable workflow: now `.github/workflows/chomp-review.yml` (display name "Chomp Review", job `chomp-review`). New `chomp_ref` / `chomp_app_id` / `chomp_agent` inputs and the `CHOMP_APP_PRIVATE_KEY` secret are preferred; the `forge_*` inputs and `FORGE_APP_PRIVATE_KEY` remain accepted as legacy aliases, with chomp_* winning when both are set. The app-token step scopes the renamed `chomp-reviewer` repo for the scripts checkout.
  - GitLab template renamed to `templates/chomp.gitlab-ci.yml`; its jobs are `chomp:diff`, `chomp:review`, `chomp:thermos-correctness`, `chomp:thermos-structure`, `chomp:master`.
  - Deliberately unchanged (internal plumbing with no adopter-visible effect): the `.forge/` scripts directory, `forge-recorded.json`, the `FORGE_MODEL` / `FORGE_REF` / `FORGE_ENABLED` environment variables, and the `[forge]` section name in consumer `.pr_agent.toml` files.
  - Consumer action: none at existing pins - released tags are immutable and keep working as-is. On the next pin bump, point callers at `chomp-review.yml` and switch to the chomp_* names; CHOMP-31 tracks the rollout.

## v2.0.0 (2026-10-29)

- Feat: Forge 2.0 — repo-aware agentic code review, opt-in behind the `forge_agent` workflow input (default `off`; the 1.x path is unchanged and remains the default). A Rust orchestration host (`agent/`, `chomp review`, built on the agent_core crate) replaces the single-pass producers with a full fan-out per review: parallel lens sessions for architecture, correctness, and testing plus a contract lens that reads the consumer repo's agent file at the PR's base revision (FRG-24; the base revision governs, so a PR cannot weaken the contract it is checked against), with PR-Agent kept in the lineup as an unmodified producer (FRG-23 adapter, PR-Agent 0.49.0). Producer findings pass through deterministic pre-dedup clustering (FRG-25), then a synthesizer session verifies and adjudicates every finding with read-only follow-up tools, a recorded decision log, and a budget-exhaustion fallback (FRG-26) — including a bounded number of PR-Agent re-runs under a host-held cap of 2 (FRG-27). Workflow integration fetches the base branch, builds `chomp` with cache, and keeps credentials separated (app token to the repo, `OPENROUTER_API_KEY` to the model API): `forge_agent: "on"` posts the 2.0 review, `"shadow"` runs 2.0 alongside the 1.x review, posts nothing, and uploads the 2.0 findings plus decision log as run artifacts (FRG-28). A proof suite with fixtures and a 1.x-vs-2.0 harness reports scores per defect class (FRG-29). Adopter docs (2.0 overview, configuration reference with as-shipped defaults, app-setup delta, contract-writing guidance) are in the README (FRG-32).
- Status caveats, stated plainly — this is why the flag defaults off: the proof suite's live evaluation has not run (blocked on a scratch repo, `OPENROUTER_API_KEY`, and model/spend confirmation), so no gates are claimed; shadow measurements and default tuning are pending (FRG-30, blocked on those gates); consumer rollout stays human-run (FRG-31, out of scope); per-lens model overrides are not implemented; and the 1.x verify loop is unchanged on both paths.

## v1.1.8 (2026-10-29)

- Chore: bump the pinned PR-Agent from 0.46.0 to 0.49.0 (FRG-23). The reusable workflow's `pr_agent_version` input now defaults to `0.49.0` and installs `pr-agent[github]==…`; the GitLab template installs `pr-agent[gitlab]==0.49.0` (0.48 split provider dependencies into pip extras, so a bare install no longer carries the provider SDKs). Plain-diff mode — the silent-producer path both integrations use — is unchanged upstream, so 1.x review behavior is preserved; consumers can still pin their own version via the workflow input. Note one upstream removal rides along: 0.48 no longer reads a `[tool.pr-agent]` table from a consumer's `pyproject.toml` (move those settings to `.pr_agent.toml`).
- Feat (Forge 2.0, not yet wired into review runs): PR-Agent subprocess adapter for chomp in `agent/src/pr_agent.rs` (FRG-23, proposal §8.6 Move 1). It invokes the unmodified PR-Agent CLI once per review against the real PR URL through the GitHub provider — replacing the `--diff-file` plain-diff invocation under which `repo_context_files` was a silent no-op — with Forge's configured context files, the host-rendered repo map injected via `[artifacts]`, publishing disabled, and the structured review captured via `--json-output` as synthesis evidence. Every failure (missing credentials, spawn failure, nonzero exit, timeout kill, invalid output) is a producer-failure value, never a crashed run. Fan-out wiring is FRG-24; workflow and credential provisioning is FRG-28.

## v1.1.7 (2026-10-29)

- Fix: GitHub diff fetch survives PRs past GitHub's diff size limits (FRG-53). `github_backend.fetch_pull_diff` made one request with the diff media type and exited on any error; that endpoint answers HTTP 406 once a diff is too large, so the forge-review job died at Fetch PR diff and reviewed nothing (observed on Stratum PR #46, 770 files, where the failed check then blocked the merge). On 406 the fetcher now pages the pulls files API (`fetch_pull_files`) and assembles the same unified-diff document from per-file patches (`assemble_pull_diff`, mirroring `fetch_diff.py`'s GitLab assembly): synthesized `diff --git` / `---` / `+++` headers with patches byte-for-byte, `rename from` / `rename to` for renames, and git's `new file mode` / `deleted file mode` lines for added/removed files — diff parsers (unidiff, which pr-agent reads `mr.diff` with) only accept a `/dev/null` side when that line marks it, and the files API reports no modes, so the standard 100644 is synthesized. A changed file whose patch the API omitted (binary, or too large to serve) keeps its section with an explicit `[forge: no patch served...]` marker instead of being silently dropped. Verified live against Stratum PR #46: all 770 file diffs assembled (346 renames, 18 additions, 3 deletions), parsing clean under unidiff, master's line map, and verify's section splitter. Adds `tests/test_github_backend.py` coverage for the assembly shapes, the multi-page 406 fallback, non-406 errors staying fatal, and parser parity.

## v1.1.6 (2026-10-27)

- Fix: verification focus-file extraction now matches cited paths with fewer than two directory components (FRG-48). The pattern behind `extract_focus_files` required `dir/dir/file`, so a finding citing `scripts/play-upload-internal.py` or `app/build.gradle.kts` extracted no focus files at all; its evidence silently degraded to the 8000-char head-truncated whole-PR diff — the cited file's hunks past the cut — and the final-state ground-truth fetch never ran, yielding a false NOT_ADDRESSED verdict for a fix that was present (observed on Stratum PR #33, where the sibling `.github/workflows/ci.yml` finding on the very same commit verified ADDRESSED). The pattern now accepts any number of leading directory segments, including none. Adds regression tests to `tests/test_verify_diff_scoping.py` covering single-directory, one-slash, and root-level citations plus a shallow-file scoping case.

## v1.1.5 (2026-10-25)

- Fix: serialize Forge reviews per PR so concurrent runs cannot post duplicate consolidated reviews (FRG-11). The reusable workflow carries a per-PR job concurrency group (`forge-review-<repo>-<PR>`, `cancel-in-progress: false`, `queue: max`) so queued pushes each still get their verify pass in FIFO order, and a marker re-check immediately before Master routes a queued run to verify; `master.py` re-checks the marker immediately before posting on GitHub and GitLab alike (GitLab parity: the template already checked at master time, the new guard closes the remaining dedup window; template unchanged) and records the suppression as `duplicate_suppressed` in `forge-recorded.json` instead of posting. Adds `tests/test_master_duplicate_guard.py` and extends `tests/test_forge_review_workflow.py` and `tests/test_github_backend.py`.

## v1.1.4 (2026-10-25)

- Fix: render finding descriptions and evidence as wrapped markdown instead of `<pre>` blocks (FRG-8). `build_rollup` drops the `<pre>` wrappers and prefixes every line of multi-line description/evidence with the blockquote marker so all paragraphs stay inside the details structure; `build_inline` emits the description as a normal markdown paragraph. The Agent Prompt triple-backtick fence is kept deliberately as a copy-paste artifact. Adds `tests/test_master_wrapped_markdown.py`.

## v1.1.3 (2026-10-24)

- Feat: ticket conformance verdict in the master rollup, covered by the verify loop (FRG-7). Master now renders a `## Ticket conformance` section (resolved tickets with links, per-criterion addressed/not evident/contradicted with evidence, neutral unrelated-changes list, one overall conforms/partially conforms/does not conform/no linked ticket line; advisory only, never a merge gate, no invented criteria for sparse tickets), Thermos correctness treats ticket-specified behavior as checkable fact and structure judges refactors against the ticket, and `verify.py` re-evaluates open criteria on re-push with the same final-state evidence as findings, posting one summary re-check comment. Adds `tests/test_conformance_rollup.py` and `tests/test_verify_conformance.py`.

## v1.1.2 (2026-10-24)

- Feat: deterministic ticket resolution for all producers (FRG-6). New `.forge/ticket.py` extracts ticket refs with a strict branch → title → body → commits cascade (first match per provider wins, distinct tickets kept, no match is normal), fetches Linear issues via GraphQL with the consumer `LINEAR_API_KEY` and GitHub issues via the Forge app token, clips descriptions, and writes `ticket.md`/`ticket.json` beside `mr.diff`; all producers receive the artifact as delimited untrusted quoted context and master records resolved IDs in `forge-recorded.json`. Fully fail-soft. Adds `tests/test_ticket_extract.py` and `tests/test_ticket_fetch.py`.

## v1.1.1 (2026-10-24)

- Feat: wire PR-Agent ticket-context plumbing into the GitHub workflow (FRG-5). The reusable workflow declares an optional `LINEAR_API_KEY` secret (absence changes nothing) forwarded to the PR-Agent and ticket steps, and enables `pr_reviewer.check_pr_additional_content` via the dynaconf `PR_REVIEWER__CHECK_PR_ADDITIONAL_CONTENT` env override. Verified against the pinned pr-agent 0.46.0 source: in `--diff-file` plain-diff mode its provider hardcodes title/branch/description, so no PR context can be consumed there and `LINEAR_API_KEY`/`check_pr_additional_content` are inert until upstream honors them — Forge's own ticket artifact (v1.1.2) is the working ticket path. Adds `tests/test_forge_review_workflow.py`.

## v1.1.0 (2026-10-24)

- Feat: GitHub Actions platform. Forge now runs on GitHub as a reusable workflow (`.github/workflows/forge-review.yml`) that consuming repos call on `pull_request`: the Shippopotamus Forge GitHub App mints an installation token, producers run silent and fail-soft exactly as in the GitLab template, master posts one consolidated review (rollup as a PR conversation comment with github.com blob links, inline comments through the pulls comments API anchored by the same diff line map that positions GitLab discussions), and re-pushes run verification — verdict replies through the review-comment replies endpoint, thread resolution through GraphQL `resolveReviewThread`. New `.forge/github_backend.py` (REST + GraphQL, stdlib only) and `.forge/fetch_diff_github.py` (pulls API diff media type); `master.py` and `verify.py` select the backend by environment (`FORGE_PLATFORM`, defaulting to GitHub under GitHub Actions) with the GitLab paths unchanged, and scripts come from a checkout of this repo instead of the GitLab file-download the template relied on. `openrouter_client.get_model()` treats an empty `FORGE_MODEL` as unset. Adds `tests/test_github_backend.py` (suite: 55 tests). The GitLab template keeps working as is; per the GitHub PR flow, the v1.1.0 tag is cut on the merge commit.

## v1.0.12 (2026-10-04)

- Feat: post verify verdicts as inline replies on the original discussions. `verify.py` printed verdicts (ADDRESSED / NOT_ADDRESSED) to the job log only, so reviewers saw nothing inline. Each verdict is now posted via `POST .../discussions/:id/notes` (replying inherits the thread) for both outcomes — ✅ ADDRESSED before resolving, ⏳ NOT_ADDRESSED leaving the thread open — with the verified sha and LLM reason in the reply body. Reply failures log ERROR without aborting the run (non-fatal requests, same as resolution) and are surfaced at the end alongside resolve failures. Adds `tests/test_verify_replies.py` regression coverage.

## v1.0.11 (2026-09-25)

- Fix: ground verify verdicts in the verified commit's final file state. Evidence is the net MR diff vs target, so a fix that removes lines the same MR added shows no removal hunk and the LLM concludes "no removal happened" (Stratum MR169 M1: the display field was removed in the fix commit but added two commits earlier, so the net diff showed only the new sidecar type). `build_final_state_block()` fetches cited files at the verified sha via the repository API and presents them as ground truth for whether cited code still exists — deleted vs unknown fetch outcomes stay distinct — with the prompt instructed that absence plus the recommended fix elsewhere is ADDRESSED. Adds `tests/test_verify_final_state.py` regression coverage.

## v1.0.10 (2026-09-24)

- Fix: scope `verify.py` evidence to the finding's cited files instead of a flat 8000-char head-truncation. Large MR diffs dropped whole files from the verification prompt (a 74k-char diff showed only the first 8k, covering app/ files but no domain files), so the LLM verdicted NOT_ADDRESSED with "diff does not touch X" for fixes that were present. `select_diff_for_finding()` parses `path[N-M]` Fix Focus Areas entries and `[path[LN-M]](url)` Code links, passes those whole file sections (cited line numbers go stale after pushes and never filter hunks), marks any remaining truncation explicitly instead of cutting silently, and keeps legacy head-truncation only when no files are cited. Adds `tests/test_verify_diff_scoping.py` regression coverage.

## v1.0.9 (2026-09-23)

- Fix: skip unresolvable discussions in `verify.py` selection. `get_forge_discussions()` included the standalone rollup note (posted via POST `/notes`, `individual_note=true`, not resolvable), so the first ADDRESSED verdict attempted `PUT {"resolved": true}` on it and failed with `403 Forbidden` — and `gitlab_request`'s `sys.exit(1)` aborted verification of the remaining discussions. Selection now skips individual notes and threads GitLab marks `resolvable: false`; resolution uses non-fatal requests so one failure logs ERROR and the run continues through all discussions (exiting 1 at the end if any resolve failed). Extends `tests/test_verify_resolve.py` regression coverage.

## v1.0.8 (2026-09-22)

- Fix: resolve addressed discussions via the correct GitLab endpoint. `verify.py` used `PUT .../merge_requests/:iid/discussions/:id/resolve`, which does not exist, so every ADDRESSED verdict failed with `404 Not Found` and no discussion was ever resolved. Resolution now uses `PUT .../merge_requests/:iid/discussions/:discussion_id` with `{"resolved": true}` via a new `resolve_discussion()` helper. Adds `tests/test_verify_resolve.py` regression coverage.

## v1.0.7 (2026-09-22)

- Fix: post every finding as an inline discussion. `forge:master` positioned each comment with a single-shot `position[new_line]=line_start` and silently dropped any finding GitLab rejected (WARNING only) — deleted lines, lines outside a hunk, or mismatched paths never appeared inline even though the rollup Guide listed them. `master.py` now parses `mr.diff` into per-file valid diff-line maps, resolves each finding to the nearest valid line (in-range lines first, `old_line` anchoring for deletion-only files, cross-file fallback for unknown paths so a comment is always inline), and retries across candidate positions instead of dropping the finding. Relocated comments carry an invisible `forge:anchor` note with the originally flagged location, and `forge-recorded.json` now records the resolved anchor plus any failures. The dedup prompt requires diff-grounded line numbers. Adds `tests/test_master_position.py` regression coverage.

## v1.0.6 (2026-09-22)

- Fix: preserve trailing blank context lines in `forge:diff` assembly. `fetch_diff.py` trimmed each per-file fragment with `.strip()`, dropping a file diff's final blank context line (`' '`), which left the hunk one body line short and crashed `forge:review` in pr-agent with `UnidiffParseError: Hunk diff line expected: diff --git ...`. Fragments now pass through byte-for-byte apart from the prepended header (only newline padding is trimmed). Adds `tests/test_fetch_diff.py` regression coverage.
- Chore: untrack compiled bytecode (`.forge/__pycache__/*.pyc`) and ignore `__pycache__/`.

## v1.0.5 (2026-09-21)

- Fix: include `verify.py` in the `.forge-setup` download list (was missing, causing `forge:master` to fail on verification runs).

## v1.0.4 (2026-09-21)

- Feat: add `verify.py` for AI-based discussion resolution on subsequent pushes. `forge:master` now checks for an existing consolidated review; if found, it runs verification (LLM determines ADDRESSED/NOT_ADDRESSED for each open Forge discussion, resolves addressed ones) instead of re-posting the full review. Eliminates reviewer churn.

## v1.0.3 (2026-09-21)

- Fix: set `OPENROUTER__KEY` (dynaconf) and `CONFIG__MODEL` for PR-Agent; without these it fell back to GPT-5/dummy_token.

## v1.0.2 (2026-09-21)

- Fix: add missing `review` command to `pr_agent.cli` invocation (was failing with "arguments are required: command, rest").

## v1.0.1 (2026-09-21)

- Fix: single-pass placeholder substitution in `thermos.py` and `master.py`. The chained `.replace()` could corrupt prompts if a diff or findings contained a placeholder string (e.g. `{file_contents}`).
- Fix: pin `pr-agent==0.46.0` in a venv (was unpinned `pip install pr-agent` with `--break-system-packages`).

## v1.0.0 (2026-09-21)

Initial release. Extracted from the Stratum project's CI-native Forge implementation.

- `forge:diff` — fetches MR diff once via GitLab API, shares as artifact
- `forge:review` — PR-Agent (PyPI, unmodified) as silent producer in plain-diff mode
- `forge:thermos-correctness` — OpenRouter LLM correctness/security lens
- `forge:thermos-structure` — OpenRouter LLM structure/maintainability lens
- `forge:master` — LLM semantic dedup, posts one consolidated review
- Review-once guard: skips if a consolidated review already exists
- Shared `.forge/openrouter_client.py` (no duplicated API code)
- `.forge/fetch_diff.py` (no inline Python in YAML)
- Thermos jobs deduplicated via `.forge-thermos-base`
- `FORGE_ENABLED` opt-in flag, `FORGE_MODEL`/`FORGE_REF` overrides
