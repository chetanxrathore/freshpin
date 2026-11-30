"""Release-age cooldown: never recommend a release younger than ``min_age``.

Most supply-chain attacks through a registry are caught and pulled within days, so
Dependabot, Renovate, npm, pnpm, uv and pip all learned to wait before adopting a new
release. freshpin does the same: a release published less than ``min_age`` ago (3 days by
default) is held back, and the newest release older than that is recommended instead.

The cooldown is applied when a lookup is *used*, not when it is fetched, so cached
registry data works for any ``--min-age``. Registries put what it needs in ``details``:

* ``timeline``: ``[[version, released_at, requires], ...]`` (PyPI, crates.io, npm). Times
  are Unix seconds or ``None`` when unknown. ``requires`` is the release's own Python,
  Rust or Node.js requirement, used for project-compatible suggestions.
* ``release_feed``: ``[[tag, released_at, sha], ...]`` (GitHub, from the releases feed).
* endoflife.date cycles carry a ``release_date``; a cycle younger than the cooldown is
  not recommended yet.

When a release date is unknown, the newest release is used, as before.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import date, datetime, timezone
from typing import Any

from freshpin.cache import parse_duration
from freshpin.registries.base import Resolution
from freshpin.registries.endoflife import cycle_summary, cycles_from_details, parse_date
from freshpin.versioning import Version, parse_version

DEFAULT_MIN_AGE_SECONDS = 3 * 24 * 60 * 60
DAY = 24 * 60 * 60

Entry = Sequence[Any]  # [version, released_at, extra]
TimelineLoader = Callable[[], "Sequence[Entry] | None"]


def default_min_age() -> float:
    """``$FRESHPIN_MIN_AGE`` (``3d``, ``12h``, ``0`` to turn the cooldown off), else 3 days."""
    raw = os.environ.get("FRESHPIN_MIN_AGE")
    if raw:
        try:
            return parse_duration(raw)
        except ValueError:
            pass
    return DEFAULT_MIN_AGE_SECONDS


def describe_age(seconds: float) -> str:
    """``3 days``, ``1 day``, ``5 hours``."""
    if seconds >= DAY:
        days = int(seconds // DAY)
        return f"{days} day{'s' if days != 1 else ''}"
    hours = max(1, int(seconds // 3600))
    return f"{hours} hour{'s' if hours != 1 else ''}"


def _released_at(entries: Sequence[Entry], version: str) -> int | None:
    wanted = parse_version(version)
    for entry in entries:
        if entry and str(entry[0]) == version:
            return entry[1] if isinstance(entry[1], int) else None
    for entry in entries:  # "v7.0.1" in a feed vs "7.0.1"
        if entry and wanted is not None and parse_version(str(entry[0])) == wanted:
            return entry[1] if isinstance(entry[1], int) else None
    return None


def _entries(details: Any, key: str) -> list[Entry]:
    raw = details.get(key)
    return [e for e in raw if isinstance(e, (list, tuple)) and e] if isinstance(raw, list) else []


def _pick(
    entries: Sequence[Entry],
    latest: Version,
    cutoff: float,
    allow_pre: bool,
    min_precision: int = 1,
) -> Entry | None:
    """The newest release no newer than ``latest`` that was published before ``cutoff``.

    ``min_precision`` skips releases named by a floating ref: GitHub repositories sometimes
    publish a release for ``v7`` itself, and that tag moves to whatever is newest.
    """
    ranked: list[tuple[Version, Entry]] = []
    for entry in entries:
        version = parse_version(str(entry[0]))
        when = entry[1] if len(entry) > 1 else None
        if version is None or not isinstance(when, int) or when > cutoff or version > latest:
            continue
        if version.precision < min_precision or (version.is_prerelease and not allow_pre):
            continue
        ranked.append((version, entry))
    return max(ranked, key=lambda item: item[0])[1] if ranked else None


def apply_cooldown(
    res: Resolution,
    min_age: float,
    now: float,
    *,
    include_pre: bool = False,
    load_timeline: TimelineLoader | None = None,
) -> Resolution:
    """``res`` with its version moved back to the newest release older than ``min_age``.

    ``load_timeline`` supplies the full release history when the lookup only carried the
    latest release's date (npm), and is called only when that release is too new.
    """
    if min_age <= 0 or not res.ok or res.version is None:
        return res
    cutoff = now - min_age
    if res.ecosystem == "eol":
        return _cool_cycles(res, cutoff, now)
    key = "release_feed" if res.ecosystem == "gha" else "timeline"
    entries = _entries(res.details, key)
    released = _released_at(entries, res.version)
    latest = parse_version(res.version)
    if released is None or released <= cutoff or latest is None:
        return res
    allow_pre = include_pre or bool(res.details.get("prerelease_only"))
    precision = latest.precision if res.ecosystem == "gha" else 1
    picked = _pick(entries, latest, cutoff, allow_pre, precision)
    if picked is None and load_timeline is not None:
        entries = list(load_timeline() or entries)
        picked = _pick(entries, latest, cutoff, allow_pre, precision)
    if picked is None:
        return res  # every known release is that new: nothing older to recommend
    version = str(picked[0])
    details: dict[str, Any] = {
        **res.details,
        "cooldown": {
            "held_back": res.version,
            "released": datetime.fromtimestamp(released, timezone.utc).strftime("%Y-%m-%d"),
            "age": describe_age(max(0.0, now - released)),
            "min_age": describe_age(min_age),
        },
    }
    if res.ecosystem == "gha":
        from freshpin.registries.github_actions import usable_ref

        floating = details.get("floating")
        details["uses_ref"] = usable_ref(
            version, set(floating) if isinstance(floating, list) else set()
        )
        sha = picked[2] if len(picked) > 2 else None
        if isinstance(sha, str) and sha:
            details["sha"] = sha
        else:
            details.pop("sha", None)
    url = res.url.replace(res.version, version) if res.url else None
    return replace(res, version=version, url=url, details=details)


def _cool_cycles(res: Resolution, cutoff: float, now: float) -> Resolution:
    """endoflife.date: a cycle released after ``cutoff`` is not recommended yet."""
    cycles = cycles_from_details(res.details)
    current = next((c for c in cycles if c.cycle == res.details.get("cycle")), None)
    released = parse_date(current.release_date) if current is not None else None
    cutoff_day = datetime.fromtimestamp(cutoff, timezone.utc).date()
    if released is None or released <= cutoff_day:
        return res
    today = datetime.fromtimestamp(now, timezone.utc).date()
    try:
        version, summary = cycle_summary(cycles, today, released_by=cutoff_day)
    except Exception:  # no cycle old enough: keep the newest
        return res
    if version == res.version:
        return res
    details = {
        key: value
        for key, value in res.details.items()
        if key not in ("cycle", "eol", "lts", "codename", "newest", "newest_cycle")
    }
    details.update(summary)
    details["cooldown"] = {
        "held_back": res.version,
        "released": released.isoformat(),
        "age": describe_age(max(0.0, now - _midnight(released))),
        "min_age": describe_age(now - cutoff),
    }
    return replace(res, version=version, details=details)


def _midnight(day: date) -> float:
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp()


def cooldown_note(res: Resolution) -> str:
    """``0.165.0 is held back: released 1 day ago, and the cooldown is 3 days``."""
    held = res.details.get("cooldown")
    if not isinstance(held, dict) or not held.get("held_back"):
        return ""
    return (
        f"{held['held_back']} is held back: released {held.get('age', '?')} ago,"
        f" and the cooldown is {held.get('min_age', '?')}"
    )
