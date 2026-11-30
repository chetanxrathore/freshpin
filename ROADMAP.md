# freshpin evolution plan

This plan follows from the landscape research ([docs/RESEARCH.md](docs/RESEARCH.md)) and the validation runs ([docs/VALIDATION.md](docs/VALIDATION.md)). It was written on 2026-11-26 against freshpin 0.1.0, and the road to 1.0 was agreed on 2026-11-30, after 0.2.0.

## Where freshpin stands

**The problem is measured, not hypothetical.**

- A May 2026 study of 10 frontier models found the median Python dependency version they chose was 9–31 months older than the model's training cutoff. 36.7–55.7% of the chosen versions had known CVEs, and 11.2% did not exist at all.
- In the same study, giving the model live, resolved versions cut CVE exposure from about 40% to about 10–12%. Telling the model in words to avoid vulnerable versions did nothing. That is exactly the mechanism freshpin automates.
- Industry data points the same way:
  - Datadog 2026: the median dependency is 278 days behind its latest major.
  - Sonatype 2026: GPT-5 invented versions in 27.8% of upgrade recommendations.

**Most tools that already exist leave a gap.** Each group misses the moment an AI agent writes a file:

- **Bots** (Renovate, Dependabot) act after the commit, through pull requests, and now wait 3 days by default.
- **CLIs** (npm-check-updates, taze, pur, `uv tree --outdated`, cargo-outdated) cover one ecosystem each and are not in the agent loop.
- **MCP servers** (package-version-check-mcp, mcp-devtools, Context7 for docs) only help if the model decides to call them. Their own READMEs admit that models often don't.
- **Security MCPs** (Snyk, Socket, Sonatype, Endor Labs) answer "is this version safe or allowed?", not "what is current?". They need accounts and tokens.

**The closest projects** are small:

- yul: a research prototype using a PreToolUse hook, with no Docker or EOL coverage.
- safer-dependencies: source-available, not open source.
- agent-versions: no GitHub Actions or Docker coverage.
- pinact and actions-up: excellent, but GitHub Actions only.

**freshpin's differentiators** are confirmed by the research:

1. One tool covers packages, GitHub Actions, Docker base images and end-of-life runtimes or databases.
2. It enforces in the agent's loop: a PostToolUse hook reports only the lines that were just written.
3. It needs no token or account, and it has zero dependencies.
4. Its suggestions are verified, not guessed:
   - GitHub tags are read from git refs, with the real commit SHA for pinned actions.
   - Docker tags are checked on Docker Hub, and retired OS variants are modernised.
5. It picks LTS releases for runtimes that have them.

## Guiding principles

- **Live data beats instructions.** Every feature should hand the agent resolved facts rather than advice.
- **"Latest" must also be safe and installable.** Never recommend a version that is too new, vulnerable, yanked, deprecated or incompatible with the project.
- **Enforce at write time, verify in CI.** Hooks give fast feedback, and `audit --fail-on-outdated` is the backstop.
- **Stay small:** stdlib-only, no token required, and every new data source has to degrade gracefully when offline.

---

## Road to 1.0 (agreed 2026-11-30)

freshpin 1.0 is the first release with a compatibility promise. It ships when five things are true:

1. **Its advice is safe, not just new.** A recommended version has been out long enough to survive the first days after release (a cooldown), has no known vulnerability, and works with the project's own Python, Node.js or Rust version.
2. **The hook helps without nagging.** It blocks only on problems that break the build or put it at risk, and on upgrades that are safe to apply. Upgrades that need judgement reach the agent as context.
3. **Teams can configure it** in `pyproject.toml` or `.freshpin.toml`, not only with inline comments.
4. **Its interfaces are frozen:** CLI flags, exit codes, the agent output format, a versioned `--json` schema and the hook's behaviour, with a changelog and a deprecation policy.
5. **It is proven on every platform:** Linux, macOS and Windows on every supported Python, live accuracy checked nightly, and the real-repository audit and the A/B agent eval re-run on a release candidate.

It gets there in three steps: 0.3, then 0.4, then a release candidate that is validated before 1.0.0. Everything under [After 1.0](#after-10) comes in 1.x releases.

### 0.3: "Latest, but safe"

The goal is to answer the strongest objection from security vendors and classic bots: the newest version is not always the safest.

| # | Feature | Why (evidence) | Done when |
|---|---|---|---|
| 1 | **Release-age cooldown** (`--min-age`, default 3 days, `0` turns it off) *(done)* | Dependabot (3 days by default since 2026-07-14), Renovate presets, npm/pnpm/uv/Poetry/pip all added cooldowns in 2025–26. 8 of 10 studied supply-chain attacks were exploited within a week. | Suggestions never name a release younger than the cooldown, for PyPI, npm, crates.io and GitHub Actions. A pin that is already newer is not flagged for it. Dates come from PyPI upload times and crates.io `created_at` (both already downloaded), GitHub's release feed (no API quota) and deps.dev for npm, whose own documents carry no dates short of the full package document (7 MB for `react`). When no date is known, the newest release is used. Runtime and database cycles wait too. |
| 2 | **Vulnerability check** via [OSV](https://osv.dev) *(done; GitHub Actions excluded, as OSV can't match their versions)* | 36.7–55.7% of model-chosen versions carried CVEs. | One batched OSV query per audit. An exact pin (or a full-version action tag) with a known advisory gets a new `vulnerable` status that names the advisories, even when it is current. Suggestions skip versions with known advisories where the version list allows. If OSV can't be reached, the pin is listed as unverified, never blocked. |
| 4 | **Project-compatible "latest"** *(done)* | `uv tree --outdated` picks fastapi 0.162.5 rather than 0.165.0 because 0.162.6+ requires Python 3.11+. | Suggestions respect the project's `requires-python` (against each PyPI release's `requires_python`), Cargo `rust-version` (against crates.io `rust_version`) and `engines.node` (against npm `engines.node`). The note names the newer release the project can't use yet. |
| 6a | **Tiered hook severity** *(done)* | pinright measured 5.9–7.5 agent turns per task with a blocking hook vs 4.0–4.3 without, and Version Sentinel backed away from blocking. | The hook blocks on `missing`, `yanked`, `vulnerable` and end-of-life findings, and on upgrades within the current major version, which are safe to apply. Major-version upgrades and stale floors reach the agent as context, with the "newest in the current major" alternative. |
| 5 | **The rest of the shell commands** *(done; shell file writes and manifest-editing `install`/`add` shipped in 0.1)* | yul's benchmark missed `npm install x@1` run through Bash. A January 2026 incident shows hallucinated `npx` commands spreading to 237+ repos. | `pip install x==1.0` and `uv pip install` without a manifest, `npx`/`pnpm dlx`/`yarn dlx`/`bunx` with `pkg@version`, and `uvx`/`pipx run` with `pkg==version` are checked for missing, yanked, vulnerable and outdated versions, with the same tiers as files: a risk or an upgrade within the major version blocks (re-running the command with the version shown is cheap), a major-version upgrade is context. |
| 6 | **GitHub Actions pin style and lockfiles** *(done)* | GitHub workflow lockfiles (`actions.lock`) became generally available on 2026-10-28, SHA pinning is now enforceable by policy, and zizmor defaults to SHA pins. | When most of a workflow's actions are pinned by SHA, `.github/workflows/actions.lock` exists, or zizmor is configured, suggestions are `@<sha> # vX.Y.Z`. With a lockfile, the agent is told to regenerate it. A bare SHA from the latest or one of the last ten releases is mapped back to its tag. |

### 0.4: "Configurable, cross-platform, committed"

| # | Feature | Done when |
|---|---|---|
| 21 | **Config file** (`[tool.freshpin]` in `pyproject.toml`, or `.freshpin.toml`) *(done)* | Level, cooldown, ignore list, excluded paths, floor checks, vulnerability check and hook mode can be set per project, with per-ecosystem level and cooldown. Command-line flags win, then environment variables, then the file: environment variables are a person's or a CI job's explicit choice. Python 3.9 and 3.10 have no `tomllib`, so a small reader covers the subset the file uses. |
| C1 | **A frozen contract** *(done)* | `--json` output carries a `schema_version` and a JSON Schema in `docs/`. Exit codes, the agent output line format and the hook's block/context rules are documented as stable. `CHANGELOG.md` exists, and the deprecation policy is written down: a flag or field is deprecated with a warning for at least one minor release, and nothing is removed within 1.x. |
| W1 | **Windows support** *(done; verified by CI on push)* | The test suite runs on Windows in CI. The hook works under Git Bash, which Claude Code uses on Windows, and the bundled launcher finds a Python there (including the `py` launcher) from a backslash path. Paths in the output use forward slashes on every platform, so the format is the same everywhere. |

### 1.0.0rc1, then 1.0.0: "Proven"

| # | Check | Done when |
|---|---|---|
| 25 | **Nightly live accuracy** *(done: `.github/workflows/nightly.yml`)* | A scheduled workflow runs `validation/accuracy.py` against independent sources and fails on any mismatch or on a suggested Docker tag or `uses:` ref that doesn't exist. |
| T1 | **Deeper tests** *(done; they found three suggestions that didn't fix their own finding, now fixed)* | Property-based tests (Hypothesis, a dev-only dependency) for version parsing, constraint rewriting and the TOML subset parser. CI fails below the current branch coverage. |
| T2 | **Hook speed budget** *(done: 2 s for a manifest, 1 s for other files; about 0.1 s on a laptop)* | With a warm cache, the hook finishes a typical manifest edit within a fixed budget, measured in CI. |
| T3 | **Installed-plugin test** *(checklist in [docs/PLUGIN-CHECKLIST.md](docs/PLUGIN-CHECKLIST.md); macOS passed on 2026-11-30, Windows still to run)* | On macOS and Windows, freshpin is installed from the GitHub marketplace into a clean Claude Code setup and checked on a fixture project, using a written checklist. |
| 24 | **Validation on the release candidate** *(done 2026-11-30: 0 crashes in the corpus; the eval scores 78/78 with freshpin on Sonnet 5.5 and Haiku 5.5)* | The 18-repository corpus audit and the A/B agent eval are re-run on 1.0.0rc1, the eval on at least two models, and `docs/VALIDATION.md` is updated with the results. |

1.0.0 is tagged once 1.0.0rc1 has been out for a week with no correctness bug reported.

### Shipped

| Release | # | Feature |
|---|---|---|
| 0.2.0 (2026-11-27) | 3 | **Non-existent and yanked version detection.** Exact pins (`==`/`===`, npm and Poetry exact versions, Cargo `=`) are checked against the registry's published versions. Two new statuses, `missing` and `yanked`, are reported at every `--level`, listed by `--format agent` and the hook, and fail `--fail-on-outdated`. `yanked` covers PyPI and crates.io yanks, and npm versions that are `deprecated` while the latest release is not. PyPI and crates.io reuse the package response, so there is no extra request. npm costs one cached per-version lookup per exact pin that isn't the latest release. A pin missing from a cached list is re-checked live before it is reported. The suggested fix stays on the pin's release line (same major, or same minor on `0.x`) when that line has another release. Pins that may install from a private index or source (requirements index options, uv sources and indexes, Poetry sources) are not checked. A GitHub Action ref that doesn't exist now reports `missing` too. |
| 0.1.0 (2026-11-26) | 5 (part) | Shell file writes and manifest-editing `install`/`add` commands are audited by the hook. |

## After 1.0

These come in 1.x releases, in roughly this order.

### Every agent, every surface

| # | Feature | Notes |
|---|---|---|
| 7 | **MCP server mode** (`freshpin mcp`) | A stdlib JSON-RPC stdio server with `resolve`, `audit_file` and `check_version` tools. It makes freshpin usable from Cursor, Copilot, Codex, Gemini CLI, Windsurf, Cline and Junie with no hooks. |
| 8 | **Hook adapters** for Codex (`apply_patch` with `Edit`/`Write` aliases), Gemini CLI extensions (hooks and skills bundled since v0.26) and Copilot CLI (reads `.claude/settings.json`, PreToolUse only) | Same audit core, different payload shapes. Cursor's `postToolUse` context injection was reported broken in the forums, so verify it before claiming support. |
| 9 | **`freshpin install --agent <name>`** | Copies the skill to the right place: `.claude/skills`, `.agents/skills` (Codex, Gemini and Cursor aliases), `.github/skills` (Copilot), `.gemini/skills`, `.junie/skills`. Also writes a matching `AGENTS.md` / `.cursor/rules` snippet for agents with weak hooks. |
| 10 | **GitHub Action + SARIF output** (`--format sarif`) | Findings appear as code-scanning alerts on pull requests. pinact already offers SARIF. |
| 11 | **pre-commit hook** (`.pre-commit-hooks.yaml`) | `freshpin audit --fail-on-outdated` on changed files. |
| 11a | **Session-start summary and subagent coverage** | A `SessionStart` hook summarises what is already outdated, and hooks also cover files written by subagents. safer-dependencies and agent-versions already do both. |
| 11b | **Scan agent instructions for install commands** | Flag `npx`/`uvx`/`pip install` lines in `SKILL.md`, `AGENTS.md` and `CLAUDE.md` that name missing or stale packages. The react-codeshift incident spread through skill files. |

### More of the stack

| # | Feature | Source |
|---|---|---|
| 12 | Go modules (`go.mod`) | proxy.golang.org (`@latest`, retracted and deprecated info) |
| 13 | Maven / Gradle, RubyGems, NuGet, Packagist, Hex, pub.dev | Registry JSON APIs. deps.dev v3 covers several with one schema. |
| 14 | Terraform/OpenTofu providers and modules, Helm charts | registry.terraform.io, Artifact Hub |
| 15 | Version files: `.nvmrc`, `.python-version`, `rust-toolchain.toml`, `.tool-versions` / mise, `runs-on: ubuntu-22.04` runner labels | endoflife.date plus GitHub runner images |
| 16 | Any container image (not only endoflife.date products), including ghcr.io and quay.io | OCI distribution API tag listing (`/v2/<repo>/tags/list`), so arbitrary images get "newest tag with the same suffix" |
| 17 | Kubernetes manifests and `pre-commit` `rev:` fields | Same image and GitHub resolvers |
| 18 | endoflife.date **API v1** | 490 products. Use `isLts`/`isEol` and its `pkg:docker/...` identifiers to map images to products automatically instead of keeping a hand-written table. |

### Fix, don't just flag

| # | Feature | Notes |
|---|---|---|
| 19 | **`freshpin audit --fix`** | Apply suggestions in place while preserving formatting and comments. The `template` model already knows each declaration's exact text. |
| 20 | `--diff` and interactive mode | Review before writing. |
| 22 | **Respect existing bot config** | Read `renovate.json` / `dependabot.yml` ignore rules, cooldowns and allowed versions so freshpin never fights the repo's bot. |
| 23 | Monorepo awareness | Workspaces (npm/pnpm/yarn, Cargo, uv), catalog versions, `workspace:` references. |

### Trust and reach

| # | Feature | Notes |
|---|---|---|
| 24 | **Published benchmark** | Run the `evals/` A/B suite across several models every release and publish the score deltas. This would be the first public measurement for GitHub Actions and Docker staleness; no study measures those today. (1.0 re-runs the eval once, on the release candidate.) |
| 26 | Release provenance | PyPI Trusted Publishing with PEP 740 and GitHub build-provenance attestations is in place (`.github/workflows/release.yml`). Still to do: signed tags and an SBOM. |
| 27 | Docs site and listing in the Claude Code plugin directory | Use the icon and validator-clean manifest already in place. |
| 28 | Caching upgrades | ETags / `If-None-Match` and a shared, opt-in team cache. Strictly no telemetry. |

## Non-goals

These areas already have strong owners. freshpin should integrate with them rather than rebuild them:

- **Pinning and lockfiles:** GitHub `actions.lock` and pinact. freshpin should *respect* them (item 6), not reimplement them.
- **Documentation retrieval:** Context7 and others. Pairing freshpin with them is the better story.
- **Security scoring:** Socket, Snyk, Sonatype, Endor. freshpin uses open OSV data only to avoid recommending known-bad versions.
- **Renovate's code:** it is AGPL, so any cross-check (e.g. a `--via renovate` mode) must run Renovate as a separate process.

---

## Known limitations today (0.4)

- **Vulnerabilities in GitHub Actions** are not checked: OSV records their advisories but can't match a version query against them.
- **npm version history** for the cooldown and for compatible suggestions comes from deps.dev, and compatible npm suggestions try at most 8 releases. Without deps.dev, the newest release is used.
- **A GitHub release's date** is its last edit, from the release feed, so an edited release waits longer than its age. A bare commit SHA is traced back only when it is the latest release or one of the last ten.
- **Stale floors on libraries:** a lower bound a breaking release behind (`packaging>=20`) is reported by default. Libraries should use `--no-floor-check`.
- **Docker coverage:** only images that map to an endoflife.date product are evaluated (about 60 images). Other images are listed as skipped.
- **Registry coverage:** suggested tags are verified to exist on Docker Hub, and suggested GitHub Action refs against the repository's tags and branches. Exact package pins are checked against PyPI, npm and crates.io (`missing`, `yanked`). Not yet checked:
  - ranges whose floor names a version that doesn't exist (`fastapi>=0.999`, `"next": "^99.0.0"`). These are reported as `ok` today, because a floor above the latest release is never "behind".
  - package *names* that don't exist. These are reported as `error` ("not found on pypi"), not `missing`, so they don't fail `--fail-on-outdated`.
  - exact Docker tags that aren't endoflife.date products.
- **Offline existence checks:** a pin missing from a cached version list is not reported as `missing` until freshpin can confirm it live. Until then it is listed as `unverified` in agent output and passed to the hook as non-blocking context.
- **Private indexes configured outside the file are not seen:** pip, uv and Poetry config files, `PIP_INDEX_URL`-style environment variables, index options in a `-r` file, and npm registries in `.npmrc`. Pins installed from such an index can be reported as `missing` when PyPI or npm has a package of the same name.
- **npm fixes for missing or deprecated pins:** npm has no cheap version list, so the suggestion is the latest release, even across a major version. The note then names the `npm view` command for the newest release on the pin's line.
- **GitHub releases:** "latest" follows the repository's own *latest release* marker. If a repository never marks one, the highest semver tag is used.
- **Hook coverage:** `Write`/`Edit`/`MultiEdit` and `Bash` are audited. Bash covers file writes, plus `install`/`add` commands that edit a manifest. Not yet covered:
  - `pip install x==1.0` with no manifest
  - `npx`/`uvx` one-off runs
  - files written by subagents (item 11a)
- **Release model changes:** the A/B eval graders and the hard-coded LTS assumptions must be refreshed when release models change. For example, Node.js 27+ makes every major an LTS. The LTS check reads endoflife.date's dates, so the logic itself adapts; the test data does not.
