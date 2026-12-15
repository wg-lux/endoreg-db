from pathlib import Path

import pytest

from tests.plugins.run_log import RunLog

pytestmark = pytest.mark.no_db


def test_default_controller_logs_stay_separate_and_follow_latest(
    tmp_path: Path,
) -> None:
    latest = tmp_path / ".pytest_cache" / "last-run.log"
    first = RunLog.create_default(tmp_path)
    try:
        first.record("PASSED", "first-start", 0.1)
        assert latest.resolve() == first.path
        assert latest.read_text(encoding="utf-8") == "PASSED first-start (0.10s)\n"
        second = RunLog.create_default(tmp_path)
        try:
            second.record("ERROR", "second-result", 0.2, "traceback")
            first.record("PASSED", "first-finish", 0.3)
            assert latest.is_symlink()
            assert latest.resolve() == second.path
            assert latest.read_text(encoding="utf-8") == (
                "ERROR second-result (0.20s)\ntraceback\n"
            )
            assert first.path.read_text(encoding="utf-8") == (
                "PASSED first-start (0.10s)\nPASSED first-finish (0.30s)\n"
            )
            with pytest.raises(pytest.UsageError, match="Another pytest controller"):
                RunLog(latest)
        finally:
            second.close()
    finally:
        first.close()
    assert "2 PASSED" in first.path.read_text(encoding="utf-8")
    assert "1 ERROR" in second.path.read_text(encoding="utf-8")


def test_default_alias_preserves_a_legacy_controllers_open_log(tmp_path: Path) -> None:
    latest = tmp_path / ".pytest_cache" / "last-run.log"
    latest.parent.mkdir()
    with latest.open("w", encoding="utf-8", buffering=1) as legacy_log:
        legacy_log.write("legacy start\n")
        current = RunLog.create_default(tmp_path)
        try:
            current.record("PASSED", "current", 0.1)
            legacy_log.write("legacy finish\n")
            archived = current.path.with_suffix(".previous.log")
            assert archived.read_text(encoding="utf-8") == (
                "legacy start\nlegacy finish\n"
            )
            assert latest.read_text(encoding="utf-8") == "PASSED current (0.10s)\n"
        finally:
            current.close()


def test_explicit_log_path_is_reusable_after_its_owner_closes(tmp_path: Path) -> None:
    path = tmp_path / "explicit.log"
    first = RunLog(path)
    try:
        first.record("PASSED", "first", 0.1)
        with pytest.raises(pytest.UsageError, match="Another pytest controller"):
            RunLog(path)
        assert path.read_text(encoding="utf-8") == "PASSED first (0.10s)\n"
    finally:
        first.close()
    second = RunLog(path)
    try:
        second.record("PASSED", "second", 0.2)
        assert path.read_text(encoding="utf-8") == "PASSED second (0.20s)\n"
    finally:
        second.close()
