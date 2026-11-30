# freshpin's stable interface

From 1.0.0, everything on this page follows [Semantic Versioning](https://semver.org): within 1.x it only grows. Until then, 0.4 is the preview of this contract, so please open an issue if something here should change before 1.0.

Tests hold the code to this page: [`tests/test_contract.py`](../tests/test_contract.py) checks real output against the JSON schemas, the agent line grammar and the exit codes.

## What is stable

### Commands, flags and exit codes

`freshpin resolve`, `freshpin audit`, `freshpin cache-clear` and `freshpin ecosystems`, with every flag their `--help` lists.

| Exit code | Meaning |
|---|---|
| `0` | Done. For `audit`, findings don't change this unless `--fail-on-outdated` is given. |
| `1` | `audit --fail-on-outdated` found something to fix (`outdated`, `missing`, `yanked` or `vulnerable`), or a `resolve` lookup failed. |
| `2` | Usage error: an unknown flag, audit paths none of which exist, or an invalid settings file. |

### JSON

`audit --json` and `resolve --json` write one JSON document each, described by [`schema/audit-v1.json`](schema/audit-v1.json) and [`schema/resolve-v1.json`](schema/resolve-v1.json) (JSON Schema 2020-12). Both carry `schema_version` (now `1`) and `freshpin_version`.

- **Fields are only ever added.** No field is removed, renamed or given a new meaning while `schema_version` stays the same. Ignore fields you don't know.
- **New `status` values can appear** in a minor release, as `missing`, `yanked` and `vulnerable` did. To decide whether a declaration needs a change, use the `flagged` field, which covers every status that does.
- **`schema_version` changes only in a major release**, and only when a field has to change incompatibly.
- In `resolve --json`, the `details` keys listed in the schema are stable. Other keys are informative and may change.

### Agent output

`--format agent` and the hook write lines in this form:

```text
<file>:<line> | <current> -> <fix> [<status>, <bump>] <note>
```

- `<fix>` is the declaration to write, or `no fix yet` (a vulnerable pin with no newer release) or `remove it` (a package that doesn't exist).
- The brackets hold the status for anything other than `outdated`, then the bump size when there is one: `[minor]`, `[missing]`, `[vulnerable, patch]`. They are left out when both are empty.
- The first line is a header: `freshpin: N outdated of M checked - …`, `freshpin: N to fix of M checked (…) - …` or `freshpin: OK - M checked, none outdated.`
- Lines starting with `unverified:` name what freshpin couldn't check, and lines starting with `error:` report problems with files or services.
- **The `<note>` text is not part of the contract.** Its wording improves from release to release; don't parse it.

### The hook

- **Payload:** `{"decision": "block", "reason": …}` when Claude should fix something before moving on, and `{"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": …}}` otherwise. Nothing is written when there is nothing to say.
- **What blocks:** `missing`, `yanked` and `vulnerable` findings, end-of-life runtimes, databases and images, and upgrades within the current major version. Major-version upgrades alone are context. `hook-mode` (`tiered`, `strict`, `context`) changes this as documented.
- **It never breaks the agent loop:** on any internal error it exits 0 with no output.

### Settings and environment variables

- **The settings file:** `.freshpin.toml` or `[tool.freshpin]`, with the keys `level`, `min-age`, `ignore`, `exclude`, `floor-check`, `vuln-check`, `hook-mode` and `ecosystems.<name>.level` / `.min-age`. It is found and combined as the README describes.
- **Environment variables:** `FRESHPIN_CACHE_DIR`, `FRESHPIN_CACHE_TTL`, `FRESHPIN_MIN_AGE`, `FRESHPIN_OFFLINE`, `FRESHPIN_HOOK`, `FRESHPIN_HOOK_MODE`, `FRESHPIN_HOOK_TIMEOUT`, `FRESHPIN_HOOK_DEBUG`, `GITHUB_TOKEN` and `GH_TOKEN`.
- **Precedence:** command-line flags, then environment variables, then the settings file, then defaults.

## What is not stable

- **Which version is recommended.** Registries change every day, and better data or policy (a more accurate release date, a fixed version comparison) is a bug fix, not a breaking change.
- **Note wording and the human `table` format.**
- **The Python API.** `import freshpin` works, but its modules are internal; use the CLI or the JSON.
- **The cache file**, which is discarded and rebuilt whenever its format changes.

## Deprecation policy

- A flag, setting, environment variable or JSON field that has to go is **deprecated first**. It keeps working and prints a warning to stderr for at least one minor release, and the changelog says so.
- **Nothing is removed within 1.x.** Removals wait for 2.0.

## Platforms

- **Python 3.9 to 3.15.** Python 3.9 stays supported while macOS ships it as `/usr/bin/python3`, because Claude Code's sandbox can only start that interpreter on many Macs. Dropping a Python version happens in a minor release and is announced in the changelog first.
- **Linux, macOS and Windows.** On Windows, the hook runs through Git Bash, which Claude Code uses there.
