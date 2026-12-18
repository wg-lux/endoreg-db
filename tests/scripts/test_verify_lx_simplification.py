import sys
from pathlib import Path

import pytest

from scripts import verify_lx_simplification as verify
from scripts.verify_lx_simplification import Check, Outcome, Repository, Result

pytestmark = pytest.mark.no_db


def _checkout(root: Path, body: str) -> Path:
    python = root / verify.PYTHON
    python.parent.mkdir(parents=True)
    python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    python.chmod(0o755)
    (root / "test_sample.py").write_text(body, encoding="utf-8")
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    return root


def test_every_criterion_has_checks_and_feature_file_is_unchanged() -> None:
    before = verify.FEATURE_FILE.read_bytes()
    assert verify.main(["--list"]) == 0
    assert verify.FEATURE_FILE.read_bytes() == before


def test_renamed_criterion_is_reported(tmp_path: Path) -> None:
    feature = tmp_path / "feature.yml"
    feature.write_text("definition_of_done: [{id: renamed}]", encoding="utf-8")
    with pytest.raises(verify.CheckSetupError, match="renamed"):
        verify.require_matching_criteria(feature)


@pytest.mark.parametrize(
    ("body", "timeout", "outcome"),
    [
        ("def test_a(): pass", 60, Outcome.PASSED),
        ("def test_a(): assert False", 60, Outcome.FAILED),
        ("import pytest\ndef test_a(): pytest.skip()", 60, Outcome.NOT_RUN),
        ("", 60, Outcome.NOT_RUN),
        ("import time\ndef test_a(): time.sleep(60)", 1, Outcome.NOT_RUN),
    ],
    ids=["pass", "fail", "only-skips", "no-tests", "timeout"],
)
def test_only_executed_passing_tests_count(
    tmp_path: Path, body: str, timeout: int, outcome: Outcome
) -> None:
    checkout = _checkout(tmp_path / "checkout", body)
    check = Check(Repository.LUXNIX, ("test_sample.py",))
    result = verify.run_check("sample", check, checkout, tmp_path, timeout)
    assert result.outcome is outcome, result.detail


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("def test_other(): pass", Outcome.PASSED),
        ("import pytest\ndef test_other(): pytest.skip()", Outcome.NOT_RUN),
        ("", Outcome.NOT_RUN),
    ],
)
def test_each_file_must_contribute_a_pass(
    tmp_path: Path, body: str, expected: Outcome
) -> None:
    checkout = _checkout(tmp_path / "checkout", "def test_a(): pass")
    (checkout / "test_other.py").write_text(body, encoding="utf-8")
    check = Check(Repository.LUXNIX, ("test_sample.py::test_a", "test_other.py"))
    result = verify.run_check("sample", check, checkout, tmp_path, 60)
    assert result.outcome is expected, result.detail
    if expected is Outcome.NOT_RUN:
        assert "test_other.py" in result.detail


def test_missing_devenv_is_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout = _checkout(tmp_path / "checkout", "def test_a(): pass")
    monkeypatch.setenv("PATH", str(tmp_path))
    check = Check(Repository.ENDOREG_DB, ("test_sample.py",))
    result = verify.run_check("sample", check, checkout, tmp_path, 60)
    assert result.outcome is Outcome.NOT_RUN
    assert "devenv" in result.detail


def test_missing_checkout_or_test_is_not_a_pass(tmp_path: Path) -> None:
    check = Check(Repository.LUXNIX, ("test_absent.py",))
    absent = verify.run_check("sample", check, None, tmp_path, 1)
    assert (absent.outcome, absent.detail) == (
        Outcome.NOT_RUN,
        "pass --luxnix <checkout>",
    )
    checkout = _checkout(tmp_path / "checkout", "")
    missing = verify.run_check("sample", check, checkout, tmp_path, 1)
    assert "test_absent.py" in missing.detail


def test_missing_pytest_is_not_reported_as_a_test_failure(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path / "checkout", "def test_a(): pass")
    (checkout / verify.PYTHON).write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    check = Check(Repository.LUXNIX, ("test_sample.py",))
    result = verify.run_check("sample", check, checkout, tmp_path, 60)
    assert result.outcome is Outcome.NOT_RUN


def test_exit_code_never_hides_failed_or_unrun_checks() -> None:
    check = Check(Repository.LUXNIX, ())
    passed, failed, unrun = (
        Result("sample", check, outcome, "")
        for outcome in (Outcome.PASSED, Outcome.FAILED, Outcome.NOT_RUN)
    )
    assert verify.exit_code([passed]) == 0
    assert verify.exit_code([passed, unrun]) == 2
    assert verify.exit_code([unrun, failed]) == 1
    assert verify.exit_code([]) == 2
