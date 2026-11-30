#!/usr/bin/env python3
"""Claude Code ``PostToolUse`` hook: catch stale versions the moment they are written.

Wire-up (see ``hooks/hooks.json``): runs after ``Write``/``Edit``/``MultiEdit`` and ``Bash``.
When a manifest, workflow or Dockerfile was just written - by an edit tool, or by a shell
command such as ``cat > Dockerfile <<EOF`` or ``npm install react@18`` - it audits what was
written, and hands Claude a compact list of ``file:line | current -> suggested`` fixes.
Packages a command runs or installs without a manifest (``pip install x==1.0``,
``npx pkg@1.2.3``, ``uvx tool==1.0``) are checked too.

What blocks (see ``Finding.urgent``): versions that don't exist, were withdrawn, have
known vulnerabilities or are end-of-life, and upgrades within the current major version.
Major-version upgrades alone are passed on as context, since they need a judgement call.

Design rules:

* It never breaks the agent loop: any unexpected problem exits 0 silently
  (set ``FRESHPIN_HOOK_DEBUG=1`` to see errors on stderr).
* It is fast: non-matching files return before freshpin is even imported, lookups are
  cached for 6h and run concurrently.
* For ``Edit``/``MultiEdit`` only the lines containing the new text are reported, so an
  intentional old pin elsewhere in the file does not nag on every edit.

Settings come from the project's ``.freshpin.toml`` or ``[tool.freshpin]`` (level, min-age,
ignore, exclude, floor-check, vuln-check, hook-mode); see ``freshpin/config.py``.

Environment (wins over the settings file):
  FRESHPIN_HOOK=off          disable the hook
  FRESHPIN_HOOK_MODE=context never block: add everything as context
  FRESHPIN_HOOK_MODE=strict  block on every finding, major upgrades included
  FRESHPIN_MIN_AGE=7d        release-age cooldown
  FRESHPIN_HOOK_TIMEOUT=4    per-request HTTP timeout in seconds
  FRESHPIN_OFFLINE=1         use cached data only
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, TextIO

HOOK_DIR = Path(__file__).resolve().parent
_CANDIDATE_RE = re.compile(
    r"(?:^pyproject\.toml|requirements.*\.(?:txt|in)|^package\.json|^Cargo\.toml|\.ya?ml"
    r"|^dockerfile.*|\.dockerfile|^containerfile.*|\.containerfile)$",
    re.IGNORECASE,
)
_OFF = {"0", "off", "false", "no", "disable", "disabled"}
FOOTER = (
    "Update these to the versions shown before continuing (confirm with "
    "`freshpin resolve <ecosystem>:<name>` if unsure). If an older version is genuinely "
    "required, keep it, add a `# freshpin: ignore` comment on that line where the format "
    "allows comments, and tell the user why."
)
# Nothing to fix, but an exact pin could not be confirmed: said as context, never blocking.
ADVISORY_FOOTER = (
    "freshpin could not confirm the versions listed as unverified. Check them with "
    "`freshpin resolve <ecosystem>:<name>` before relying on them."
)
# Only major-version upgrades: context, never blocking.
OPTIONAL_FOOTER = (
    "These are major-version upgrades and may need code changes. Apply them if the user "
    "wants the project upgraded; otherwise mention them and carry on."
)
FOOTERS = {
    "fix": FOOTER,
    "fix-context": FOOTER,
    "optional": OPTIONAL_FOOTER,
    "unverified": ADVISORY_FOOTER,
}
Audit = tuple[str, str]  # (message, kind): only "fix" blocks


def plugin_root() -> Path:
    return Path(os.environ.get("CLAUDE_PLUGIN_ROOT") or HOOK_DIR.parent)


def _import_freshpin() -> bool:
    """Make ``freshpin`` importable, preferring the copy bundled with the plugin."""
    src = plugin_root() / "src"
    if (src / "freshpin" / "__init__.py").is_file() and str(src) not in sys.path:
        sys.path.insert(0, str(src))
    try:
        import freshpin.auditors  # noqa: F401
    except ImportError:
        return False
    return True


def changed_lines(path: Path, tool_name: str, tool_input: Mapping[str, Any]) -> set[int] | None:
    """Line numbers touched by an Edit/MultiEdit (``None`` means the whole file)."""
    snippets: list[str] = []
    if isinstance(tool_input.get("new_string"), str):
        snippets.append(tool_input["new_string"])
    edits = tool_input.get("edits")
    if isinstance(edits, list):
        snippets.extend(
            e["new_string"]
            for e in edits
            if isinstance(e, dict) and isinstance(e.get("new_string"), str)
        )
    if tool_name == "Write" or not snippets:
        return None
    wanted = {
        line.strip()
        for snippet in snippets
        for line in snippet.splitlines()
        if len(line.strip()) >= 3 and re.search(r"[A-Za-z0-9]", line)
    }
    if not wanted:
        return set()
    file_lines = path.read_text(encoding="utf-8").splitlines()
    return {
        i
        for i, line in enumerate(file_lines, start=1)
        if any(w in line or (line.strip() and line.strip() in w) for w in wanted)
    }


_REDIRECT_RE = re.compile(r"(?<![<>=&\d])(?:\d?>>?|&>)(?!=)\s*([^\s;&|<>()]+)")
_TEE_RE = re.compile(r"\btee\s+(?:-a\s+)?([^\s;&|<>()]+)")
_HEREDOC_RE = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
_CD_RE = re.compile(r"^\s*cd\s+([^\s;&|]+)")
_INSTALL_RE = re.compile(
    r"\b(?:(npm|pnpm|yarn|bun)\s+(?:i|install|add)|(uv|poetry|pdm)\s+add|(cargo)\s+add)\b([^;&|\n]*)"
)
_INSTALL_MANIFESTS = {
    "npm": "package.json",
    "pnpm": "package.json",
    "yarn": "package.json",
    "bun": "package.json",
    "uv": "pyproject.toml",
    "poetry": "pyproject.toml",
    "pdm": "pyproject.toml",
    "cargo": "Cargo.toml",
}
BASH_HINT_RE = re.compile(r">|\btee\b|\b(?:install|add|npx|bunx|uvx|dlx|exec|run)\b")
# Commands that run or install a package without touching a manifest.
_PIP_RE = re.compile(r"(?:^|\s)(?:python3?\s+-m\s+)?(?:uv\s+)?pip3?\s+install\s+(.*)")
_NPX_RE = re.compile(r"(?:^|\s)(?:npx|bunx|pnpm\s+dlx|yarn\s+dlx|npm\s+exec)\s+(.*)")
_UVX_RE = re.compile(r"(?:^|\s)(?:uvx|uv\s+tool\s+(?:run|install)|pipx\s+(?:run|install))\s+(.*)")
_OPTIONS_WITH_VALUE = {
    "-r",
    "-c",
    "-e",
    "--requirement",
    "--constraint",
    "--editable",
    "-i",
    "--index-url",
    "--extra-index-url",
    "-f",
    "--find-links",
    "--python",
    "--target",
    "-t",
    "--prefix",
    "--root",
    "--with",
    "-w",
    "--python-version",
}


def _package_name(token: str) -> str:
    """``react@18`` -> ``react``; ``@types/node@20`` -> ``@types/node``; ``a>=1`` -> ``a``."""
    token = token.strip("'\"")
    if token.startswith("@"):
        head, _, _ = token[1:].partition("@")
        return "@" + head
    return re.split(r"[@=<>~!\[;]", token, maxsplit=1)[0]


_MSYS_DRIVE_RE = re.compile(r"^/(?:cygdrive/)?([a-zA-Z])(?=/|$)")


def shell_path(raw: str, here: Path, *, windows: bool = os.name == "nt") -> Path:
    """A path from a shell command, relative to ``here``, as the file system knows it.

    On Windows, Claude Code runs commands in Git Bash, where ``C:\\proj`` is written
    ``/c/proj``; that form is translated back. Joining with ``/`` keeps an absolute path.
    """
    raw = raw.strip("'\"")
    if windows:
        raw = _MSYS_DRIVE_RE.sub(lambda m: m.group(1).upper() + ":", raw)
    return here / Path(raw).expanduser()


def bash_targets(command: str, cwd: Path) -> tuple[list[Path], dict[Path, set[str]]]:
    """Files a shell command writes, and manifests an install command edits (with names).

    Heredoc bodies are skipped, so ``fastapi>=0.165`` inside ``cat <<EOF`` is not mistaken
    for a redirect. ``cd`` prefixes are followed so relative paths resolve correctly.
    """
    written: list[Path] = []
    installs: dict[Path, set[str]] = {}
    here = cwd
    heredoc_end: str | None = None
    for line in command.splitlines():
        if heredoc_end is not None:
            if line.strip() == heredoc_end:
                heredoc_end = None
            continue
        for segment in re.split(r"&&|\|\||;", line):
            cd = _CD_RE.match(segment)
            if cd:
                here = shell_path(cd.group(1), here)
                continue
            for match in (*_REDIRECT_RE.finditer(segment), *_TEE_RE.finditer(segment)):
                raw = match.group(1).strip("'\"")
                if raw.startswith("/dev/") or not raw:
                    continue
                written.append(shell_path(raw, here))
            for match in _INSTALL_RE.finditer(segment):
                tool = match.group(1) or match.group(2) or match.group(3)
                names = {
                    _package_name(tok)
                    for tok in match.group(4).split()
                    if tok and not tok.startswith("-")
                }
                names.discard("")
                if names:
                    installs.setdefault(here / _INSTALL_MANIFESTS[tool], set()).update(names)
        doc = _HEREDOC_RE.search(line)
        if doc:
            heredoc_end = doc.group(2)
    return list(dict.fromkeys(written)), installs


def audit_in_process(path: Path, lines: set[int] | None, cwd: Path) -> Audit | None:
    if lines is not None and not lines:
        return None
    return audit_many([path], cwd, None if lines is None else (lambda ref: ref.line in lines))


def audit_many(
    paths: list[Path],
    cwd: Path,
    line_filter: Callable[[Any], bool] | None,
    extra_refs: Sequence[Any] = (),
) -> Audit | None:
    """The agent-format report and its kind (see ``report.format_hook``)."""
    from freshpin.auditors import audit_paths
    from freshpin.cache import Cache
    from freshpin.registries import HttpClient, Resolver
    from freshpin.report import format_hook

    config = settings(cwd)
    timeout = float(os.environ.get("FRESHPIN_HOOK_TIMEOUT") or 4)
    own_min_age = not os.environ.get("FRESHPIN_MIN_AGE")  # the environment wins over the file
    resolver = Resolver(
        http=HttpClient(timeout=timeout, retries=1),
        cache=Cache(),
        offline=os.environ.get("FRESHPIN_OFFLINE", "").lower() in ("1", "true", "yes"),
        min_age=config.min_age if own_min_age else None,
        min_ages=config.min_ages() if own_min_age else None,
    )
    report = audit_paths(
        paths,
        resolver,
        base=cwd,
        line_filter=line_filter,
        extra_refs=list(extra_refs),
        level=config.level or "minor",
        levels=config.levels(),
        ignore=config.ignore,
        exclude=config.exclude,
        check_floors=config.floor_check is not False,
        check_vulns=config.vuln_check is not False,
    )
    report.findings = [_missing_package(f) for f in report.findings]
    mode = hook_mode(config)
    found = format_hook(report, strict=mode == "strict")
    if found is not None and mode == "context" and found[1] == "fix":
        return found[0], "fix-context"
    return found


def settings(cwd: Path) -> Any:
    """The project's freshpin settings; a broken file is ignored, never fatal here."""
    from freshpin.config import Config, ConfigError, discover

    try:
        return discover(cwd)
    except ConfigError as exc:
        if os.environ.get("FRESHPIN_HOOK_DEBUG"):
            print(f"freshpin hook: ignoring settings: {exc}", file=sys.stderr)
        return Config()


def hook_mode(config: Any = None) -> str:
    """``FRESHPIN_HOOK_MODE``, else the settings file's ``hook-mode``, else ``tiered``."""
    mode = os.environ.get("FRESHPIN_HOOK_MODE", "").lower()
    if mode in ("tiered", "strict", "context"):
        return mode
    return getattr(config, "hook_mode", None) or "tiered"


def _missing_package(finding: Any) -> Any:
    """A package a shell command named that its registry doesn't know was most likely
    made up (hallucinated ``npx`` packages are a known supply-chain risk): ``missing``."""
    from dataclasses import replace

    if finding.ref.section != "command" or finding.status != "error":
        return finding
    match = re.search(r"not found on (\w+)", finding.note)
    if not match:
        return finding
    registry = {"pypi": "PyPI", "npm": "npm", "crates": "crates.io"}.get(match.group(1), "?")
    note = f"{finding.ref.display_name} does not exist on {registry}"
    return replace(finding, status="missing", note=note, suggested=None, target=None)


def _positionals(args: str) -> list[str]:
    """Arguments that aren't options (or an option's value); stops at shell syntax."""
    tokens = args.split()
    out: list[str] = []
    skip = False
    for token in tokens:
        token = token.strip("'\"")
        if skip:
            skip = False
            continue
        if token in _OPTIONS_WITH_VALUE:
            skip = True
            continue
        if not token or token.startswith("-") or token.startswith((">", "<", "|", "&")):
            continue
        out.append(token)
    return out


def _option_value(args: str, *names: str) -> list[str]:
    tokens = [t.strip("'\"") for t in args.split()]
    values = []
    for i, token in enumerate(tokens):
        for name in names:
            if token == name and i + 1 < len(tokens):
                values.append(tokens[i + 1])
            elif token.startswith(name + "="):
                values.append(token[len(name) + 1 :])
    return values


def command_refs(command: str) -> list[Any]:
    """Packages a shell command runs or installs without a manifest, as dependency refs.

    ``pip install x==1.0`` and ``uv pip install``; ``npx``, ``bunx``, ``pnpm dlx``,
    ``yarn dlx`` and ``npm exec`` with ``pkg@1.2.3``; ``uvx``, ``uv tool run/install`` and
    ``pipx run/install`` with ``pkg==1.0`` or ``pkg@1.0``. Names without a version are
    checked for existence only. Paths, URLs and requirement files are left alone.
    """
    from freshpin.auditors.base import DependencyRef
    from freshpin.auditors.pyproject import parse_requirement
    from freshpin.registries.pypi import PyPIRegistry

    refs: list[Any] = []
    seen: set[tuple[str, str, str]] = set()

    def add(ecosystem: str, name: str, spec: str, display: str, template: str) -> None:
        key = (ecosystem, name, spec)
        if name and key not in seen:
            seen.add(key)
            refs.append(
                DependencyRef(
                    file=Path("command"),
                    line=len(refs) + 1,
                    ecosystem=ecosystem,
                    name=name,
                    spec=spec,
                    kind="pep508" if ecosystem == "pypi" else "npm",
                    display_name=display,
                    template=template,
                    section="command",
                )
            )

    def python_package(token: str) -> None:
        if "/" in token or "://" in token or token.startswith(".") or token.endswith(".whl"):
            return
        if "@" in token and "==" not in token:  # uvx's "ruff@0.8.0" form
            name, _, version = token.partition("@")
            token = f"{name}=={version}" if version and version != "latest" else name
        parsed = parse_requirement(token)
        if parsed is None or parsed[3]:
            return
        name, extras, spec, _ = parsed
        add("pypi", PyPIRegistry().normalize(name), spec, name, f"{name}{extras}{{spec}}")

    def npm_package(token: str) -> None:
        if token.startswith((".", "/")) or "://" in token or token.startswith(("git+", "github:")):
            return
        head, sep, version = (
            token[1:].partition("@") if token.startswith("@") else token.partition("@")
        )
        name = ("@" + head) if token.startswith("@") else head
        if "/" in name and not name.startswith("@"):
            return  # a GitHub shorthand like owner/repo
        spec = version if sep and version not in ("", "latest") else ""
        add("npm", name, spec, name, f"{name}@{{spec}}")

    for line in command.splitlines():
        for segment in re.split(r"&&|\|\||;|\|", line):
            pip = _PIP_RE.search(segment)
            if pip:
                for token in _positionals(pip.group(1)):
                    python_package(token)
                continue
            npx = _NPX_RE.search(segment)
            if npx:
                packages = _option_value(npx.group(1), "-p", "--package")
                positional = _positionals(npx.group(1))
                for token in packages or positional[:1]:
                    npm_package(token)
                continue
            uvx = _UVX_RE.search(segment)
            if uvx:
                sources = _option_value(uvx.group(1), "--from", "--spec")
                positional = _positionals(uvx.group(1))
                for token in sources or positional[:1]:
                    python_package(token)
    return refs


def audit_bash(command: str, cwd: Path) -> Audit | None:
    """Audit what a shell command just wrote (whole files) or installed (named packages)."""
    from freshpin.auditors import detect_kind

    written, installs = bash_targets(command, cwd)
    files = [p for p in written if p.is_file() and detect_kind(p) is not None]
    manifests = {p: names for p, names in installs.items() if p.is_file()}
    whole = {p.resolve() for p in files}
    wanted = {p.resolve(): {n.lower() for n in names} for p, names in manifests.items()}

    def keep(ref: Any) -> bool:
        target = ref.file.resolve()
        if target in whole:
            return True
        names = wanted.get(target) or set()
        return ref.name.lower() in names or ref.display_name.lower() in names

    commands = command_refs(command)
    if not files and not manifests and not commands:
        return None
    return audit_many(list(dict.fromkeys([*files, *manifests])), cwd, keep, commands)


def audit_via_cli(path: Path) -> Audit | None:
    exe = shutil.which("freshpin")
    if exe is None:
        return None
    proc = subprocess.run(
        [exe, "audit", str(path), "--format", "agent", "--fail-on-outdated"],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        timeout=50,
        check=False,
    )
    if proc.returncode != 1 or not proc.stdout.strip():
        return None
    return proc.stdout.strip(), "fix-context" if hook_mode() == "context" else "fix"


def emit(audit: Audit, out: TextIO) -> None:
    message, kind = audit
    text = f"{message}\n{FOOTERS.get(kind, FOOTER)}"
    if kind != "fix":  # "fix-context" (hook-mode context), "optional" and "unverified"
        payload: dict[str, Any] = {
            "hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}
        }
    else:
        payload = {"decision": "block", "reason": text}
    out.write(json.dumps(payload) + "\n")


def run(stdin: TextIO, stdout: TextIO) -> int:
    if os.environ.get("FRESHPIN_HOOK", "").lower() in _OFF:
        return 0
    try:
        payload = json.load(stdin)
    except (ValueError, OSError):
        return 0
    if not isinstance(payload, dict):
        return 0
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return 0
    cwd = Path(payload.get("cwd") or Path.cwd())
    if payload.get("tool_name") == "Bash":
        command = tool_input.get("command")
        if not isinstance(command, str) or not BASH_HINT_RE.search(command):
            return 0  # fast path: the command cannot have written a manifest
        if not _import_freshpin():
            return 0
        message = audit_bash(command, cwd)
        if message:
            emit(message, stdout)
        return 0
    file_path = tool_input.get("file_path")
    if not isinstance(file_path, str) or not file_path:
        return 0
    path = Path(file_path)
    if not path.is_absolute():
        path = cwd / path
    if not _CANDIDATE_RE.search(path.name) or not path.is_file():
        return 0  # fast path: not a file freshpin understands

    if _import_freshpin():
        from freshpin.auditors import detect_kind

        if detect_kind(path) is None:
            return 0
        lines = changed_lines(path, str(payload.get("tool_name") or ""), tool_input)
        message = audit_in_process(path, lines, cwd)
    else:
        message = audit_via_cli(path)
    if message:
        emit(message, stdout)
    return 0


def main() -> int:
    try:
        # Claude Code sends UTF-8; Windows would otherwise decode with its ANSI code page.
        if isinstance(sys.stdin, io.TextIOWrapper):
            sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        return run(sys.stdin, sys.stdout)
    except Exception as exc:  # never break Claude's flow because of the hook
        if os.environ.get("FRESHPIN_HOOK_DEBUG"):
            print(f"freshpin hook error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 0


if __name__ == "__main__":
    sys.exit(main())
