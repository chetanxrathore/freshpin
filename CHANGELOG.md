# Changelog

All notable changes to freshpin. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org); the stable interface is described in [docs/CONTRACT.md](docs/CONTRACT.md).

## [1.0.0rc1] - 2026-11-30

The release candidate for 1.0. If no correctness bug is reported for a week, it becomes 1.0.0 unchanged. Install it with `pip install --pre freshpin` or `uv tool install --prerelease allow freshpin`.

### Fixed

- **Windows:** the hook and the skill's launcher are now checked out with LF line endings even when Git converts text files to CRLF, which Git for Windows does by default. Bash can't run a script with CRLF endings, so the hook stayed silent.
- **Windows:** files that a shell command writes through a Git Bash path (`/c/Users/me/proj/requirements.txt`) are now found and checked.
- **Windows:** the hook reads Claude Code's input as UTF-8, and the CLI prints a replacement character instead of crashing when the console can't show one.
- **A suggested range now always fixes the finding.** `>1.0` now moves to `>=2.0`, where it used to become `>2.0`. Cargo `"0"` moves to `"0.1"` for 0.1.0, where the suggestion used to be `"0"` again. npm `0.x` becomes `^0.0.1` for 0.0.1, where it used to stay `0.x`. Property-based tests found all three.
- On Python 3.9 and 3.10, the settings file reader no longer ends a line at U+0085 or U+2028 inside a string.

### Added

- **A nightly workflow** checks freshpin's live answers against independent sources, and runs the property tests with 5,000 examples each.
- **Property-based tests** (Hypothesis) check version ordering against `packaging`, rewritten ranges, the TOML reader, and that no parser crashes on any input.
- CI fails if branch coverage drops below 95%.
- **A speed budget for the hook,** tested on Linux, macOS and Windows: a warm-cache audit of a manifest takes about 0.1 s on a laptop.
- **[docs/PLUGIN-CHECKLIST.md](docs/PLUGIN-CHECKLIST.md):** how to check the plugin installed from the marketplace on macOS and Windows.
- On GitHub, failed tests appear as annotations, which anyone can read.
- GitHub releases of release candidates and betas are marked as pre-releases.

### Changed

- The plugin manifests write a pre-release in SemVer (`1.0.0-rc.1`). The Python package uses PEP 440 (`1.0.0rc1`), and both name the same version.

## [0.4.0] - 2026-11-30

### Added

- **Settings file:** `.freshpin.toml`, or `[tool.freshpin]` in `pyproject.toml`, read by the CLI and the hook. It sets `level`, `min-age`, `ignore`, `exclude`, `floor-check`, `vuln-check` and `hook-mode`, with per-ecosystem `level` and `min-age`. `--config FILE` and `--no-config` choose another file or none.
- `--floor-check` and `--vuln-check`, to turn a check back on when the settings file turns it off.
- **A written contract:** [docs/CONTRACT.md](docs/CONTRACT.md) and JSON Schemas for `audit --json` and `resolve --json` in [docs/schema/](docs/schema/), checked by the tests.
- `schema_version` and `freshpin_version` in every JSON document.
- **Windows support:** the test suite runs on Windows in CI, and the hook and bundled launcher find their scripts and a Python there.

### Changed

- **Breaking:** `resolve --json` is now an object, `{"schema_version": 1, "freshpin_version": …, "results": [...]}`, instead of a bare list.
- Settings combine as: command-line flags, then environment variables, then the settings file, then defaults.

## [0.3.0] - 2026-11-30

### Added

- **Release-age cooldown:** a release younger than 3 days is never recommended (`--min-age`, `FRESHPIN_MIN_AGE`). Dates come from PyPI, crates.io, GitHub's release feed and deps.dev for npm. Runtime and database release cycles wait too.
- **Known vulnerabilities:** exact pins on PyPI, npm and crates.io are checked against OSV, and get the new status `vulnerable`. Fixes move forward on the pin's own release line, or to the newest release when that line is vulnerable too. Suggested versions are checked as well. `--no-vuln-check` turns this off.
- **Versions that fit the project:** suggestions respect `requires-python`, `engines.node` and `rust-version`. `resolve` reads them from the current directory, or from `--python`, `--node` and `--rust`.
- **Shell commands:** the hook checks packages that `pip install`, `uv pip install`, `npx`, `bunx`, `pnpm dlx`, `yarn dlx`, `npm exec`, `uvx`, `uv tool` and `pipx` run or install. A package that doesn't exist is reported as `missing`.
- **SHA-pinned workflows:** with `.github/workflows/actions.lock`, a zizmor config, or mostly SHA-pinned actions, suggestions are `@<sha> # vX.Y.Z`. A bare SHA from a recent release is traced back to its tag.

### Changed

- **The hook blocks only on what needs fixing now:** `missing`, `yanked`, `vulnerable`, end-of-life, and upgrades within the current major version. Major-version upgrades are passed on as context. `FRESHPIN_HOOK_MODE=strict` restores the old behaviour.
- Cache format 4. Older caches are discarded.

### Fixed

- PEP 440 implicit post-releases (`0.5.6-2` is `0.5.6.post2`) are no longer reported as missing.

## [0.2.0] - 2026-11-27

### Added

- **Missing and yanked pins:** exact pins are checked against the registry, with two new statuses, `missing` and `yanked` (PyPI and crates.io yanks, npm deprecations). Fixes stay on the pin's release line.
- Pins that may come from a private index or source are not checked against PyPI.
- `flagged` in every JSON finding, `unconfirmed` for pins that couldn't be checked live, and an `unverified:` line in agent output.
- The cache drops entries older than 30 days.

### Changed

- A GitHub Action ref that doesn't exist is reported as `missing` (it was `outdated`).
- Agent lines for missing and yanked pins carry the bump size (`[missing, minor]`).

## [0.1.0] - 2026-11-26

- First release: `freshpin resolve` and `freshpin audit` for PyPI, npm, crates.io, GitHub Actions and endoflife.date runtimes, databases and Docker images.
- Audits `pyproject.toml`, `requirements*.txt`, `package.json`, `Cargo.toml`, GitHub workflows, Dockerfiles and Compose files.
- A Claude Code plugin with a skill and a `PostToolUse` hook.
- No dependencies, no account or token, and Python 3.9 or newer.

[1.0.0rc1]: https://github.com/chetanxrathore/freshpin/compare/v0.4.0...v1.0.0rc1
[0.4.0]: https://github.com/chetanxrathore/freshpin/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/chetanxrathore/freshpin/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/chetanxrathore/freshpin/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/chetanxrathore/freshpin/releases/tag/v0.1.0
