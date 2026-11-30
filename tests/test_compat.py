"""Project-compatible suggestions: the newest release that runs on the project's runtime."""

from __future__ import annotations

import io
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from conftest import FakeHttp, world
from freshpin.auditors import audit_paths, parse_file
from freshpin.auditors.compat import (
    NPM_LOOKUPS,
    Runtimes,
    compat_note,
    make_compatible,
    runtimes_from_refs,
    supports,
)
from freshpin.cache import Cache
from freshpin.cli import main
from freshpin.registries import Resolver
from freshpin.registries.base import Resolution
from freshpin.versioning import parse_version

TODAY = date(2026, 11, 30)


def v(text: str) -> Any:
    parsed = parse_version(text)
    assert parsed is not None
    return parsed


@pytest.mark.parametrize(
    ("ecosystem", "requires", "floor", "fits"),
    [
        ("pypi", ">=3.10", "3.9", False),
        ("pypi", ">=3.9.2", "3.9", True),  # some 3.9.x runs it
        ("pypi", ">=3.9,<3.13", "3.9", True),
        ("pypi", "!=3.9.*,>=3.8", "3.9", False),
        ("pypi", None, "3.9", True),  # unknown: assume it fits
        ("pypi", "garbage", "3.9", True),
        ("npm", ">=18.18.0", "18", True),
        ("npm", "^20.19.0 || >=22.12.0", "18", False),
        ("npm", ">=16", "18.17", True),
        ("crates", "1.85", "1.70", False),
        ("crates", "1.70", "1.70", True),
        ("crates", "1.70.1", "1.70", True),
        ("gha", "anything", "1", True),
    ],
)
def test_supports(ecosystem: str, requires: str | None, floor: str, fits: bool) -> None:
    assert supports(ecosystem, requires, v(floor)) is fits


def test_runtime_floors_from_project_files(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[project]\nname = "x"\nrequires-python = ">=3.9"\n')
    assert runtimes_from_refs(parse_file(pyproject)).python == v("3.9")
    pyproject.write_text('[tool.poetry.dependencies]\npython = "^3.10"\n')
    assert runtimes_from_refs(parse_file(pyproject)).python == v("3.10")
    pkg = tmp_path / "package.json"
    pkg.write_text('{"engines": {"node": ">=18.17"}}')
    assert runtimes_from_refs(parse_file(pkg)).node == v("18.17")
    cargo = '[package]\nname = "x"\nrust-version = "1.70"\n'
    assert runtimes_from_refs([], cargo).rust == v("1.70")
    assert Runtimes(python=v("3.9")).floor("pypi") == v("3.9")
    assert Runtimes(python=v("3.9")).floor("npm") is None


def pypi_res(version: str, *timeline: list[Any]) -> Resolution:
    return Resolution(
        "pypi",
        "x",
        "pypi:x",
        version=version,
        url=f"https://pypi.org/project/x/{version}/",
        details={"timeline": [list(t) for t in timeline]},
    )


def test_pypi_moves_back_to_the_newest_release_that_fits() -> None:
    res = pypi_res(
        "3.0.0",
        ["3.0.0", 100, ">=3.11"],
        ["2.5.0rc1", 90, ">=3.8"],  # pre-releases are never suggested for a stable latest
        ["2.4.1", 300, ">=3.8"],  # a backport released after the cooldown cutoff
        ["2.4.0", 50, ">=3.8"],
        ["2.3.0", 40, ">=3.8"],
    )
    fitted = make_compatible(res, Runtimes(python=v("3.9")), cutoff=200)
    assert (fitted.version, fitted.url) == ("2.4.0", "https://pypi.org/project/x/2.4.0/")
    assert compat_note(fitted) == "3.0.0 needs Python >=3.11, but this project supports Python 3.9"
    assert make_compatible(res, Runtimes(python=v("3.9"))).version == "2.4.1"  # no cooldown
    assert make_compatible(res, Runtimes(python=v("3.12"))) is res  # the latest fits
    assert make_compatible(res, Runtimes()) is res  # nothing known about the project
    stuck = make_compatible(res, Runtimes(python=v("3.7")))
    assert stuck.version == "3.0.0" and compat_note(stuck).endswith(
        "but this project supports Python 3.7, and no older release that does was found"
    )


def npm_res() -> Resolution:
    return Resolution(
        "npm",
        "x",
        "npm:x",
        version="16.1.0",
        details={"timeline": [["16.1.0", 100, ">=20.9.0"]]},
    )


def npm_history() -> list[list[Any]]:
    versions = ["16.1.0", "16.0.3", "15.5.2", "15.5.1", "15.4.0", "15.3.0", "15.2.0", "14.2.1"]
    return [[text, 10, None] for text in versions]


def test_npm_tries_majors_then_narrows_down() -> None:
    engines = {
        "16.1.0": ">=20.9.0",
        "16.0.3": ">=20.9.0",
        "15.5.2": ">=20",  # the newest 15.x needs Node.js 20...
        "15.4.0": ">=20",
        "15.3.0": ">=18.18",  # ...but 15.3 still ran on 18
        "15.2.0": ">=18.18",
        "14.2.1": ">=18.17",
    }
    asked: list[str] = []

    def requirement(text: str) -> str | None:
        asked.append(text)
        return engines.get(text)

    fitted = make_compatible(
        npm_res(), Runtimes(node=v("18")), load_timeline=npm_history, load_requirement=requirement
    )
    assert fitted.version == "15.3.0"
    assert len(asked) <= NPM_LOOKUPS and asked[:2] == ["16.0.3", "15.5.2"]
    assert (
        compat_note(fitted) == "16.1.0 needs Node.js >=20.9.0, but this project supports Node.js 18"
    )


def test_npm_gives_up_within_its_budget() -> None:
    asked: list[str] = []

    def never(text: str) -> str:
        asked.append(text)
        return ">=99"

    history = [[f"{major}.0.0", 10, None] for major in range(30, 1, -1)]
    res = Resolution(
        "npm", "x", "npm:x", version="31.0.0", details={"timeline": [["31.0.0", 1, ">=99"]]}
    )
    fitted = make_compatible(
        res, Runtimes(node=v("18")), load_timeline=lambda: history, load_requirement=never
    )
    assert fitted.version == "31.0.0" and len(asked) == NPM_LOOKUPS
    assert fitted.details["compat"]["found"] is False


# --- audit and CLI -------------------------------------------------------------------------


def fastapi_world() -> dict[str, Any]:
    routes = world()

    def release(rp: str) -> list[dict[str, Any]]:
        return [{"filename": "x.tar.gz", "requires_python": rp}]

    routes["https://pypi.org/pypi/fastapi/json"] = {
        "info": {"version": "0.165.0", "summary": "FastAPI"},
        "releases": {
            "0.100.0": release(">=3.7"),
            "0.128.8": release(">=3.9"),
            "0.130.0": release(">=3.10"),
            "0.165.0": release(">=3.11"),
        },
    }
    return routes


def audit(paths: list[Path], **kwargs: Any) -> Any:
    resolver = Resolver(http=FakeHttp(fastapi_world()), cache=Cache(enabled=False), min_age=0)
    return audit_paths(paths, resolver, today=TODAY, **kwargs)


def test_audit_fits_suggestions_to_the_project(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "x"\nrequires-python = ">=3.9"\n'
        'dependencies = [\n  "fastapi==0.100.0",\n  "fastapi==0.165.0",\n]\n'
    )
    report = audit([pyproject])
    old, newest = (f for f in report.findings if f.ref.name == "fastapi")
    assert (old.status, old.suggested) == ("outdated", "fastapi==0.128.8")
    assert old.note.endswith("0.165.0 needs Python >=3.11, but this project supports Python 3.9")
    assert newest.status == "ok"  # pinned to a release the project can't run: not our call here
    # The hook audits only the changed line, but the floor still comes from the whole file.
    only_line_5 = audit([pyproject], line_filter=lambda ref: ref.line == 5)
    (finding,) = only_line_5.findings
    assert finding.suggested == "fastapi==0.128.8"


def test_requirements_use_the_pyproject_beside_them(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\nrequires-python = ">=3.9"\n')
    req = tmp_path / "requirements.txt"
    req.write_text("fastapi==0.100.0\n")
    assert next(f for f in audit([req]).findings).suggested == "fastapi==0.128.8"
    alone = tmp_path / "other" / "requirements.txt"
    alone.parent.mkdir()
    alone.write_text("fastapi==0.100.0\n")
    assert next(f for f in audit([alone]).findings).suggested == "fastapi==0.128.8"  # parent dir
    (tmp_path / "pyproject.toml").unlink()
    assert next(f for f in audit([req]).findings).suggested == "fastapi==0.165.0"


@pytest.fixture
def patched(patch_http: Callable[..., FakeHttp]) -> FakeHttp:
    return patch_http(fastapi_world())


def cli(*argv: str) -> str:
    out = io.StringIO()
    main([*argv, "--min-age", "0"], out=out)
    return out.getvalue().strip()


def test_resolve_reads_the_project_or_the_flags(
    patched: FakeHttp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert cli("resolve", "pypi:fastapi", "-f", "agent") == "pypi:fastapi 0.165.0"
    assert cli("resolve", "pypi:fastapi", "-f", "agent", "--python", "3.9") == (
        "pypi:fastapi 0.128.8 (0.165.0 needs Python >=3.11, but this project supports Python 3.9)"
    )
    (tmp_path / "pyproject.toml").write_text('[project]\nrequires-python = ">=3.10"\n')
    assert cli("resolve", "pypi:fastapi", "-f", "agent").startswith("pypi:fastapi 0.130.0 (")
    assert cli("resolve", "pypi:fastapi", "-f", "agent", "--python", "3.12") == (
        "pypi:fastapi 0.165.0"  # a flag overrides the file
    )
    assert cli("resolve", "pypi:fastapi", "-f", "agent", "--any-runtime") == "pypi:fastapi 0.165.0"
