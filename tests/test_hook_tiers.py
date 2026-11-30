"""The hook blocks only on what needs a change now; shell commands are audited too."""

from __future__ import annotations

import importlib.util
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from conftest import FakeHttp
from freshpin.auditors import AuditReport
from freshpin.auditors.base import DependencyRef, Finding
from freshpin.report import format_hook
from test_hook import call

_SPEC = importlib.util.spec_from_file_location(
    "freshpin_hook_tiers",
    Path(__file__).resolve().parent.parent / "hooks" / "check_written_file.py",
)
assert _SPEC is not None and _SPEC.loader is not None
hook = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(hook)


def finding(status: str, bump: str | None = None, *, eol: bool = False, line: int = 1) -> Finding:
    ref = DependencyRef(
        file=Path("requirements.txt"),
        line=line,
        ecosystem="pypi",
        name="x",
        spec="==1.0",
        kind="pep508",
        display_name="x",
        template="x{spec}",
    )
    return Finding(ref, status, latest="2.0", suggested="x==2.0", bump=bump, eol=eol)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("status", "bump", "eol", "urgent"),
    [
        ("missing", None, False, True),
        ("yanked", "major", False, True),
        ("vulnerable", "major", False, True),
        ("outdated", "minor", False, True),
        ("outdated", "patch", False, True),
        ("outdated", "major", False, False),  # a judgement call: context
        ("outdated", "major", True, True),  # end-of-life: must move
        ("ok", None, False, False),
    ],
)
def test_what_is_urgent(status: str, bump: str | None, eol: bool, urgent: bool) -> None:
    assert finding(status, bump, eol=eol).urgent is urgent


def test_format_hook_tiers() -> None:
    mixed = AuditReport(findings=[finding("missing", line=1), finding("outdated", "major", line=2)])
    text, kind = format_hook(mixed) or ("", "")
    assert kind == "fix"
    lines = text.splitlines()
    assert lines[0] == "freshpin: 1 to fix of 2 checked (1 missing) - use the versions shown:"
    assert lines[2] == "Optional major-version upgrades (apply them if the project is ready):"
    assert lines[3].startswith("requirements.txt:2 | x==1.0 -> x==2.0 [major]")

    major_only = AuditReport(findings=[finding("outdated", "major"), finding("ok")])
    text, kind = format_hook(major_only) or ("", "")
    assert kind == "optional"
    assert text.splitlines()[0] == (
        "freshpin: 1 major-version upgrade available of 2 checked (optional):"
    )
    assert (format_hook(major_only, strict=True) or ("", ""))[1] == "fix"
    assert format_hook(AuditReport(findings=[finding("ok")])) is None


def tokens(command: str) -> list[tuple[str, str, str]]:
    return [(r.ecosystem, r.name, r.spec) for r in hook.command_refs(command)]


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (
            "pip install requests==2.0.0 'flask[async]>=2' -r reqs.txt ./local -e . && ls",
            [("pypi", "requests", "==2.0.0"), ("pypi", "flask", ">=2")],
        ),
        ("python -m pip install --upgrade Django==4.2", [("pypi", "django", "==4.2")]),
        ("uv pip install numpy==2.0.0 --python 3.12", [("pypi", "numpy", "==2.0.0")]),
        ("npx -y create-next-app@14.2.3 my-app --ts", [("npm", "create-next-app", "14.2.3")]),
        ("npx --package=@scope/tool@2.0.0 tool", [("npm", "@scope/tool", "2.0.0")]),
        ("pnpm dlx vite@latest", [("npm", "vite", "")]),
        ("bunx react-codeshift", [("npm", "react-codeshift", "")]),
        ("npx owner/repo", []),  # a GitHub shorthand, not an npm package
        ("uvx ruff@0.8.0 check .", [("pypi", "ruff", "==0.8.0")]),
        ("uvx --from black==24.1.0 black .", [("pypi", "black", "==24.1.0")]),
        ("pipx run poetry==1.8.0 --version", [("pypi", "poetry", "==1.8.0")]),
        ("pip list; npm test", []),
    ],
)
def test_command_refs(command: str, expected: list[tuple[str, str, str]]) -> None:
    assert tokens(command) == expected


@pytest.fixture
def world(patch_http: Callable[..., FakeHttp]) -> FakeHttp:
    return patch_http()


def bash(command: str, cwd: Path) -> dict[str, Any]:
    return {
        "session_id": "s",
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "cwd": str(cwd),
        "tool_input": {"command": command},
        "tool_response": {"stdout": ""},
    }


def test_shell_commands_are_audited(
    world: FakeHttp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, out = call(bash("npx made-up-package@1.0.0 init", tmp_path))
    assert out is not None and out["decision"] == "block"
    assert (
        "command:1 | made-up-package@1.0.0 -> remove it [missing]"
        " made-up-package does not exist on npm" in out["reason"]
    )
    _, out = call(bash("pip install requests==2.28.0", tmp_path))
    assert out is not None and out["decision"] == "block"  # a minor upgrade: just do it
    assert "requests==2.28.0 -> requests==2.32.5 [minor]" in out["reason"]
    _, out = call(bash("pip install django==4.2", tmp_path))
    assert out is not None and "decision" not in out  # a major upgrade: context
    monkeypatch.setenv("FRESHPIN_HOOK_MODE", "strict")
    _, out = call(bash("pip install django==4.2", tmp_path))
    assert out is not None and out["decision"] == "block"
    assert call(bash("pip install requests==2.32.5", tmp_path)) == (0, None)


def test_shell_commands_use_the_project_runtime(
    patch_http: Callable[..., FakeHttp], tmp_path: Path
) -> None:
    from conftest import world as routes_world

    def release(rp: str) -> list[dict[str, Any]]:
        return [{"filename": "x.tar.gz", "requires_python": rp}]

    routes = routes_world()
    routes["https://pypi.org/pypi/fastapi/json"] = {
        "info": {"version": "0.165.0"},
        "releases": {
            "0.100.0": release(">=3.7"),
            "0.128.8": release(">=3.9"),
            "0.165.0": release(">=3.11"),
        },
    }
    patch_http(routes)
    (tmp_path / "pyproject.toml").write_text('[project]\nrequires-python = ">=3.9"\n')
    _, out = call(bash("pip install fastapi==0.100.0", tmp_path))
    assert out is not None and "fastapi==0.100.0 -> fastapi==0.128.8 [minor]" in out["reason"]
