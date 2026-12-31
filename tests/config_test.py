# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for config loading and validation."""

from pathlib import Path

import pytest

from git_wt.config import (
    DEFAULT_CONFIG,
    ProjectConfig,
    load_config,
    load_project_config,
)
from git_wt.errors import ConfigError
from git_wt.project import Project
from tests.conftest import write_config

FULL = """
version = 1

[naming]
template = "{git_user_email_local}/{topic}"

[manifest]
copy = [".env", "config/*.local"]
exclude = ["config/skip.local"]

[hooks]
post_create = ["uv sync"]
pre_remove = ["echo bye || true"]
post_update_locals = ["echo synced"]

[provider]
type = "gitlab"
"""


def write(tmp_path: Path, text: str) -> Path:
    """Write ``text`` to a config file and return its path."""
    path = tmp_path / "git-wt.toml"
    path.write_text(text)
    return path


def test_minimal_config_uses_defaults(tmp_path: Path) -> None:
    """Only ``version`` is required; every list defaults to empty."""
    assert load_config(write(tmp_path, "version = 1\n")) == ProjectConfig()


def test_full_config_round_trip(tmp_path: Path) -> None:
    """Every documented key is read."""
    assert load_config(write(tmp_path, FULL)) == ProjectConfig(
        template="{git_user_email_local}/{topic}",
        copy=(".env", "config/*.local"),
        exclude=("config/skip.local",),
        post_create=("uv sync",),
        pre_remove=("echo bye || true",),
        post_update_locals=("echo synced",),
        provider="gitlab",
    )


def test_default_config_loads() -> None:
    """The shipped default config parses to the built-in defaults: every list empty."""
    assert load_config(DEFAULT_CONFIG) == ProjectConfig()


def test_malformed_toml_reports_line(tmp_path: Path) -> None:
    """A parse error shows the file and the line."""
    path = write(tmp_path, "version = 1\n[naming\n")
    with pytest.raises(ConfigError, match=r"invalid TOML.*line 2") as info:
        load_config(path)
    assert str(path) in str(info.value)


def test_unknown_keys_warn_but_load(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Unknown keys are reported on stderr and otherwise ignored."""
    text = (
        'version = 1\ncolour = "red"\n[naming]\nstyle = "x"\n'
        '[provider]\nunknown = "x"\n[future]\nx = 1\n'
    )
    assert load_config(write(tmp_path, text)) == ProjectConfig()
    err = capsys.readouterr().err
    assert "unknown key 'colour'" in err
    assert "unknown key 'naming.style'" in err
    assert "unknown key 'provider.unknown'" in err
    assert "unknown key 'future'" in err


def test_unknown_keys_can_load_silently(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """With ``warn_unknown=False``, unknown keys are ignored without a word."""
    text = 'version = 1\ncolour = "red"\n'
    assert load_config(write(tmp_path, text), warn_unknown=False) == ProjectConfig()
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ('version = "1"\n', "'version' must be an integer"),
        ("version = 1\n[naming]\ntemplate = 3\n", "'naming.template' must be a string"),
        (
            'version = 1\n[manifest]\ncopy = ".env"\n',
            "'manifest.copy' must be a list of strings",
        ),
        (
            "version = 1\n[hooks]\npost_create = [1]\n",
            "'hooks.post_create' must be a list of strings",
        ),
        ("version = 1\nhooks = 5\n", "'hooks' must be a table"),
        ("version = 1\n[provider]\ntype = 3\n", "'provider.type' must be a string"),
        (
            'version = 1\n[provider]\ntype = "bitbucket"\n',
            "'provider.type' must be one of auto, github, gitlab, none",
        ),
    ],
)
def test_wrong_types_fail(tmp_path: Path, text: str, problem: str) -> None:
    """Type errors show the offending key and the expected type."""
    with pytest.raises(ConfigError, match=problem):
        load_config(write(tmp_path, text))


def test_version_too_new(tmp_path: Path) -> None:
    """A newer schema version asks for an upgrade."""
    with pytest.raises(ConfigError, match="newer than this git-wt supports"):
        load_config(write(tmp_path, "version = 2\n"))


def test_bad_template_fails(tmp_path: Path) -> None:
    """Template problems surface at load time."""
    with pytest.raises(ConfigError, match=r"invalid naming template.*unknown variable"):
        load_config(
            write(tmp_path, 'version = 1\n[naming]\ntemplate = "{who}/{topic}"\n'),
        )


def test_missing_file(tmp_path: Path) -> None:
    """A missing config is a config error naming the path."""
    with pytest.raises(ConfigError, match=r"git-wt\.toml"):
        load_config(tmp_path / "git-wt.toml")


def test_project_without_config_uses_defaults(tmp_path: Path) -> None:
    """A project with no config file gets the built-in defaults."""
    assert load_project_config(Project(tmp_path)) == ProjectConfig()


def test_project_config_reads_the_file_in_use(tmp_path: Path) -> None:
    """The project's config file in use is parsed and validated."""
    project = Project(tmp_path)
    write_config(project, FULL)
    assert load_project_config(project).post_create == ("uv sync",)
    write_config(project, "version = 2\n")
    with pytest.raises(ConfigError, match="newer than this git-wt supports"):
        load_project_config(project)


@pytest.mark.parametrize(
    ("pattern", "problem"),
    [
        (".env**", "must be a whole component"),
        ("/", "is empty"),
        ("./", "'.' path component"),
        ("./x", "'.' path component"),
        ("a//b", "empty or '.' path component"),
        ("../x", "stay inside main/"),
        ("a/../../b", "stay inside main/"),
        ("/etc/passwd", "stay inside main/"),
    ],
)
def test_invalid_manifest_patterns_fail_at_load(
    tmp_path: Path,
    pattern: str,
    problem: str,
) -> None:
    """Patterns the copy step cannot use are config errors before anything runs."""
    text = f'version = 1\n[manifest]\ncopy = ["{pattern}"]\n'
    with pytest.raises(ConfigError, match=problem):
        load_config(write(tmp_path, text))


def test_non_utf8_config_is_a_config_error(tmp_path: Path) -> None:
    """A config that is not UTF-8 is reported as such."""
    path = tmp_path / "git-wt.toml"
    path.write_bytes(b"version = 1\n# \xff\n")
    with pytest.raises(ConfigError, match="not valid UTF-8"):
        load_config(path)
