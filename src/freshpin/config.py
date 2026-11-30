"""Project settings: ``.freshpin.toml`` or ``[tool.freshpin]`` in ``pyproject.toml``.

.. code-block:: toml

    [tool.freshpin]
    level = "minor"              # smallest bump to report: major, minor or patch
    min-age = "3d"               # release-age cooldown ("0" turns it off)
    ignore = ["eslint*", "pypi:django"]
    exclude = ["examples/*"]
    floor-check = true           # false: library mode (see --no-floor-check)
    vuln-check = true            # false: skip the OSV check
    hook-mode = "tiered"         # tiered, strict or context

    [tool.freshpin.ecosystems.gha]   # per ecosystem: level and min-age
    level = "major"

The file is found by walking up from the audited path (or the current directory) to the
repository root, the first folder with ``.git``. In one folder, ``.freshpin.toml`` wins
over ``pyproject.toml``. Settings combine as: command-line flags, then environment
variables (``FRESHPIN_MIN_AGE``, ``FRESHPIN_HOOK_MODE``), then the file, then defaults.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from freshpin.cache import parse_duration
from freshpin.toml_subset import TOMLError, loads
from freshpin.versioning import Bump

CONFIG_FILE = ".freshpin.toml"
LEVELS = ("major", "minor", "patch")
HOOK_MODES = ("tiered", "strict", "context")
_TOP_KEYS = {
    "level",
    "min-age",
    "ignore",
    "exclude",
    "floor-check",
    "vuln-check",
    "hook-mode",
    "ecosystems",
}
_ECOSYSTEM_KEYS = {"level", "min-age"}


class ConfigError(ValueError):
    """A settings file that can't be used. The message names the file and the key."""


@dataclass(frozen=True)
class EcosystemSettings:
    level: Bump | None = None
    min_age: float | None = None


@dataclass(frozen=True)
class Config:
    """Settings from a file; ``None`` means "not set here"."""

    level: Bump | None = None
    min_age: float | None = None
    ignore: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    floor_check: bool | None = None
    vuln_check: bool | None = None
    hook_mode: str | None = None
    ecosystems: Mapping[str, EcosystemSettings] = field(default_factory=dict)
    source: Path | None = None
    warnings: tuple[str, ...] = ()

    def levels(self) -> dict[str, Bump]:
        return {eco: s.level for eco, s in self.ecosystems.items() if s.level}

    def min_ages(self) -> dict[str, float]:
        return {eco: s.min_age for eco, s in self.ecosystems.items() if s.min_age is not None}


def find_config(start: Path) -> Path | None:
    """The settings file that applies to ``start`` (a file or folder), if any."""
    folder = start if start.is_dir() else start.parent
    folder = folder.resolve()
    for candidate in (folder, *folder.parents):
        own = candidate / CONFIG_FILE
        if own.is_file():
            return own
        pyproject = candidate / "pyproject.toml"
        if pyproject.is_file() and _has_tool_table(pyproject):
            return pyproject
        if (candidate / ".git").exists():
            return None  # the repository root: settings above it belong to someone else
    return None


def _has_tool_table(pyproject: Path) -> bool:
    try:
        text = pyproject.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return False
    return "freshpin" in text and bool(_table(text, pyproject))


def _table(text: str, path: Path) -> dict[str, Any]:
    try:
        if path.name == "pyproject.toml":
            return loads(text, tables="tool.freshpin")
        return loads(text)
    except TOMLError as exc:
        raise ConfigError(f"{path}: {exc}") from None


def load_config(path: Path) -> Config:
    """Read and check one settings file."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{path}: {exc}") from None
    return parse_config(_table(text, path), path)


def discover(start: Path) -> Config:
    """The settings for ``start``, or empty settings when there is no file."""
    found = find_config(start)
    return load_config(found) if found is not None else Config()


def parse_config(data: Mapping[str, Any], source: Path | None = None) -> Config:
    where = str(source) if source else "settings"
    section = "[tool.freshpin]" if source and source.name == "pyproject.toml" else ""
    warnings = [
        f"{where}: unknown setting {section}{' ' if section else ''}{key!r} (ignored)"
        for key in data
        if key not in _TOP_KEYS
    ]

    def fail(key: str, message: str) -> ConfigError:
        return ConfigError(f"{where}: {key} {message}")

    ecosystems: dict[str, EcosystemSettings] = {}
    raw_ecosystems = data.get("ecosystems", {})
    if not isinstance(raw_ecosystems, dict):
        raise fail("ecosystems", "must be a table, e.g. [tool.freshpin.ecosystems.npm]")
    for name, values in raw_ecosystems.items():
        if not isinstance(values, dict):
            raise fail(f"ecosystems.{name}", "must be a table")
        eco = _ecosystem(name)
        if eco is None:
            raise fail(f"ecosystems.{name}", "is not an ecosystem freshpin knows")
        warnings += [
            f"{where}: unknown setting ecosystems.{name}.{key} (ignored)"
            for key in values
            if key not in _ECOSYSTEM_KEYS
        ]
        ecosystems[eco] = EcosystemSettings(
            level=_level(values.get("level"), f"ecosystems.{name}.level", fail),
            min_age=_duration(values.get("min-age"), f"ecosystems.{name}.min-age", fail),
        )
    hook_mode = data.get("hook-mode")
    if hook_mode is not None and hook_mode not in HOOK_MODES:
        raise fail("hook-mode", f"must be one of {', '.join(HOOK_MODES)}")
    return Config(
        level=_level(data.get("level"), "level", fail),
        min_age=_duration(data.get("min-age"), "min-age", fail),
        ignore=_strings(data.get("ignore"), "ignore", fail),
        exclude=_strings(data.get("exclude"), "exclude", fail),
        floor_check=_bool(data.get("floor-check"), "floor-check", fail),
        vuln_check=_bool(data.get("vuln-check"), "vuln-check", fail),
        hook_mode=hook_mode,
        ecosystems=ecosystems,
        source=source,
        warnings=tuple(warnings),
    )


def _ecosystem(name: str) -> str | None:
    from freshpin.registries import DOCKER_ALIASES, UnknownEcosystemError, canonical_ecosystem

    if name.lower() in DOCKER_ALIASES:
        return "eol"  # Docker images are judged by their endoflife.date product
    try:
        return canonical_ecosystem(name)
    except UnknownEcosystemError:
        return None


Fail = Any  # Callable[[str, str], ConfigError]


def _level(value: Any, key: str, fail: Fail) -> Bump | None:
    if value is None:
        return None
    if value not in LEVELS:
        raise fail(key, f"must be one of {', '.join(LEVELS)}")
    return cast(Bump, value)


def _duration(value: Any, key: str, fail: Fail) -> float | None:
    if value is None:
        return None
    if value == 0 and not isinstance(value, bool):
        return 0.0
    if not isinstance(value, str):
        raise fail(key, 'must be a duration such as "3d", "12h" or "0"')
    try:
        return parse_duration(value)
    except ValueError:
        raise fail(key, 'must be a duration such as "3d", "12h" or "0"') from None


def _bool(value: Any, key: str, fail: Fail) -> bool | None:
    if value is None:
        return None
    if not isinstance(value, bool):
        raise fail(key, "must be true or false")
    return value


def _strings(value: Any, key: str, fail: Fail) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise fail(key, "must be a list of strings")
    return tuple(value)
