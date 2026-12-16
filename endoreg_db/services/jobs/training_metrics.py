"""Aggregate training events across Celery children sharing one runtime root."""

import logging
from pathlib import Path
from typing import Literal

from django.db.models import Count, Q
from pydantic import BaseModel, ConfigDict, NonNegativeFloat, NonNegativeInt

from endoreg_db.config.env import env_bool
from endoreg_db.models.aidataset.aidataset import AIModelTrainingRun as Run
from endoreg_db.utils.file_operations import advisory_file_lock, atomic_write_file
from endoreg_db.utils.paths import get_runtime_paths

logger = logging.getLogger(__name__)


class _Events(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    retries: NonNegativeInt
    stale: NonNegativeInt
    failures: NonNegativeInt
    recovery: NonNegativeFloat | None


def _path() -> Path:
    return get_runtime_paths().locks / "training-metrics.json"


def _read(path: Path) -> _Events:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return _Events(retries=0, stale=0, failures=0, recovery=None)
    return _Events.model_validate_json(raw)


def record(event: Literal["retry", "stale", "failure"] | float) -> None:
    """Best effort. Telemetry failure must never change a job outcome."""
    try:
        if not env_bool("ENDOREG_TRAINING_METRICS"):
            return
        path = _path()
        with advisory_file_lock(
            lock_path=path.with_suffix(".lock"),
            # Allow a burst of workers to finish their durable writes under load.
            timeout_seconds=2.0,
            poll_interval_seconds=0.005,
        ):
            events = _read(path)
            if event == "retry":
                events.retries += 1
            elif event == "stale":
                events.stale += 1
            elif event == "failure":
                events.failures += 1
            else:
                events.recovery = event
            atomic_write_file(
                destination=path,
                content=[events.model_dump_json().encode()],
                file_mode=0o600,
            )
    except TimeoutError:
        logger.warning("Training telemetry update timed out")
    except (OSError, ValueError, RuntimeError):
        logger.warning("Training telemetry update failed")


def export(destination: Path) -> None:
    """Publish a complete node_exporter snapshot or leave the previous file intact."""
    if not env_bool("ENDOREG_TRAINING_METRICS"):
        raise ValueError("Training metrics are disabled")
    events = _read(_path())
    counts = Run.objects.aggregate(
        pending=Count(
            "pk", filter=Q(status__in=[Run.STATUS_QUEUED, Run.STATUS_RETRY_WAIT])
        ),
        running=Count("pk", filter=Q(status=Run.STATUS_RUNNING)),
    )
    samples = {
        "jobs_pending": counts["pending"],
        "jobs_running": counts["running"],
        "job_retries_total": events.retries,
        "stale_publications_rejected_total": events.stale,
        "artifact_verification_failures_total": events.failures,
        "recovery_duration_seconds": events.recovery,
    }
    lines: list[str] = []
    for suffix, value in samples.items():
        if value is not None:
            name = f"endoreg_training_{suffix}"
            kind = "counter" if suffix.endswith("_total") else "gauge"
            lines.extend([f"# TYPE {name} {kind}\n", f"{name} {value}\n"])
    atomic_write_file(
        destination=destination, content=["".join(lines).encode()], file_mode=0o644
    )
