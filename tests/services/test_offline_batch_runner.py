from __future__ import annotations

# pyright: reportPrivateUsage=false

import json
import os
import signal
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml

from endoreg_db.services.runtime import offline_batch_runner as runner
from endoreg_db.utils import rust_backend
from endoreg_db.utils.file_operations import advisory_file_lock


pytestmark = pytest.mark.no_db


@pytest.fixture(autouse=True)
def stub_runtime_readiness(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[runner.OfflineBatchRunnerConfig], None]:
    original = runner._assert_runtime_readiness

    def accept(_config: runner.OfflineBatchRunnerConfig) -> None:
        return None

    monkeypatch.setattr(runner, "_assert_runtime_readiness", accept)
    return original


class _FakeProcess:
    def __init__(self, wait_result: int | None = 0) -> None:
        self.pid = 4242
        self.returncode: int | None = None
        self.wait_result = wait_result
        self.wait_calls = 0
        self.stop_signal: int | None = None
        self.on_first_wait: Callable[[], None] | None = None

    def wait(self, timeout: float | None = None) -> int:
        self.wait_calls += 1
        if self.wait_calls == 1 and self.on_first_wait is not None:
            self.on_first_wait()
        if self.stop_signal is not None:
            self.returncode = -self.stop_signal
            return self.returncode
        if self.wait_result is None:
            raise subprocess.TimeoutExpired("snakemake", timeout or 0.0)
        self.returncode = self.wait_result
        return self.wait_result

    def terminate(self) -> None:
        self.stop_signal = signal.SIGTERM

    def kill(self) -> None:
        self.stop_signal = signal.SIGKILL


def _write_config(
    tmp_path: Path,
    *,
    resources: dict[str, int] | None = None,
    lock_path: str = "state/runner.lock",
    max_runtime_seconds: float = 10,
    file_identity_version: str = "batch_file_identity_v1",
    include_video_jobs: bool = True,
) -> Path:
    workflow_root = tmp_path / "workflow-root"
    workflow_root.mkdir()
    snakefile = workflow_root / "Snakefile"
    snakefile.write_text("rule all:\n    input: []\n", encoding="utf-8")
    workflow_config = workflow_root / "imports.yaml"
    workflow_config.write_text(
        yaml.safe_dump(
            {
                "django_settings_module": None,
                "receipt_directory": "receipts",
                "resources": {
                    "video": {
                        "threads": 4,
                        "mem_mb": 16000,
                        "rust_workers": 4,
                        "ffmpeg_threads": 4,
                        "gpu": 1,
                    },
                    "report": {
                        "threads": 1,
                        "mem_mb": 2048,
                        "rust_workers": 1,
                        "ffmpeg_threads": 1,
                        "gpu": 0,
                    },
                    "video_transcode": {
                        "threads": 4,
                        "mem_mb": 16000,
                        "rust_workers": 4,
                        "ffmpeg_threads": 4,
                        "gpu": 1,
                    },
                    "video_hls": {
                        "threads": 4,
                        "mem_mb": 16000,
                        "rust_workers": 4,
                        "ffmpeg_threads": 4,
                        "gpu": 1,
                    },
                },
                "video_imports": {
                    "video-job": {
                        "source": "source.mp4",
                        "center_name": "center",
                        "processor_name": "processor",
                    }
                }
                if include_video_jobs
                else {},
                "report_imports": {
                    "report-job": {
                        "source": "report.pdf",
                        "center_name": "center",
                    }
                },
                "video_transcodes": {
                    "transcode-job": {
                        "video_id": 1,
                        "apply": True,
                    }
                }
                if include_video_jobs
                else {},
                "video_hls_materializations": {
                    "hls-job": {
                        "video_id": 1,
                    }
                }
                if include_video_jobs
                else {},
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    profile = workflow_root / "profile"
    profile.mkdir()
    (profile / "config.yaml").write_text("printshellcmds: true\n", encoding="utf-8")
    config_path = tmp_path / "runner.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "schema_version": "1.0",
                "workflow_root": "workflow-root",
                "snakefile": "workflow-root/Snakefile",
                "workflow_config": "workflow-root/imports.yaml",
                "profile": "workflow-root/profile",
                "lock_path": f"workflow-root/{lock_path}",
                "summary_directory": "workflow-root/state/summaries",
                "assert_environment_readiness": False,
                "required_native_capabilities": [
                    {
                        "name": "batch_file_identity",
                        "contract_version": file_identity_version,
                    }
                ],
                "resources": resources
                or {
                    "cores": 4,
                    "mem_mb": 16000,
                    "gpu": 1,
                    "rust_workers": 4,
                },
                "lock_timeout_seconds": 0,
                "shutdown_grace_seconds": 0.01,
                "max_runtime_seconds": max_runtime_seconds,
                "heartbeat_seconds": 0.01,
                "poll_interval_seconds": 0.005,
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    return config_path


def _event_payloads(caplog: pytest.LogCaptureFixture) -> list[dict[str, object]]:
    return [
        json.loads(record.getMessage())
        for record in caplog.records
        if record.name == runner.__name__ and record.getMessage().startswith("{")
    ]


def test_load_config_resolves_reviewed_paths_and_builds_bounded_command(
    tmp_path: Path,
) -> None:
    config = runner.load_offline_batch_runner_config(_write_config(tmp_path))

    command = config.command(batch_id="test-batch")

    assert config.workflow_root == tmp_path / "workflow-root"
    assert config.lock_path == tmp_path / "workflow-root/state/runner.lock"
    assert command[1:3] == ("-m", "snakemake")
    assert command[-5:] == (
        "mem_mb=16000",
        "gpu=1",
        "rust_workers=4",
        "--config",
        "batch_id=test-batch",
    )


def test_command_preserves_filesystem_encoding_and_large_resource_values(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    large_value = 10**80
    config = runner.load_offline_batch_runner_config(
        _write_config(
            tmp_path,
            resources={
                "cores": large_value,
                "mem_mb": large_value + 1,
                "gpu": 1,
                "rust_workers": large_value,
            },
        )
    )
    snakefile = config.snakefile.with_name(os.fsdecode(b"Snakefile\xff"))
    config = config.model_copy(update={"snakefile": snakefile})

    assert config.command(batch_id="test-batch") == (
        sys.executable,
        "-m",
        "snakemake",
        "--snakefile",
        str(snakefile),
        "--profile",
        str(config.profile),
        "--configfile",
        str(config.workflow_config),
        "--cores",
        str(large_value),
        "--resources",
        f"mem_mb={large_value + 1}",
        "gpu=1",
        f"rust_workers={large_value}",
        "--config",
        "batch_id=test-batch",
    )

    def extra_resources(_budget: runner.OfflineBatchResourceBudget) -> tuple[str, ...]:
        return ("extra=1",)

    monkeypatch.setattr(
        runner.OfflineBatchResourceBudget,
        "resource_arguments",
        extra_resources,
    )
    assert config.command(batch_id="test-batch")[11:] == (
        "--resources",
        "extra=1",
        "--config",
        "batch_id=test-batch",
    )


@pytest.mark.parametrize(
    ("resources", "message"),
    [
        (
            {"cores": 2, "mem_mb": 16000, "gpu": 1, "rust_workers": 3},
            "rust_workers cannot exceed",
        ),
        (
            {"cores": 0, "mem_mb": 16000, "gpu": 1, "rust_workers": 1},
            "Invalid offline batch runner configuration",
        ),
        (
            {"cores": 4, "mem_mb": 100, "gpu": 1, "rust_workers": 4},
            "cannot schedule configured video_import jobs",
        ),
        (
            {"cores": 4, "mem_mb": 16000, "gpu": 0, "rust_workers": 4},
            "cannot schedule configured video_import jobs",
        ),
    ],
)
def test_load_config_rejects_invalid_resource_budgets(
    tmp_path: Path,
    resources: dict[str, int],
    message: str,
) -> None:
    config_path = _write_config(tmp_path, resources=resources)

    with pytest.raises(runner.OfflineBatchConfigurationError, match=message):
        runner.load_offline_batch_runner_config(config_path)


def test_load_config_preserves_stage_and_resource_failure_order(tmp_path: Path) -> None:
    config_path = _write_config(
        tmp_path,
        resources={"cores": 2, "mem_mb": 100, "gpu": 0, "rust_workers": 2},
        file_identity_version="batch_file_identity_v0",
    )

    with pytest.raises(runner.OfflineBatchConfigurationError) as error:
        runner.load_offline_batch_runner_config(config_path)

    assert str(error.value) == (
        "Runner resource budget cannot schedule configured video_import jobs: "
        "threads=4 > cores=2, mem_mb=16000 > mem_mb=100, gpu=1 > gpu=0, "
        "rust_workers=4 > rust_workers=2."
    )


def test_load_config_requires_exact_file_identity_capability(tmp_path: Path) -> None:
    config_path = _write_config(
        tmp_path, file_identity_version="batch_file_identity_v0"
    )

    with pytest.raises(runner.OfflineBatchConfigurationError) as error:
        runner.load_offline_batch_runner_config(config_path)

    assert str(error.value) == (
        "Configured video imports require native capability "
        "batch_file_identity/batch_file_identity_v1."
    )


def test_load_config_validates_only_enabled_stages_with_python_int_precision(
    tmp_path: Path,
) -> None:
    memory_budget = 1 << 100
    config_path = _write_config(
        tmp_path,
        resources={"cores": 1, "mem_mb": memory_budget, "gpu": 0, "rust_workers": 1},
        file_identity_version="batch_file_identity_v0",
        include_video_jobs=False,
    )

    config = runner.load_offline_batch_runner_config(config_path)

    assert config.resources.mem_mb == memory_budget


def test_load_config_rejects_lock_outside_approved_workflow_root(
    tmp_path: Path,
) -> None:
    config_path = _write_config(tmp_path, lock_path="../../runner.lock")

    with pytest.raises(
        runner.OfflineBatchConfigurationError,
        match="lock_path must stay inside workflow_root",
    ):
        runner.load_offline_batch_runner_config(config_path)


def test_runner_emits_machine_readable_success_metrics(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = runner.load_offline_batch_runner_config(_write_config(tmp_path))
    process = _FakeProcess(wait_result=0)
    observed: list[tuple[tuple[str, ...], Path]] = []

    def start(command: tuple[str, ...], cwd: Path) -> _FakeProcess:
        observed.append((command, cwd))
        return process

    with caplog.at_level("INFO", logger=runner.__name__):
        result = runner.run_offline_batch(config, process_factory=start)

    assert result.exit_code == 0
    assert observed == [
        (config.command(batch_id=result.batch_id), config.workflow_root)
    ]
    summary_path = config.summary_directory / f"{result.batch_id}.json"
    persisted = runner.OfflineBatchRunSummary.model_validate_json(
        summary_path.read_text(encoding="utf-8")
    )
    assert persisted == result
    assert summary_path.stat().st_mode & 0o777 == 0o600
    assert config.summary_directory.stat().st_mode & 0o777 == 0o700
    payloads = _event_payloads(caplog)
    assert [payload["event"] for payload in payloads] == [
        "offline_batch.runner.lock_acquired",
        "offline_batch.runner.started",
        "offline_batch.runner.completed",
    ]
    assert payloads[-1]["metric_name"] == "offline_batch_completed_total"
    assert payloads[-1]["metric_value"] == 1
    assert "snakefile" not in json.dumps(payloads)


def test_runtime_readiness_rejection_prevents_process_start_and_persists_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = runner.load_offline_batch_runner_config(_write_config(tmp_path))
    started = False

    def reject(_config: runner.OfflineBatchRunnerConfig) -> None:
        raise runner.OfflineBatchConfigurationError("readiness rejected")

    def forbidden_start(
        _command: tuple[str, ...],
        _cwd: Path,
    ) -> _FakeProcess:
        nonlocal started
        started = True
        return _FakeProcess()

    monkeypatch.setattr(runner, "_assert_runtime_readiness", reject)

    with pytest.raises(runner.OfflineBatchConfigurationError):
        runner.run_offline_batch(config, process_factory=forbidden_start)

    assert started is False
    summaries = list(config.summary_directory.glob("*.json"))
    assert len(summaries) == 1
    persisted = runner.OfflineBatchRunSummary.model_validate_json(
        summaries[0].read_text(encoding="utf-8")
    )
    assert persisted.status == "failed"
    assert persisted.exit_code == 78


def test_missing_required_native_capability_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stub_runtime_readiness: Callable[[runner.OfflineBatchRunnerConfig], None],
) -> None:
    config = runner.load_offline_batch_runner_config(_write_config(tmp_path))

    def capability_missing(_name: str, _version: str) -> bool:
        return False

    monkeypatch.setattr(rust_backend, "has_native_capability", capability_missing)

    with pytest.raises(
        runner.OfflineBatchConfigurationError,
        match="Required native capabilities are unavailable",
    ):
        stub_runtime_readiness(config)


def test_runner_rejects_second_local_instance_without_starting_process(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = runner.load_offline_batch_runner_config(_write_config(tmp_path))
    started = False

    def forbidden_start(
        _command: tuple[str, ...],
        _cwd: Path,
    ) -> _FakeProcess:
        nonlocal started
        started = True
        return _FakeProcess()

    with advisory_file_lock(lock_path=config.lock_path):
        with caplog.at_level("ERROR", logger=runner.__name__):
            with pytest.raises(runner.OfflineBatchAlreadyRunning):
                runner.run_offline_batch(config, process_factory=forbidden_start)

    assert started is False
    payloads = _event_payloads(caplog)
    assert payloads[-1]["event"] == "offline_batch.runner.lock_rejected"
    assert payloads[-1]["metric_name"] == "offline_batch_lock_contention_total"
    summaries = list(config.summary_directory.glob("*.json"))
    assert len(summaries) == 1
    persisted = runner.OfflineBatchRunSummary.model_validate_json(
        summaries[0].read_text(encoding="utf-8")
    )
    assert persisted.status == "lock_rejected"
    assert persisted.exit_code == 75


def test_runner_runtime_limit_terminates_and_reaps_process_group(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = runner.load_offline_batch_runner_config(
        _write_config(tmp_path, max_runtime_seconds=0.01)
    )
    process = _FakeProcess(wait_result=None)
    signals: list[int] = []

    def record_signal(target: _FakeProcess, signal_number: int) -> None:
        assert target is process
        signals.append(signal_number)
        target.stop_signal = signal_number

    monkeypatch.setattr(runner, "_signal_process_group", record_signal)

    with pytest.raises(runner.OfflineBatchRuntimeExceeded):
        runner.run_offline_batch(
            config,
            process_factory=lambda _command, _cwd: process,
        )

    assert signals == [signal.SIGTERM]
    assert process.returncode == -signal.SIGTERM


def test_runner_rebases_late_heartbeat_and_bounds_wait_at_deadline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = runner.load_offline_batch_runner_config(_write_config(tmp_path))
    config = config.model_copy(
        update={
            "heartbeat_seconds": 2.0,
            "max_runtime_seconds": 6.0,
            "poll_interval_seconds": 2.0,
        }
    )
    clocks = iter((10.0, 13.0, 13.0, 14.999, 15.99975))
    waits: list[float | None] = []

    class ScriptedClock:
        @staticmethod
        def monotonic() -> float:
            return next(clocks)

    class PollingProcess(_FakeProcess):
        def wait(self, timeout: float | None = None) -> int:
            waits.append(timeout)
            if len(waits) == 3:
                self.wait_result = 0
            return super().wait(timeout)

    process = PollingProcess(wait_result=None)
    monkeypatch.setattr(runner, "time", ScriptedClock)
    with caplog.at_level("INFO", logger=runner.__name__):
        result = runner._wait_for_process(
            process,
            config=config,
            batch_id="test-batch",
            shutdown_state=runner._ShutdownState(),
            started_at=10.0,
        )

    assert result == 0
    assert waits == [2.0, 2.0, 0.001]
    heartbeats = _event_payloads(caplog)
    assert [payload["event"] for payload in heartbeats] == [
        "offline_batch.runner.heartbeat",
    ]
    assert heartbeats[0]["elapsed_seconds"] == 3.0
    assert heartbeats[0]["metric_name"] == "offline_batch_active"


@pytest.mark.skipif(
    not hasattr(signal, "raise_signal"),
    reason="signal.raise_signal is unavailable",
)
def test_runner_operator_signal_terminates_and_reaps_process_group(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = runner.load_offline_batch_runner_config(_write_config(tmp_path))
    process = _FakeProcess(wait_result=None)
    process.on_first_wait = lambda: signal.raise_signal(signal.SIGTERM)
    signals: list[int] = []

    def record_signal(target: _FakeProcess, signal_number: int) -> None:
        signals.append(signal_number)
        target.stop_signal = signal_number

    monkeypatch.setattr(runner, "_signal_process_group", record_signal)

    with pytest.raises(runner.OfflineBatchInterrupted) as exc_info:
        runner.run_offline_batch(
            config,
            process_factory=lambda _command, _cwd: process,
        )

    assert exc_info.value.signal_number == signal.SIGTERM
    assert signals == [signal.SIGTERM]
    assert process.returncode == -signal.SIGTERM


def test_runner_nonzero_exit_is_loud_and_observable(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = runner.load_offline_batch_runner_config(_write_config(tmp_path))

    with caplog.at_level("ERROR", logger=runner.__name__):
        with pytest.raises(runner.OfflineBatchExecutionError) as exc_info:
            runner.run_offline_batch(
                config,
                process_factory=lambda _command, _cwd: _FakeProcess(wait_result=7),
            )

    assert exc_info.value.return_code == 7
    payloads = _event_payloads(caplog)
    assert payloads[-1]["event"] == "offline_batch.runner.failed"
    assert payloads[-1]["exit_code"] == 7
