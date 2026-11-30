"""Settings files: ``.freshpin.toml`` and ``[tool.freshpin]``, and how they combine."""

from __future__ import annotations

import io
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from conftest import FakeHttp
from freshpin.cli import main
from freshpin.config import (
    Config,
    ConfigError,
    EcosystemSettings,
    discover,
    find_config,
    load_config,
    parse_config,
)
from freshpin.toml_subset import TOMLError, loads
from test_hook import call, write_payload

PYPROJECT = """\
[project]
name = "demo"
description = \"\"\"
[tool.freshpin]
level = "patch"
\"\"\"

[tool.freshpin]
level = "major"            # only major upgrades
min-age = "7d"
ignore = [
  "eslint*",  # a comment
  'pypi:django',
]
"quoted" = true

[tool.freshpin.ecosystems.npm]
min-age = "14d"

[tool.other]
inline = { a = 1, b = [1, 2] }
when = 1979-05-27T07:32:00Z

[[tool.uv.index]]
name = "x"
"""

SAMPLES = [
    ('level = "minor"\nvuln-check = false\n', None),
    ('s = "tab\\there \\u00e9 \\"q\\""\nn = -1_000\nf = 2.5e3\nempty = []\n', None),
    ('[ecosystems."github"]\nlevel = "major"\n[ecosystems.npm]\nmin-age = "0"\n', None),
    ("arr = [\n  'a',\n  \"b\",  # c\n]\n", None),
    (PYPROJECT, "tool.freshpin"),
    ('[project]\nname = "x"\n', "tool.freshpin"),
]


@pytest.mark.parametrize(("text", "tables"), SAMPLES)
def test_subset_reader_agrees_with_tomllib(text: str, tables: str | None) -> None:
    ours = loads(text, tables=tables, prefer_stdlib=False)
    if sys.version_info >= (3, 11):
        assert ours == loads(text, tables=tables, prefer_stdlib=True)
    if tables:
        assert "level" not in ours or ours["level"] == "major"  # the decoy string is skipped


@pytest.mark.parametrize(
    "text",
    [
        "x = { a = 1 }\n",  # inline tables aren't part of the subset
        'x = """\nlong\n"""\n',
        "x = 1979-05-27\n",
        "[[array]]\nx = 1\n",
        "x = 1\nx = 2\n",  # defined twice
        "x = [1, 2\n",
        'x = "open\n',
        "just words\n",
    ],
)
def test_subset_reader_rejects_what_it_does_not_understand(text: str) -> None:
    with pytest.raises(TOMLError):
        loads(text, prefer_stdlib=False)


def test_find_config(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    deep = repo / "services" / "api"
    deep.mkdir(parents=True)
    assert find_config(deep) is None
    (repo / "pyproject.toml").write_text('[project]\nname = "x"\n')  # no [tool.freshpin]
    assert find_config(deep) is None
    (repo / "pyproject.toml").write_text('[tool.freshpin]\nlevel = "major"\n')
    assert find_config(deep / "requirements.txt") == (repo / "pyproject.toml").resolve()
    (deep / ".freshpin.toml").write_text('level = "patch"\n')
    assert find_config(deep) == (deep / ".freshpin.toml").resolve()  # the nearest wins
    (tmp_path / ".freshpin.toml").write_text('level = "minor"\n')  # above the repository root
    assert find_config(repo) == (repo / "pyproject.toml").resolve()
    assert discover(tmp_path / "elsewhere").level == "minor"


def test_parse_and_validate(tmp_path: Path) -> None:
    path = tmp_path / "pyproject.toml"
    path.write_text(PYPROJECT)
    config = load_config(path)
    assert (config.level, config.min_age, config.ignore) == (
        "major",
        7 * 86400,
        ("eslint*", "pypi:django"),
    )
    assert config.ecosystems == {"npm": EcosystemSettings(min_age=14 * 86400)}
    assert config.min_ages() == {"npm": 14 * 86400} and config.levels() == {}
    assert config.warnings == (f"{path}: unknown setting [tool.freshpin] 'quoted' (ignored)",)
    aliases = parse_config({"ecosystems": {"github": {"level": "major"}, "docker": {"min-age": 0}}})
    assert aliases.levels() == {"gha": "major"} and aliases.min_ages() == {"eol": 0.0}
    assert parse_config({"ignore": "one"}).ignore == ("one",)


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"level": "huge"}, "level must be one of major, minor, patch"),
        ({"min-age": 7}, 'min-age must be a duration such as "3d"'),
        ({"min-age": "soon"}, "min-age must be a duration"),
        ({"ignore": [1]}, "ignore must be a list of strings"),
        ({"floor-check": "no"}, "floor-check must be true or false"),
        ({"hook-mode": "loud"}, "hook-mode must be one of tiered, strict, context"),
        ({"ecosystems": {"cobol": {}}}, "ecosystems.cobol is not an ecosystem freshpin knows"),
        ({"ecosystems": {"npm": "fast"}}, "ecosystems.npm must be a table"),
        ({"ecosystems": []}, "ecosystems must be a table"),
    ],
)
def test_invalid_settings(data: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_config(data, Path("x/.freshpin.toml"))


# --- the CLI: flags, then environment, then the file ------------------------------------------


@pytest.fixture
def patched(patch_http: Callable[..., FakeHttp]) -> FakeHttp:
    return patch_http()


def audit(*argv: str) -> tuple[int, dict[str, Any] | str]:
    out = io.StringIO()
    code = main(["audit", *argv, "--json", "--min-age", "0"], out=out)
    text = out.getvalue()
    return code, (json.loads(text) if text.startswith("{") else text)


def statuses(report: Any) -> dict[str, str]:
    return {f["name"]: f["status"] for f in report["findings"]}


def test_cli_applies_the_settings_file(patched: FakeHttp, tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("requests==2.28.0\ndjango==4.2\nnumpy>=1.20\n")
    _, report = audit(str(tmp_path))
    assert statuses(report) == {"requests": "outdated", "django": "outdated", "numpy": "outdated"}
    (tmp_path / ".freshpin.toml").write_text(
        'level = "major"\nignore = ["django"]\nfloor-check = false\n'
    )
    _, report = audit(str(tmp_path))  # minor drift, the ignored package and the floor: quiet
    assert statuses(report) == {"requests": "ok", "django": "skipped", "numpy": "ok"}
    _, report = audit(str(tmp_path), "--level", "minor", "--floor-check")  # flags win
    assert statuses(report)["requests"] == "outdated" and statuses(report)["numpy"] == "outdated"
    _, report = audit(str(tmp_path), "--no-config")
    assert statuses(report)["django"] == "outdated"
    other = tmp_path / "other.toml"
    other.write_text('ignore = ["requests"]\n')
    _, report = audit(str(tmp_path), "--config", str(other))
    assert statuses(report)["requests"] == "skipped" and statuses(report)["django"] == "outdated"


def test_cli_per_ecosystem_level(patched: FakeHttp, tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("requests==2.28.0\n")
    (tmp_path / ".freshpin.toml").write_text('[ecosystems.pypi]\nlevel = "major"\n')
    _, report = audit(str(tmp_path))
    assert statuses(report)["requests"] == "ok"


def test_cli_reports_a_broken_settings_file(patched: FakeHttp, tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("requests==2.28.0\n")
    (tmp_path / ".freshpin.toml").write_text('level = "huge"\n')
    code, text = audit(str(tmp_path))
    assert code == 2 and "error:" in str(text) and "level must be one of" in str(text)


def test_cooldown_precedence(
    patch_http: Callable[..., FakeHttp], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from freshpin.cli import build_parser, build_resolver

    def resolver_for(*argv: str, config: Config | None = None) -> Any:
        return build_resolver(build_parser().parse_args(["resolve", "x", *argv]), config)

    config = Config(min_age=86400.0, ecosystems={"npm": EcosystemSettings(min_age=0.0)})
    plain = resolver_for(config=config)
    assert (plain.min_age_for("pypi"), plain.min_age_for("npm")) == (86400.0, 0.0)
    flag = resolver_for("--min-age", "12h", config=config)  # a flag applies everywhere
    assert (flag.min_age_for("pypi"), flag.min_age_for("npm")) == (43200.0, 43200.0)
    monkeypatch.setenv("FRESHPIN_MIN_AGE", "2d")
    env = resolver_for(config=config)
    assert (env.min_age_for("pypi"), env.min_age_for("npm")) == (172800.0, 172800.0)
    assert resolver_for("--min-age", "0", config=config).min_age_for("npm") == 0.0


# --- the hook ---------------------------------------------------------------------------------


def test_hook_reads_the_project_settings(
    patch_http: Callable[..., FakeHttp], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_http()
    req = tmp_path / "requirements.txt"
    req.write_text("requests==2.28.0\n")
    _, out = call(write_payload(req))
    assert out is not None and out["decision"] == "block"  # a minor upgrade blocks by default
    (tmp_path / ".freshpin.toml").write_text('hook-mode = "context"\n')
    _, out = call(write_payload(req))
    assert out is not None and "decision" not in out
    monkeypatch.setenv("FRESHPIN_HOOK_MODE", "tiered")  # the environment wins
    _, out = call(write_payload(req))
    assert out is not None and out["decision"] == "block"
    monkeypatch.delenv("FRESHPIN_HOOK_MODE")
    (tmp_path / ".freshpin.toml").write_text('ignore = ["requests"]\n')
    assert call(write_payload(req)) == (0, None)
    (tmp_path / ".freshpin.toml").write_text("level = = broken\n")  # ignored, never fatal
    _, out = call(write_payload(req))
    assert out is not None and out["decision"] == "block"
