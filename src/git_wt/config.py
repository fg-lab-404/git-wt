# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Load and validate the project config."""

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from git_wt import console, naming
from git_wt.change_requests import TERMS_BY_PROVIDER
from git_wt.errors import ConfigError, GitWtError
from git_wt.project import Project

SUPPORTED_VERSION = 1
DEFAULT_TEMPLATE = "u/{git_user_first_name}/{topic}"
DEFAULT_PROVIDER = "auto"
PROVIDER_NONE = "none"
VALID_PROVIDERS = frozenset({DEFAULT_PROVIDER, PROVIDER_NONE, *TERMS_BY_PROVIDER})

DEFAULT_CONFIG = Path(__file__).with_name("git-wt.toml")


def pattern_problem(pattern: str) -> str | None:
    """Return why a ``[manifest]`` pattern is invalid, or ``None`` if it is valid."""
    # Invalid: "" or "/" (empty). Valid: ".env", "config/*.toml", "secrets/".
    stripped = pattern.rstrip("/")
    if not stripped:
        return "is empty"
    parts = stripped.split("/")
    # Invalid: "/etc/hosts", "../x" (leave main/). Valid: "src/app.py".
    if stripped.startswith("/") or ".." in parts:
        return "must be relative and stay inside main/"
    # Invalid: "a//b", "./a" (empty or "." component). Valid: "a/b".
    if any(part in {"", "."} for part in parts):
        return "has an empty or '.' path component"
    # Invalid: "src/**.py" (** mixed into a name). Valid: "**/local.json".
    if any("**" in part and part != "**" for part in parts):
        return "uses ** inside a path component; ** must be a whole component"
    return None


@dataclass(frozen=True)
class ProjectConfig:
    """Validated project configuration."""

    template: str = DEFAULT_TEMPLATE
    copy: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    post_create: tuple[str, ...] = ()
    pre_remove: tuple[str, ...] = ()
    post_update_locals: tuple[str, ...] = ()
    provider: str = DEFAULT_PROVIDER


class TomlTable:
    """Typed access to one TOML table, tracking which keys were consumed."""

    def __init__(self, path: Path, name: str, data: Mapping[str, object]) -> None:
        """Wrap ``data``, the table called ``name`` (empty for the root) in ``path``."""
        self.path = path
        self.name = name
        self.data = data
        self.seen: set[str] = set()

    def _label(self, key: str) -> str:
        return f"{self.name}.{key}" if self.name else key

    def _fail(self, key: str, expected: str) -> ConfigError:
        return ConfigError(f"{self.path}: '{self._label(key)}' must be {expected}")

    def integer(self, key: str, default: int) -> int:
        """Return an integer value."""
        self.seen.add(key)
        value = self.data.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int):
            raise self._fail(key, "an integer")
        return value

    def text(self, key: str, default: str) -> str:
        """Return a string value."""
        self.seen.add(key)
        value = self.data.get(key, default)
        if not isinstance(value, str):
            raise self._fail(key, "a string")
        return value

    def texts(self, key: str) -> tuple[str, ...]:
        """Return a list-of-strings value, empty when absent."""
        self.seen.add(key)
        value = self.data.get(key, [])
        if not isinstance(value, list):
            raise self._fail(key, "a list of strings")
        items = [item for item in value if isinstance(item, str)]
        if len(items) != len(value):
            raise self._fail(key, "a list of strings")
        return tuple(items)

    def patterns(self, key: str) -> tuple[str, ...]:
        """Return ``[manifest]`` patterns; reject ones the copy step cannot use."""
        patterns = self.texts(key)
        for pattern in patterns:
            problem = pattern_problem(pattern)
            if problem is not None:
                msg = f"{self.path}: {self._label(key)} pattern {pattern!r} {problem}"
                raise ConfigError(msg)
        return patterns

    def check_version_support(self, supported: int, kind: str) -> None:
        """Refuse a ``version`` key newer than ``supported``."""
        version = self.integer("version", supported)
        if version > supported:
            msg = (
                f"{self.path}: {kind} version {version} is newer than this git-wt "
                f"supports (version {supported}); upgrade git-wt"
            )
            raise ConfigError(msg)

    def table(self, key: str) -> "TomlTable":
        """Return a nested table, empty when absent."""
        self.seen.add(key)
        value = self.data.get(key, {})
        if not isinstance(value, dict):
            raise self._fail(key, "a table")
        return TomlTable(self.path, self._label(key), value)

    def warn_unknown(self) -> None:
        """Warn about keys nothing consumed."""
        for key in sorted(set(self.data) - self.seen):
            console.warn(f"{self.path}: unknown key '{self._label(key)}' ignored")


def load_toml(path: Path) -> Mapping[str, object]:
    """Read and parse the TOML file at ``path``; any failure is a ``ConfigError``."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        msg = f"{path}: {exc.strerror}"
        raise ConfigError(msg) from exc
    except UnicodeDecodeError as exc:
        msg = f"{path}: not valid UTF-8 ({exc.reason})"
        raise ConfigError(msg) from exc
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        msg = f"{path}: invalid TOML: {exc}"
        raise ConfigError(msg) from exc


def load_config(path: Path, *, warn_unknown: bool = True) -> ProjectConfig:
    """Parse and validate the config file at ``path``.

    Unknown keys are reported on stderr unless ``warn_unknown`` is false.
    """
    root = TomlTable(path, "", load_toml(path))
    root.check_version_support(SUPPORTED_VERSION, "config")
    naming_table = root.table("naming")
    manifest = root.table("manifest")
    hooks = root.table("hooks")
    provider_table = root.table("provider")
    provider_type = provider_table.text("type", DEFAULT_PROVIDER)
    if provider_type not in VALID_PROVIDERS:
        allowed = ", ".join(sorted(VALID_PROVIDERS))
        msg = (
            f"{path}: 'provider.type' must be one of {allowed} (got {provider_type!r})"
        )
        raise ConfigError(msg)
    config = ProjectConfig(
        template=naming_table.text("template", DEFAULT_TEMPLATE),
        copy=manifest.patterns("copy"),
        exclude=manifest.patterns("exclude"),
        post_create=hooks.texts("post_create"),
        pre_remove=hooks.texts("pre_remove"),
        post_update_locals=hooks.texts("post_update_locals"),
        provider=provider_type,
    )
    if warn_unknown:
        for table in (root, naming_table, manifest, hooks, provider_table):
            table.warn_unknown()
    try:
        naming.validate_template(config.template)
    except GitWtError as exc:
        msg = f"{path}: invalid naming template {config.template!r}: {exc}"
        raise ConfigError(msg) from exc
    return config


def load_project_config(
    project: Project,
    *,
    warn_unknown: bool = True,
) -> ProjectConfig:
    """Load the config ``project`` uses, or the defaults when it has no config file.

    Unknown keys are reported on stderr unless ``warn_unknown`` is false.
    """
    path = project.config_path()
    if path is None:
        return ProjectConfig()
    return load_config(path, warn_unknown=warn_unknown)
