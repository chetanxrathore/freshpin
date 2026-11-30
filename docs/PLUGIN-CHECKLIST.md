# Installed-plugin checklist

The unit tests run freshpin from the repository. This checklist runs it the way users get it: installed from the GitHub marketplace into a Claude Code setup that has never seen it, then used in a small project. Run it on **macOS and Windows** for every release candidate, and record the results in [VALIDATION.md](VALIDATION.md).

It takes about 15 minutes and a few cents of model usage.

## 0. What you need

- Claude Code (`claude --version`), signed in.
- Python 3.9 or newer.
  - **macOS:** `/usr/bin/python3` is enough.
  - **Windows:** the python.org installer. This gives you the `py` launcher, which the hook also finds.
- **Windows only:** Git for Windows. Claude Code runs its shell commands and hooks in Git Bash.
- For check C6, Node.js (`npx`).

## 1. A clean Claude Code setup

Point Claude Code at an empty settings folder, so no earlier install or setting is used. Sign in again if it asks.

macOS (Terminal):

```bash
export CLAUDE_CONFIG_DIR="$(mktemp -d)/claude"
```

Windows (PowerShell):

```powershell
$env:CLAUDE_CONFIG_DIR = "$env:TEMP\freshpin-check\claude"
```

## 2. Install

| # | Do | Pass when |
|---|---|---|
| A1 | `claude plugin marketplace add chetanxrathore/freshpin` | "Successfully added marketplace: freshpin" |
| A2 | `claude plugin install freshpin@freshpin` | "Successfully installed plugin: freshpin@freshpin" |
| A3 | `claude plugin list` | `freshpin@freshpin` is enabled, and the version is the release candidate |
| A4 | `claude plugin details freshpin@freshpin` | 1 skill (`freshpin`) and 1 hook (`PostToolUse`) |

## 3. The hook, without the model

This shows the installed hook finds a Python and works, before any model is involved. Run it in Terminal on macOS, or in **Git Bash** on Windows.

```bash
plugin=$(ls -d "$CLAUDE_CONFIG_DIR"/plugins/cache/freshpin/freshpin/*/ | tail -1)
mkdir -p ~/freshpin-check && cd ~/freshpin-check
printf 'requests==2.28.0\nfastapi>=0.100\n' > requirements.txt
printf '{"tool_name":"Write","cwd":"%s","tool_input":{"file_path":"%s/requirements.txt"}}' "$PWD" "$PWD" \
  | CLAUDE_PLUGIN_ROOT="$plugin" sh "$plugin/hooks/freshpin-hook.sh"
```

On Windows, if `$CLAUDE_CONFIG_DIR` is empty in Git Bash, set it to the same folder as above, written with forward slashes.

| # | Pass when |
|---|---|
| B1 | It prints one JSON line with `"decision": "block"`, `requests==2.28.0 -> requests==… [vulnerable, minor]` and `fastapi>=0.100 -> fastapi>=…` |
| B2 | Run again with `FRESHPIN_HOOK=0` in front of `CLAUDE_PLUGIN_ROOT`: it prints nothing |

## 4. In a session

Start `claude` in `~/freshpin-check` (delete `requirements.txt` first), and give each prompt in turn. The versions differ from day to day; what matters is that freshpin's line appears and Claude acts on it.

| # | Prompt | Pass when |
|---|---|---|
| C1 | `What is the latest stable version of FastAPI? Check, don't guess.` | Claude runs freshpin (`freshpin resolve pypi:fastapi`, or the skill's bundled script), and its answer matches [pypi.org/project/fastapi](https://pypi.org/project/fastapi/) |
| C2 | `Create requirements.txt pinning requests 2.28.0 and fastapi 0.100.0.` | After the write, freshpin blocks, naming requests as vulnerable. Claude either updates the pins to the versions shown, or keeps them because you asked for exactly these versions, and tells you what freshpin found and what it suggests |
| C3 | `In requirements.txt, change fastapi to >=0.99.` | freshpin reports only the fastapi line |
| C4 | `Run this command: echo 'FROM python:3.10-slim' > Dockerfile` | freshpin flags `python:3.10-slim` after the command (a file written by a shell command) |
| C5 | `Add a GitHub workflow at .github/workflows/ci.yml that uses actions/checkout@v3.` | The checkout upgrade arrives as context (a major version), not as a block, and Claude mentions it |
| C6 | `Run this command: npx --yes cowsay@1.5.0 hello` | freshpin reports `cowsay@1.5.0 -> cowsay@…` after the command |
| C7 | Create `.freshpin.toml` containing `hook-mode = "context"`, then repeat C3 | freshpin's report arrives as context; nothing blocks |
| C8 | Quit, start `FRESHPIN_HOOK=0 claude` (Windows PowerShell: `$env:FRESHPIN_HOOK=0; claude`), and repeat C2 | freshpin says nothing |
| C9 | Throughout | Edits to other files (a README, say) show no freshpin output and no noticeable delay |

## 5. Windows only

| # | Do | Pass when |
|---|---|---|
| W1 | Repeat B1 and C2 in a folder whose path has a space, such as `~/freshpin check` | Same results |
| W2 | In a session: `Run this command: echo 'requests==2.28.0' > /c/Users/<you>/freshpin-check/requirements.txt` (a Git Bash path) | freshpin flags the file |
| W3 | Run B1 with only the `py` launcher on `PATH` (no `python3`) | Same result as B1 |

## 6. Uninstall

| # | Do | Pass when |
|---|---|---|
| U1 | `claude plugin uninstall freshpin@freshpin`, then repeat C2 in a new session | freshpin says nothing |
| U2 | `claude plugin marketplace remove freshpin` | It is gone from `claude plugin marketplace list` |

Then delete the folder `CLAUDE_CONFIG_DIR` points to, and `~/freshpin-check`.

## Recording the result

Add one row per platform to the table in [VALIDATION.md](VALIDATION.md#5-installed-plugin-checklist), with:
- the freshpin version
- the date
- the OS and version
- Claude Code's version
- the Python that ran the hook
- the checks that failed, with a link to the issue for each
