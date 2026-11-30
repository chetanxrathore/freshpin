"""Property-based tests (Hypothesis): version ordering, constraint rewriting, the TOML
reader, and parsers that never crash on any input."""

from __future__ import annotations

import contextlib
import json
import os
import string
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("hypothesis")

from hypothesis import HealthCheck, assume, example, given, settings
from hypothesis import strategies as st
from packaging.version import Version as Pep440

from freshpin import toml_subset
from freshpin.auditors import PARSERS, project_runtimes
from freshpin.auditors.base import _FALLBACK_OP, _parse_constraint
from freshpin.versioning import ConstraintError, assess, max_version, parse_version, rewrite_spec

settings.register_profile(
    "freshpin", deadline=None, max_examples=200, suppress_health_check=[HealthCheck.too_slow]
)
# The nightly workflow runs many more examples: HYPOTHESIS_PROFILE=deep.
settings.register_profile("deep", parent=settings.get_profile("freshpin"), max_examples=5000)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "freshpin"))

small = st.integers(min_value=0, max_value=30)


# --- versions -----------------------------------------------------------------------------


@st.composite
def pep440_versions(draw: st.DrawFn) -> str:
    """PEP 440 versions in the forms registries publish: release, then one of a
    pre-release, a dev release or a post-release."""
    epoch = draw(st.sampled_from(["", "", "", "1!"]))
    release = ".".join(str(n) for n in draw(st.lists(small, min_size=1, max_size=4)))
    suffix = draw(
        st.one_of(
            st.just(""),
            st.builds(lambda tag, n: f"{tag}{n}", st.sampled_from(["a", "b", "rc"]), small),
            st.builds(lambda n: f".dev{n}", small),
            st.builds(lambda n: f".post{n}", small),
        )
    )
    return f"{epoch}{release}{suffix}"


@given(pep440_versions(), pep440_versions())
@example("1.0", "1.0.0")
@example("1.0.dev1", "1.0a1")
@example("1.0rc1", "1.0")
@example("1.0", "1.0.post1")
@example("1!0.1", "2.0")
def test_pep440_ordering_matches_packaging(a: str, b: str) -> None:
    va, vb = parse_version(a), parse_version(b)
    assert va is not None and vb is not None
    assert (va < vb) == (Pep440(a) < Pep440(b))
    assert (va == vb) == (Pep440(a) == Pep440(b))
    if va == vb:
        assert hash(va) == hash(vb)


@given(pep440_versions())
def test_parse_keeps_the_text_and_the_release(text: str) -> None:
    version = parse_version(text)
    assert version is not None and version.raw == text
    assert version.base == ".".join(str(n) for n in Pep440(text).release)
    assert version.is_prerelease == (Pep440(text).is_prerelease)


semver_pre = st.one_of(
    st.just(""),
    st.builds(lambda tag: f"-{tag}", st.sampled_from(["alpha", "beta", "rc"])),
    st.builds(lambda tag, n: f"-{tag}.{n}", st.sampled_from(["alpha", "beta", "rc"]), small),
)
semver = st.builds(lambda a, b, c, pre: f"{a}.{b}.{c}{pre}", small, small, small, semver_pre)


def semver_key(text: str) -> tuple[Any, ...]:
    core, _, pre = text.partition("-")
    release = tuple(int(p) for p in core.split("."))
    if not pre:
        return (release, 1, "", -1)
    tag, _, n = pre.partition(".")
    return (release, 0, tag, int(n) if n else -1)


@given(semver, semver)
@example("1.0.0-alpha", "1.0.0-alpha.1")
@example("1.0.0-beta.2", "1.0.0-beta.11")
@example("1.0.0-rc.1", "1.0.0")
def test_semver_ordering_follows_the_spec(a: str, b: str) -> None:
    va, vb = parse_version(a), parse_version(b)
    assert va is not None and vb is not None
    assert (va < vb) == (semver_key(a) < semver_key(b))
    assert parse_version("v" + a) == va


@given(st.lists(pep440_versions(), min_size=1, max_size=8))
def test_max_version_picks_the_newest_stable(candidates: list[str]) -> None:
    stable = [c for c in candidates if not Pep440(c).is_prerelease]
    best = max_version(candidates)
    if not stable:
        assert best is None
    else:
        assert best is not None and Pep440(best) == max(Pep440(c) for c in stable)


# --- constraint rewriting -----------------------------------------------------------------

FORMS = {
    "pep508": [">={v}", "~={v}", "=={v}", ">={v},<{next}", ">={v}, !={v}", ">{v}"],
    "poetry": ["^{v}", "~{v}", ">={v}", "{v}"],
    "npm": ["^{v}", "~{v}", "{v}", ">={v}", ">={v} <{next}", "{major}.x", ">{v}"],
    "cargo": ["{v}", "^{v}", "~{v}", "={v}", ">={v}", ">={v}, <{next}"],
}


@st.composite
def stale_declarations(draw: st.DrawFn) -> tuple[str, str, str]:
    """A declaration kind, a spec written against an old version, and a newer release."""
    kind = draw(st.sampled_from(sorted(FORMS)))
    old = draw(st.lists(small, min_size=1, max_size=3))
    if kind == "pep508" and len(old) == 1:
        old.append(0)  # ~= needs two components
    latest = draw(st.lists(small, min_size=3, max_size=3))
    v = ".".join(map(str, old))
    assume(Pep440(".".join(map(str, latest))) > Pep440(v))
    form = draw(st.sampled_from(FORMS[kind]))
    spec = form.format(v=v, next=old[0] + 1, major=old[0])
    return kind, spec, ".".join(map(str, latest))


@given(stale_declarations())
@example(("pep508", ">1.0", "2.0.0"))
@example(("npm", ">1.2.3", "1.2.4"))
@example(("pep508", "~=4.2", "5.2.3"))
@example(("npm", "18.x", "19.1.0"))
@example(("cargo", "0", "0.1.0"))  # found by Hypothesis: the fix was "0" again
@example(("npm", "0.x", "0.0.1"))  # found by Hypothesis: "0.0.1.x" is not a range
def test_a_suggested_spec_allows_the_release_it_targets(case: tuple[str, str, str]) -> None:
    """Applying freshpin's fix makes the finding go away: the new spec parses, allows the
    target release, and is not itself reported as outdated."""
    kind, spec, latest_text = case
    latest = parse_version(latest_text)
    assert latest is not None
    try:
        constraint = _parse_constraint(kind, spec)
    except ConstraintError:
        return
    new = rewrite_spec(constraint, latest, fallback_op=_FALLBACK_OP[kind])
    fixed = _parse_constraint(kind, new)
    assert fixed.allows(latest), (spec, new)
    for level in ("major", "minor", "patch"):
        assert not assess(fixed, latest, level=level).outdated, (spec, new, level)  # type: ignore[arg-type]


@given(st.text(max_size=40), st.sampled_from(sorted(FORMS)))
def test_constraint_parsing_never_crashes(spec: str, kind: str) -> None:
    try:
        constraint = _parse_constraint(kind, spec)
    except ConstraintError:
        return
    latest = parse_version("1.2.3")
    assert latest is not None
    assess(constraint, latest)
    rewrite_spec(constraint, latest, fallback_op=_FALLBACK_OP[kind])


# --- the TOML reader ----------------------------------------------------------------------

bare_keys = st.text(string.ascii_lowercase + string.digits + "_-", min_size=1, max_size=8)
quoted_keys = st.text(string.ascii_letters + " .é", min_size=1, max_size=8)
keys = st.one_of(bare_keys, quoted_keys)
# Anything but the control characters TOML requires escaped (and lone surrogates).
safe_text = st.text(
    st.characters(blacklist_categories=("Cs",), blacklist_characters="\x7f"), max_size=12
).filter(lambda s: all(c in "\t\n" or ord(c) >= 0x20 for c in s))
scalars = st.one_of(
    safe_text,
    st.integers(min_value=-(10**12), max_value=10**12),
    st.floats(allow_nan=False, allow_infinity=False, width=64),
    st.booleans(),
)
values = st.one_of(scalars, st.lists(scalars, max_size=4))
tables = st.dictionaries(keys, values, max_size=4)


def toml_key(key: str) -> str:
    return (
        key
        if all(c in string.ascii_letters + string.digits + "_-" for c in key)
        else json.dumps(key, ensure_ascii=False)
    )


def toml_value(value: Any, *, multiline: bool = False) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        if "'" not in value and "\n" not in value and value.isprintable() and len(value) % 2:
            return f"'{value}'"  # literal string, no escapes
        return json.dumps(value, ensure_ascii=False)
    items = [toml_value(v) for v in value]
    if multiline and items:
        return "[\n" + "".join(f"  {item},  # item\n" for item in items) + "]"
    return "[" + ", ".join(items) + "]"


@st.composite
def toml_documents(draw: st.DrawFn) -> tuple[str, dict[str, Any]]:
    """A TOML document in the subset and the data it holds."""
    top = draw(tables)
    subtables = draw(st.dictionaries(bare_keys, tables, max_size=3))
    for name in subtables:
        top.pop(name, None)
    lines = ["# settings", ""]
    for key, value in top.items():
        multiline = draw(st.booleans())
        lines.append(f"{toml_key(key)} = {toml_value(value, multiline=multiline)}  # note")
    for name, body in subtables.items():
        lines += ["", f"[ {name} ]"]
        lines += [f"{toml_key(k)}={toml_value(v)}" for k, v in body.items()]
    return "\n".join(lines) + "\n", {**top, **subtables}


@given(toml_documents())
@example(('[ t ]\n0="\x85"\nk = "\u2028"\n', {"t": {"0": "\x85", "k": "\u2028"}}))
def test_toml_subset_reads_what_was_written(doc: tuple[str, dict[str, Any]]) -> None:
    text, data = doc
    assert toml_subset.loads(text, prefer_stdlib=False) == data
    if toml_subset._tomllib is not None:  # the serializer above is real TOML
        assert toml_subset._tomllib.loads(text) == data


JUNK = """\
[project]
name = "demo"
description = \"\"\"
[tool.freshpin]
level = "major"
\"\"\"
authors = [{ name = "A", email = "a@example.com" }]
released = 2026-11-30T12:00:00Z

[[tool.other.items]]
x = { y = 1 }
"""


@given(toml_documents())
def test_toml_subset_reads_one_table_of_a_rich_pyproject(doc: tuple[str, dict[str, Any]]) -> None:
    text, data = doc
    body = text.replace("[ ", "[ tool.freshpin.")
    document = f"{JUNK}\n[tool.freshpin]\n{body}\n[tool.after]\nk = {{ inline = true }}\n"
    assert toml_subset.loads(document, tables="tool.freshpin", prefer_stdlib=False) == data
    if toml_subset._tomllib is not None:
        assert toml_subset.loads(document, tables="tool.freshpin") == data


@given(st.text(max_size=200))
def test_toml_subset_fails_only_with_toml_error(text: str) -> None:
    with contextlib.suppress(toml_subset.TOMLError):
        toml_subset.loads(text, prefer_stdlib=False)


# --- parsers never crash ------------------------------------------------------------------

FILES = {
    "pyproject": "pyproject.toml",
    "requirements": "requirements.txt",
    "package_json": "package.json",
    "cargo": "Cargo.toml",
    "workflow": ".github/workflows/ci.yml",
    "dockerfile": "Dockerfile",
    "compose": "compose.yaml",
}
FRAGMENTS = [
    "[project]",
    'requires-python = ">=3.9"',
    "dependencies = [",
    '  "fastapi>=0.100",',
    "\"requests==2.28.0 ; python_version<'3.9'\",",
    "]",
    "[tool.poetry.dependencies]",
    'django = { version = "^4.2", optional = true }',
    "[tool.uv.sources]",
    "[dependencies]",
    'serde = "1"',
    'tokio = { version = "1.0", features = ["full"] }',
    "[workspace.dependencies]",
    "-r other.txt",
    "--index-url https://example.com",
    "flask>=2 # comment",
    "git+https://github.com/a/b",
    "{",
    '"dependencies": {',
    '"react": "^18.2.0",',
    '"engines": { "node": ">=18" }',
    "}",
    "jobs:",
    "  steps:",
    "    - uses: actions/checkout@v4",
    "      uses: ./local",
    "    container: node:18",
    "runs-on: ubuntu-22.04",
    "FROM python:3.10-slim AS build",
    "FROM --platform=$BUILDPLATFORM node:${NODE}",
    "ARG NODE=20",
    "services:",
    "  db:",
    "    image: postgres:15",
    "image: redis@sha256:abc",
    "\t",
    "# freshpin: ignore",
    '"""',
    "'''",
]
texts = st.lists(st.one_of(st.sampled_from(FRAGMENTS), st.text(max_size=15)), max_size=25).map(
    "\n".join
)


@pytest.mark.parametrize("kind", sorted(FILES))
@given(text=texts)
def test_parsers_never_crash(kind: str, text: str) -> None:
    """Any input either parses or raises ValueError (reported as a file error). Anything
    else would abort a whole audit, and silence the hook."""
    path = Path("fuzz-project") / FILES[kind]
    try:
        refs = PARSERS[kind](path, text)
    except ValueError:
        return
    project_runtimes(path, refs)
    for ref in refs:
        assert ref.file == path and ref.line >= 1
