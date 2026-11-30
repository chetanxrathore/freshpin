"""The stable interface (docs/CONTRACT.md): JSON schemas, agent lines and exit codes."""

from __future__ import annotations

import io
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from conftest import OSV_BATCH, FakeHttp, osv_answer, world
from freshpin.auditors.base import FLAGGED, STATUSES
from freshpin.cli import EXIT_FINDINGS, EXIT_OK, EXIT_USAGE, main

ROOT = Path(__file__).resolve().parent.parent
SCHEMAS = ROOT / "docs" / "schema"
STALE = Path(__file__).resolve().parent / "fixtures" / "stale"

# file:line | current -> fix [tags] note   (tags and note are optional)
AGENT_LINE = re.compile(
    r"^(?P<file>[^|]+):(?P<line>\d+) \| (?P<current>.+?) -> (?P<fix>.+?)"
    r"(?: \[(?P<tags>(?:outdated|missing|yanked|vulnerable|major|minor|patch)"
    r"(?:, (?:major|minor|patch))?)\])?(?: (?P<note>.+))?$"
)
HEADERS = (
    re.compile(r"^freshpin: \d+ outdated of \d+ checked - upgrade to the latest stable versions:$"),
    re.compile(r"^freshpin: \d+ to fix of \d+ checked \(.+\) - use the versions shown:$"),
    re.compile(r"^freshpin: OK - \d+ checked, none outdated\.$"),
)


def schema(name: str) -> dict[str, Any]:
    return json.loads((SCHEMAS / f"{name}-v1.json").read_text(encoding="utf-8"))


def validate(document: Any, name: str) -> None:
    jsonschema = pytest.importorskip("jsonschema")
    jsonschema.Draft202012Validator(schema(name)).validate(document)


@pytest.fixture
def patched(patch_http: Callable[..., FakeHttp]) -> FakeHttp:
    routes = world()
    routes[OSV_BATCH] = osv_answer({"pypi:requests@2.28.0": ["GHSA-test"]})
    return patch_http(routes)


def cli(*argv: str) -> tuple[int, str]:
    out = io.StringIO()
    return main([*argv, "--min-age", "0"], out=out), out.getvalue()


def test_schemas_match_the_code() -> None:
    audit = schema("audit")
    statuses = audit["$defs"]["finding"]["properties"]["status"]["enum"]
    assert set(statuses) == set(STATUSES)
    assert set(audit["properties"]["summary"]["required"]) == {"files", "checked", *STATUSES}
    assert set(FLAGGED) <= set(statuses)


def test_audit_json_follows_the_schema(patched: FakeHttp, tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text(
        "requests==2.28.0\nfastapi==0.999.0\npydantic==2.12.0\nflask\n"
    )
    for target in (STALE, tmp_path):
        code, out = cli("audit", str(target), "--json")
        document = json.loads(out)
        validate(document, "audit")
        assert document["schema_version"] == 1 and code == EXIT_OK
        assert {f["status"] for f in document["findings"]} - {"ok"}  # findings of interest


def test_resolve_json_follows_the_schema(patched: FakeHttp) -> None:
    _, out = cli(
        "resolve",
        "pypi:fastapi",
        "npm:@types/node",
        "crates:tokio",
        "gha:actions/checkout",
        "eol:postgres",
        "docker:redis",
        "pypi:does-not-exist",
        "nonsense",
        "--json",
    )
    document = json.loads(out)
    validate(document, "resolve")
    assert [r["query"] for r in document["results"]][-1] == "nonsense"


def test_agent_lines_follow_the_grammar(patched: FakeHttp, tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("requests==2.28.0\nfastapi==0.999.0\n")
    for target in (STALE, tmp_path):
        _, out = cli("audit", str(target), "-f", "agent")
        lines = out.splitlines()
        assert any(h.match(lines[0]) for h in HEADERS), lines[0]
        for line in lines[1:]:
            if line.startswith(("unverified: ", "error: ")):
                continue
            match = AGENT_LINE.match(line)
            assert match, line
            assert match.group("tags") is None or match.group("tags").split(", ")[0] in (
                *FLAGGED,
                "major",
                "minor",
                "patch",
            )


def test_exit_codes(patched: FakeHttp, tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("requests==2.32.5\n")
    assert cli("audit", str(tmp_path), "--fail-on-outdated")[0] == EXIT_OK
    (tmp_path / "requirements.txt").write_text("requests==2.28.0\n")
    assert cli("audit", str(tmp_path))[0] == EXIT_OK  # findings fail only when asked to
    assert cli("audit", str(tmp_path), "--fail-on-outdated")[0] == EXIT_FINDINGS
    assert cli("audit", str(tmp_path / "missing-dir"))[0] == EXIT_USAGE
    (tmp_path / ".freshpin.toml").write_text('level = "huge"\n')
    assert cli("audit", str(tmp_path))[0] == EXIT_USAGE
    assert cli("resolve", "pypi:requests")[0] == EXIT_OK
    assert cli("resolve", "pypi:does-not-exist")[0] == EXIT_FINDINGS
    with pytest.raises(SystemExit) as exc:
        main(["audit", "--level", "huge"], out=io.StringIO())
    assert exc.value.code == EXIT_USAGE  # argparse errors use the same code
    assert (EXIT_OK, EXIT_FINDINGS, EXIT_USAGE) == (0, 1, 2)
