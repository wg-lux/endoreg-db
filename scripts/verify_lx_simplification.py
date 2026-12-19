#!/usr/bin/env python3
"""Run the automated checks behind feature-tracking/LxSimplification.yml.

The feature file is only read. Each run reports the acceptance work that still
needs a person, because passing tests alone never make a criterion verified.

Exit codes: 0 every selected check passed, 1 a check failed, 2 a check could not
run. Checks run one at a time unless ``--jobs`` allows repositories to overlap.
"""

from __future__ import annotations

import argparse
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ElementTree
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict

ROOT = Path(__file__).resolve().parents[1]
FEATURE_FILE = ROOT / "feature-tracking" / "LxSimplification.yml"
PYTHON = Path(".devenv/state/venv/bin/python")
INTERRUPT_GRACE_SECONDS = 20
# LuxNix wrapper that runs a command in a user slice with a memory ceiling, so a
# heavy suite cannot make systemd-oomd kill the editor session that started it.
MEMORY_LIMITER = "luxnix-batch"


class Repository(StrEnum):
    ENDOREG_DB = "endoreg-db"
    LUXNIX = "luxnix"
    LX_ANNOTATE = "lx-annotate"


class Outcome(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    NOT_RUN = "not run"


@dataclass(frozen=True)
class Check:
    """One pytest selection in one repository."""

    repository: Repository
    targets: tuple[str, ...]


@dataclass(frozen=True)
class CriterionChecks:
    checks: tuple[Check, ...]
    manual: str | None


@dataclass(frozen=True)
class Result:
    criterion: str
    check: Check
    outcome: Outcome
    detail: str
    seconds: float = 0.0


_LUXNIX = "tests/lx-annotate"
CHECKS: Mapping[str, CriterionChecks] = {
    "release_environment": CriterionChecks(
        (
            Check(
                Repository.LUXNIX,
                (
                    f"{_LUXNIX}/test_wheel_downgrade_guard.py",
                    f"{_LUXNIX}/test_lx_annotate_wheel_runtime_install.py",
                ),
            ),
        ),
        "Rehearse interrupted staging and rollback on each supported platform.",
    ),
    "operation_ownership": CriterionChecks(
        (
            Check(
                Repository.ENDOREG_DB,
                (
                    "tests/views/report/test_pdf_redaction.py",
                    "tests/services/test_polling_coordinator.py",
                    "tests/services/test_upload_job_import_lease_postgresql.py",
                    "tests/rust_backend/test_lease_safety.py",
                ),
            ),
        ),
        None,
    ),
    "startup_recovery": CriterionChecks(
        (
            Check(
                Repository.ENDOREG_DB,
                (
                    "tests/services/test_reconciliation_service.py",
                    "tests/test_app_startup.py",
                ),
            ),
            Check(
                Repository.LX_ANNOTATE,
                ("tests/system/test_console_scripts_contract.py",),
            ),
            Check(
                Repository.LUXNIX,
                (
                    f"{_LUXNIX}/test_lx_annotate_nix_eval_contract.py"
                    "::test_retry_respects_maintenance_stops",
                ),
            ),
        ),
        "Rehearse late dependencies and maintenance on an isolated host.",
    ),
    "deployment_inputs": CriterionChecks(
        (
            Check(
                Repository.LUXNIX,
                (
                    f"{_LUXNIX}/test_application_services.py::test_hub_state",
                    f"{_LUXNIX}/test_database_ownership.py",
                    "tests/test_inventory_contract.py",
                    "tests/test_ansible_inventory.py",
                ),
            ),
        ),
        "Compare evaluated service, secret and network settings of every supported "
        "host before retiring aliases.",
    ),
    "artifact_interface": CriterionChecks(
        (
            Check(Repository.LUXNIX, (f"{_LUXNIX}/test_wheel_static_check.py",)),
            Check(
                Repository.LX_ANNOTATE,
                ("tests/system/test_console_scripts_contract.py",),
            ),
        ),
        "Execute the installed commands on the oldest and newest supported releases.",
    ),
    "storage_recovery": CriterionChecks(
        (
            Check(
                Repository.LX_ANNOTATE,
                ("tests/hub/test_storage_recovery.py", "tests/hub/test_tasks.py"),
            ),
        ),
        "Rehearse full broker loss and replay after publication.",
    ),
    "task_routes": CriterionChecks(
        (
            Check(
                Repository.LX_ANNOTATE,
                ("tests/system/test_production_celery_routing.py",),
            ),
            Check(Repository.LUXNIX, (f"{_LUXNIX}/test_lx_annotate_worker_shape.py",)),
        ),
        "Inventory pending broker messages and rehearse a mixed producer upgrade.",
    ),
    "transfer_interop": CriterionChecks(
        (
            Check(
                Repository.LX_ANNOTATE,
                ("tests/hub/test_hub_export_envelope.py",),
            ),
        ),
        "Check historical transfer fixtures against a coordinated package release.",
    ),
    "native_boundary": CriterionChecks(
        (
            Check(
                Repository.ENDOREG_DB,
                (
                    "tests/rust_backend/test_lease_safety.py",
                    "tests/rust_backend/test_native_api_surface.py",
                ),
            ),
        ),
        "Repeat the capability checks on the matching released Python and native wheel.",
    ),
    "training_contract": CriterionChecks(
        (
            Check(
                Repository.ENDOREG_DB,
                ("tests/ai/test_aidataset_training_manifest.py",),
            ),
        ),
        None,
    ),
}


class CheckSetupError(RuntimeError):
    """The checks do not match the feature file or the command line."""


class _Criterion(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    id: str


class _Feature(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    definition_of_done: tuple[_Criterion, ...]


def require_matching_criteria(feature_file: Path = FEATURE_FILE) -> None:
    """Fail when a criterion was added, renamed or removed without its checks."""
    feature = _Feature.model_validate(
        yaml.safe_load(feature_file.read_text(encoding="utf-8"))
    )
    declared = {criterion.id for criterion in feature.definition_of_done}
    if declared != set(CHECKS):
        raise CheckSetupError(
            f"{feature_file.name} and CHECKS differ: "
            f"without checks {sorted(declared - CHECKS.keys())}, "
            f"unknown {sorted(CHECKS.keys() - declared)}"
        )


def build_command(check: Check, report: Path) -> tuple[str, ...]:
    # The LuxNix environment has no pytest-xdist; the others default to -n auto.
    serial = () if check.repository is Repository.LUXNIX else ("-n", "0")
    # EndoReg DB imports OpenCV, whose shared libraries come from devenv.
    shell = (
        ("devenv", "shell", "--") if check.repository is Repository.ENDOREG_DB else ()
    )
    limiter = (MEMORY_LIMITER,) if shutil.which(MEMORY_LIMITER) else ()
    return (
        *limiter,
        *shell,
        str(PYTHON),
        "-m",
        "pytest",
        *serial,
        "-q",
        # Pytest only emits each testcase's file attribute in xunit1.
        "-o",
        "junit_family=xunit1",
        f"--junitxml={report}",
        *check.targets,
    )


def read_report(report: Path, targets: Sequence[str]) -> tuple[Outcome, str]:
    """Require evidence of a passing test in every selected file."""
    try:
        suites = list(ElementTree.parse(report).getroot().iter("testsuite"))
        tests = sum(int(suite.attrib["tests"]) for suite in suites)
        skipped = sum(int(suite.attrib["skipped"]) for suite in suites)
    except (OSError, ElementTree.ParseError, KeyError, ValueError) as error:
        return Outcome.NOT_RUN, f"unreadable test report: {error}"
    passed_files = {
        case.get("file")
        for suite in suites
        for case in suite.findall("testcase")
        if not any(
            case.find(tag) is not None for tag in ("skipped", "failure", "error")
        )
    }
    missing = {target.partition("::")[0] for target in targets} - passed_files
    if missing:
        return Outcome.NOT_RUN, f"no passing tests in: {', '.join(sorted(missing))}"
    passed = tests - skipped
    detail = f"{passed} passed, {skipped} skipped"
    return (Outcome.PASSED if passed > 0 else Outcome.NOT_RUN), detail


def _stop(process: subprocess.Popen[bytes]) -> None:
    """Interrupt pytest first so that its fixtures stop their own servers."""
    os.killpg(process.pid, signal.SIGINT)
    try:
        process.wait(timeout=INTERRUPT_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()


def run_check(
    criterion: str, check: Check, repository: Path | None, logs: Path, timeout: int
) -> Result:
    def not_run(detail: str) -> Result:
        return Result(criterion, check, Outcome.NOT_RUN, detail)

    if repository is None:
        return not_run(f"pass --{check.repository} <checkout>")
    if not (repository / PYTHON).exists():
        return not_run(f"no environment at {repository / PYTHON}")
    missing = [
        target
        for target in check.targets
        if not (repository / target.partition("::")[0]).is_file()
    ]
    if missing:
        return not_run(f"missing tests: {', '.join(missing)}")

    stem = f"{criterion}-{check.repository}"
    log, report = logs / f"{stem}.log", logs / f"{stem}.xml"
    report.unlink(missing_ok=True)
    environment = {**os.environ, "PYTHONPATH": "."}
    environment.pop("VIRTUAL_ENV", None)
    environment.pop("DJANGO_SETTINGS_MODULE", None)
    started = time.monotonic()
    with log.open("wb") as output:
        try:
            process = subprocess.Popen(
                build_command(check, report),
                cwd=repository,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as error:
            return not_run(f"could not start check: {error}")
        try:
            code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return Result(
                criterion,
                check,
                Outcome.NOT_RUN,
                f"stopped after {timeout}s, see {log}",
                time.monotonic() - started,
            )
        finally:
            if process.poll() is None:
                _stop(process)
    seconds = time.monotonic() - started
    if code == 0:
        outcome, detail = read_report(report, check.targets)
    elif code == 1 and report.is_file():
        outcome, detail = Outcome.FAILED, f"tests failed, see {log}"
    else:
        outcome, detail = Outcome.NOT_RUN, f"pytest exit {code}, see {log}"
    return Result(criterion, check, outcome, detail, seconds)


def exit_code(results: Sequence[Result]) -> int:
    outcomes = {result.outcome for result in results}
    if Outcome.FAILED in outcomes:
        return 1
    return 2 if Outcome.NOT_RUN in outcomes or not results else 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the automated checks behind LxSimplification.yml."
    )
    parser.add_argument("criteria", nargs="*", help="criterion ids, default all")
    parser.add_argument("--luxnix", type=Path, help="LuxNix checkout")
    parser.add_argument("--lx-annotate", type=Path, help="LX-Annotate checkout")
    parser.add_argument("--list", action="store_true", help="show checks and exit")
    parser.add_argument(
        "--jobs",
        type=int,
        choices=range(1, len(Repository) + 1),
        default=1,
        help="repositories to test at the same time; keep 1 on a busy host",
    )
    parser.add_argument("--timeout", type=int, default=1800, help="seconds per check")
    parser.add_argument("--logs", type=Path, help="log directory, default temporary")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    arguments = parser.parse_args(argv)
    selected: list[str] = list(dict.fromkeys(arguments.criteria)) or list(CHECKS)
    unknown = [name for name in selected if name not in CHECKS]
    if unknown:
        parser.error(f"unknown criteria: {', '.join(unknown)}")
    try:
        require_matching_criteria()
    except (CheckSetupError, OSError, ValueError, yaml.YAMLError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    if arguments.list:
        for name in selected:
            print(name)
            for check in CHECKS[name].checks:
                print(f"  {check.repository}: {' '.join(check.targets)}")
            print(f"  manual: {CHECKS[name].manual or 'none'}")
        return 0

    repositories: dict[Repository, Path | None] = {
        Repository.ENDOREG_DB: ROOT,
        Repository.LUXNIX: arguments.luxnix and arguments.luxnix.resolve(),
        Repository.LX_ANNOTATE: arguments.lx_annotate
        and arguments.lx_annotate.resolve(),
    }
    logs: Path = (
        arguments.logs or Path(tempfile.mkdtemp(prefix="lx-simplification-"))
    ).resolve()
    logs.mkdir(parents=True, exist_ok=True)
    if shutil.which(MEMORY_LIMITER) is None:
        print(f"note: {MEMORY_LIMITER} not found, running without a memory limit")

    def run_repository(repository: Repository) -> list[Result]:
        results: list[Result] = []
        for name in selected:
            for check in CHECKS[name].checks:
                if check.repository is repository:
                    result = run_check(
                        name, check, repositories[repository], logs, arguments.timeout
                    )
                    print(
                        f"{result.outcome:8} {name} [{repository}] "
                        f"{result.detail} ({result.seconds:.0f}s)",
                        flush=True,
                    )
                    results.append(result)
        return results

    with ThreadPoolExecutor(max_workers=arguments.jobs) as executor:
        results = [
            result
            for group in executor.map(run_repository, Repository)
            for result in group
        ]

    print("\nStill needs a person:")
    for name in selected:
        if CHECKS[name].manual:
            print(f"  {name}: {CHECKS[name].manual}")
    print(f"\nLogs: {logs}")
    return exit_code(results)


if __name__ == "__main__":
    raise SystemExit(main())
