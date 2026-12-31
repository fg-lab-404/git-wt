# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for CI Python version discovery, JUnit reporting, and the aggregate gate."""

from __future__ import annotations

import functools
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
import yaml

from scripts.ci import ci_report
from scripts.ci.ci_report import (
    DiscoveryError,
    discover_python_versions,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "tests.yml"
SCRIPT_PATH = REPO_ROOT / "scripts" / "ci" / "ci_report.py"
RUN_ID = "987654321"
MINOR = f"{sys.version_info.major}.{sys.version_info.minor}"
ACTUAL = f"{MINOR}.{sys.version_info.micro}"
VERSIONS = ["3.12", "3.13", "3.14", "3.15"]
VERSION_JSON = json.dumps(VERSIONS)
ALLOWED_ACTIONS = frozenset(
    {
        "actions/checkout",
        "astral-sh/setup-uv",
        "actions/upload-artifact",
        "actions/download-artifact",
    },
)
FULL_SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
GREEN_XML = """\
<?xml version="1.0" encoding="utf-8"?>
<testsuites name="pytest tests">
  <testsuite name="pytest" errors="0" failures="0" skipped="2" tests="5" time="12.345">
    <testcase classname="tests.cli_test" name="test_help" time="0.120" />
    <testcase classname="tests.add_test" name="test_add_basic" time="1.450" />
    <testcase classname="tests.submodules_test" name="test_sub" time="2.100" />
    <testcase classname="tests.repair_test" name="test_macos" time="0.001">
      <skipped type="pytest.skip" message="macOS case-insensitive APFS" />
    </testcase>
    <testcase classname="tests.task_test" name="test_known" time="0.001">
      <skipped type="pytest.xfail" message="known edge case" />
    </testcase>
  </testsuite>
</testsuites>
"""
FAILING_XML = """\
<?xml version="1.0" encoding="utf-8"?>
<testsuites name="pytest tests">
  <testsuite name="pytest" errors="1" failures="2" skipped="1" tests="5" time="14.200">
    <testcase classname="tests.cli_test" name="test_ok" time="0.050" />
    <testcase classname="tests.example_test" name="test_example" time="0.300">
      <failure message="assert 1 == 2">/private/secret/path.py:12: in test_example
    assert 1 == 2
E   assert 1 == 2

/private/secret/path.py:12: AssertionError</failure>
    </testcase>
    <testcase classname="tests.example_test" name="test_strict_xpass" time="0.010">
      <failure message="[XPASS(strict)] fixed">[XPASS(strict)] fixed</failure>
    </testcase>
    <testcase classname="tests.example_test" name="test_fixture_err" time="0.020">
      <error message='failed on setup with "RuntimeError: boom"'>E RuntimeError</error>
    </testcase>
    <testcase classname="tests.repair_test" name="test_macos" time="0.001">
      <skipped type="pytest.skip" message="macOS case-insensitive APFS" />
    </testcase>
  </testsuite>
</testsuites>
"""
COLLECTION_ERROR_XML = """\
<?xml version="1.0" encoding="utf-8"?>
<testsuites name="pytest tests">
  <testsuite name="pytest" errors="1" failures="0" skipped="0" tests="1" time="0.050">
    <testcase classname="" name="tests.broken_test" time="0.000">
      <error message="collection failure">tests/broken_test.py:1: in &lt;module&gt;
E   SyntaxError: invalid syntax</error>
    </testcase>
  </testsuite>
</testsuites>
"""
ZERO_TESTS_XML = """\
<?xml version="1.0" encoding="utf-8"?>
<testsuites name="pytest tests">
  <testsuite name="pytest" errors="0" failures="0" skipped="0" tests="0" time="0.010" />
</testsuites>
"""


@functools.cache
def _load_workflow() -> dict[str, object]:
    """Load ``.github/workflows/tests.yml`` as a YAML mapping."""
    loaded = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return cast("dict[str, object]", loaded)


def _job_steps(job_id: str) -> list[dict[str, object]]:
    """Read the steps of one job in ``.github/workflows/tests.yml``."""
    jobs = cast("dict[str, dict[str, object]]", _load_workflow()["jobs"])
    return cast("list[dict[str, object]]", jobs[job_id]["steps"])


def test_workflow_structure_pins_and_security_invariants() -> None:
    """Workflow keeps required Linux gate, non-required macOS, SHA pins, no checkout."""
    workflow = _load_workflow()
    assert workflow["name"] == "Tests"
    triggers = cast("dict[str, object]", workflow["on"])
    assert set(triggers) == {"pull_request", "push"}
    assert triggers["push"] == {"branches": ["main"]}
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["concurrency"] == {
        "group": "${{ github.workflow }}-${{ github.ref }}",
        "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
    }

    jobs = cast("dict[str, dict[str, object]]", workflow["jobs"])
    assert set(jobs) == {
        "versions",
        "pytest_linux",
        "pytest_macos",
        "python_suite",
        "platform_summary",
    }

    suite_named_jobs = [
        job_id
        for wf_path in sorted((REPO_ROOT / ".github" / "workflows").glob("*.y*ml"))
        for job_id, job in cast(
            "dict[str, dict[str, object]]",
            (
                workflow
                if wf_path == WORKFLOW_PATH
                else yaml.safe_load(wf_path.read_text(encoding="utf-8"))
            )["jobs"],
        ).items()
        if job.get("name") == "Python suite"
    ]
    assert suite_named_jobs == ["python_suite"]

    suite_job = jobs["python_suite"]
    assert suite_job["needs"] == ["versions", "pytest_linux"]
    assert suite_job["if"] == "${{ always() }}"
    assert suite_job["permissions"] == {}

    cross_job = jobs["platform_summary"]
    assert cross_job["name"] == "Cross-platform summary"
    assert cross_job["needs"] == ["versions", "pytest_linux", "pytest_macos"]
    assert cross_job["if"] == "${{ always() }}"
    assert cross_job["permissions"] == {}

    assert jobs["versions"]["runs-on"] == "ubuntu-latest"
    versions_steps = cast("list[dict[str, object]]", jobs["versions"]["steps"])
    assert "python3 -I scripts/ci/ci_report.py discover" in str(
        versions_steps[1]["run"],
    )

    for job in jobs.values():
        for step in cast("list[dict[str, object]]", job["steps"]):
            assert "continue-on-error" not in step
            uses = step.get("uses")
            if isinstance(uses, str):
                action, _, ref = uses.partition("@")
                assert action in ALLOWED_ACTIONS
                assert FULL_SHA_RE.fullmatch(ref) is not None
                if action == "actions/checkout":
                    step_with = cast("dict[str, object]", step["with"])
                    assert step_with["persist-credentials"] is False
            run_body = step.get("run")
            if isinstance(run_body, str):
                assert "${{" not in run_body
    assert FULL_SHA_RE.fullmatch("a" * 40) is not None
    assert FULL_SHA_RE.fullmatch("b" * 64) is not None
    assert FULL_SHA_RE.fullmatch("v7.0.1") is None
    assert FULL_SHA_RE.fullmatch("a" * 39) is None


def test_aggregate_jobs_wire_download_summary_and_final_gates() -> None:
    """Both aggregate jobs run without checkout and propagate download outcomes."""
    jobs = cast("dict[str, dict[str, object]]", _load_workflow()["jobs"])
    for job_id, dl_if, pattern, expected_env in (
        (
            "python_suite",
            (
                "${{ needs.versions.result == 'success'"
                " && needs.pytest_linux.result != 'skipped' }}"
            ),
            "pytest-${{ github.run_id }}-ubuntu-latest-*",
            {
                "VERSIONS": "${{ needs.versions.result }}",
                "LINUX": "${{ needs.pytest_linux.result }}",
                "DOWNLOAD": "${{ steps.download.outcome }}",
                "SUMMARY": "${{ steps.summary.outcome }}",
            },
        ),
        (
            "platform_summary",
            (
                "${{ needs.versions.result == 'success'"
                " && (needs.pytest_linux.result != 'skipped'"
                " || needs.pytest_macos.result != 'skipped') }}"
            ),
            "pytest-${{ github.run_id }}-*",
            {
                "VERSIONS": "${{ needs.versions.result }}",
                "LINUX": "${{ needs.pytest_linux.result }}",
                "MACOS": "${{ needs.pytest_macos.result }}",
                "DOWNLOAD": "${{ steps.download.outcome }}",
                "SUMMARY": "${{ steps.summary.outcome }}",
            },
        ),
    ):
        report_job = jobs[job_id]
        report_steps = cast("list[dict[str, object]]", report_job["steps"])
        assert report_job["runs-on"] == "ubuntu-latest"
        assert not any(
            str(step.get("uses", "")).startswith("actions/checkout@")
            for step in report_steps
        )
        assert report_steps[0]["id"] == "download"
        assert report_steps[0]["if"] == dl_if
        dl_with = cast("dict[str, object]", report_steps[0]["with"])
        assert dl_with["pattern"] == pattern
        assert dl_with["path"] == "${{ runner.temp }}/reports"
        assert dl_with["merge-multiple"] is False
        assert (
            report_steps[1]["if"]
            == "${{ success() && needs.versions.result == 'success' }}"
        )
        assert report_steps[-1]["if"] == "${{ always() }}"
        assert report_steps[-1]["env"] == expected_env


@pytest.mark.parametrize(
    ("job_id", "platform"),
    [
        ("pytest_linux", "ubuntu-latest"),
        ("pytest_macos", "macos-latest"),
    ],
)
def test_pytest_job_matrix_setup_and_artifact_invariants(
    job_id: str,
    platform: str,
) -> None:
    """Both platform matrices use full history, managed Python, -n auto, and uploads."""
    jobs = cast("dict[str, dict[str, object]]", _load_workflow()["jobs"])
    job = jobs[job_id]
    assert job["needs"] == "versions"
    assert job["runs-on"] == platform
    assert job["strategy"] == {
        "fail-fast": False,
        "matrix": {
            "python": "${{ fromJSON(needs.versions.outputs.python) }}",
        },
    }
    assert job["env"] == {
        "PLATFORM": platform,
        "PYTHON_VERSION": "${{ matrix.python }}",
    }
    assert platform in str(job["name"])
    assert "matrix.python" in str(job["name"])
    steps = cast("list[dict[str, object]]", job["steps"])
    checkout_with = cast("dict[str, object]", steps[0]["with"])
    assert checkout_with["fetch-depth"] == 0
    assert checkout_with["persist-credentials"] is False
    uv_with = cast("dict[str, object]", steps[1]["with"])
    assert uv_with["enable-cache"] is False
    assert "check-python" in str(steps[2]["run"])
    pytest_run = str(steps[3]["run"])
    assert "-n 2" not in pytest_run
    assert "--managed-python" in pytest_run
    summarize = steps[4]
    assert summarize["if"] == "${{ !cancelled() }}"
    assert summarize["shell"] == "bash"
    assert summarize["env"] == {
        "OUTCOME": "${{ steps.pytest.outcome }}",
        "RUN_ATTEMPT": "${{ github.run_attempt }}",
    }
    assert steps[-1]["if"] == "${{ !cancelled() }}"
    upload = cast("dict[str, str]", steps[-1]["with"])
    assert upload["name"] == (
        "pytest-${{ github.run_id }}-${{ env.PLATFORM }}-"
        "py${{ matrix.python }}-${{ github.run_attempt }}"
    )
    assert upload["if-no-files-found"] == "error"
    assert upload["path"].splitlines() == [
        "${{ runner.temp }}/pytest-status.txt",
        "${{ runner.temp }}/pytest-meta.txt",
        "${{ runner.temp }}/pytest-row.txt",
    ]


def _run_matrix_summarize(
    workdir: Path,
    runner_temp: Path,
    *,
    outcome: str,
    attempt: str = "1",
) -> tuple[int, str]:
    """Run the matrix job's ``Summarize this test run`` bash step."""
    bash = shutil.which("bash")
    assert bash is not None
    step = _job_steps("pytest_linux")[4]
    summary_file = runner_temp / "job-summary.md"
    summary_file.write_text("")
    # Runs the workflow's matrix summarize bash step with fixed env values.
    res = subprocess.run(  # noqa: S603
        [bash, "-c", str(step["run"])],
        cwd=workdir,
        env={
            **os.environ,
            "PLATFORM": "ubuntu-latest",
            "PYTHON_VERSION": MINOR,
            "OUTCOME": outcome,
            "RUN_ATTEMPT": attempt,
            "RUNNER_TEMP": str(runner_temp),
            "GITHUB_STEP_SUMMARY": str(summary_file),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    return res.returncode, summary_file.read_text()


def test_matrix_summarize_step_and_aggregate_contract(tmp_path: Path) -> None:
    """Matrix summarize handles setup failure, failing runs, and feeds aggregate."""
    skip_work = tmp_path / "skip-work"
    skip_work.mkdir()
    skip_temp = tmp_path / "skip-temp"
    skip_temp.mkdir()
    rc, summary = _run_matrix_summarize(skip_work, skip_temp, outcome="skipped")
    assert rc == 1
    assert (skip_temp / "pytest-status.txt").read_text() == "skipped\n"
    assert (skip_temp / "pytest-meta.txt").read_text() == f"ubuntu-latest {MINOR} 1\n"
    assert not (skip_temp / "pytest-row.txt").exists()
    assert "Setup failed before pytest could start." in summary

    work = tmp_path / "work"
    (work / ".venv" / "bin").mkdir(parents=True)
    (work / ".venv" / "bin" / "python").symlink_to(sys.executable)
    (work / "scripts").symlink_to(REPO_ROOT / "scripts")

    ok_temp = tmp_path / "ok-temp"
    ok_temp.mkdir()
    (ok_temp / "pytest-results.xml").write_text(GREEN_XML, encoding="utf-8")
    rc, _ = _run_matrix_summarize(work, ok_temp, outcome="success")
    assert rc == 0
    assert (ok_temp / "pytest-row.txt").read_text() == f"{ACTUAL} 3 0 0 2 12.3\n"

    # Producer output must work in both named-subdir and flat single-artifact layouts.
    subdir_root = tmp_path / "subdir-agg"
    cell_dir = subdir_root / "reports" / f"pytest-{RUN_ID}-ubuntu-latest-py{MINOR}-1"
    cell_dir.mkdir(parents=True)
    flat_root = tmp_path / "flat-agg"
    (flat_root / "reports").mkdir(parents=True)
    for fname in ("pytest-status.txt", "pytest-meta.txt", "pytest-row.txt"):
        data = (ok_temp / fname).read_text()
        (cell_dir / fname).write_text(data)
        (flat_root / "reports" / fname).write_text(data)
    single_versions = json.dumps([MINOR])
    for agg_root in (subdir_root, flat_root):
        agg_rc, agg_summary, agg_stdout = _summary(
            agg_root,
            versions=single_versions,
        )
        assert agg_rc == 0
        assert agg_stdout == ""
        assert (
            f"| Ubuntu (required) | {ACTUAL} | ✅ Passed | 3 | 0 | 0 | 2 | 12.3 s | 1 |"
            in agg_summary
        )

    fail_temp = tmp_path / "fail-temp"
    fail_temp.mkdir()
    (fail_temp / "pytest-results.xml").write_text(FAILING_XML, encoding="utf-8")
    rc, _ = _run_matrix_summarize(work, fail_temp, outcome="failure")
    assert rc == 1
    assert (fail_temp / "pytest-status.txt").read_text() == "failure\n"
    assert (fail_temp / "pytest-row.txt").exists()

    no_xml_temp = tmp_path / "no-xml-temp"
    no_xml_temp.mkdir()
    rc, _ = _run_matrix_summarize(work, no_xml_temp, outcome="failure")
    assert rc == 1
    assert (no_xml_temp / "pytest-status.txt").read_text() == "failure\n"
    assert not (no_xml_temp / "pytest-row.txt").exists()


def test_workflow_deduplicates_with_merge_free_yaml_anchors() -> None:
    """Shared matrix steps and aggregate validator use YAML anchors without ``<<:``."""
    raw = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "<<" not in raw
    for anchor in ("&pytest_strategy", "&pytest_steps", "&aggregate_report"):
        assert anchor in raw
    jobs = cast("dict[str, dict[str, object]]", _load_workflow()["jobs"])
    assert jobs["pytest_macos"]["strategy"] == jobs["pytest_linux"]["strategy"]
    assert jobs["pytest_macos"]["steps"] == jobs["pytest_linux"]["steps"]
    suite_step = _job_steps("python_suite")[-2]
    cross_step = _job_steps("platform_summary")[-2]
    assert suite_step["run"] == cross_step["run"]
    assert cast("dict[str, str]", suite_step["env"])["MODE"] == "linux"
    assert cast("dict[str, str]", cross_step["env"])["MODE"] == "all"


def test_discover_real_repository_files_and_github_output(tmp_path: Path) -> None:
    """Version discovery reads the real Makefile and pyproject.toml accurately."""
    versions = discover_python_versions(
        REPO_ROOT / "Makefile",
        REPO_ROOT / "pyproject.toml",
    )
    assert versions

    gh_output = tmp_path / "github_output.txt"
    # Invokes the local stdlib script via sys.executable with fixed arguments.
    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-I",
            str(SCRIPT_PATH),
            "discover",
            "--makefile",
            str(REPO_ROOT / "Makefile"),
            "--pyproject",
            str(REPO_ROOT / "pyproject.toml"),
            "--github-output",
            str(gh_output),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == versions
    assert gh_output.read_text(encoding="utf-8") == f"python={json.dumps(versions)}\n"


def test_discover_cli_error_writes_matrix_diagnostic_without_output(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Discover CLI failures hit DiscoveryError with stderr diagnostic and no output."""
    makefile = tmp_path / "Makefile"
    makefile.write_text("PYTHON_VERSIONS := 3.12 3.14\n", encoding="utf-8")
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        '[project]\nrequires-python = ">=3.12"\n',
        encoding="utf-8",
    )
    gh_output = tmp_path / "github_output.txt"
    rc = ci_report.main(
        [
            "discover",
            "--makefile",
            str(makefile),
            "--pyproject",
            str(pyproject),
            "--github-output",
            str(gh_output),
        ],
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == ""
    assert "Invalid Python matrix:" in captured.err
    assert "gap between '3.12' and '3.14'" in captured.err
    assert not gh_output.exists()


def test_discover_extends_automatically_and_never_executes_makefile(
    tmp_path: Path,
) -> None:
    """Adding a future minor extends the matrix and Makefile recipes never execute."""
    marker = tmp_path / "should-not-exist"
    makefile = tmp_path / "Makefile"
    makefile.write_text(
        f"DANGER := $(shell touch {marker})\n"
        "PYTHON_VERSIONS := 3.12 3.13 3.14 3.15 3.16\n",
        encoding="utf-8",
    )
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.12"\n',
        encoding="utf-8",
    )
    assert discover_python_versions(makefile, pyproject) == [
        "3.12",
        "3.13",
        "3.14",
        "3.15",
        "3.16",
    ]
    assert not marker.exists()


@pytest.mark.parametrize(
    ("makefile_text", "pyproject_text", "expected_error"),
    [
        (
            "all:\n\techo hi\n",
            '[project]\nrequires-python = ">=3.12"\n',
            "does not define PYTHON_VERSIONS",
        ),
        (
            "PYTHON_VERSIONS :=   # comment only\n",
            '[project]\nrequires-python = ">=3.12"\n',
            "empty PYTHON_VERSIONS",
        ),
        (
            "PYTHON_VERSIONS := 3.12 3.13\nPYTHON_VERSIONS := 3.12 3.13 3.14\n",
            '[project]\nrequires-python = ">=3.12"\n',
            "multiple times",
        ),
        (
            "PYTHON_VERSIONS = 3.12 3.13\n",
            '[project]\nrequires-python = ">=3.12"\n',
            "unsupported assignment form",
        ),
        (
            "PYTHON_VERSIONS := 3.12 \\\n\t3.13\n",
            '[project]\nrequires-python = ">=3.12"\n',
            "line continuation",
        ),
        (
            "PYTHON_VERSIONS := 3.12 3.12 3.13\n",
            '[project]\nrequires-python = ">=3.12"\n',
            "Duplicate Python version",
        ),
        (
            "PYTHON_VERSIONS := 3.12.1 3.13\n",
            '[project]\nrequires-python = ">=3.12"\n',
            "Invalid Python version '3.12.1'",
        ),
        (
            "PYTHON_VERSIONS := 3.012 3.13\n",
            '[project]\nrequires-python = ">=3.12"\n',
            "Invalid Python version '3.012'",
        ),
        (
            "PYTHON_VERSIONS := 3.12 3.14\n",
            '[project]\nrequires-python = ">=3.12"\n',
            "gap between '3.12' and '3.14'",
        ),
        (
            "PYTHON_VERSIONS := 3.13 3.12\n",
            '[project]\nrequires-python = ">=3.12"\n',
            "out of order: '3.12' follows '3.13'",
        ),
        (
            "PYTHON_VERSIONS := 3.13 3.14\n",
            '[project]\nrequires-python = ">=3.12"\n',
            "does not match",
        ),
        (
            "PYTHON_VERSIONS := "
            + " ".join(f"3.{minor}" for minor in range(12, 26))
            + "\n",
            '[project]\nrequires-python = ">=3.12"\n',
            "exceeding the maximum",
        ),
        (
            "PYTHON_VERSIONS := 3.12 3.13\n",
            '[project]\nrequires-python = "==3.12"\n',
            "Unsupported project.requires-python='==3.12'",
        ),
        (
            "PYTHON_VERSIONS := 3.12 3.13\n",
            '[project]\nrequires-python = ">=3.12.0"\n',
            "Unsupported project.requires-python='>=3.12.0'",
        ),
        (
            "PYTHON_VERSIONS := 3.12 3.13 3.14 3.15\n",
            '[project]\nrequires-python = ">=3.12,<3.15"\n',
            "Unsupported project.requires-python='>=3.12,<3.15'",
        ),
        (
            "PYTHON_VERSIONS := 3.12 3.13\n",
            '[project]\nrequires-python = ">=3.12,<4"\n',
            "Unsupported project.requires-python='>=3.12,<4'",
        ),
        (
            "PYTHON_VERSIONS := 3.12 3.13\n",
            '[project]\nrequires-python = ">=3.12,not-a-specifier"\n',
            "Unsupported project.requires-python='>=3.12,not-a-specifier'",
        ),
        (
            "PYTHON_VERSIONS := 3.12 3.13\n",
            '[project]\nrequires-python = ">=3.12,!=3.13"\n',
            "Unsupported project.requires-python='>=3.12,!=3.13'",
        ),
        (
            "PYTHON_VERSIONS := 3.12 3.13\n",
            '[project]\nrequires-python = ">=3.12,"\n',
            "Unsupported project.requires-python='>=3.12,'",
        ),
    ],
)
def test_discover_rejects_invalid_inputs(
    tmp_path: Path,
    makefile_text: str,
    pyproject_text: str,
    expected_error: str,
) -> None:
    """Invalid Makefile or pyproject version declarations fail with clear errors."""
    makefile = tmp_path / "Makefile"
    pyproject = tmp_path / "pyproject.toml"
    makefile.write_text(makefile_text, encoding="utf-8")
    pyproject.write_text(pyproject_text, encoding="utf-8")
    with pytest.raises(DiscoveryError, match=re.escape(expected_error)):
        discover_python_versions(makefile, pyproject)


def _record(tmp_path: Path, xml: str | None, minor: str = MINOR) -> int:
    """Exercise the job CLI using one disposable report."""
    source = tmp_path / "results.xml"
    if xml is not None:
        source.write_text(xml, encoding="utf-8")
    return ci_report.main(
        [
            "record",
            "--platform",
            "macos-latest",
            "--requested-python",
            minor,
            "--junit-xml",
            str(source),
            "--output",
            str(tmp_path / "row"),
            "--summary",
            str(tmp_path / "summary"),
        ],
    )


def test_job_summary_has_counts_skips_and_timings(tmp_path: Path) -> None:
    """Only numbers leave the job, while details stay in its summary."""
    assert _record(tmp_path, GREEN_XML) == 0
    assert (tmp_path / "row").read_text() == f"{ACTUAL} 3 0 0 2 12.3\n"
    summary = (tmp_path / "summary").read_text()
    assert f"macos-latest · Python {ACTUAL}" in summary
    assert "2 skipped (1 xfail)" in summary
    assert "JUnit counts:" in summary
    assert "[xfail] known edge case" in summary
    assert "macOS case-insensitive APFS" in summary
    assert summary.index("test_sub") < summary.index("test_add_basic")


def test_job_groups_reasons_and_redacts_untrusted_text(tmp_path: Path) -> None:
    """Preserve branch and URL test IDs while redacting absolute paths and markup."""
    xml = GREEN_XML.replace("known edge case", "macOS case-insensitive APFS")
    xml = xml.replace("pytest.xfail", "pytest.skip")
    xml = xml.replace("test_sub", "test_sub`&lt;script&gt; | /private/secret")
    xml = xml.replace(
        "test_help",
        "test_branch[u/test/feat]",
    )
    xml = xml.replace(
        "test_add_basic",
        "test_url[https://gitlab.com/org/app/-/merge_requests/42]",
    )
    assert _record(tmp_path, xml) == 0
    report = (tmp_path / "summary").read_text()
    assert "2 \u00d7 `macOS case-insensitive APFS`" in report
    assert "tests.cli_test::test_branch[u/test/feat]" in report
    assert (
        "tests.add_test::test_url[https://gitlab.com/org/app/-/merge_requests/42]"
        in report
    )
    assert "tests.submodules_test::test_sub" in report
    assert "<script>" not in report
    assert "secret" not in report
    assert "|" not in report


@pytest.mark.parametrize(
    ("raw", "expected_present", "expected_absent"),
    [
        (
            "tests.foo_test::test_tmp[/private/var/folders/x/secret]",
            "tests.foo_test::test_tmp[[path]]",
            "secret",
        ),
        (
            "tests.foo_test::test_tmp[ok-/private/secret/file.py]",
            "tests.foo_test::test_tmp[ok-[path]]",
            "secret",
        ),
        (
            r"tests.foo_test::test_win[C:\Users\runner\secret.txt]",
            "tests.foo_test::test_win[[path]]",
            "secret",
        ),
        (
            r"tests.foo_test::test_unc[\\server\share\secret]",
            "tests.foo_test::test_unc[[path]]",
            "secret",
        ),
        (
            "tests.foo_test::test_home[~/secret/key]",
            "tests.foo_test::test_home[[path]]",
            "secret",
        ),
        (
            "tests.foo_test::test_file[file:///private/secret]",
            "tests.foo_test::test_file[[path]]",
            "secret",
        ),
    ],
)
def test_job_redacts_absolute_paths_without_wiping_test_ids(
    tmp_path: Path,
    raw: str,
    expected_present: str,
    expected_absent: str,
) -> None:
    """Absolute POSIX, Windows, UNC, home, and file URLs redact inside param IDs."""
    classname, _, name = raw.partition("::")
    xml = (
        '<testsuite tests="1" failures="1" errors="0" skipped="0" time="1">'
        f'<testcase classname="{classname}" name="{name}" time="0.2">'
        '<failure message="boom">trace</failure></testcase></testsuite>'
    )
    assert _record(tmp_path, xml) == 1
    report = (tmp_path / "summary").read_text()
    assert expected_present in report
    assert expected_absent not in report


def test_collection_error_omits_empty_classname_prefix(tmp_path: Path) -> None:
    """Collection errors with empty classname render without a leading ``::``."""
    assert _record(tmp_path, COLLECTION_ERROR_XML) == 1
    summary = (tmp_path / "summary").read_text()
    assert "`tests.broken_test`" in summary
    assert "`::tests.broken_test`" not in summary


@pytest.mark.parametrize(
    ("xml", "counts"),
    [
        (FAILING_XML, "1 2 1 1"),
        (COLLECTION_ERROR_XML, "0 0 1 0"),
        (ZERO_TESTS_XML, "0 0 0 0"),
        (
            (
                '<testsuite tests="1" failures="0" errors="0" skipped="1" time="1">'
                '<testcase name="example"><skipped /></testcase></testsuite>'
            ),
            "0 0 0 1",
        ),
        (
            (
                '<testsuite tests="2" failures="1" errors="0" skipped="0" time="1">'
                '<testcase name="ok" />'
                '<testcase name="bad"><failure message="boom" /></testcase>'
                "</testsuite>"
            ),
            "1 1 0 0",
        ),
        (
            (
                '<testsuite tests="2" failures="0" errors="1" skipped="0" time="1">'
                '<testcase name="ok" />'
                '<testcase name="err"><error message="boom" /></testcase>'
                "</testsuite>"
            ),
            "1 0 1 0",
        ),
    ],
)
def test_unhealthy_run_still_reports(tmp_path: Path, xml: str, counts: str) -> None:
    """A failing run must retain its metrics without leaking failure content."""
    assert _record(tmp_path, xml) == 1
    assert (tmp_path / "row").read_text().startswith(f"{ACTUAL} {counts} ")
    summary = (tmp_path / "summary").read_text()
    assert "/private/" not in summary
    assert "RuntimeError" not in summary


@pytest.mark.parametrize(
    ("xml", "expected_err"),
    [
        (None, "Missing or unsafe JUnit file"),
        ("", "Invalid pytest report, interpreter, or output path."),
        ("<testsuites />", "Expected one pytest suite"),
        (
            "<testsuites><testsuite /><testsuite /></testsuites>",
            "Expected one pytest suite",
        ),
        ("<other />", "Expected pytest JUnit XML"),
        (
            GREEN_XML.replace("<testsuites", "<!DOCTYPE testsuites><testsuites"),
            "Unexpected JUnit encoding or DTD",
        ),
        (
            GREEN_XML.replace("utf-8", "iso-8859-1"),
            "Unexpected JUnit encoding or DTD",
        ),
        (GREEN_XML + "\0", "Unexpected JUnit encoding or DTD"),
        (GREEN_XML.replace('time="12.345"', 'time="NaN"'), "Bad duration"),
        (GREEN_XML.replace('tests="5"', 'tests="4"'), "Inconsistent JUnit counts"),
        (
            ZERO_TESTS_XML.replace('tests="0"', 'tests="1"'),
            "Inconsistent JUnit counts",
        ),
        (
            GREEN_XML.replace('failures="0"', 'failures="1"'),
            "Inconsistent JUnit counts",
        ),
        (
            (
                '<testsuite tests="1" failures="0" errors="0" skipped="0" time="1">'
                '<testcase name="t"><unexpected /></testcase></testsuite>'
            ),
            "Inconsistent JUnit counts",
        ),
    ],
)
def test_invalid_job_report_rejected(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    xml: str | None,
    expected_err: str,
) -> None:
    """Incomplete and unsafe XML fails with the expected diagnostic and no outputs."""
    assert _record(tmp_path, xml) == 1
    assert expected_err in capsys.readouterr().err
    assert not (tmp_path / "row").exists()
    assert not (tmp_path / "summary").exists()


def test_unsafe_inputs_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Require a matching Python, a regular file and a bounded report."""
    assert ci_report.main(["check-python", "--requested-python", MINOR]) == 0
    assert ci_report.main(["check-python", "--requested-python", "3.0"]) == 1
    err = capsys.readouterr().err
    assert "Invalid Python interpreter: Expected stable CPython" in err
    assert "Invalid pytest report:" not in err
    assert _record(tmp_path, GREEN_XML, "3.0") == 1
    err = capsys.readouterr().err
    assert "Invalid Python interpreter: Expected stable CPython" in err
    assert "Invalid pytest report:" not in err
    source = tmp_path / "results.xml"
    target = source.rename(tmp_path / "target")
    source.symlink_to(target)
    assert _record(tmp_path, None) == 1
    assert "Missing or unsafe JUnit file" in capsys.readouterr().err
    source.unlink()
    source.mkdir()
    assert _record(tmp_path, None) == 1
    assert "Missing or unsafe JUnit file" in capsys.readouterr().err
    source.rmdir()
    monkeypatch.setattr(ci_report, "MAX_JUNIT_BYTES", 16)
    assert _record(tmp_path, GREEN_XML) == 1
    assert "Oversized JUnit report" in capsys.readouterr().err
    assert not (tmp_path / "row").exists()


@pytest.mark.parametrize(
    ("impl_name", "releaselevel"),
    [
        ("cpython", "beta"),
        ("pypy", "final"),
    ],
)
def test_check_python_rejects_prerelease_and_non_cpython(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    impl_name: str,
    releaselevel: str,
) -> None:
    """Interpreter check rejects non-final release levels and non-CPython builds."""
    fake_sys = SimpleNamespace(
        version_info=SimpleNamespace(
            major=sys.version_info.major,
            minor=sys.version_info.minor,
            micro=sys.version_info.micro,
            releaselevel=releaselevel,
        ),
        implementation=SimpleNamespace(name=impl_name),
        stderr=sys.stderr,
    )
    monkeypatch.setattr(ci_report, "sys", fake_sys)
    assert ci_report.main(["check-python", "--requested-python", MINOR]) == 1
    assert "Invalid Python interpreter: Expected stable CPython" in (
        capsys.readouterr().err
    )


def _run_pytest_xml(tmp_path: Path, name: str, source_code: str) -> tuple[int, str]:
    """Run pytest on one disposable file and return ``(returncode, junit_xml)``."""
    suite_file = tmp_path / f"{name}_test.py"
    suite_file.write_text(source_code, encoding="utf-8")
    xml_path = tmp_path / f"{name}.xml"
    # Runs pytest on an isolated temp test file with fixed argv; no shell.
    proc = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "pytest",
            "-o",
            "addopts=",
            "-p",
            "no:xdist",
            "-p",
            "no:cacheprovider",
            "-ra",
            f"--junitxml={xml_path}",
            str(suite_file),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode, xml_path.read_text(encoding="utf-8")


def test_real_pytest_teardown_outcomes(
    tmp_path: Path,
) -> None:
    """Real pytest teardown XML counts honestly, fails closed, and deduplicates slow."""
    rc, xml = _run_pytest_xml(
        tmp_path,
        "td_suite",
        "import pytest\n"
        "@pytest.fixture\n"
        "def bad_td():\n"
        "    yield\n"
        '    raise RuntimeError("teardown boom")\n'
        "def test_clean_pass():\n"
        "    assert True\n"
        "def test_pass_td(bad_td):\n"
        "    assert True\n"
        "def test_fail_td(bad_td):\n"
        "    assert False\n"
        "def test_skip_td(bad_td):\n"
        '    pytest.skip("skip inside body")\n'
        '@pytest.mark.xfail(reason="expected fail")\n'
        "def test_xfail_td(bad_td):\n"
        "    assert False\n",
    )
    assert rc == 1

    assert _record(tmp_path, xml) == 1
    assert (tmp_path / "row").read_text().startswith(f"{ACTUAL} 1 1 3 3 ")
    summary = (tmp_path / "summary").read_text()
    assert "3 skipped (2 xfail)" in summary
    assert "test_fail_td" in summary
    assert str(tmp_path) not in summary
    assert summary.split("Slowest tests")[1].count("test_fail_td") == 1


def test_real_pytest_subtests_and_teardown_skip_outcomes(tmp_path: Path) -> None:
    """Built-in pytest subtests and teardown skips/xfails parse without false errors."""
    rc, pass_xml = _run_pytest_xml(
        tmp_path,
        "subtests_pass",
        "import pytest\n"
        "@pytest.fixture\n"
        "def skip_td():\n"
        "    yield\n"
        '    pytest.skip("teardown skip")\n'
        "@pytest.fixture\n"
        "def xfail_td():\n"
        "    yield\n"
        '    pytest.xfail("teardown xfail")\n'
        "def test_subtests(subtests):\n"
        "    for i in range(3):\n"
        "        with subtests.test(i=i):\n"
        "            assert i < 5\n"
        "def test_pass_skip_td(skip_td):\n"
        "    assert True\n"
        "def test_pass_xfail_td(xfail_td):\n"
        "    assert True\n",
    )
    assert rc == 0
    pass_dir = tmp_path / "pass_case"
    pass_dir.mkdir()
    assert _record(pass_dir, pass_xml) == 0
    assert (pass_dir / "row").read_text().startswith(f"{ACTUAL} 1 0 0 2 ")
    assert "2 skipped (1 xfail)" in (pass_dir / "summary").read_text()

    fail_rc, fail_xml = _run_pytest_xml(
        tmp_path,
        "subtests_fail",
        "def test_subtests(subtests):\n"
        "    for i in range(3):\n"
        "        with subtests.test(i=i):\n"
        "            assert i == 0\n",
    )
    assert fail_rc == 1
    fail_dir = tmp_path / "fail_case"
    fail_dir.mkdir()
    assert _record(fail_dir, fail_xml) == 1
    assert (fail_dir / "row").read_text().startswith(f"{ACTUAL} 0 3 0 0 ")
    assert "test_subtests" in (fail_dir / "summary").read_text()


def _artifact(tmp_path: Path, platform: str, minor: str, attempt: int = 1) -> Path:
    """Build a report directory like download-artifact with merge-multiple off."""
    folder = tmp_path / "reports" / f"pytest-{RUN_ID}-{platform}-py{minor}-{attempt}"
    folder.mkdir(parents=True)
    (folder / "pytest-status.txt").write_text("success\n")
    (folder / "pytest-row.txt").write_text(f"{minor}.2 30 0 0 3 1.0\n")
    return folder


@pytest.fixture
def reports(tmp_path: Path) -> Path:
    """Build a complete set of synthetic reports across both platforms."""
    root = tmp_path / "populated"
    for platform in ("ubuntu-latest", "macos-latest"):
        for minor in VERSIONS:
            _artifact(root, platform, minor)
    return root


def _run_aggregate(
    job_id: str,
    root: Path,
    extra_env: dict[str, str],
) -> tuple[int, str, str]:
    """Run one aggregate job's inline summary script in isolated Python."""
    script = _job_steps(job_id)[-2]
    assert script["shell"] == "python3 -I {0}"
    step_env = cast("dict[str, str]", script["env"])
    summary = root / f"{job_id}-summary.md"
    summary.write_text("")
    # Runs the workflow's standalone summary script in isolated Python.
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-c", str(script["run"])],
        env={
            **os.environ,
            "MODE": step_env["MODE"],
            "GITHUB_STEP_SUMMARY": str(summary),
            "RUNNER_TEMP": str(root),
            "GITHUB_RUN_ID": RUN_ID,
            **extra_env,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode, summary.read_text(), result.stdout


def _summary(
    root: Path,
    *,
    linux: str = "success",
    attempt: int = 1,
    versions: str = VERSION_JSON,
    mode: str | None = None,
) -> tuple[int, str, str]:
    """Run the required Linux ``python_suite`` summary script."""
    extra_env = {
        "VERSIONS": versions,
        "LINUX_RESULT": linux,
        "GITHUB_RUN_ATTEMPT": str(attempt),
    }
    if mode is not None:
        extra_env["MODE"] = mode
    return _run_aggregate("python_suite", root, extra_env)


def _cross_summary(
    root: Path,
    *,
    linux: str = "success",
    macos: str = "success",
    attempt: int = 1,
    versions: str = VERSION_JSON,
) -> tuple[int, str, str]:
    """Run the non-required ``platform_summary`` consolidated summary script."""
    return _run_aggregate(
        "platform_summary",
        root,
        {
            "VERSIONS": versions,
            "LINUX_RESULT": linux,
            "MACOS_RESULT": macos,
            "GITHUB_RUN_ATTEMPT": str(attempt),
        },
    )


def test_required_linux_suite_passes_without_macos_and_notes_gap(
    tmp_path: Path,
) -> None:
    """Required Python suite passes on Linux alone and states macOS is non-required."""
    for minor in VERSIONS:
        _artifact(tmp_path, "ubuntu-latest", minor)
    rc, summary, stdout = _summary(tmp_path)
    assert rc == 0
    assert stdout == ""
    assert "All Linux runs passed · 4/4 passing Linux reports" in summary
    assert "Required Linux check only" in summary
    assert "non-required" in summary
    assert "Cross-platform summary" in summary
    assert (
        "Among these test checks, only **Python suite** (Ubuntu) is required to merge."
        in summary
    )
    assert "JUnit counts:" in summary
    for version in VERSIONS:
        assert (
            f"| Ubuntu (required) | {version}.2 | ✅ Passed | 30 | 0 | 0 | 3 |"
            in summary
        )
    assert "macOS (non-required)" not in summary
    assert _summary(tmp_path, mode="unexpected")[0] != 0


def test_macos_failures_do_not_block_required_linux_suite(reports: Path) -> None:
    """A failing or malformed macOS run still allows Python suite to pass."""
    failed = _artifact(reports, "macos-latest", "3.12", 2)
    (failed / "pytest-status.txt").write_text("failure\n")
    (failed / "pytest-row.txt").write_text("3.12.2 29 1 0 3 2.5\n")
    rc, summary, stdout = _summary(reports, attempt=2)
    assert rc == 0
    assert stdout == ""
    assert "All Linux runs passed · 4/4" in summary

    cross_rc, cross_summary, cross_stdout = _cross_summary(
        reports,
        linux="success",
        macos="failure",
        attempt=2,
    )
    assert cross_rc != 0
    assert "Linux passed, macOS action needed · 7/8 passing reports" in cross_summary
    assert "Ubuntu (required): 4/4 (matrix=success)" in cross_summary
    assert "macOS (non-required): 3/4 (matrix=failure)" in cross_summary
    assert (
        "Among these test checks, only **Python suite** (Ubuntu) is required to merge."
        in cross_summary
    )
    assert (
        "| macOS (non-required) | 3.12.2 | Failed | 29 | 1 | 0 | 3 | 2.5 s | 2 |"
        in cross_summary
    )
    assert "::error::pytest (macos-latest, Python 3.12) — Failed" in cross_stdout


def test_cross_platform_summary_includes_both_platforms(reports: Path) -> None:
    """Consolidated cross-platform summary reports all 8 runs across both tiers."""
    rc, summary, stdout = _cross_summary(reports)
    assert rc == 0
    assert stdout == ""
    assert "All runs passed · 8/8 passing reports" in summary
    assert "JUnit counts:" in summary
    for label in ("Ubuntu (required)", "macOS (non-required)"):
        for version in VERSIONS:
            assert f"| {label} | {version}.2 | ✅ Passed | 30 | 0 | 0 | 3 |" in summary


def test_artifacts_cannot_override_failed_jobs(reports: Path) -> None:
    """Stale green artifacts cannot turn a failed rerun green on either gate."""
    for state in ("failure", "cancelled", "skipped"):
        rc, summary, stdout = _summary(reports, linux=state, attempt=2)
        assert rc != 0
        assert "Action needed" in summary
        assert f"matrix={state}" in summary
        assert "All Linux runs passed" not in summary
        assert f"::error::pytest (ubuntu-latest) matrix ended with {state};" in stdout

        cross_rc, cross_summary, cross_stdout = _cross_summary(
            reports,
            linux="success",
            macos=state,
            attempt=2,
        )
        assert cross_rc != 0
        assert "Linux passed, macOS action needed" in cross_summary
        assert (
            f"::error::pytest (macos-latest) matrix ended with {state};" in cross_stdout
        )


def test_latest_attempt_is_scoped_to_one_os_and_version(reports: Path) -> None:
    """Partial reruns preserve earlier siblings across both Linux and macOS."""
    failed_linux = _artifact(reports, "ubuntu-latest", "3.12", 2)
    (failed_linux / "pytest-status.txt").write_text("failure")
    (failed_linux / "pytest-row.txt").write_text("3.12.2 29 1 0 3 2.5")
    rc, summary, stdout = _summary(reports, attempt=2)
    assert rc != 0
    assert (
        "| Ubuntu (required) | 3.12.2 | Failed | 29 | 1 | 0 | 3 | 2.5 s | 2 |"
        in summary
    )
    assert (
        "| Ubuntu (required) | 3.13.2 | ✅ Passed | 30 | 0 | 0 | 3 | 1.0 s | 1 |"
        in summary
    )
    assert "::error::pytest (ubuntu-latest, Python 3.12) — Failed" in stdout
    _artifact(reports, "ubuntu-latest", "3.12", 3)
    assert _summary(reports, attempt=3)[0] == 0

    failed_mac = _artifact(reports, "macos-latest", "3.12", 4)
    (failed_mac / "pytest-status.txt").write_text("failure")
    (failed_mac / "pytest-row.txt").write_text("3.12.2 29 1 0 3 2.5")
    cross_rc, cross_summary, _ = _cross_summary(reports, attempt=4)
    assert cross_rc != 0
    assert (
        "| macOS (non-required) | 3.12.2 | Failed | 29 | 1 | 0 | 3 | 2.5 s | 4 |"
        in cross_summary
    )
    assert (
        "| Ubuntu (required) | 3.12.2 | ✅ Passed | 30 | 0 | 0 | 3 | 1.0 s | 3 |"
        in cross_summary
    )
    _artifact(reports, "macos-latest", "3.12", 5)
    assert _cross_summary(reports, attempt=5)[0] == 0


def test_malformed_newest_attempt_does_not_fall_back_to_older_green(
    reports: Path,
) -> None:
    """A regular file or broken symlink at a newer attempt fails closed as invalid."""
    newest_linux = reports / "reports" / f"pytest-{RUN_ID}-ubuntu-latest-py3.12-2"
    newest_linux.write_text("not a directory", encoding="utf-8")
    rc, summary, stdout = _summary(reports, attempt=2)
    assert rc != 0
    assert (
        "| Ubuntu (required) | 3.12 | Invalid report | — | — | — | — | — | 2 |"
        in summary
    )
    assert "::error::pytest (ubuntu-latest, Python 3.12) — Invalid report" in stdout

    newest_linux.unlink()
    newest_linux.symlink_to(reports / "does-not-exist")
    rc, summary, _ = _summary(reports, attempt=2)
    assert rc != 0
    assert (
        "| Ubuntu (required) | 3.12 | Invalid report | — | — | — | — | — | 2 |"
        in summary
    )
    newest_linux.unlink()

    newest_mac = reports / "reports" / f"pytest-{RUN_ID}-macos-latest-py3.12-2"
    newest_mac.write_text("not a directory", encoding="utf-8")
    assert _summary(reports, attempt=2)[0] == 0
    cross_rc, cross_summary, _ = _cross_summary(reports, attempt=2)
    assert cross_rc != 0
    assert (
        "| macOS (non-required) | 3.12 | Invalid report | — | — | — | — | — | 2 |"
        in cross_summary
    )


def test_failed_without_report_and_cancelled_are_distinguished(reports: Path) -> None:
    """Failure without a valid row and cancelled status render distinct labels."""
    no_row = _artifact(reports, "ubuntu-latest", "3.12", 2)
    (no_row / "pytest-status.txt").write_text("failure\n")
    (no_row / "pytest-row.txt").unlink()
    cancelled = _artifact(reports, "ubuntu-latest", "3.13", 2)
    (cancelled / "pytest-status.txt").write_text("cancelled\n")
    (cancelled / "pytest-row.txt").unlink()
    rc, summary, _ = _summary(reports, attempt=2)
    assert rc != 0
    assert "| Ubuntu (required) | 3.12 | Failed (no report) |" in summary
    assert "| Ubuntu (required) | 3.13 | Cancelled |" in summary


@pytest.mark.parametrize(
    ("row", "expected_status"),
    [
        ("", "Invalid report"),
        ("3.12.2 0 0 0 3 1.0", "No passes"),
        ("3.12.2 0 1 0 0 1.0", "Failed"),
        ("3.12.2 0 0 1 0 1.0", "Failed"),
        ("3.12.2 30 1 0 3 1.0", "Failed"),
        ("3.12.2 30 0 1 3 1.0", "Failed"),
        ("3.13.2 30 0 0 3 1.0", "Invalid report"),
        ("3.12.2 30 0 0 3 NaN", "Invalid report"),
        ("3.12.2 30 0 0 3 1.0\n::warning::unsafe", "Invalid report"),
        ("3.12.2 30 0 0 3 1.0" + " " * 200, "Invalid report"),
    ],
)
def test_bad_report_cannot_pass(
    reports: Path,
    row: str,
    expected_status: str,
) -> None:
    """Reject inconsistent, malformed, oversized and missing evidence."""
    folder = _artifact(reports, "ubuntu-latest", "3.12", 2)
    (folder / "pytest-row.txt").write_text(row)
    rc, summary, stdout = _summary(reports, attempt=2)
    assert rc != 0
    assert f"| {expected_status} |" in summary
    assert f"::error::pytest (ubuntu-latest, Python 3.12) — {expected_status}" in stdout
    assert "unsafe" not in summary
    assert "unsafe" not in stdout


@pytest.mark.parametrize(
    ("status_text", "expected_status"),
    [
        ("failure\n", "Failed"),
        ("cancelled\n", "Cancelled"),
        ("skipped\n", "Setup failed"),
        ("bogus\n", "Invalid report"),
        (None, "Invalid report"),
    ],
)
def test_non_success_status_with_green_row_cannot_pass(
    reports: Path,
    status_text: str | None,
    expected_status: str,
) -> None:
    """A green pytest-row.txt cannot pass when pytest-status.txt is not success."""
    folder = _artifact(reports, "ubuntu-latest", "3.12", 2)
    if status_text is None:
        (folder / "pytest-status.txt").unlink()
    else:
        (folder / "pytest-status.txt").write_text(status_text)
    rc, summary, stdout = _summary(reports, attempt=2)
    assert rc != 0
    assert f"| Ubuntu (required) | 3.12.2 | {expected_status} |" in summary
    assert f"::error::pytest (ubuntu-latest, Python 3.12) — {expected_status}" in stdout


def test_flat_single_artifact_layout_handles_survivor_and_rejects_bad_meta(
    tmp_path: Path,
) -> None:
    """Flat single-artifact layout populates only its own cell and fails closed."""
    reports_dir = tmp_path / "reports"
    reports_dir.mkdir()
    (reports_dir / "pytest-status.txt").write_text("success\n")
    (reports_dir / "pytest-row.txt").write_text("3.12.2 30 0 0 3 1.0\n")
    (reports_dir / "pytest-meta.txt").write_text("ubuntu-latest 3.12 1\n")

    rc, summary, stdout = _summary(tmp_path, linux="failure")
    assert rc != 0
    assert (
        "| Ubuntu (required) | 3.12.2 | ✅ Passed | 30 | 0 | 0 | 3 | 1.0 s | 1 |"
        in summary
    )
    assert "| Ubuntu (required) | 3.13 | Missing report |" in summary
    assert "::error::pytest (ubuntu-latest, Python 3.12)" not in stdout

    # Earlier-attempt flat survivor remains valid on a partial rerun (1 <= 2).
    rc, summary, stdout = _summary(tmp_path, versions='["3.12"]', attempt=2)
    assert rc == 0
    assert stdout == ""
    assert (
        "| Ubuntu (required) | 3.12.2 | ✅ Passed | 30 | 0 | 0 | 3 | 1.0 s | 1 |"
        in summary
    )

    # Platform scoping in MODE=all and MODE=linux prevents macOS spoofing Ubuntu.
    (reports_dir / "pytest-meta.txt").write_text("macos-latest 3.12 1\n")
    cross_rc, cross_summary, _ = _cross_summary(
        tmp_path,
        linux="failure",
        macos="failure",
        versions='["3.12","3.13"]',
    )
    assert cross_rc != 0
    assert (
        "| macOS (non-required) | 3.12.2 | ✅ Passed | 30 | 0 | 0 | 3 | 1.0 s | 1 |"
        in cross_summary
    )
    assert "| Ubuntu (required) | 3.12 | Missing report |" in cross_summary
    rc, summary, _ = _summary(tmp_path, versions='["3.12"]')
    assert rc != 0
    assert "| Ubuntu (required) | 3.12 | Missing report |" in summary

    # Future, non-positive, malformed, or symlinked meta must fail closed.
    for bad_meta in (
        "ubuntu-latest 3.12 2\n",
        "ubuntu-latest 3.12 0\n",
        "ubuntu-latest 3.12 -1\n",
        "ubuntu-latest 3.12 bad\n",
    ):
        (reports_dir / "pytest-meta.txt").write_text(bad_meta)
        rc, summary, _ = _summary(tmp_path, versions='["3.12"]', attempt=1)
        assert rc != 0
        assert "| Ubuntu (required) | 3.12 | Missing report |" in summary

    real_meta = tmp_path / "real-meta.txt"
    real_meta.write_text("ubuntu-latest 3.12 1\n")
    (reports_dir / "pytest-meta.txt").unlink()
    (reports_dir / "pytest-meta.txt").symlink_to(real_meta)
    rc, summary, _ = _summary(tmp_path, versions='["3.12"]', attempt=1)
    assert rc != 0
    assert "| Ubuntu (required) | 3.12 | Missing report |" in summary


def test_missing_setup_failed_and_linked_reports(reports: Path) -> None:
    """Missing or linked reports fail even when other cells succeeded."""
    folder = reports / f"reports/pytest-{RUN_ID}-ubuntu-latest-py3.12-1"
    (folder / "pytest-status.txt").write_text("skipped")
    (folder / "pytest-row.txt").unlink()
    rc, summary, _ = _summary(reports)
    assert rc != 0
    assert "Setup failed" in summary
    moved = folder.rename(reports / "another-run")
    rc, summary, _ = _summary(reports)
    assert rc != 0
    assert "Missing report" in summary
    (moved / "pytest-row.txt").write_text("3.12.2 30 0 0 3 1.0")
    (moved / "pytest-status.txt").write_text("success")
    folder.symlink_to(moved)
    rc, summary, _ = _summary(reports)
    assert rc != 0
    assert "Invalid report" in summary
    folder.unlink()
    folder.mkdir()
    (folder / "pytest-status.txt").write_text("success\n")
    (folder / "pytest-row.txt").symlink_to(moved / "pytest-row.txt")
    rc, summary, _ = _summary(reports)
    assert rc != 0
    assert "Invalid report" in summary
    (folder / "pytest-row.txt").unlink()
    (folder / "pytest-row.txt").write_text("3.12.2 30 0 0 3 1.0\n")
    (folder / "pytest-status.txt").unlink()
    (folder / "pytest-status.txt").symlink_to(moved / "pytest-status.txt")
    rc, summary, _ = _summary(reports)
    assert rc != 0
    assert "Invalid report" in summary
    (folder / "pytest-status.txt").unlink()
    (folder / "pytest-row.txt").unlink()
    (folder / "pytest-status.txt").mkdir()
    (folder / "pytest-row.txt").mkdir()
    rc, summary, _ = _summary(reports)
    assert rc != 0
    assert "Invalid report" in summary


@pytest.mark.parametrize(
    "payload",
    [
        "",
        "[]",
        "[3.12]",
        '[["3.12"]]',
        '["3.12","3.12"]',
        '["3.12/../../"]',
        '["3.12","bad"]',
    ],
)
def test_missing_or_duplicate_versions_fail_closed(
    reports: Path,
    payload: str,
) -> None:
    """Reject invalid discovery output cleanly even with green artifacts."""
    rc, summary, stdout = _summary(reports, versions=payload)
    assert rc != 0
    assert summary == ""
    assert stdout == ""
    cross_rc, cross_summary, cross_stdout = _cross_summary(
        reports,
        versions=payload,
    )
    assert cross_rc != 0
    assert cross_summary == ""
    assert cross_stdout == ""


@pytest.mark.parametrize("payload", ['["3.12","bad"]', '["3.12","3.12"]'])
def test_invalid_versions_fail_before_scanning_empty_reports(
    tmp_path: Path,
    payload: str,
) -> None:
    """Invalid later version entries fail before emitting earlier missing errors."""
    rc, summary, stdout = _summary(tmp_path, versions=payload)
    assert rc != 0
    assert summary == ""
    assert stdout == ""
    cross_rc, cross_summary, cross_stdout = _cross_summary(
        tmp_path,
        versions=payload,
    )
    assert cross_rc != 0
    assert cross_summary == ""
    assert cross_stdout == ""


def _run_final_gate(
    job_id: str,
    tmp_path: Path,
    gate_env: dict[str, str],
    *,
    initial_summary: str = "",
) -> tuple[int, str, str]:
    """Run one aggregate job's final bash gate step with fixed env values."""
    bash = shutil.which("bash")
    assert bash is not None

    gate = _job_steps(job_id)[-1]
    assert gate["shell"] == "bash"
    summary_file = tmp_path / f"{job_id}-summary.md"
    summary_file.write_text(initial_summary)
    # Runs the aggregate gate's final step with fixed env values.
    res = subprocess.run(  # noqa: S603
        [bash, "-c", str(gate["run"])],
        env={
            **os.environ,
            **gate_env,
            "GITHUB_STEP_SUMMARY": str(summary_file),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    return res.returncode, summary_file.read_text(), res.stdout


@pytest.mark.parametrize(
    ("job_id", "gate_env", "expected_error", "expected_summary"),
    [
        (
            "python_suite",
            {
                "VERSIONS": "failure",
                "LINUX": "skipped",
                "DOWNLOAD": "skipped",
                "SUMMARY": "skipped",
            },
            "::error::Python suite incomplete",
            "Discovery=failure · Linux=skipped · Download=skipped · Report=skipped",
        ),
        (
            "python_suite",
            {
                "VERSIONS": "success",
                "LINUX": "success",
                "DOWNLOAD": "failure",
                "SUMMARY": "skipped",
            },
            "::error::Python suite incomplete",
            "Discovery=success · Linux=success · Download=failure · Report=skipped",
        ),
        (
            "python_suite",
            {
                "VERSIONS": "success",
                "LINUX": "success",
                "DOWNLOAD": "success",
                "SUMMARY": "failure",
            },
            "::error::Python suite incomplete",
            "Discovery=success · Linux=success · Download=success · Report=failure",
        ),
        (
            "platform_summary",
            {
                "VERSIONS": "failure",
                "LINUX": "skipped",
                "MACOS": "skipped",
                "DOWNLOAD": "skipped",
                "SUMMARY": "skipped",
            },
            "::error::Cross-platform summary incomplete",
            (
                "Discovery=failure · Linux=skipped · macOS=skipped · Download=skipped"
                " · Report=skipped"
            ),
        ),
        (
            "platform_summary",
            {
                "VERSIONS": "success",
                "LINUX": "success",
                "MACOS": "success",
                "DOWNLOAD": "failure",
                "SUMMARY": "skipped",
            },
            "::error::Cross-platform summary incomplete",
            (
                "Discovery=success · Linux=success · macOS=success · Download=failure"
                " · Report=skipped"
            ),
        ),
        (
            "platform_summary",
            {
                "VERSIONS": "success",
                "LINUX": "success",
                "MACOS": "success",
                "DOWNLOAD": "success",
                "SUMMARY": "failure",
            },
            "::error::Cross-platform summary incomplete",
            (
                "Discovery=success · Linux=success · macOS=success · Download=success"
                " · Report=failure"
            ),
        ),
    ],
)
def test_final_gates_emit_diagnostic_when_summary_missing(
    tmp_path: Path,
    job_id: str,
    gate_env: dict[str, str],
    expected_error: str,
    expected_summary: str,
) -> None:
    """Final gates emit an annotation and fallback summary when no summary ran."""
    rc, summary_text, stdout = _run_final_gate(job_id, tmp_path, gate_env)
    assert rc == 1
    assert expected_error in stdout
    assert expected_summary in summary_text


@pytest.mark.parametrize(
    ("job_id", "gate_env", "existing"),
    [
        (
            "python_suite",
            {
                "VERSIONS": "success",
                "LINUX": "failure",
                "DOWNLOAD": "success",
                "SUMMARY": "failure",
            },
            "## Python suite · Action needed\n",
        ),
        (
            "platform_summary",
            {
                "VERSIONS": "success",
                "LINUX": "success",
                "MACOS": "failure",
                "DOWNLOAD": "success",
                "SUMMARY": "failure",
            },
            "## Cross-platform summary · Linux passed, macOS action needed\n",
        ),
    ],
)
def test_final_gate_preserves_existing_summary_on_normal_report_failure(
    tmp_path: Path,
    job_id: str,
    gate_env: dict[str, str],
    existing: str,
) -> None:
    """Final gates do not overwrite or duplicate a summary written before exit."""
    rc, summary_text, stdout = _run_final_gate(
        job_id,
        tmp_path,
        gate_env,
        initial_summary=existing,
    )
    assert rc == 1
    assert "::error::" not in stdout
    assert summary_text == existing


@pytest.mark.parametrize(
    ("job_id", "gate_env", "expected_error", "expected_summary"),
    [
        (
            "python_suite",
            {
                "VERSIONS": "success",
                "LINUX": "cancelled",
                "DOWNLOAD": "success",
                "SUMMARY": "cancelled",
            },
            "::error::Python suite incomplete",
            "Discovery=success · Linux=cancelled · Download=success · Report=cancelled",
        ),
        (
            "python_suite",
            {
                "VERSIONS": "success",
                "LINUX": "success",
                "DOWNLOAD": "failure",
                "SUMMARY": "skipped",
            },
            "::error::Python suite incomplete",
            "Discovery=success · Linux=success · Download=failure · Report=skipped",
        ),
        (
            "platform_summary",
            {
                "VERSIONS": "success",
                "LINUX": "success",
                "MACOS": "cancelled",
                "DOWNLOAD": "success",
                "SUMMARY": "cancelled",
            },
            "::error::Cross-platform summary incomplete",
            (
                "Discovery=success · Linux=success · macOS=cancelled · Download=success"
                " · Report=cancelled"
            ),
        ),
        (
            "platform_summary",
            {
                "VERSIONS": "success",
                "LINUX": "success",
                "MACOS": "success",
                "DOWNLOAD": "failure",
                "SUMMARY": "skipped",
            },
            "::error::Cross-platform summary incomplete",
            (
                "Discovery=success · Linux=success · macOS=success · Download=failure"
                " · Report=skipped"
            ),
        ),
    ],
)
def test_final_gates_append_diagnostic_when_cancelled_or_skipped_with_partial_summary(
    tmp_path: Path,
    job_id: str,
    gate_env: dict[str, str],
    expected_error: str,
    expected_summary: str,
) -> None:
    """Cancelled or skipped summaries still emit fallback diagnostics when non-empty."""
    existing = "## Partial summary\n"
    rc, summary_text, stdout = _run_final_gate(
        job_id,
        tmp_path,
        gate_env,
        initial_summary=existing,
    )
    assert rc == 1
    assert expected_error in stdout
    assert summary_text.startswith(existing)
    assert expected_summary in summary_text


@pytest.mark.parametrize(
    ("job_id", "gate_env"),
    [
        (
            "python_suite",
            {
                "VERSIONS": "success",
                "LINUX": "success",
                "DOWNLOAD": "success",
                "SUMMARY": "success",
            },
        ),
        (
            "platform_summary",
            {
                "VERSIONS": "success",
                "LINUX": "success",
                "MACOS": "success",
                "DOWNLOAD": "success",
                "SUMMARY": "success",
            },
        ),
    ],
)
def test_final_gates_pass_when_all_dependencies_succeed(
    tmp_path: Path,
    job_id: str,
    gate_env: dict[str, str],
) -> None:
    """Final gates exit 0 without annotations when all dependencies succeed."""
    existing = "## Passing summary\n"
    rc, summary_text, stdout = _run_final_gate(
        job_id,
        tmp_path,
        gate_env,
        initial_summary=existing,
    )
    assert rc == 0
    assert "::error::" not in stdout
    assert summary_text == existing


@pytest.mark.parametrize(
    ("job_id", "gate_env"),
    [
        (
            "python_suite",
            {
                "VERSIONS": "failure",
                "LINUX": "success",
                "DOWNLOAD": "success",
                "SUMMARY": "success",
            },
        ),
        (
            "python_suite",
            {
                "VERSIONS": "success",
                "LINUX": "failure",
                "DOWNLOAD": "success",
                "SUMMARY": "success",
            },
        ),
        (
            "python_suite",
            {
                "VERSIONS": "success",
                "LINUX": "success",
                "DOWNLOAD": "failure",
                "SUMMARY": "success",
            },
        ),
        (
            "platform_summary",
            {
                "VERSIONS": "failure",
                "LINUX": "success",
                "MACOS": "success",
                "DOWNLOAD": "success",
                "SUMMARY": "success",
            },
        ),
        (
            "platform_summary",
            {
                "VERSIONS": "success",
                "LINUX": "failure",
                "MACOS": "success",
                "DOWNLOAD": "success",
                "SUMMARY": "success",
            },
        ),
        (
            "platform_summary",
            {
                "VERSIONS": "success",
                "LINUX": "success",
                "MACOS": "failure",
                "DOWNLOAD": "success",
                "SUMMARY": "success",
            },
        ),
        (
            "platform_summary",
            {
                "VERSIONS": "success",
                "LINUX": "success",
                "MACOS": "success",
                "DOWNLOAD": "failure",
                "SUMMARY": "success",
            },
        ),
    ],
)
def test_final_gates_fail_on_any_non_success_dependency_even_if_summary_succeeded(
    tmp_path: Path,
    job_id: str,
    gate_env: dict[str, str],
) -> None:
    """Every upstream status variable must be success for the final gate to pass."""
    rc, _, _ = _run_final_gate(
        job_id,
        tmp_path,
        gate_env,
        initial_summary="## Summary\n",
    )
    assert rc == 1
