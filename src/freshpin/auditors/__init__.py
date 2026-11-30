"""File discovery, parsing dispatch and the ``audit`` orchestration."""

from __future__ import annotations

import contextlib
import fnmatch
import os
import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import date
from functools import partial
from pathlib import Path

from freshpin import __version__
from freshpin.auditors.base import (
    _PIN_KINDS,
    STATUSES,
    DependencyRef,
    Finding,
    display_path,
    evaluate,
    pinned_version,
    release_state,
    vulnerable_fix,
    with_status,
)
from freshpin.auditors.cargo_toml import parse_cargo_toml
from freshpin.auditors.compat import (
    Runtimes,
    compat_note,
    make_compatible,
    requirements_project,
    runtimes_from_refs,
)
from freshpin.auditors.docker import parse_compose, parse_dockerfile
from freshpin.auditors.github_workflows import parse_workflow
from freshpin.auditors.package_json import parse_package_json
from freshpin.auditors.pyproject import parse_pyproject, parse_requirements
from freshpin.registries import Resolution, Resolver
from freshpin.registries.dockerhub import TagChecker
from freshpin.registries.endoflife import cycles_from_details, sort_cycles
from freshpin.registries.osv import OSV_ECOSYSTEMS, VulnerabilityChecker, advisory_note
from freshpin.versioning import Bump, Version, is_breaking, parse_version, truncate

__all__ = [
    "AuditReport",
    "DependencyRef",
    "Finding",
    "FitToProject",
    "audit_paths",
    "detect_kind",
    "discover_files",
    "folder_runtimes",
    "parse_file",
]

# The version of the --json documents. It changes only when a field is removed, renamed
# or changes meaning; new fields can appear at any time (docs/CONTRACT.md).
JSON_SCHEMA_VERSION = 1

Parser = Callable[[Path, str], list[DependencyRef]]
PARSERS: dict[str, Parser] = {
    "pyproject": parse_pyproject,
    "requirements": parse_requirements,
    "package_json": parse_package_json,
    "cargo": parse_cargo_toml,
    "workflow": parse_workflow,
    "dockerfile": parse_dockerfile,
    "compose": parse_compose,
}

SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    "bower_components",
    ".venv",
    "venv",
    ".tox",
    ".nox",
    "__pycache__",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    "site-packages",
    "target",
    "dist",
    "build",
    ".next",
    ".nuxt",
    ".svelte-kit",
    ".turbo",
    ".terraform",
    ".cache",
}

_REQUIREMENTS_RE = re.compile(r"^(?:.*[-_.])?requirements(?:[-_.].*)?\.(?:txt|in)$")
_COMPOSE_RE = re.compile(r"^(?:docker-)?compose(?:[-_.][\w.-]*)?\.ya?ml$")


def detect_kind(path: Path) -> str | None:
    """Which auditor understands ``path`` (by file name), or ``None``."""
    name = path.name
    lower = name.lower()
    if name == "pyproject.toml":
        return "pyproject"
    if name == "package.json":
        return "package_json"
    if name == "Cargo.toml":
        return "cargo"
    if _REQUIREMENTS_RE.match(lower) or (
        path.parent.name == "requirements" and lower.endswith((".txt", ".in"))
    ):
        return "requirements"
    if lower.endswith((".yml", ".yaml")):
        parts = [p.lower() for p in path.parts]
        for i in range(len(parts) - 2):
            if parts[i] == ".github" and parts[i + 1] == "workflows":
                return "workflow"
        if lower in ("action.yml", "action.yaml"):
            return "workflow"
        if _COMPOSE_RE.match(lower):
            return "compose"
        return None
    if (
        lower in ("dockerfile", "containerfile")
        or lower.startswith(("dockerfile.", "containerfile."))
        or lower.endswith((".dockerfile", ".containerfile"))
    ):
        return "dockerfile"
    return None


def _excluded(rel: str, patterns: Sequence[str]) -> bool:
    return any(
        fnmatch.fnmatch(rel, p) or fnmatch.fnmatch(rel, p.rstrip("/") + "/*") for p in patterns
    )


def discover_files(root: Path, *, exclude: Sequence[str] = ()) -> list[Path]:
    """Recursively find every supported file under ``root`` (skipping vendored dirs)."""
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        current = Path(dirpath)
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in SKIP_DIRS
            and not d.endswith(".egg-info")
            and not _excluded((current / d).relative_to(root).as_posix(), exclude)
        )
        for filename in sorted(filenames):
            path = current / filename
            rel = path.relative_to(root).as_posix()
            if detect_kind(path) and not _excluded(rel, exclude):
                found.append(path)
    return sorted(found, key=lambda p: p.relative_to(root).as_posix())


def parse_file(path: Path, kind: str | None = None) -> list[DependencyRef]:
    kind = kind or detect_kind(path)
    if kind is None:
        raise ValueError(f"unsupported file type: {path.name}")
    text = path.read_text(encoding="utf-8-sig")  # tolerate a UTF-8 byte-order mark
    return PARSERS[kind](path, text)


@dataclass
class AuditReport:
    files: list[Path] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    base: Path | None = None

    @property
    def outdated(self) -> list[Finding]:
        return [f for f in self.findings if f.status == "outdated"]

    @property
    def flagged(self) -> list[Finding]:
        """Everything that needs a change: outdated, missing and yanked findings."""
        return [f for f in self.findings if f.flagged]

    @property
    def unconfirmed(self) -> list[Finding]:
        """Exact pins that may not exist: absent from a cached list, not re-checked live."""
        return [f for f in self.findings if f.unconfirmed]

    def counts(self) -> dict[str, int]:
        tally = Counter(f.status for f in self.findings)
        return {status: tally.get(status, 0) for status in STATUSES}

    def to_dict(self) -> dict[str, object]:
        """The ``audit --json`` document (see ``docs/schema/audit-v1.json``)."""
        return {
            "schema_version": JSON_SCHEMA_VERSION,
            "freshpin_version": __version__,
            "summary": {
                "files": len(self.files),
                "checked": len(self.findings),
                **self.counts(),
            },
            "files": [display_path(p, self.base) for p in self.files],
            "findings": [f.to_dict(self.base) for f in self.findings],
            "errors": self.errors,
        }


def _matches_any(ref: DependencyRef, names: Iterable[str]) -> bool:
    candidates = {ref.name.lower(), ref.display_name.lower(), f"{ref.ecosystem}:{ref.name}".lower()}
    return any(fnmatch.fnmatch(c, pat.lower()) for pat in names for c in candidates)


def audit_paths(
    paths: Sequence[Path],
    resolver: Resolver,
    *,
    level: Bump = "minor",
    ignore: Sequence[str] = (),
    exclude: Sequence[str] = (),
    today: date | None = None,
    base: Path | None = None,
    line_filter: Callable[[DependencyRef], bool] | None = None,
    verify_tags: bool = True,
    check_floors: bool = True,
    check_vulns: bool = True,
    extra_refs: Sequence[DependencyRef] = (),
    levels: Mapping[str, Bump] | None = None,
) -> AuditReport:
    """Discover, parse, resolve (concurrently) and evaluate every declaration."""
    report = AuditReport(base=base)
    for path in paths:
        if path.is_dir():
            report.files.extend(discover_files(path, exclude=exclude))
        elif path.is_file():
            if detect_kind(path) is None:
                report.errors.append(f"{display_path(path, base)}: unsupported file type")
            else:
                report.files.append(path)
        else:
            report.errors.append(f"{display_path(path, base)}: no such file or directory")
    refs: list[DependencyRef] = []
    runtimes: dict[Path, Runtimes] = {}
    for file in report.files:
        try:
            parsed = parse_file(file)
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            report.errors.append(f"{display_path(file, base)}: {exc}")
            continue
        runtimes[file] = project_runtimes(file, parsed)  # from the whole file, not the filter
        for ref in sorted(parsed, key=lambda r: r.line):
            if line_filter is not None and not line_filter(ref):
                continue
            if ignore and _matches_any(ref, ignore):
                ref = with_status(ref, "skipped", "ignored (--ignore)")
            refs.append(ref)
    refs.extend(extra_refs)  # e.g. packages named by a shell command (the hook)
    lookups = [(r.ecosystem, r.name) for r in refs if r.needs_lookup]
    resolutions = resolver.resolve_many(lookups) if lookups else {}
    resolutions = check_pinned_releases(refs, resolutions, resolver)
    if extra_refs and base is not None:  # shell commands run in the project at ``base``
        runtimes.setdefault(Path("command"), folder_runtimes(base))
    fitted = FitToProject(resolver)
    used: list[Resolution | None] = []
    raw: list[Resolution | None] = []
    report.findings = []
    for ref in refs:
        unfitted = resolutions.get((ref.ecosystem, ref.name))
        raw.append(unfitted)
        res = fitted(ref, unfitted, runtimes.get(ref.file))
        ref_level = (levels or {}).get(ref.ecosystem, level)
        finding = evaluate(ref, res, level=ref_level, today=today, floors=check_floors)
        note = compat_note(res) if res is not None and finding.flagged else ""
        if note:  # why the suggestion is not the newest release
            finding = replace(finding, note="; ".join(n for n in (finding.note, note) if n))
        report.findings.append(finding)
        used.append(res)
    resolver.cache.flush()
    if check_vulns:
        osv = VulnerabilityChecker(resolver.http, resolver.cache, offline=resolver.offline)
        report.findings, complete = flag_vulnerabilities(report.findings, used, osv, raw)
        if not complete:
            report.errors.append("vulnerability check incomplete: OSV could not be reached")
    if verify_tags:
        checker = TagChecker(resolver.http, resolver.cache, offline=resolver.offline)
        report.findings = verify_docker_suggestions(
            report.findings, checker, OsVariants(resolver, today or date.today())
        )
        resolver.cache.flush()
    return report


Key = tuple[str, str]
Release = tuple[str, str, str]  # (ecosystem, name, version)


def _join(*notes: str) -> str:
    return "; ".join(n for n in notes if n)


def flag_vulnerabilities(
    findings: Sequence[Finding],
    resolutions: Sequence[Resolution | None],
    checker: VulnerabilityChecker,
    unfitted: Sequence[Resolution | None] | None = None,
) -> tuple[list[Finding], bool]:
    """Mark exact pins with known vulnerabilities, and say when a suggestion has some too.

    One OSV batch covers every exact pin and every suggested version. A vulnerable pin
    that is otherwise fine gets a forward suggestion (see :func:`vulnerable_fix`), checked
    in a second, small batch. Missing pins are skipped (they don't exist), and a yanked pin
    keeps its status with the advisories added to its note.
    """
    out = list(findings)
    pins: dict[int, Release] = {}
    targets: dict[int, Release] = {}
    newest: dict[int, Release] = {}  # the newest release, when a fix stays on the pin's line
    for i, (finding, res) in enumerate(zip(findings, resolutions)):
        ref = finding.ref
        if ref.ecosystem not in OSV_ECOSYSTEMS or finding.status in ("missing", "error"):
            continue
        name = res.name if res is not None else ref.name
        pinned = pinned_version(ref) if ref.needs_lookup else None
        if pinned is not None:
            pins[i] = (ref.ecosystem, name, pinned.raw)
        if finding.flagged and finding.target:
            targets[i] = (ref.ecosystem, name, finding.target)
    found, complete = checker.check([*pins.values(), *targets.values()])
    for i, item in pins.items():
        ids = found.get(item)
        finding, res = out[i], resolutions[i]
        if not ids or res is None:
            continue
        advisories = advisory_note(ids)
        if finding.status == "yanked":
            out[i] = replace(finding, note=_join(finding.note, advisories))
            continue
        pinned = parse_version(item[2])
        current = parse_version(finding.target) if finding.target else None
        if pinned is None or (
            finding.suggested and current is not None and not is_breaking(pinned, current)
        ):
            out[i] = replace(finding, status="vulnerable", note=_join(advisories, finding.note))
            continue
        # No suggestion yet, or one that jumps a major version: the newest release on the
        # pin's own line fixes the vulnerability without a migration. The major upgrade is
        # still named, and left to the normal outdated check. A fix only moves forward, so
        # when fitting the project's runtime moved the release behind the pin (the project
        # claims an older runtime than its own pins need), the unfitted lookup is used.
        fitted_version = parse_version(res.version) if res.version else None
        if unfitted is not None and (fitted_version is None or fitted_version <= pinned):
            res = unfitted[i] or res
        suggested, target, bump, how = vulnerable_fix(finding.ref, res, pinned)
        if suggested is None and finding.suggested:
            out[i] = replace(finding, status="vulnerable", note=_join(advisories, finding.note))
            continue
        if target and res.version and target != res.version:
            how = _join(how, f"{res.version} is the newest release")
        generic = ("constraint excludes the latest release", "floor is a breaking release behind")
        rest = _join(*(n for n in finding.note.split("; ") if n not in generic))
        out[i] = replace(
            finding,
            status="vulnerable",
            suggested=suggested,
            target=target,
            bump=bump,
            note=_join(advisories, how, rest),
        )
        if target:
            targets[i] = (item[0], item[1], target)
            if res.version and target != res.version:
                newest[i] = (item[0], item[1], res.version)
    more, done = checker.check([t for t in (*targets.values(), *newest.values()) if t not in found])
    found.update(more)
    for i, item in newest.items():  # the in-line fix is vulnerable too, the newest release not
        finding, res = out[i], resolutions[i]
        pinned = parse_version(pins[i][2])
        if res is None or pinned is None or not found.get(targets[i]) or found.get(item) != []:
            continue
        line_fix = targets[i][2]
        suggested, target, bump, how = vulnerable_fix(finding.ref, res, pinned, on_line=False)
        kept = [n for n in finding.note.split("; ") if not n.endswith("is the newest release")]
        note = f"{line_fix}, the newest release on this line, has known vulnerabilities too"
        out[i] = replace(
            finding,
            suggested=suggested,
            target=target,
            bump=bump,
            note=_join(*kept, how, note),
        )
        targets[i] = item
    for i, item in targets.items():
        ids = found.get(item)
        finding = out[i]
        if ids and finding.flagged and finding.target == item[2]:
            note = f"{item[2]} has {advisory_note(ids)}".replace(" has 1 known", " has a known")
            out[i] = replace(finding, note=_join(finding.note, note))
    return out, complete and done


def project_runtimes(file: Path, parsed: Sequence[DependencyRef]) -> Runtimes:
    """The runtime floors that apply to ``file``: its own declarations, a ``Cargo.toml``'s
    ``rust-version``, or for a requirements file the ``pyproject.toml`` beside it."""
    text = ""
    if file.name == "Cargo.toml":
        try:
            text = file.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            text = ""
    found = runtimes_from_refs(parsed, text)
    if found.python is None and detect_kind(file) == "requirements":
        project = requirements_project(file)
        if project is not None:
            with contextlib.suppress(OSError, UnicodeDecodeError, ValueError):
                found = replace(found, python=runtimes_from_refs(parse_file(project)).python)
    return found


def folder_runtimes(folder: Path) -> Runtimes:
    """Runtime floors from the ``pyproject.toml``, ``package.json`` and ``Cargo.toml`` in
    ``folder`` (used for ``freshpin resolve`` and for shell commands run there)."""
    found = Runtimes()
    for name in ("pyproject.toml", "package.json", "Cargo.toml"):
        path = folder / name
        if not path.is_file():
            continue
        try:
            more = project_runtimes(path, parse_file(path))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        found = Runtimes(
            python=found.python or more.python,
            node=found.node or more.node,
            rust=found.rust or more.rust,
        )
    return found


class FitToProject:
    """Moves each package lookup back to the newest release the declaring project can run
    (see :mod:`freshpin.auditors.compat`), once per package and runtime floor."""

    def __init__(self, resolver: Resolver) -> None:
        self.resolver = resolver
        self.now = resolver.clock()
        self.done: dict[tuple[str, str, str], Resolution] = {}

    def cutoff(self, ecosystem: str) -> float | None:
        min_age = self.resolver.min_age_for(ecosystem)
        return self.now - min_age if min_age > 0 else None

    def __call__(
        self, ref: DependencyRef, res: Resolution | None, found: Runtimes | None
    ) -> Resolution | None:
        if res is None or found is None or not ref.needs_lookup or ref.kind not in _PIN_KINDS:
            return res
        floor = found.floor(res.ecosystem)
        if floor is None:
            return res
        key = (res.ecosystem, res.name, floor.raw)
        if key not in self.done:
            npm = res.ecosystem == "npm"
            self.done[key] = make_compatible(
                res,
                found,
                cutoff=self.cutoff(res.ecosystem),
                load_timeline=partial(self.resolver.npm_timeline, res.name) if npm else None,
                load_requirement=partial(self._engines, res.name) if npm else None,
            )
        return self.done[key]

    def _engines(self, name: str, version: str) -> str | None:
        facts = self.resolver.release_facts("npm", name, version)
        node = facts.get("engines_node") if facts else None
        return node if isinstance(node, str) else None


def check_pinned_releases(
    refs: Sequence[DependencyRef], resolutions: dict[Key, Resolution], resolver: Resolver
) -> dict[Key, Resolution]:
    """Gather what evaluation needs to tell whether exact pins exist and are not yanked.

    * A pin that is absent from a *cached* version list (PyPI, crates.io) may simply be
      newer than the cache, so that package is fetched again, live, before it is reported
      as missing. Offline, it stays unconfirmed and is not reported.
    * npm's package lookup lists no versions, so each exact pin that is not the latest
      release gets one small, cached per-version lookup, merged in as ``releases``.
    * A version confirmed missing live is remembered for a few minutes
      (:data:`~freshpin.registries.MISSING_TTL_SECONDS`), so an agent editing the file
      again before fixing it does not trigger another full download each time.
    """
    refetch: dict[Key, None] = {}
    recheck: list[tuple[Release, Key, Version]] = []
    per_version: dict[Release, Key] = {}
    known: dict[Key, dict[str, object]] = {}  # facts merged into details["releases"]
    for ref in refs:
        key = (ref.ecosystem, ref.name)
        res = resolutions.get(key)
        pinned = pinned_version(ref) if ref.needs_lookup else None
        if pinned is None or res is None or not res.ok:
            continue
        state, _ = release_state(res, pinned)
        item = (res.ecosystem, res.name, pinned.raw)
        if state == "unconfirmed":
            if resolver.confirmed_missing(*item):
                known.setdefault(key, {})[pinned.raw] = {"published": False}
            else:
                refetch[key] = None
                recheck.append((item, key, pinned))
        elif state == "unknown":
            per_version[item] = key
    out = dict(resolutions)
    if refetch and not resolver.offline:
        for key, res in resolver.resolve_many(list(refetch), refresh=True).items():
            if res.ok and not res.cached:
                out[key] = res
    for item, key, pinned in recheck:
        if out[key] is not resolutions[key] and release_state(out[key], pinned)[0] == "missing":
            resolver.remember_missing(*item)
    for item, facts in resolver.check_releases(per_version).items():
        known.setdefault(per_version[item], {})[item[2]] = facts
    for key, found in known.items():
        res = out[key]
        previous = res.details.get("releases")
        merged = {**(previous if isinstance(previous, dict) else {}), **found}
        out[key] = replace(res, details={**res.details, "releases": merged})
    resolver.cache.flush()
    return out


class OsVariants:
    """Current replacements for OS-specific Docker tag suffixes, from endoflife.date.

    ``-buster``/``-bullseye`` -> ``-trixie``/``-bookworm``; ``-focal`` -> ``-noble``...;
    ``-alpine3.14`` -> ``-alpine3.24`` or ``-alpine``. Looked up lazily, once.
    """

    def __init__(self, resolver: Resolver, today: date) -> None:
        self.resolver = resolver
        self.today = today
        self._families: list[tuple[set[str], list[str]]] | None = None

    def _load(self) -> list[tuple[set[str], list[str]]]:
        if self._families is None:
            found = self.resolver.resolve_many(
                [("eol", "debian"), ("eol", "ubuntu"), ("eol", "alpine-linux")]
            )
            families: list[tuple[set[str], list[str]]] = []
            for product in ("debian", "ubuntu"):
                res = found[("eol", product)]
                cycles = sort_cycles(cycles_from_details(res.details))
                known = {c.codename_slug for c in cycles if c.codename_slug}
                current = [
                    slug
                    for c in cycles
                    if (slug := c.codename_slug)
                    and c.is_released(self.today)
                    and not c.is_eol(self.today)
                    and (product == "debian" or c.is_lts(self.today))
                ]
                families.append((known, current[:2]))
            alpine = found[("eol", "alpine-linux")]
            cycles = sort_cycles(cycles_from_details(alpine.details))
            current_alpine = [f"alpine{c.cycle}" for c in cycles if not c.is_eol(self.today)]
            families.append(({"alpine"}, [*current_alpine[:1], "alpine"]))
            self._families = families
        return self._families

    def alternatives(self, suffix: str) -> list[str]:
        """Rewrites of ``suffix`` that swap an old OS release for a current one."""
        out: list[str] = []
        for known, current in self._load():
            for token in re.findall(r"[a-z]+[0-9.]*", suffix):
                base = re.sub(r"[0-9.]+$", "", token) if token.startswith("alpine") else token
                if base not in known and not (base == "alpine" and "alpine" in known):
                    continue
                for replacement in current:
                    candidate = suffix.replace(token, replacement, 1)
                    if candidate != suffix and candidate not in out:
                        out.append(candidate)
        return out


def _tag_of(image: str, rendered: str) -> str:
    """``postgres:19-alpine@sha256:x`` with image ``postgres`` -> ``19-alpine``."""
    return rendered[len(image) + 1 :].split("@", 1)[0] if rendered.startswith(image + ":") else ""


def _version_forms(value: str, latest: str | None) -> list[str]:
    """Spellings of the target version to try, most precise first (12.3.4, 12.3, 12)."""
    forms = [value]
    parsed = parse_version(latest) if latest else None
    if latest:
        forms.append(latest)
    if parsed is not None:
        forms += [truncate(parsed, n).raw for n in range(parsed.precision - 1, 0, -1)]
    return [f for f in dict.fromkeys(forms) if f]


def _verify_one(finding: Finding, checker: TagChecker, os_variants: OsVariants | None) -> Finding:
    ref = finding.ref
    if finding.status != "outdated" or not ref.image or not finding.suggested:
        return finding
    tag = _tag_of(ref.image, finding.suggested)
    exists = checker.exists(ref.image, tag)
    if exists is not False:
        return replace(finding, verified=exists)
    # The short tag is not published (e.g. elasticsearch:9.5): try the full version.
    if finding.latest:
        alternative = ref.render(finding.latest)
        alt_tag = _tag_of(ref.image, alternative)
        if alt_tag and alt_tag != tag and checker.exists(ref.image, alt_tag):
            note = f"{ref.image}:{tag} is not published; use the full version tag"
            return replace(
                finding,
                suggested=alternative,
                verified=True,
                note="; ".join(n for n in (finding.note, note) if n),
            )
    # The OS variant in the suffix may be retired (python:3.15-buster): try current ones.
    head, _, tail = ref.template.partition("{spec}")
    suffix, at, digest = tail.partition("@")
    if os_variants is not None and finding.suggested.startswith(head):
        value = finding.suggested[len(head) : len(finding.suggested) - len(tail)]
        for alt_suffix in os_variants.alternatives(suffix):
            for version in _version_forms(value, finding.latest):
                candidate = f"{head}{version}{alt_suffix}{at}{digest}"
                alt_tag = _tag_of(ref.image, candidate)
                if checker.exists(ref.image, alt_tag):
                    old, new = suffix.lstrip("-"), alt_suffix.lstrip("-")
                    note = f"{old} variant is not published for {value}; using {new}"
                    return replace(
                        finding,
                        suggested=candidate,
                        verified=True,
                        note="; ".join(n for n in (finding.note, note) if n),
                    )
    note = f"{ref.image}:{tag} not found on Docker Hub - pick an available tag"
    return replace(finding, verified=False, note="; ".join(n for n in (finding.note, note) if n))


def verify_docker_suggestions(
    findings: list[Finding], checker: TagChecker, os_variants: OsVariants | None = None
) -> list[Finding]:
    """Confirm suggested Docker Hub tags exist (concurrently); repair or flag the rest."""
    todo = [i for i, f in enumerate(findings) if f.status == "outdated" and f.ref.image]
    if not todo:
        return findings
    out = list(findings)
    with ThreadPoolExecutor(max_workers=min(8, len(todo))) as pool:
        checked = list(pool.map(lambda i: _verify_one(findings[i], checker, os_variants), todo))
    for i, verified in zip(todo, checked):
        out[i] = verified
    return out
