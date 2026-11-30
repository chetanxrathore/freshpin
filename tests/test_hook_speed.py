"""The hook's speed budget (ROADMAP T2), checked on every CI platform.

Claude waits for the hook after every edit, so a slow hook makes every session slower.
These run the real hook in a fresh process, Python start-up included, with the cache
already warm, which is the common case: lookups are cached for 6 hours.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from conftest import FIXTURES, FakeHttp
from test_hook import HOOK_PATH, ROOT, SH, hook, write_payload

# Seconds for one hook run, measured as the best of three. On a 2024 laptop a manifest
# takes about 0.1 s and another file 0.03 s; CI machines, Windows in particular, start
# processes far more slowly, and these budgets leave room for that.
MANIFEST_BUDGET = 2.0  # audit a typical pyproject.toml: one edited line, or the whole file
OTHER_FILE_BUDGET = 1.0  # a file freshpin doesn't read: freshpin is never imported


def best_of_three(
    argv: list[str], payload: dict[str, Any], env: dict[str, str]
) -> tuple[float, str]:
    times, out = [], ""
    for _ in range(3):
        start = time.perf_counter()
        proc = subprocess.run(
            argv,
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
            check=False,
        )
        times.append(time.perf_counter() - start)
        assert proc.returncode == 0, proc.stderr
        out = proc.stdout
    return min(times), out


@pytest.fixture
def warm(
    patch_http: Callable[..., FakeHttp], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, dict[str, str]]:
    """A copy of the stale project, a cache warmed by auditing it, and the hook's
    environment, which keeps it offline so every answer has to come from the cache."""
    project = tmp_path / "proj"
    shutil.copytree(FIXTURES / "stale", project)
    cache_dir = tmp_path / "cache"
    monkeypatch.setenv("FRESHPIN_CACHE_DIR", str(cache_dir))
    monkeypatch.delenv("FRESHPIN_HOOK", raising=False)
    patch_http()
    assert answer(write(project)), "the warm-up run found nothing to report"
    env = {
        **os.environ,
        "FRESHPIN_CACHE_DIR": str(cache_dir),
        "FRESHPIN_OFFLINE": "1",
        "CLAUDE_PLUGIN_ROOT": str(ROOT),
    }
    return project, env


def write(project: Path) -> dict[str, Any]:
    return write_payload(project / "pyproject.toml")


def edit(project: Path) -> dict[str, Any]:
    return write_payload(
        project / "pyproject.toml",
        tool_name="Edit",
        old_string='"fastapi>=0.99.0",',
        new_string='"fastapi>=0.100.0",',
    )


def answer(payload: dict[str, Any]) -> str:
    out = io.StringIO()
    hook.run(io.StringIO(json.dumps(payload)), out)
    return out.getvalue()


@pytest.mark.parametrize("payload", [write, edit], ids=["whole file", "one edited line"])
def test_a_manifest_is_audited_within_budget(
    warm: tuple[Path, dict[str, str]], payload: Callable[[Path], dict[str, Any]]
) -> None:
    project, env = warm
    expected = answer(payload(project))
    seconds, out = best_of_three([sys.executable, str(HOOK_PATH)], payload(project), env)
    assert out == expected  # the same answer offline: the run did the whole audit, from cache
    assert seconds < MANIFEST_BUDGET, f"{seconds:.2f}s"


@pytest.mark.skipif(SH is None, reason="needs a POSIX shell (Git Bash on Windows)")
def test_the_launcher_stays_within_budget(warm: tuple[Path, dict[str, str]]) -> None:
    """Through freshpin-hook.sh, as Claude Code runs it: it starts Python twice."""
    project, env = warm
    launcher = str(ROOT / "hooks" / "freshpin-hook.sh")
    env = {**env, "PATH": str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")}
    seconds, out = best_of_three([str(SH), launcher], edit(project), env)
    assert out == answer(edit(project))
    assert seconds < MANIFEST_BUDGET, f"{seconds:.2f}s"


def test_other_files_take_the_fast_path(tmp_path: Path) -> None:
    readme = tmp_path / "README.md"
    readme.write_text("# hello\n")
    env = {**os.environ, "FRESHPIN_OFFLINE": "1", "CLAUDE_PLUGIN_ROOT": str(ROOT)}
    script = "import runpy, sys; runpy.run_path(sys.argv[1], run_name='__main__')"
    probe = [sys.executable, "-X", "importtime", "-c", script, str(HOOK_PATH)]
    proc = subprocess.run(
        probe,
        input=json.dumps(write_payload(readme)),
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.stdout == "" and "freshpin" not in proc.stderr  # nothing of freshpin loaded
    seconds, out = best_of_three([sys.executable, str(HOOK_PATH)], write_payload(readme), env)
    assert out == ""
    assert seconds < OTHER_FILE_BUDGET, f"{seconds:.2f}s"
