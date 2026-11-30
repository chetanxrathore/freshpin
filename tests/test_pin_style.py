"""GitHub Actions suggestions follow the repository's pin style and lockfile."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from conftest import FakeHttp
from freshpin.auditors import audit_paths
from freshpin.auditors.base import evaluate
from freshpin.auditors.github_workflows import parse_workflow, pin_style
from freshpin.cache import Cache
from freshpin.registries import Resolver
from freshpin.registries.base import Resolution

SHA_A = "a" * 40
SHA_B = "b" * 40


def workflow(root: Path, body: str) -> Path:
    folder = root / ".github" / "workflows"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "ci.yml"
    path.write_text("jobs:\n  t:\n    steps:\n" + body)
    return path


def uses(*refs: str) -> str:
    return "".join(f"      - uses: {r}\n" for r in refs)


def test_pin_style_signals(tmp_path: Path) -> None:
    tags = workflow(tmp_path / "tags", uses("actions/checkout@v4", "actions/setup-node@v4"))
    assert pin_style(tags, parse_workflow(tags, tags.read_text())) == ""
    # third-party by SHA, actions/* by tag (GitHub's own advice): tags stay
    mixed = workflow(
        tmp_path / "mixed",
        uses("actions/checkout@v4", "actions/setup-node@v4", f"some/action@{SHA_A} # v1.2.0"),
    )
    assert pin_style(mixed, parse_workflow(mixed, mixed.read_text())) == ""
    mostly = workflow(
        tmp_path / "mostly",
        uses(f"actions/checkout@{SHA_A} # v4.2.2", f"x/y@{SHA_B} # v1.0.0", "actions/cache@v4"),
    )
    assert pin_style(mostly, parse_workflow(mostly, mostly.read_text())) == "sha"
    zizmor = workflow(tmp_path / "zizmor", uses("actions/checkout@v4"))
    (tmp_path / "zizmor" / ".github" / "zizmor.yml").write_text("rules: {}\n")
    assert pin_style(zizmor, []) == "sha"
    locked = workflow(tmp_path / "locked", uses("actions/checkout@v4"))
    (locked.parent / "actions.lock").write_text("version: v0.0.3\n")
    assert pin_style(locked, []) == "sha+lock"
    action = tmp_path / "action" / "action.yml"  # a composite action: no repository signals
    action.parent.mkdir()
    action.write_text("runs:\n  steps:\n" + uses("actions/checkout@v4"))
    assert pin_style(action, parse_workflow(action, action.read_text())) == ""
    (ref,) = parse_workflow(locked, locked.read_text())
    assert ref.pin_style == "sha+lock"


def test_suggestions_in_the_repository_style(tmp_path: Path) -> None:
    res = Resolution(
        "gha",
        "actions/checkout",
        "gha:actions/checkout",
        version="v5.0.0",
        details={"sha": SHA_B, "floating": ["v3", "v4", "v5"], "refs_complete": True},
    )
    locked = workflow(tmp_path, uses("actions/checkout@v3", "actions/checkout@v9"))
    (locked.parent / "actions.lock").write_text("version: v0.0.3\n")
    old, missing = parse_workflow(locked, locked.read_text())
    found = evaluate(old, res)
    assert (found.status, found.suggested) == ("outdated", f"actions/checkout@{SHA_B} # v5.0.0")
    assert found.note == (
        "this repository pins actions by commit SHA; then regenerate .github/workflows/actions.lock"
    )
    gone = evaluate(missing, res)
    assert (gone.status, gone.suggested) == ("missing", f"actions/checkout@{SHA_B} # v5.0.0")
    assert gone.note.endswith("then regenerate .github/workflows/actions.lock")


def test_audit_end_to_end(tmp_path: Path) -> None:
    path = workflow(tmp_path, uses("actions/checkout@v3"))
    (tmp_path / "zizmor.yml").write_text("rules: {}\n")
    resolver = Resolver(http=FakeHttp(), cache=Cache(enabled=False), min_age=0)
    (finding,) = audit_paths([path], resolver, today=date(2026, 11, 30)).findings
    assert finding.suggested is not None and finding.suggested.startswith("actions/checkout@")
    assert finding.suggested.endswith(" # v5.0.0") and "@v5 " not in finding.suggested
