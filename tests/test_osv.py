"""Known vulnerabilities from OSV: exact pins, and the versions freshpin suggests."""

from __future__ import annotations

import io
import json
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from conftest import OSV_BATCH, FakeHttp, osv_answer, world
from freshpin.auditors import AuditReport, Finding, audit_paths
from freshpin.cache import Cache
from freshpin.cli import main
from freshpin.registries import Resolver
from freshpin.registries.base import HttpError
from freshpin.registries.osv import VulnerabilityChecker, advisory_note
from test_hook import call, write_payload

TODAY = date(2026, 11, 30)


def audit(path: Path, vulns: dict[str, list[str]], **kwargs: Any) -> AuditReport:
    routes = world()
    routes[OSV_BATCH] = osv_answer(vulns)
    resolver = Resolver(http=FakeHttp(routes), cache=Cache(enabled=False), min_age=0)
    return audit_paths([path], resolver, today=TODAY, **kwargs)


def by_line(report: AuditReport) -> dict[int, Finding]:
    return {f.ref.line: f for f in report.findings}


def test_advisory_note() -> None:
    assert advisory_note(["GHSA-a"]) == "1 known vulnerability: GHSA-a"
    assert advisory_note(["A", "B", "C", "D", "E"]) == (
        "5 known vulnerabilities: A, B, C and 2 more"
    )


def test_checker_batches_caches_and_degrades(tmp_path: Path) -> None:
    http = FakeHttp({OSV_BATCH: osv_answer({"pypi:urllib3@2.0.0": ["GHSA-b", "GHSA-a"]})})
    cache_path = tmp_path / "c.json"
    items = [
        ("pypi", "urllib3", "2.0.0"),
        ("npm", "lodash", "4.17.21"),
        ("crates", "tokio", "1.48.0"),
        ("gha", "actions/checkout", "v7.0.1"),  # OSV can't match Actions by version
        ("pypi", "urllib3", "2.0.0"),  # duplicates are asked once
    ]
    found, complete = VulnerabilityChecker(http, Cache(cache_path)).check(items)
    assert complete and found == {
        ("pypi", "urllib3", "2.0.0"): ["GHSA-a", "GHSA-b"],
        ("npm", "lodash", "4.17.21"): [],
        ("crates", "tokio", "1.48.0"): [],
    }
    ((url, payload),) = http.posts  # one request for the whole audit
    assert url == OSV_BATCH and payload["queries"][1] == {
        "package": {"ecosystem": "npm", "name": "lodash"},
        "version": "4.17.21",
    }
    assert [q["package"]["ecosystem"] for q in payload["queries"]] == ["PyPI", "npm", "crates.io"]
    again, _ = VulnerabilityChecker(http, Cache(cache_path)).check(items)
    assert again == found and len(http.posts) == 1  # answered from the cache

    offline = VulnerabilityChecker(http, Cache(enabled=False), offline=True)
    assert offline.check(items) == ({}, False)
    down = FakeHttp({OSV_BATCH: HttpError("network down")})
    assert VulnerabilityChecker(down, Cache(enabled=False)).check(items) == ({}, False)
    odd = FakeHttp({OSV_BATCH: {"results": []}})  # an answer that doesn't line up
    assert VulnerabilityChecker(odd, Cache(enabled=False)).check(items)[1] is False


def test_vulnerable_pins(tmp_path: Path) -> None:
    req = tmp_path / "requirements.txt"
    req.write_text(
        "requests==2.31.0\n"  # within --level major, but vulnerable: move forward
        "numpy==2.3.4\n"  # the newest release, and vulnerable: nothing to move to yet
        "pydantic==2.12.0\n"  # yanked and vulnerable: stays yanked
        "django==4.2\n"  # outdated and vulnerable: the suggestion is kept
        "fastapi==0.999.0\n"  # doesn't exist: not asked about
    )
    vulns = {
        "pypi:requests@2.31.0": ["GHSA-r1"],
        "pypi:numpy@2.3.4": ["GHSA-n1", "GHSA-n2"],
        "pypi:pydantic@2.12.0": ["GHSA-p1"],
        "pypi:django@4.2": ["GHSA-d1"],
        "pypi:django@5.2.8": ["GHSA-d2"],  # the suggested release has one too
    }
    found = by_line(audit(req, vulns, level="major"))
    requests = found[1]
    assert (requests.status, requests.suggested, requests.bump) == (
        "vulnerable",
        "requests==2.32.5",
        "minor",
    )
    assert requests.note == "1 known vulnerability: GHSA-r1"
    numpy = found[2]
    assert (numpy.status, numpy.suggested) == ("vulnerable", None)
    assert numpy.note == "2 known vulnerabilities: GHSA-n1, GHSA-n2; no newer release yet"
    assert found[3].status == "yanked" and found[3].note.endswith("1 known vulnerability: GHSA-p1")
    django = found[4]
    assert (django.status, django.suggested) == ("vulnerable", "django==5.2.8")
    assert django.note.startswith("1 known vulnerability: GHSA-d1")
    assert django.note.endswith("5.2.8 has a known vulnerability: GHSA-d2")
    assert found[5].status == "missing"
    clean = audit(req, vulns, level="major", check_vulns=False)
    assert "vulnerable" not in {f.status for f in clean.findings}


def test_an_unreachable_osv_is_reported_not_guessed(tmp_path: Path) -> None:
    req = tmp_path / "requirements.txt"
    req.write_text("requests==2.32.5\n")
    routes = world()
    routes[OSV_BATCH] = HttpError("network down")
    resolver = Resolver(http=FakeHttp(routes), cache=Cache(enabled=False), min_age=0)
    report = audit_paths([req], resolver, today=TODAY)
    assert report.findings[0].status == "ok"
    assert report.errors == ["vulnerability check incomplete: OSV could not be reached"]


@pytest.fixture
def patched(patch_http: Callable[..., FakeHttp]) -> FakeHttp:
    routes = world()
    routes[OSV_BATCH] = osv_answer({"pypi:requests@2.32.5": ["GHSA-x"]})
    return patch_http(routes)


def cli(*argv: str) -> tuple[int, str]:
    out = io.StringIO()
    return main([*argv, "--min-age", "0"], out=out), out.getvalue()


def test_cli_and_hook_treat_vulnerable_pins_as_findings(patched: FakeHttp, tmp_path: Path) -> None:
    req = tmp_path / "requirements.txt"
    req.write_text("requests==2.32.5\n")
    code, out = cli("audit", str(req), "-f", "agent", "--fail-on-outdated")
    assert code == 1
    lines = out.splitlines()
    assert lines[0] == "freshpin: 1 to fix of 1 checked (1 vulnerable) - use the versions shown:"
    assert lines[1].endswith(
        "requirements.txt:1 | requests==2.32.5 -> no fix yet [vulnerable]"
        " 1 known vulnerability: GHSA-x; no newer release yet"
    )
    code, out = cli("audit", str(req), "--json", "--no-vuln-check")
    assert code == 0 and json.loads(out)["findings"][0]["status"] == "ok"
    _, hook_out = call(write_payload(req))
    assert hook_out is not None and "[vulnerable]" in hook_out["reason"]


def test_a_vulnerable_pin_is_fixed_on_its_own_line_first(tmp_path: Path) -> None:
    from conftest import pypi

    req = tmp_path / "requirements.txt"
    req.write_text("django==4.2\n")
    routes = world()
    routes["https://pypi.org/pypi/django/json"] = pypi("4.2", "4.2.26", "5.2.8")
    routes[OSV_BATCH] = osv_answer({"pypi:django@4.2": ["GHSA-d1"]})
    resolver = Resolver(http=FakeHttp(routes), cache=Cache(enabled=False), min_age=0)
    (finding,) = audit_paths([req], resolver, today=TODAY).findings
    assert (finding.status, finding.suggested, finding.bump) == (
        "vulnerable",
        "django==4.2.26",
        "patch",
    )  # not the two-major jump the outdated check would suggest
    assert finding.note == "1 known vulnerability: GHSA-d1; 5.2.8 is the newest release"


def test_when_the_line_is_vulnerable_too_the_newest_release_is_suggested(tmp_path: Path) -> None:
    from conftest import pypi

    req = tmp_path / "requirements.txt"
    req.write_text("django==4.2\n")
    routes = world()
    routes["https://pypi.org/pypi/django/json"] = pypi("4.2", "4.2.26", "5.2.8")
    routes[OSV_BATCH] = osv_answer(
        {"pypi:django@4.2": ["GHSA-d1"], "pypi:django@4.2.26": ["GHSA-d9"]}
    )
    resolver = Resolver(http=FakeHttp(routes), cache=Cache(enabled=False), min_age=0)
    (finding,) = audit_paths([req], resolver, today=TODAY).findings
    assert (finding.status, finding.suggested, finding.bump) == (
        "vulnerable",
        "django==5.2.8",
        "major",
    )
    assert finding.note == (
        "1 known vulnerability: GHSA-d1; 5.2.8 is a breaking upgrade;"
        " 4.2.26, the newest release on this line, has known vulnerabilities too"
    )


def test_a_fix_moves_forward_even_when_the_project_claims_an_older_runtime(
    tmp_path: Path,
) -> None:
    """The project says Python 3.9, but pins a Django that needs 3.10: fitting the runtime
    moves Django's release back to 4.2.x, behind the pin. A fix must still move forward."""

    def release(rp: str) -> list[dict[str, Any]]:
        return [{"filename": "x.tar.gz", "requires_python": rp}]

    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "x"\nrequires-python = ">=3.9"\ndependencies = ["django==5.2.0"]\n'
    )
    routes = world()
    routes["https://pypi.org/pypi/django/json"] = {
        "info": {"version": "6.1.3"},
        "releases": {
            "4.2.30": release(">=3.8"),
            "5.2.0": release(">=3.10"),
            "5.2.9": release(">=3.10"),
            "6.1.3": release(">=3.12"),
        },
    }
    routes[OSV_BATCH] = osv_answer({"pypi:django@5.2.0": ["GHSA-d1"]})
    resolver = Resolver(http=FakeHttp(routes), cache=Cache(enabled=False), min_age=0)
    report = audit_paths([pyproject], resolver, today=TODAY)
    django = next(f for f in report.findings if f.ref.name == "django")
    assert (django.status, django.suggested) == ("vulnerable", "django==5.2.9")
