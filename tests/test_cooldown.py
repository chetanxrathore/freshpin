"""Release-age cooldown: releases younger than ``--min-age`` are never recommended."""

from __future__ import annotations

import io
import json
from collections.abc import Callable
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from conftest import FakeHttp, world
from freshpin.auditors import audit_paths
from freshpin.cache import Cache
from freshpin.cli import main
from freshpin.registries import Resolver
from freshpin.registries.base import Resolution, to_timestamp
from freshpin.registries.cooldown import (
    DEFAULT_MIN_AGE_SECONDS,
    apply_cooldown,
    cooldown_note,
    default_min_age,
    describe_age,
)
from freshpin.registries.crates import CratesRegistry
from freshpin.registries.github_actions import GitHubActionsRegistry
from freshpin.registries.npm import NpmRegistry
from freshpin.registries.pypi import release_timeline

DAY = 86400
NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc).timestamp()
THREE_DAYS = 3 * DAY


def ago(days: float) -> int:
    return int(NOW - days * DAY)


def iso(days: float) -> str:
    return datetime.fromtimestamp(ago(days), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def pypi_res(*timeline: list[Any], version: str, **details: Any) -> Resolution:
    return Resolution(
        "pypi",
        "x",
        "pypi:x",
        version=version,
        url=f"https://pypi.org/project/x/{version}/",
        details={"timeline": [list(t) for t in timeline], **details},
    )


# --- the policy ----------------------------------------------------------------------------


def test_a_release_younger_than_the_cooldown_is_held_back() -> None:
    res = pypi_res(
        ["1.3.0", ago(1), ">=3.10"],
        ["1.2.0", ago(10), None],
        ["1.1.0", ago(40), None],
        version="1.3.0",
    )
    cooled = apply_cooldown(res, THREE_DAYS, NOW)
    assert (cooled.version, cooled.url) == ("1.2.0", "https://pypi.org/project/x/1.2.0/")
    assert cooled.details["cooldown"] == {
        "held_back": "1.3.0",
        "released": "2026-11-29",
        "age": "1 day",
        "min_age": "3 days",
    }
    assert cooldown_note(cooled) == (
        "1.3.0 is held back: released 1 day ago, and the cooldown is 3 days"
    )
    assert apply_cooldown(res, 0, NOW) is res  # turned off
    assert apply_cooldown(res, 12 * 3600, NOW) is res  # 1 day old passes a 12-hour cooldown


def test_the_newest_release_is_kept_when_the_cooldown_cannot_tell() -> None:
    old_enough = pypi_res(["1.3.0", ago(5), None], ["1.2.0", ago(10), None], version="1.3.0")
    assert apply_cooldown(old_enough, THREE_DAYS, NOW) is old_enough
    no_date = pypi_res(["1.3.0", None, None], ["1.2.0", ago(10), None], version="1.3.0")
    assert apply_cooldown(no_date, THREE_DAYS, NOW) is no_date
    all_new = pypi_res(["1.3.0", ago(1), None], ["1.2.0", ago(2), None], version="1.3.0")
    assert apply_cooldown(all_new, THREE_DAYS, NOW) is all_new  # nothing older to suggest
    no_timeline = Resolution("pypi", "x", "pypi:x", version="1.3.0")
    assert apply_cooldown(no_timeline, THREE_DAYS, NOW) is no_timeline
    failed = Resolution("pypi", "x", "pypi:x", error="offline")
    assert apply_cooldown(failed, THREE_DAYS, NOW) is failed


def test_pre_releases_and_newer_versions_are_never_picked() -> None:
    res = pypi_res(
        ["2.0.0rc1", ago(30), None],  # newer than the latest stable release: never picked
        ["1.3.0", ago(1), None],
        ["1.3.0rc1", ago(9), None],
        ["1.2.0", ago(20), None],
        version="1.3.0",
    )
    assert apply_cooldown(res, THREE_DAYS, NOW).version == "1.2.0"
    assert apply_cooldown(res, THREE_DAYS, NOW, include_pre=True).version == "1.3.0rc1"
    only_pre = pypi_res(
        ["1.0.0b2", ago(1), None],
        ["1.0.0b1", ago(9), None],
        version="1.0.0b2",
        prerelease_only=True,
    )
    assert apply_cooldown(only_pre, THREE_DAYS, NOW).version == "1.0.0b1"


def test_github_actions_move_back_a_release_with_its_ref_and_sha() -> None:
    res = Resolution(
        "gha",
        "actions/checkout",
        "gha:actions/checkout",
        version="v8.0.0",
        url="https://github.com/actions/checkout/releases/tag/v8.0.0",
        details={
            "uses_ref": "v8",
            "sha": "8" * 40,
            "floating": ["v6", "v7", "v8"],
            "release_feed": [
                ["v8.0.0", ago(1), "8" * 40],
                ["v8", ago(1.5), None],  # a release for the floating tag: never picked
                ["v7", ago(4), None],
                ["v7.3.1", ago(12), "7" * 40],
                ["v6.9.9", ago(2), None],  # a recent backport on an older major
            ],
        },
    )
    cooled = apply_cooldown(res, THREE_DAYS, NOW)
    assert cooled.version == "v7.3.1"
    assert (cooled.details["uses_ref"], cooled.details["sha"]) == ("v7", "7" * 40)
    assert cooled.url == "https://github.com/actions/checkout/releases/tag/v7.3.1"
    without_sha = Resolution(
        "gha",
        "a/b",
        "gha:a/b",
        version="v2.0.0",
        details={"sha": "2" * 40, "release_feed": [["v2.0.0", ago(1)], ["v1.4.0", ago(9)]]},
    )
    cooled = apply_cooldown(without_sha, THREE_DAYS, NOW)
    assert cooled.version == "v1.4.0" and "sha" not in cooled.details  # never a stale SHA
    assert cooled.details["uses_ref"] == "v1.4.0"  # no floating refs known


def test_npm_loads_the_full_history_only_when_needed() -> None:
    calls: list[str] = []

    def load() -> list[list[Any]]:
        calls.append("load")
        return [["2.0.0", ago(1), None], ["1.9.0", ago(6), None]]

    fresh = Resolution(
        "npm", "x", "npm:x", version="2.0.0", details={"timeline": [["2.0.0", ago(1), None]]}
    )
    assert apply_cooldown(fresh, THREE_DAYS, NOW, load_timeline=load).version == "1.9.0"
    old = Resolution(
        "npm", "x", "npm:x", version="2.0.0", details={"timeline": [["2.0.0", ago(9), None]]}
    )
    assert apply_cooldown(old, THREE_DAYS, NOW, load_timeline=load) is old
    assert calls == ["load"]  # only the release that was too new needed the history


def test_a_new_runtime_cycle_waits_for_the_cooldown() -> None:
    cycles = [
        {"cycle": "19", "latest": "19.0", "eol": "2031-11-14", "release_date": "2026-11-29"},
        {"cycle": "18", "latest": "18.4", "eol": "2030-11-14", "release_date": "2025-09-25"},
    ]
    res = Resolution(
        "eol",
        "postgresql",
        "eol:postgres",
        version="19.0",
        details={"cycle": "19", "eol": "2031-11-14", "lts": False, "cycles": cycles},
    )
    cooled = apply_cooldown(res, THREE_DAYS, NOW)
    assert (cooled.version, cooled.details["cycle"]) == ("18.4", "18")
    assert cooled.details["cooldown"]["held_back"] == "19.0"
    assert (
        apply_cooldown(res, 12 * 3600, datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp())
        is res
    )


def test_settings_and_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRESHPIN_MIN_AGE", raising=False)
    assert default_min_age() == DEFAULT_MIN_AGE_SECONDS == THREE_DAYS
    monkeypatch.setenv("FRESHPIN_MIN_AGE", "12h")
    assert default_min_age() == 12 * 3600
    monkeypatch.setenv("FRESHPIN_MIN_AGE", "0")
    assert default_min_age() == 0
    monkeypatch.setenv("FRESHPIN_MIN_AGE", "soon")
    assert default_min_age() == THREE_DAYS  # an unreadable value falls back to the default
    assert describe_age(2 * DAY + 5) == "2 days" and describe_age(DAY) == "1 day"
    assert describe_age(5 * 3600) == "5 hours" and describe_age(60) == "1 hour"
    assert to_timestamp("2026-11-20T14:06:19Z") == int(
        datetime(2026, 11, 20, 14, 6, 19, tzinfo=timezone.utc).timestamp()
    )
    assert to_timestamp("2024-05-29T15:37:47.5194Z") == to_timestamp("2024-05-29T15:37:47Z")
    assert to_timestamp("2024-05-29T15:37:47") == to_timestamp("2024-05-29T15:37:47+00:00")
    assert to_timestamp("yesterday") is None and to_timestamp(None) is None


# --- where the dates come from -------------------------------------------------------------


def test_pypi_timeline_from_upload_times() -> None:
    def files(when: str, *, yanked: bool = False, rp: str | None = ">=3.9") -> list[dict[str, Any]]:
        return [
            {"upload_time_iso_8601": when, "yanked": yanked, "requires_python": rp},
            {
                "upload_time_iso_8601": "2099-01-01T00:00:00Z",
                "yanked": yanked,
                "requires_python": rp,
            },
        ]

    releases = {
        "1.0": files("2026-01-01T00:00:00.123456Z", rp=None),
        "1.1": files("2026-02-01T00:00:00Z"),
        "1.2": files("2026-03-01T00:00:00Z", yanked=True),  # yanked: never suggested
        "0.9": [],  # no files
        "nonsense": files("2026-04-01T00:00:00Z"),
    }
    assert release_timeline(releases) == [
        ["1.1", to_timestamp("2026-02-01T00:00:00Z"), ">=3.9"],  # earliest file wins
        ["1.0", to_timestamp("2026-01-01T00:00:00Z"), None],
    ]


def test_crates_and_npm_and_github_dates(fake_http: FakeHttp) -> None:
    fake_http.routes["https://crates.io/api/v1/crates/tokio"]["versions"][0].update(
        created_at="2026-11-29T08:00:00.000000Z", rust_version="1.70"
    )
    details = CratesRegistry().fetch("tokio", fake_http)["details"]
    assert details["timeline"][0] == ["1.48.0", to_timestamp("2026-11-29T08:00:00Z"), "1.70"]
    assert [row[0] for row in details["timeline"]] == ["1.48.0", "1.28.0"]  # 1.47.0 is yanked

    fake_http.routes[
        "https://api.deps.dev/v3/systems/npm/packages/%40types%2Fnode/versions/24.10.0"
    ] = {"publishedAt": "2026-11-28T10:00:00Z"}
    details = NpmRegistry().fetch("@types/node", fake_http)["details"]
    assert details["timeline"] == [["24.10.0", to_timestamp("2026-11-28T10:00:00Z"), None]]
    assert NpmRegistry().fetch("react", fake_http)["details"]["timeline"][0][1] is None  # unknown
    fake_http.routes["https://api.deps.dev/v3/systems/npm/packages/react"] = {
        "versions": [
            {"versionKey": {"version": "19.2.0"}, "publishedAt": "2026-11-29T00:00:00Z"},
            {
                "versionKey": {"version": "19.1.0"},
                "publishedAt": "2026-10-01T00:00:00Z",
                "isDeprecated": True,
            },
            {"versionKey": {"version": "18.3.1"}, "publishedAt": "2026-04-01T00:00:00Z"},
        ]
    }
    assert [r[0] for r in NpmRegistry().fetch_timeline("react", fake_http)] == ["19.2.0", "18.3.1"]

    feed = (
        "<feed><entry><updated>2026-11-29T10:00:00Z</updated>"
        '<link rel="alternate" href="https://github.com/actions/checkout/releases/tag/v5.0.0"/>'
        "</entry><entry><updated>2026-10-01T10:00:00Z</updated>"
        '<link rel="alternate" href="https://github.com/actions/checkout/releases/tag/v4.3.0"/>'
        "</entry></feed>"
    )
    fake_http.routes["https://github.com/actions/checkout/releases.atom"] = feed
    details = GitHubActionsRegistry().fetch("actions/checkout", fake_http)["details"]
    feed_rows = details["release_feed"]
    assert [row[0] for row in feed_rows] == ["v5.0.0", "v4.3.0"]
    assert feed_rows[0][1] == to_timestamp("2026-11-29T10:00:00Z") and len(feed_rows[0][2]) == 40


def test_lookups_work_without_any_dates(fake_http: FakeHttp) -> None:
    """deps.dev and the release feed are optional: their absence changes nothing."""
    assert NpmRegistry().fetch("react", fake_http)["version"] == "19.2.0"
    assert (
        "release_feed"
        not in GitHubActionsRegistry().fetch("actions/checkout", fake_http)["details"]
    )


# --- resolver, audit and CLI ---------------------------------------------------------------


def dated_world() -> dict[str, Any]:
    routes = world()
    routes["https://pypi.org/pypi/fastapi/json"] = {
        "info": {"version": "0.122.0", "summary": "FastAPI"},
        "releases": {
            "0.120.0": [{"upload_time_iso_8601": iso(60)}],
            "0.121.3": [{"upload_time_iso_8601": iso(20)}],
            "0.122.0": [{"upload_time_iso_8601": iso(1)}],
        },
    }
    return routes


def resolver(http: FakeHttp, tmp_path: Path, **kwargs: Any) -> Resolver:
    return Resolver(http=http, cache=Cache(tmp_path / "c.json"), clock=lambda: NOW, **kwargs)


def test_resolver_applies_the_cooldown_after_the_cache(tmp_path: Path) -> None:
    http = FakeHttp(dated_world())
    cooled = resolver(http, tmp_path, min_age=THREE_DAYS).resolve("pypi", "fastapi")
    assert cooled.version == "0.121.3" and cooled.details["cooldown"]["held_back"] == "0.122.0"
    newest = resolver(http, tmp_path, min_age=0).resolve("pypi", "fastapi")
    assert newest.version == "0.122.0" and newest.cached  # same cached data, no new request
    assert http.calls.count("https://pypi.org/pypi/fastapi/json") == 1
    later = Resolver(
        http=http,
        cache=Cache(tmp_path / "c.json"),
        clock=lambda: NOW + 3 * DAY,
        min_age=THREE_DAYS,
    )
    assert later.resolve("pypi", "fastapi").version == "0.122.0"  # now old enough


def test_npm_history_is_fetched_once_and_cached(tmp_path: Path) -> None:
    routes = world()
    routes["https://api.deps.dev/v3/systems/npm/packages/react/versions/19.2.0"] = {
        "publishedAt": iso(1)
    }
    routes["https://api.deps.dev/v3/systems/npm/packages/react"] = {
        "versions": [
            {"versionKey": {"version": "19.2.0"}, "publishedAt": iso(1)},
            {"versionKey": {"version": "19.1.1"}, "publishedAt": iso(30)},
        ]
    }
    http = FakeHttp(routes)
    for _ in range(2):
        assert resolver(http, tmp_path, min_age=THREE_DAYS).resolve("npm", "react").version == (
            "19.1.1"
        )
    assert http.calls.count("https://api.deps.dev/v3/systems/npm/packages/react") == 1


def test_audit_suggests_the_cooled_release_and_says_why(tmp_path: Path) -> None:
    req = tmp_path / "requirements.txt"
    req.write_text("fastapi==0.120.0\nfastapi==0.122.0\n")
    report = audit_paths(
        [req],
        resolver(FakeHttp(dated_world()), tmp_path, min_age=THREE_DAYS),
        today=date(2026, 11, 30),
    )
    outdated, newest = report.findings
    assert (outdated.status, outdated.suggested) == ("outdated", "fastapi==0.121.3")
    assert outdated.note.endswith(
        "0.122.0 is held back: released 1 day ago, and the cooldown is 3 days"
    )
    assert newest.status == "ok" and "held back" not in newest.note  # already on it: fine


@pytest.fixture
def patched(patch_http: Callable[..., FakeHttp], monkeypatch: pytest.MonkeyPatch) -> FakeHttp:
    monkeypatch.setattr("freshpin.registries.time.time", lambda: NOW)
    return patch_http(dated_world())


def cli(*argv: str) -> tuple[int, str]:
    out = io.StringIO()
    return main(list(argv), out=out), out.getvalue()


def test_cli_min_age(patched: FakeHttp) -> None:
    _, out = cli("resolve", "pypi:fastapi", "-f", "agent")
    assert out.strip() == (
        "pypi:fastapi 0.121.3 (0.122.0 is held back: released 1 day ago, and the cooldown"
        " is 3 days)"
    )
    _, out = cli("resolve", "pypi:fastapi", "-f", "agent", "--min-age", "0")
    assert out.strip() == "pypi:fastapi 0.122.0"
    _, out = cli("resolve", "pypi:fastapi", "--json", "--min-age", "12h")
    data = json.loads(out)["results"][0]
    assert data["version"] == "0.122.0" and "cooldown" not in data.get("details", {})
    _, out = cli("resolve", "pypi:fastapi", "--json")
    assert json.loads(out)["results"][0]["details"]["cooldown"]["held_back"] == "0.122.0"
    assert (
        "timeline" not in json.loads(out)["results"][0]["details"]
    )  # internal data stays internal
