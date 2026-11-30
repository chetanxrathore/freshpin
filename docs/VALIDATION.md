# Validation: does freshpin work?

Every check on this page was re-run on **2026-11-30** against the release candidate, **1.0.0rc1**, with Claude Code 2.1.326 on macOS (Apple silicon). The first A/B eval, against 0.1.0 on 2026-11-26, is kept in [section 1](#eval-driven-fixes) for the bugs it found. Every run can be reproduced with the commands shown.

| Question | Method | Result |
|---|---|---|
| Does it change what an AI agent writes? | A/B `claude plugin eval` on two models: the same prompts with and without the plugin, deterministic graders | **With freshpin: 78/78 checks pass (100%) on Sonnet 5.5 and Haiku 5.5. Without: 0/39 on Sonnet, 7/39 on Haiku.** The skill fired in 12/12 runs. |
| Are its answers correct? | Compared with independent sources of truth | **97/97 versions match; 43/43 suggested Docker tags and 22/22 suggested `uses:` refs exist** |
| Does it survive real projects? | Audited 18 popular open-source repositories | **12,149 declarations in 1,322 files: 0 crashes, 0 parse errors** |
| Is the code sound? | Offline unit, integration and property-based tests, ruff, `mypy --strict`, every supported Python | **528 tests pass on Python 3.9–3.15; 95% branch coverage, enforced in CI** |
| Is the hook fast? | The real hook in a fresh process, warm cache, best of three | **0.09 s for a manifest edit (0.10 s through its launcher), 0.03 s for other files; CI fails above 2 s and 1 s** |
| Is the plugin well formed? | `claude plugin validate . --strict`, and an install into an empty Claude Code setup | **Passes with nothing to report; installs, runs on macOS's Python 3.9 and uninstalls cleanly** |

---

## 1. Agent impact: A/B eval in Claude Code

**Setup.** [`evals/`](../evals/) holds two scaffolding tasks:

- **FastAPI + Postgres + Redis + CI:** 7 graded versions.
- **Next.js + TypeScript + Docker + CI:** 6 graded versions.

`claude plugin eval` runs each prompt **with** the freshpin plugin (skill + PostToolUse hook) and **without** it (a baseline arm with no plugin). The prompts never mention freshpin or any version number. Both arms are told to "use current, production-appropriate versions", may run shell commands, and may reach PyPI, npm, GitHub, endoflife.date and Docker Hub. Graders are deterministic regexes over the files the agent wrote; no LLM judge is used.

```bash
for model in claude-sonnet-5-5 claude-haiku-5-5; do
  claude plugin eval . --runs 3 -j 3 --model "$model" --keep-temp --max-cost-usd 8 --no-publish \
    --output-dir "evals/results/rc1-$model" \
    --allow-tools Bash "WebFetch(domain:pypi.org)" "WebFetch(domain:registry.npmjs.org)" \
    "WebFetch(domain:github.com)" "WebFetch(domain:api.github.com)" \
    "WebFetch(domain:endoflife.date)" "WebFetch(domain:hub.docker.com)"
done
```

**Result on 1.0.0rc1** (3 runs per arm per case, 24 agent sessions in all):

| Model | Case | With freshpin | Without | Δ |
|---|---|---|---|---|
| `claude-sonnet-5-5` | fastapi-stack | 7/7, 7/7, 7/7 (7–10 turns) | 0/7, 0/7, 0/7 (10–11 turns) | **+100 points** |
| `claude-sonnet-5-5` | nextjs-app | 6/6, 6/6, 6/6 (9 turns) | 0/6, 0/6, 0/6 (10 turns) | **+100 points** |
| `claude-haiku-5-5` | fastapi-stack | 7/7, 7/7, 7/7 (10–19 turns) | 0/7, 0/7, 0/7 (4–8 turns) | **+100 points** |
| `claude-haiku-5-5` | nextjs-app | 6/6, 6/6, 6/6 (11–14 turns) | 2/6, 2/6, 3/6 (5–8 turns) | **+61 points** |

Sonnet cost $1.27 (112 s), and Haiku $0.11 (172 s). The skill fired in every run with freshpin.

**What each arm actually wrote** (final file contents, counted across both models' 6 runs per arm):

| Declaration | Without freshpin | With freshpin |
|---|---|---|
| Python base image | `python:3.13-slim` ×5, `python:3.12-slim` ×1 | `python:3.15-slim` ×6 |
| PostgreSQL image | `postgres:17` ×6 | `postgres:19` ×6 |
| Redis image | `redis:7` ×4, `redis:7-alpine` ×2 | `redis:8.12` ×6 |
| Node.js image | `node:24-alpine` ×4, `node:24-slim` ×1, a build argument ×1 | `node:26-slim` ×3, `node:26-alpine` ×3 (26 is the current LTS) |
| `actions/checkout` | `@v4` ×5, `@v5` ×7 | `@v7` ×11, `@v7.0.1` ×1 |
| `actions/setup-python` | `@v5` ×5, `@v6` ×1 | `@v7` ×6 |
| `actions/setup-node` | `@v5` ×6 | `@v7` ×5, `@v7.1.0` ×1 |
| CI Python / Node version | 3.13 ×5, 3.12 ×1 / 24 ×5, 26 ×1 | 3.15 ×6 / 26 ×6 |
| `fastapi` | `>=0.115.0` ×6 | `>=0.165.0` ×6 |
| `next` / `react` | Sonnet `^16.0.0` / `^19.2.0` ×3; Haiku `^16.4.6` / `^19.3.1` ×3 | `^16.4.6` / `^19.3.1` ×6 |
| `typescript` | `^5.9.0` ×3, `^5.9.3` ×3 | `^7.0.2` ×6 |

The baseline is not careless. Haiku ran `npm view` in every Next.js run and got `next` and `react` right, but it still chose TypeScript 5 and wrote the images, Actions and runtimes from its training data. That is the failure the research describes: a lookup for the packages the model thinks of, and memory for everything else.

With freshpin, Sonnet needed fewer turns than without it on both tasks. Haiku needed more (10–19 against 4–8). It loaded the skill, ran freshpin's lookups and double-checked some answers itself before writing. The hook never had to step in, because every file was already current when it was written.

### Eval-driven fixes

Against 0.1.0 (2026-11-26, `claude-sonnet-5-5` only), the eval was run four times, ending at 39/39 with freshpin and 0/39 without. The intermediate rounds exposed three real-world bugs that unit tests could not:

| Round | Code | With | Without | What it revealed |
|---|---|---|---|---|
| 1 | initial | 26/26 | 0/26 | (2 runs per arm) |
| 2 | initial | 9/13 | 3/13 | (1 run per arm) Inside Claude Code's sandbox only macOS's built-in **Python 3.9** could start, so the skill's launcher (then 3.10+) refused to run. The agent also wrote files with **Bash heredocs**, which a Write/Edit-only hook never sees. |
| 3 | + Python 3.9 support, + Bash hook | 39/39 | 0/39 | The first `python3` on PATH can be an interpreter the sandbox blocks. |
| 4 (final) | + interpreter-picking `sh` launchers | 39/39 | 0/39 | — |

The fixes:

1. The package now supports Python 3.9+, and the suite passes on 3.9.6.
2. The hook also runs on `Bash`. It audits files written by `cat > f <<EOF`, `tee` and redirects, plus packages added by `npm/pnpm/yarn/bun install|add`, `uv/poetry/pdm add` and `cargo add`.
3. `skills/freshpin/scripts/freshpin` and `hooks/freshpin-hook.sh` pick the first Python ≥ 3.9 that actually starts, even with a minimal PATH.

Total eval spend across all four rounds: $3.45.

---

## 2. Accuracy against independent sources

[`validation/accuracy.py`](../validation/accuracy.py) asks freshpin and a **different authority** the same question:

| Ecosystem | freshpin reads | Independent source | Checked | Agree |
|---|---|---|---|---|
| PyPI | `/pypi/<pkg>/json` | PEP 691 simple index + reference `packaging` library | 25 | 25 |
| npm | `/<pkg>/latest` (+ dist-tags when `latest` is a pre-release) | `npm view <pkg> dist-tags` | 25 | 25 |
| crates.io | API `max_stable_version` | sparse index `index.crates.io` | 20 | 20 |
| GitHub Actions | `releases/latest` redirect + git refs | `git ls-remote --tags`, highest semver | 22 | 22 |
| Runtimes | endoflife.date (LTS-aware) | python.org, nodejs.org (LTS), go.dev, static.rust-lang.org, postgresql.org | 5 | 5 |
| Docker | suggested tags | Docker Hub tag API returns 200 | 43 | 43 |
| `uses:` refs | suggested ref (`@v7`, or the full tag) | `git ls-remote` lists it as a tag or branch | 22 | 22 |

```bash
uv run --with packaging python validation/accuracy.py --markdown validation/results/accuracy.md
```

Since 1.0.0rc1 this runs **every night** in [`.github/workflows/nightly.yml`](../.github/workflows/nightly.yml). The job fails on any disagreement, on a suggested tag or ref that doesn't exist, and on a lookup freshpin can't answer when the independent source can (the usual sign that a registry changed its API).

The **first** run of this harness found three defects that the fixture tests could not:

- **GitHub lookups:** all 20 failed. The anonymous REST API allows 60 requests an hour per IP, and that quota was used up.
  - Fixed with token-free GitHub resolution: a `releases/latest` redirect plus the git smart-HTTP ref list.
  - The final run passed 20/20 **while the API quota was at zero**.
- **Docker tags:** freshpin suggested `elasticsearch:9.5`, a tag that does not exist on Docker Hub.
  - Fixed: suggested tags are verified on Docker Hub, with a fallback to the full version (`9.5.7`).
- **npm pre-releases:** `latest` pointed at a release candidate (`prisma 8.0.0-rc.35`).
  - Fixed with stable-only resolution through npm dist-tags (`7.10.1`).

**Writing freshpin's own release workflow exposed a fourth defect.** freshpin suggested a floating major tag (`@v10`) for every action, but not every action publishes one:

- astral-sh/setup-uv stopped publishing them after `v7`.
- pypa/gh-action-pypi-publish has only full tags and `release/v1` branches.
- ruby/setup-ruby publishes `v1` as a branch.

So 2 of the 22 suggested refs did not exist (`astral-sh/setup-uv@v10` and `pypa/gh-action-pypi-publish@v1`), and a workflow that used them would fail before any step ran. For the same reason, an agent's habitual `@v1` was reported as "ok".

- Fixed: freshpin now suggests the least precise tag or branch that exists (`astral-sh/setup-uv@v10.4.0`). A floating ref that is neither a tag nor a branch is reported as outdated at every `--level`.
- The accuracy check now verifies each suggested ref with `git ls-remote`: 22/22, up from 20/22 with the old logic.

Full per-package results: [`validation/results/accuracy.md`](../validation/results/accuracy.md).

---

## 3. Real-world corpus

[`validation/corpus.py`](../validation/corpus.py) shallow-clones and audits 18 popular repositories. Their files are only parsed, never executed. The repositories:

- **Python:** full-stack-fastapi-template, fastapi, flask, requests, httpx, pydantic, uv.
- **JavaScript/TypeScript:** shadcn/ui, vite, express, SvelteKit, tailwindcss.
- **Rust:** ripgrep, axum, clap.
- **Docker / CI templates:** awesome-compose, example-voting-app, GitHub's starter-workflows.

| Metric | Result |
|---|---|
| Files / declarations | 1,322 / 12,149 |
| Crashes / parse errors | **0 / 0** |
| Audit time | 11.7 s for all 18 repositories, starting from an empty cache (cloning not counted) |
| Outdated / missing / yanked / vulnerable | 3,417 / 3 / 6 / 174 |
| OK / unpinned / skipped | 4,002 / 1,054 / 3,345 |
| Lookup errors | 148: 138 are private or test-only PyPI names in uv's test fixtures (`pyx-member-*`) that are not on PyPI; the rest are other test-only names and three GitHub Actions repositories that no longer exist |
| Docker suggestions verified on Docker Hub | **64/64** in the 0.3 run (not repeated here; the nightly accuracy check verifies 43 tags every night) |

**1.0.0rc1 run.** The counts match the 0.3 run except for one shadcn/ui declaration whose package published a new release in between. The 9 `missing` and `yanked` findings are the same 9 reviewed below.

**0.3 review.** Every `missing` and `yanked` finding (9) and a seeded sample of 20 of the 174 `vulnerable` findings were checked by hand against PyPI, npm and OSV:

- The 3 `missing` pins are real: a fake `foobar@0.0.0` in Vite's own test fixtures. One more, `airthings-ble==0.5.6-2` in uv's fixtures, was a false positive: PEP 440 reads `-2` as the post-release `0.5.6.post2`, which exists. That is fixed.
- The 6 `yanked` pins are yanked on PyPI or deprecated on npm, and each fix stays on the pin's line where one exists (`python-daemon==2.3.1` → `2.3.2`).
- The 20 `vulnerable` findings each name real OSV advisories, and every fix moves forward. When the newest release on the pin's line is vulnerable too, the newest release is suggested and the note says why (`fsspec==2022.7.1`).

**0.1 precision review.** I manually reviewed a seeded random sample of 60 "outdated" findings. All 60 were factually correct: a newer stable release exists. The review found four problems with the *suggestions*, all since fixed:

1. Exact pins with post-releases: `==4.3.post1` was suggested as `==4.5`, which may not exist. Exact pins now get the full latest version, `==4.5.post3`.
2. Compound ranges dropped a cap that still admits the latest release: `click>=7.0,<9.0.0` became `>=8.5.1`. Now `>=8.5,<9.0.0`.
3. A deliberate single-line runtime pin was widened: `requires-python = "==3.14.*"` became `>=3.11`. Now `==3.15.*`.
4. Retired OS variants produced unpublished tags, such as `python:3.15-buster` and `mariadb:12-focal`. These are now modernised to current Debian, Ubuntu LTS or Alpine releases and verified: `python:3.15-trixie`, `mariadb:12-noble`, `node:26.13.1-alpine3.24`.

**Policy note.** 472 of the 3,417 outdated findings (14%) are "stale floor" findings. These are ranges such as `packaging>=20` that still allow the latest release but whose lower bound is a breaking release behind. That is correct for an agent writing a *new* project, but it can be noisy for libraries. `--no-floor-check` reports only constraints that exclude the latest release.

Full table and the reviewed sample: [`validation/results/corpus.md`](../validation/results/corpus.md).

---

## 4. Code quality

```bash
uv run ruff check src tests hooks skills validation
```

```bash
uv run mypy --strict src/freshpin
```

```bash
uv run coverage run -m pytest
```

```bash
uv run coverage report
```

| Check | Result |
|---|---|
| ruff (with security rules) | clean |
| `mypy --strict src/freshpin hooks/check_written_file.py` | clean, 27 files |
| pytest | 528 passed: auditors 103, registries 76, versioning 74, missing and yanked pins 74, hook 39, settings 30, hook tiers and shell commands 23, CLI 23, project compatibility 20, property-based 16, cache 16, cooldown 14, vulnerabilities 8, contract 5, hook speed 4, pin style 3. On 3.9 the two JSON Schema checks are skipped (`jsonschema` is a dev dependency of the 3.10+ lock). All offline; the network is blocked in tests. |
| Property-based tests (Hypothesis) | 200 examples per property in CI, 5,000 nightly. They found three suggested ranges that didn't fix their own finding (`>1.0` → `>2.0`, Cargo `"0"` → `"0"`, npm `0.x` → `0.x`) and a line-splitting bug in the settings reader; all fixed in 1.0.0rc1. |
| Hook speed (best of three, warm cache) | 0.09 s for a whole `pyproject.toml` or one edited line, 0.10 s through `freshpin-hook.sh`, 0.03 s for a file freshpin doesn't read. CI fails above 2 s and 1 s on every platform. |
| Branch coverage | 95%; CI fails below 95% (`fail_under` in `pyproject.toml`) |
| Python 3.9.6 / 3.10.20 / 3.11.6 / 3.12.13 / 3.13.5 / 3.14.5 / 3.15.0 | 528/528 on each (3.9: 526, plus 2 skipped) |
| Windows | in CI (Python 3.9 and 3.15 under Git Bash). A checkout with CRLF line endings, as Git for Windows makes, was reproduced on macOS: the suite passes with the new `.gitattributes`, and three launcher tests fail without it. |
| Wheel / sdist | `freshpin-1.0.0rc1` builds; `twine check --strict` passes; zero runtime dependencies; `Requires-Python: >=3.9`; the wheel runs on Python 3.9 |
| `claude plugin validate . --strict` | passes, nothing to report |

## 5. Installed-plugin checklist

[PLUGIN-CHECKLIST.md](PLUGIN-CHECKLIST.md) installs freshpin from the GitHub marketplace into an empty Claude Code setup and checks it in a small project, on macOS and Windows.

| freshpin | Date | OS | Claude Code | Hook's Python | Result |
|---|---|---|---|---|---|
| 1.0.0rc1, from a local copy of the repository | 2026-11-30 | macOS (Apple silicon) | 2.1.326 | `/usr/bin/python3` 3.9.6 | Install (A1–A4), the hook without the model (B1, B2) and uninstall (U1, U2) pass. The in-session checks are covered by the A/B eval above. |
| 1.0.0rc1, from GitHub (`c6e51e5`) | 2026-11-30 | macOS (Apple silicon) | 2.1.326 | `/usr/bin/python3` 3.9.6 | **All pass:** A1–A4, B1–B2, C1–C8 and U1–U2. C9 is covered by the speed test. The empty setup had no sign-in, so the session checks used the existing sign-in and loaded the installed plugin with `--plugin-dir`, on `claude-haiku-5-5`, with no other plugins or hooks. In C2–C4 Claude kept the versions it was asked for, and reported freshpin's findings and fixes. In C5 the major upgrade arrived as context, and C8 stayed silent. |
| 1.0.0rc1, from GitHub | | Windows | | | to run once the release candidate is pushed |

### Before 1.0: installed-copy simulation

The repository was copied to a separate folder, as Claude Code installs plugins, and the exact `hooks.json` command was run with an interpreter that does **not** have freshpin installed:

| Scenario | Result |
|---|---|
| Write a stale Dockerfile | `decision: block` with `python:3.10-slim -> python:3.15-slim`, `postgres:14-alpine -> postgres:19-alpine` |
| Edit one line | only the edited line is reported |
| Relative path, up-to-date file, non-manifest file | correct; non-manifest files return in about 50 ms |
| Context mode / `FRESHPIN_HOOK=off` / malformed input / offline | all behave as designed; the hook always exits 0 |
| Skill launcher on macOS `/usr/bin/python3` (3.9.6) | resolves live |

## Limits of this validation

- The A/B eval covers **two models** (`claude-sonnet-5-5` and `claude-haiku-5-5`) and two scaffolding tasks, with 3 runs per arm. Graders encode the versions that were current on 2026-11-30 and must be refreshed (see `evals/README.md`).
- Windows is tested by CI and by the checklist, not by the A/B eval, which ran on macOS.
- Accuracy checks a fixed list of popular packages, not the long tail.
- The corpus "outdated" counts are freshpin's own policy applied to real repositories. Correctness was checked on a 60-finding sample in 0.1, not on every finding.
