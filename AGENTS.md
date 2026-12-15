# AGENTS.md — chomp-reviewer contributor notes

## Gospels

The cross-repo canon lives in the `shippopotamuslabs/gospels` repo,
pinned in this repo as a submodule at `contracts/gospel/`. Read the
gospels there; bump the pin deliberately, and never edit the
submodule's contents from this repo.

- Architecture of the Rust crate (`agent/`) follows
  `contracts/gospel/RUST-ARCHITECTURE-GOSPEL.md` — the dependency
  rule in Rust form: crates as boundaries, traits only at genuine
  ports, checked facts as types, typed errors. (Its sibling,
  `ARCHITECTURE-GOSPEL.md`, is the Android/Kotlin statement of the
  same intent; it does not govern this repo.)
- Anything a person reads — `.forge/prompts/`, posted review
  comments, docs — follows `contracts/gospel/WUMBO-GOSPEL.md`.
- Tests follow `contracts/gospel/TESTING-GOSPEL.md`: the general
  sections apply in full; its Android-specific §6 does not apply
  here.
- The UI gospels (Palette, Compose, Glass Bars, Button Shape) do
  not apply to this repo; it has no UI surface.

## Tests

- Run: `python3 -m unittest discover -s tests -v` (stdlib only, no network).
- Every bug fix or behavior change in `.forge/` must add or update a focused
  test under `tests/`. Probe in `/tmp` if needed, but the durable test lives
  in the repo.

## Release process (required for every functional change)

1. Implement the fix in `.forge/` plus its regression test.
2. Add a `## vX.Y.Z (YYYY-MM-DD)` entry at the top of `CHANGELOG.md`.
3. Commit following repo convention: functional commit first
   (`fix:` / `feat:` / `chore:`), then a separate `docs: changelog for vX.Y.Z`
   commit. Patch-bump for fixes (`v1.0.6` → `v1.0.7`).
4. Tag the changelog commit (`git tag vX.Y.Z`). Versions ARE git tags;
   there is no version file.
5. Publish the release as part of the same flow — including when the
   change is going out via MR. Push the branch and the tag
   (`git push origin <branch> vX.Y.Z`) and verify with
   `git ls-remote --tags origin`. A local-only tag is NOT a release
   (this bit us with v1.0.7: upstream showed only v1.0.6 until the tag
   was pushed, blocking consumers pinning `FORGE_REF`).
6. Any other `push` still needs an explicit ask.
7. After the change has merged and the release is published, bump the
   consumer pins to the new tag (see "Pins" below). That work happens
   in the consumer repos, not in this repo.

## Pins — what the word means, and what to bump where

A **consumer pin** lives in a consumer repo, not in chomp-reviewer.
The file is `.github/workflows/chomp.yml` in that repo. A pin is
3 occurrences of the same release tag, all changed together in one
commit:

1. the supply-chain comment line ("pinned to the vX.Y.Z release tag
   of chomp-reviewer"),
2. `uses: shippopotamuslabs/chomp-reviewer/.github/workflows/chomp-review.yml@vX.Y.Z`,
3. `chomp_ref: vX.Y.Z` (in older caller files this third spot may be
   spelled `forge_ref`).

The CHANGELOG wording "bump both pins" means the `uses:` +
`chomp_ref` pair; the verification count in the file is 3x the new
tag and 0x the old tag.

Exception since v2.7.6 (CHOMP-102): a caller may omit occurrence 3
(`chomp_ref`) entirely — the reusable workflow's scripts checkout
then resolves to the workflow's own pinned commit, so the `uses:`
ref is the single source of the version. Such a caller file carries
the tag 2x (comment + `uses:`), and the verification count adjusts
accordingly. Do not "restore" the third occurrence in a caller that
has dropped it.

"Bump consumer pins to vX.Y.Z" means: open a separate PR in EACH
consumer repo making exactly that change, and nothing else. It is
never a commit in chomp-reviewer, and there is no pin to bump in
chomp-reviewer itself for a release.

Current consumers, all under `shippopotamuslabs`: `enclave`,
`stratum`, `bloviate`, `shippopotamus-labs-site`, and `agent_core`.
Manifest is not a consumer; never touch it for a pin bump.

Merge rule for every bump PR: green required checks AND zero
outstanding Chomp findings (read the inline verify verdicts, not
just the consolidated rollup counts or a green chomp-review check).
After merging, verify by reading `.github/workflows/chomp.yml`
back on that repo's `main`: 3x new tag, 0x old tag.

Two other uses of "pin" in this repo are NOT consumer pins, and
neither is changed in a release bump:

- the gospels submodule pin at `contracts/gospel/` (see "Gospels"
  above) — bumped deliberately, as its own change;
- the `FORGE_REF` default in `templates/chomp.gitlab-ci.yml` —
  do not bump it per release (see "Conventions" below).

## Conventions

- `.forge/` scripts are stdlib-only (`urllib`, no third-party imports) so
  they run on a bare runner. Keep it that way.
- Do not bump the `FORGE_REF` default (`v1.0.0`) in
  `templates/chomp.gitlab-ci.yml` per release — consumers pin `ref:` and
  `FORGE_REF` themselves (see README "Upgrading").
- Compiled bytecode is untracked and gitignored (`__pycache__/`). Never
  commit `.pyc` files.
- `chomp:master` must never silently drop a finding: unpostable items log
  ERROR (not WARNING) and are recorded in `forge-recorded.json`.
- Keep `verify.py` compatible with any `forge-recorded.json` shape changes
  (it re-fetches discussions via API; the JSON file is write-only context).

## PR titles and commit messages

PR titles follow Conventional Commits, because squash merging makes the
PR title the commit subject on main - and Chomp's ticket cascade reads
titles when linking a PR to its ticket.

Format:

    type(scope): imperative subject (KEY-123)

- type - feat, fix, polish, chore, docs, refactor, test, ci, build,
  perf, style. Types mirror the Linear type labels (feature -> feat,
  bug -> fix).
- scope - the area the change touches, lowercase: a module, layer, or
  surface.
- subject - imperative mood, lowercase, no trailing period:
  "add linear progression", not "adds" or "added".
- (KEY-123) - the Linear ticket key in parentheses at the end, when
  the work has a ticket. Branch names stay the primary ticket link
  (name the branch after the key); the title key is the backup the
  cascade reads second.

Examples:

    feat(tickets): add linked-ticket extraction cascade (CHOMP-6)
    docs(setup): document bring-your-own GitHub App (CHOMP-2)

A CI check (pr-title) enforces the shape on every PR. Individual
commit messages on a branch are NOT linted - write them for the
humans and agents reading the branch, and let the PR title carry
the standard.
