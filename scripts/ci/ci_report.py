# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Discover supported Python versions and summarize one pytest CI job."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import stat
import sys
import tomllib
from collections import Counter
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING
from xml.etree import ElementTree as ET

if TYPE_CHECKING:
    from collections.abc import Sequence

MAX_PYTHON_VERSIONS = 12
MAX_JUNIT_BYTES = 16 * 1024 * 1024
MAX_SECONDS = 86400
MAX_ITEMS = 10
_MINOR = r"(?:[3-9]|[1-9][0-9]+)\.(?:0|[1-9][0-9]*)"
_PATH_OR_URL_RE = re.compile(
    r"(https?://[^\s\]\"'<>|]+)"
    r"|(?:file://|(?<![A-Za-z0-9_])[A-Za-z]:[\\/]|\\\\"
    r"|(?<![A-Za-z0-9_./}])/|(?<![A-Za-z0-9_./])~/)[^\s\]\"'<>|]+",
)
_LABEL_UNSAFE_RE = re.compile(r"[^ \w.():,+#?=\[\]/-]")
_JUNIT_COUNTS_NOTE = (
    "_JUnit counts: passed counts clean test cases (includes non-strict xpass, "
    "excludes teardown errors or skips); skipped includes xfail; "
    "failed includes strict xpass; errors includes collection, setup, "
    "and teardown errors._"
)


class DiscoveryError(ValueError):
    """Raised for invalid or inconsistent Python version declarations."""


class _InterpreterError(ValueError):
    """Raised when the running Python interpreter does not match the CI target."""


class _ReportError(ValueError):
    """Raised with a static diagnostic for invalid pytest reports."""


def _require(condition: object, message: str) -> None:
    """Raise _ReportError with the given diagnostic if the condition fails."""
    if not condition:
        raise _ReportError(message)


def _versions(text: str) -> list[str]:
    """Read a single, bounded, consecutive PYTHON_VERSIONS list as plain text."""
    lines = [
        line.split("#", 1)[0].strip()
        for line in text.splitlines()
        if re.match(r"^\s*(?:(?:export|override)\s+)*PYTHON_VERSIONS\b", line)
    ]
    _require(lines, "Makefile does not define PYTHON_VERSIONS")
    _require(len(lines) == 1, "Makefile defines PYTHON_VERSIONS multiple times")
    line = lines[0]
    _require(not line.endswith("\\"), "Unsupported PYTHON_VERSIONS line continuation")
    _require(
        re.match(r"^PYTHON_VERSIONS\s*:=", line),
        "Makefile uses unsupported assignment form. Use PYTHON_VERSIONS := ...",
    )
    versions = line.partition(":=")[2].split()
    _require(versions, "Makefile has an empty PYTHON_VERSIONS assignment")
    _require(
        len(versions) <= MAX_PYTHON_VERSIONS,
        f"Python matrix exceeding the maximum of {MAX_PYTHON_VERSIONS} versions",
    )
    for version in versions:
        _require(
            re.fullmatch(_MINOR, version),
            f"Invalid Python version {version!r}",
        )
    _require(len(set(versions)) == len(versions), "Duplicate Python version")
    for prev, curr in pairwise(versions):
        major, minor = map(int, prev.split("."))
        next_major, next_minor = map(int, curr.split("."))
        _require(
            (next_major, next_minor) > (major, minor),
            f"PYTHON_VERSIONS out of order: {curr!r} follows {prev!r}",
        )
        _require(
            curr == f"{major}.{minor + 1}",
            f"PYTHON_VERSIONS gap between {prev!r} and {curr!r}",
        )
    return versions


def discover_python_versions(makefile_path: Path, pyproject_path: Path) -> list[str]:
    """Return consecutive minor strings starting at the project Python floor.

    Raises:
        DiscoveryError: If either input is unreadable, invalid or inconsistent.

    """
    try:
        versions = _versions(makefile_path.read_text(encoding="utf-8"))
        with pyproject_path.open("rb") as handle:
            floor = tomllib.load(handle)["project"]["requires-python"]
        _require(
            re.fullmatch(rf">=\s*{_MINOR}", str(floor)),
            f"Unsupported project.requires-python={floor!r}",
        )
        _require(
            str(floor)[2:].strip() == versions[0],
            f"First Python {versions[0]} does not match requires-python {floor}",
        )
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise DiscoveryError(str(exc)) from exc
    return versions


def _read_suite(path: Path) -> ET.Element:
    """Read one pytest suite from a bounded, regular UTF-8 file without DTDs."""
    unsafe_msg = "Missing or unsafe JUnit file"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise _ReportError(unsafe_msg) from exc
    try:
        st = os.fstat(fd)
        _require(stat.S_ISREG(st.st_mode), unsafe_msg)
        _require(st.st_size <= MAX_JUNIT_BYTES, "Oversized JUnit report")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read(MAX_JUNIT_BYTES + 1)
    finally:
        os.close(fd)
    _require(len(data) <= MAX_JUNIT_BYTES, "Oversized JUnit report")
    xml = data.decode("utf-8-sig")
    _require(
        "\0" not in xml
        and not re.search(r"<!DOCTYPE|<!ENTITY", xml, re.IGNORECASE)
        and not re.search(
            r"""^<\?xml\b[^?]*encoding\s*=\s*["'](?!utf-?8["'])""",
            xml,
            re.IGNORECASE,
        ),
        "Unexpected JUnit encoding or DTD",
    )
    # The size, encoding and DTD checks above bound untrusted XML parsing.
    root = ET.fromstring(xml)  # noqa: S314
    if root.tag == "testsuites":
        _require(len(root) == 1, "Expected one pytest suite")
        root = root[0]
    _require(root.tag == "testsuite", "Expected pytest JUnit XML")
    return root


def _seconds(raw: str) -> float:
    """Read finite elapsed seconds within a day."""
    value = float(raw)
    _require(math.isfinite(value) and 0 <= value <= MAX_SECONDS, "Bad duration")
    return abs(value)


def _redact_match(match: re.Match[str]) -> str:
    """Keep matched HTTP(S) URLs intact and redact matched filesystem paths."""
    url = match.group(1)
    return url if isinstance(url, str) and url else "[path]"


def _label(text: str) -> str:
    """Bound an inline code label, redacting absolute paths, controls, and markup."""
    redacted = _PATH_OR_URL_RE.sub(_redact_match, text[:256])
    cleaned = _LABEL_UNSAFE_RE.sub(" ", redacted[:160])
    return " ".join(cleaned.split()) or "unspecified"


def _case_id(case: ET.Element) -> str:
    """Return a bounded test case identifier without an empty classname prefix."""
    classname = case.get("classname", "")
    name = case.attrib["name"]
    return _label(f"{classname}::{name}" if classname else name)


def _counts(
    suite: ET.Element,
    cases: Sequence[ET.Element],
) -> tuple[int, int, int, int, int]:
    """Count clean passes and individual failure, error, skip, and xfail outcomes."""
    outcomes: Counter[str] = Counter()
    xfailed = 0
    passed = 0
    # Teardown or subtests can attach multiple outcomes to one case or inflate @tests.
    for case in cases:
        clean = True
        for node in case:
            tag = node.tag
            outcomes[tag] += 1
            if tag in {"failure", "error", "skipped"}:
                clean = False
                if tag == "skipped" and node.get("type") == "pytest.xfail":
                    xfailed += 1
        if clean:
            passed += 1
    failed, errors, skipped = (
        outcomes["failure"],
        outcomes["error"],
        outcomes["skipped"],
    )
    suite_tests = int(suite.attrib["tests"])
    _require(
        set(outcomes)
        <= {"failure", "error", "skipped", "properties", "system-out", "system-err"}
        and (suite_tests == 0 if not cases else suite_tests >= len(cases))
        and failed == int(suite.attrib["failures"])
        and errors == int(suite.attrib["errors"])
        and skipped == int(suite.attrib["skipped"]),
        "Inconsistent JUnit counts",
    )
    return passed, failed, errors, skipped, xfailed


def _details(cases: Sequence[ET.Element]) -> list[str]:
    """List bounded failure IDs, grouped skip reasons and slowest tests."""
    failures: list[str] = []
    reasons: Counter[str] = Counter()
    times: dict[str, float] = {}
    for case in cases:
        name = _case_id(case)
        if "time" in case.attrib:
            times[name] = max(times.get(name, 0), _seconds(case.attrib["time"]))
        for node in case:
            if node.tag in {"failure", "error"}:
                if len(failures) < MAX_ITEMS:
                    failures.append(f"- {node.tag.title()} · `{name}`")
            elif node.tag == "skipped":
                # pytest writes local paths into the element body.
                reason = _label(node.get("message") or "no reason given")
                prefix = "[xfail] " if node.get("type") == "pytest.xfail" else ""
                reasons[prefix + reason] += 1
    lines: list[str] = []
    if failures:
        lines.extend(["", "#### Failures and errors", "", *failures])
    if reasons:
        lines.extend(["", "<details><summary>Skip reasons</summary>", ""])
        lines.extend(f"- {n} \u00d7 `{r}`" for r, n in reasons.most_common(MAX_ITEMS))
        lines.extend(["", "</details>"])
    if times:
        lines.extend(["", "<details><summary>Slowest tests</summary>", ""])
        slowest = sorted(times.items(), key=lambda pair: -pair[1])[:MAX_ITEMS]
        lines.extend(f"- {t:.2f} s · `{test}`" for test, t in slowest)
        lines.extend(["", "</details>"])
    return lines


def _check_python(requested_python: str) -> str:
    """Verify the running interpreter is final CPython matching ``requested_python``."""
    version = sys.version_info
    if not (
        sys.implementation.name == "cpython"
        and version.releaselevel == "final"
        and requested_python == f"{version.major}.{version.minor}"
    ):
        msg = "Expected stable CPython matching the requested minor"
        raise _InterpreterError(msg)
    return f"{version.major}.{version.minor}.{version.micro}"


def _record(args: argparse.Namespace) -> int:
    """Append the job summary and write one numeric row for a valid pytest run."""
    actual = _check_python(args.requested_python)
    suite = _read_suite(args.junit_xml)
    cases = suite.findall("testcase")
    passed, failed, errors, skipped, xfailed = _counts(suite, cases)
    elapsed = _seconds(suite.attrib["time"])
    skipped_text = (
        f"{skipped} skipped ({xfailed} xfail)" if xfailed else f"{skipped} skipped"
    )
    lines = [
        f"### {args.platform} · Python {actual}",
        "",
        (
            f"{passed} passed · {failed} failed · {errors} errors · "
            f"{skipped_text} · {elapsed:.1f} s"
        ),
        "",
        _JUNIT_COUNTS_NOTE,
        *_details(cases),
    ]
    with args.summary.open("a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        f"{actual} {passed} {failed} {errors} {skipped} {elapsed:.1f}\n",
        encoding="ascii",
    )
    return int(passed == 0 or failed > 0 or errors > 0)


def main(argv: Sequence[str] | None = None) -> int:
    """Run discovery, interpreter verification, or reporting; return process status."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    discover = commands.add_parser("discover")
    discover.add_argument("--makefile", type=Path, default=Path("Makefile"))
    discover.add_argument("--pyproject", type=Path, default=Path("pyproject.toml"))
    discover.add_argument("--github-output", type=Path)
    check_python = commands.add_parser("check-python")
    check_python.add_argument("--requested-python", required=True)
    record = commands.add_parser("record")
    for flag in ("--junit-xml", "--summary", "--output"):
        record.add_argument(flag, type=Path, required=True)
    record.add_argument("--requested-python", required=True)
    record.add_argument(
        "--platform",
        choices=("ubuntu-latest", "macos-latest"),
        required=True,
    )
    args = parser.parse_args(argv)
    try:
        if args.command == "check-python":
            _check_python(args.requested_python)
            return 0
        if args.command == "record":
            return _record(args)
        payload = json.dumps(discover_python_versions(args.makefile, args.pyproject))
        if args.github_output:
            with args.github_output.open("a", encoding="utf-8") as handle:
                handle.write(f"python={payload}\n")
        sys.stdout.write(f"{payload}\n")
    except DiscoveryError as exc:
        message = f"Invalid Python matrix: {exc}\n"
    except _InterpreterError as exc:
        message = f"Invalid Python interpreter: {exc}\n"
    except _ReportError as exc:
        message = f"Invalid pytest report: {exc}\n"
    except (OSError, ValueError, KeyError, ET.ParseError):
        message = "Invalid pytest report, interpreter, or output path.\n"
    else:
        return 0
    sys.stderr.write(message)
    return 1


if __name__ == "__main__":
    sys.exit(main())
