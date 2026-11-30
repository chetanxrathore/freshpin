"""Project-compatible suggestions: the newest release that supports the project's runtime.

A project that still supports Python 3.9 cannot install a release that requires Python 3.10,
so suggesting it would break the install. Each registry says what every release needs:

* PyPI: ``requires_python`` per release, compared with the project's ``requires-python``
  (or Poetry's ``python``), or with a ``pyproject.toml`` next to a requirements file.
* crates.io: ``rust_version`` (the minimum Rust) per release, compared with the
  ``rust-version`` in ``Cargo.toml``.
* npm: ``engines.node`` per release, compared with the project's ``engines.node``. npm
  lists no requirements cheaply, so a few candidate releases are looked up one by one.

Only the project's *lowest* supported version is checked: it is the one a too-new
release breaks. Suggestions move back to the newest release that supports it (and that
also passed the cooldown), and the finding says which newer release had to be skipped.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from freshpin.auditors.base import DependencyRef, _parse_constraint
from freshpin.registries.base import Resolution
from freshpin.versioning import (
    ConstraintError,
    Version,
    parse_pep440,
    parse_semver_range,
    parse_version,
)

_RUST_VERSION_RE = re.compile(r"""^\s*rust-version\s*=\s*["']([^"']+)["']""", re.MULTILINE)
RUNTIMES = {"pypi": ("python", "Python"), "crates": ("rust", "Rust"), "npm": ("node", "Node.js")}
# npm needs a request per candidate; the newest release of each minor line is tried first.
NPM_LOOKUPS = 8

TimelineLoader = Callable[[], "Sequence[Sequence[Any]] | None"]
RequirementLoader = Callable[[str], "str | None"]


@dataclass(frozen=True)
class Runtimes:
    """The lowest Python, Node.js and Rust versions a project supports (``None``: unknown)."""

    python: Version | None = None
    node: Version | None = None
    rust: Version | None = None

    def floor(self, ecosystem: str) -> Version | None:
        attr = RUNTIMES.get(ecosystem, ("", ""))[0]
        value = getattr(self, attr, None) if attr else None
        return value if isinstance(value, Version) else None


def _floor(spec: str) -> Version | None:
    try:
        return _parse_constraint("runtime", spec).floor
    except ConstraintError:
        return None


def runtimes_from_refs(refs: Iterable[DependencyRef], text: str = "") -> Runtimes:
    """Floors from a file's own runtime declarations (``requires-python``, Poetry
    ``python``, ``engines.node``) and, for ``Cargo.toml``, its ``rust-version``."""
    python = node = None
    for ref in refs:
        if ref.kind != "runtime" or ref.ecosystem != "eol":
            continue
        if ref.name == "python" and python is None:
            python = _floor(ref.spec)
        elif ref.name == "nodejs" and node is None:
            node = _floor(ref.spec)
    rust_match = _RUST_VERSION_RE.search(text) if text else None
    rust = parse_version(rust_match.group(1)) if rust_match else None
    return Runtimes(python=python, node=node, rust=rust)


def _line(floor: Version) -> list[Version]:
    """The versions a floor stands for, at the precision it was written: ``18`` is any
    Node.js 18.x and ``3.9`` any Python 3.9.x, so its first and last releases are tried."""
    top = [*floor.release[:3], *([999999] * (3 - min(3, floor.precision)))]
    last = parse_version(".".join(str(part) for part in top))
    return [floor] if last is None or last == floor else [floor, last]


def supports(ecosystem: str, requires: str | None, floor: Version) -> bool:
    """Whether a release that needs ``requires`` runs on the project's ``floor``.

    The floor counts at the precision it was written: a project whose ``engines.node`` is
    ``>=18`` runs on Node.js 18, so a release that needs ``>=18.18.0`` fits. Unknown or
    unreadable requirements count as a fit.
    """
    if not requires:
        return True
    try:
        if ecosystem == "pypi":
            constraint = parse_pep440(requires)
        elif ecosystem == "npm":
            constraint = parse_semver_range(requires, bare="exact")
        elif ecosystem == "crates":
            minimum = parse_version(requires)
            return minimum is None or minimum <= _line(floor)[-1]
        else:
            return True
    except ConstraintError:
        return True
    return any(constraint.allows(version) for version in _line(floor))


def _requirement_of(entries: Sequence[Sequence[Any]], version: str) -> tuple[bool, str | None]:
    """``(known, requirement)`` for ``version`` in a timeline."""
    for entry in entries:
        if entry and str(entry[0]) == version:
            requires = entry[2] if len(entry) > 2 else None
            return True, requires if isinstance(requires, str) else None
    return False, None


def make_compatible(
    res: Resolution,
    runtimes: Runtimes,
    *,
    cutoff: float | None = None,
    load_timeline: TimelineLoader | None = None,
    load_requirement: RequirementLoader | None = None,
) -> Resolution:
    """``res`` moved back to the newest release that runs on the project's runtime.

    ``cutoff`` keeps the release-age cooldown: an older line's fresh backport is not picked
    either. npm passes ``load_timeline`` (its release history) and ``load_requirement``
    (one release's ``engines.node``).
    """
    floor = runtimes.floor(res.ecosystem)
    latest = parse_version(res.version) if res.ok and res.version else None
    if floor is None or latest is None:
        return res
    raw = res.details.get("timeline")
    entries: list[Sequence[Any]] = (
        [e for e in raw if isinstance(e, list) and e] if isinstance(raw, list) else []
    )
    known, requires = _requirement_of(entries, res.version or "")
    if not known and load_requirement is not None:
        requires = load_requirement(res.version or "")
    if supports(res.ecosystem, requires, floor):
        return res
    allow_pre = latest.is_prerelease
    if res.ecosystem == "npm":
        picked = _npm_candidate(
            res, floor, latest, cutoff, allow_pre, load_timeline, load_requirement
        )
    else:
        picked = _from_timeline(res.ecosystem, entries, floor, latest, cutoff, allow_pre)
    runtime = RUNTIMES[res.ecosystem][1]
    info: dict[str, Any] = {
        "newest": res.version,
        "requires": requires,
        "runtime": runtime,
        "floor": floor.raw,
    }
    if picked is None:
        return replace(res, details={**res.details, "compat": {**info, "found": False}})
    details = {**res.details, "compat": {**info, "found": True}}
    url = res.url.replace(res.version or "", picked) if res.url and res.version else res.url
    return replace(res, version=picked, url=url, details=details)


def _eligible(
    version: Version, latest: Version, when: Any, cutoff: float | None, allow_pre: bool
) -> bool:
    if version >= latest or (version.is_prerelease and not allow_pre):
        return False
    # An unknown release date can't be held back, the same rule the cooldown follows.
    return cutoff is None or not isinstance(when, int) or when <= cutoff


def _from_timeline(
    ecosystem: str,
    entries: Sequence[Sequence[Any]],
    floor: Version,
    latest: Version,
    cutoff: float | None,
    allow_pre: bool,
) -> str | None:
    best: tuple[Version, str] | None = None
    for entry in entries:
        version = parse_version(str(entry[0]))
        when = entry[1] if len(entry) > 1 else None
        requires = entry[2] if len(entry) > 2 and isinstance(entry[2], str) else None
        if version is None or not _eligible(version, latest, when, cutoff, allow_pre):
            continue
        if supports(ecosystem, requires, floor) and (best is None or version > best[0]):
            best = (version, str(entry[0]))
    return best[1] if best else None


def _npm_candidate(
    res: Resolution,
    floor: Version,
    latest: Version,
    cutoff: float | None,
    allow_pre: bool,
    load_timeline: TimelineLoader | None,
    load_requirement: RequirementLoader | None,
) -> str | None:
    """Find the newest release that runs on ``floor`` with a handful of npm lookups.

    A package's runtime requirement only ever rises, so the newest release of each major
    is tried first, newest major first. The first one that fits marks the line to use, and
    then the minor lines of the major above it are searched (by halving) in case that
    major's early releases still fit too. At most :data:`NPM_LOOKUPS` lookups are made.
    """
    if load_timeline is None or load_requirement is None:
        return None
    newest: dict[tuple[int, int], tuple[Version, str]] = {}  # newest release per minor line
    for entry in load_timeline() or []:
        version = parse_version(str(entry[0]))
        when = entry[1] if len(entry) > 1 else None
        if version is None or not _eligible(version, latest, when, cutoff, allow_pre):
            continue
        line = (version.major, version.minor)
        if line not in newest or version > newest[line][0]:
            newest[line] = (version, str(entry[0]))
    budget = [NPM_LOOKUPS]
    checked: dict[str, bool] = {}

    def fits(text: str) -> bool | None:
        if text not in checked:
            if budget[0] <= 0:
                return None
            budget[0] -= 1
            checked[text] = supports("npm", load_requirement(text), floor)
        return checked[text]

    majors = sorted({line[0] for line in newest}, reverse=True)
    found_major: int | None = None
    above: int | None = None  # the newest major whose newest release did not fit
    for major in majors:
        top = max((v for (m, _), v in newest.items() if m == major), key=lambda item: item[0])
        verdict = fits(top[1])
        if verdict is None:
            break
        if verdict:
            found_major = major
            break
        above = major
    best = None
    if found_major is not None:
        best = max(
            (v for (m, _), v in newest.items() if m == found_major), key=lambda item: item[0]
        )[1]
    if above is not None:  # early minors of the major above may still fit
        lines = sorted((v for (m, _), v in newest.items() if m == above), key=lambda i: i[0])
        low, high = 0, len(lines) - 2  # the newest line of that major is known not to fit
        while low <= high:
            middle = (low + high) // 2
            verdict = fits(lines[middle][1])
            if verdict is None:
                break
            if verdict:
                best = lines[middle][1]
                low = middle + 1
            else:
                high = middle - 1
    return best


def compat_note(res: Resolution) -> str:
    """``0.165.0 needs Python >=3.10, but this project supports Python 3.9``."""
    info = res.details.get("compat")
    if not isinstance(info, dict) or not info.get("newest"):
        return ""
    needs = f" {info['requires']}" if info.get("requires") else " a newer release"
    note = (
        f"{info['newest']} needs {info.get('runtime', '')}{needs}, but this project supports"
        f" {info.get('runtime', '')} {info.get('floor', '?')}"
    )
    if info.get("found") is False:
        note += ", and no older release that does was found"
    return note


def requirements_project(path: Path) -> Path | None:
    """The ``pyproject.toml`` that describes a requirements file's project, if any."""
    for folder in (path.parent, path.parent.parent):
        candidate = folder / "pyproject.toml"
        if candidate.is_file():
            return candidate
    return None
