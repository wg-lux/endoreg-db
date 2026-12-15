"""Transactional training acceptance. Each contender owns a PostgreSQL session."""

# pyright: reportPrivateUsage=false
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import OperationalError, connection, connections, transaction
from django.test import override_settings
from django.db.models.functions import Now

from endoreg_db.models import AIModelTrainingRun as Run
from endoreg_db.services.jobs import model_training_jobs as jobs
from endoreg_db.services.jobs.model_training_jobs import ModelTrainingFence
from tests.services.test_model_training_jobs import (
    _phi_training_run,
    _phi_training_command_kwargs,
)

pytestmark = pytest.mark.django_db(transaction=True)


def race[T](*actions: Callable[[], T]) -> list[T]:
    assert connection.vendor == "postgresql"
    gate = Barrier(len(actions), timeout=30)

    def contender(action: Callable[[], T]) -> tuple[int, T]:
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET statement_timeout = '30s'")
                cursor.execute("SELECT pg_backend_pid()")
                pid = int(cursor.fetchone()[0])
            gate.wait()
            return pid, action()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=len(actions)) as workers:
        outcomes = list(workers.map(contender, actions))
    assert len({pid for pid, _ in outcomes}) == len(actions)
    return [result for _, result in outcomes]


def test_simultaneous_training_deliveries_and_rollback() -> None:
    run = _phi_training_run({"_command_name": "train_phi_region_detector"})
    with transaction.atomic():
        assert jobs._claim_model_training_run(run.run_id)
        transaction.set_rollback(True)
    claims = race(*([lambda: jobs._claim_model_training_run(run.run_id)] * 32))
    (winner,) = [f for f in claims if f is not None]
    run.refresh_from_db()
    assert run.owner_id == winner.owner_id
    assert run.attempt_id == winner.attempt_id
    assert run.fencing_token == winner.fencing_token == 1

    def renew(fence: ModelTrainingFence) -> bool:
        try:
            jobs._renew_model_training_fence(fence)
        except RuntimeError as error:
            assert "ownership fence" in str(error)
            return False
        return True

    assert race(
        lambda: renew(winner),
        lambda: renew(replace(winner, attempt_id=uuid4())),
        lambda: renew(replace(winner, owner_id="foreign")),
    ) == [True, False, False]

    def publish() -> bool:
        try:
            jobs._finish_model_training_run(winner, status=Run.STATUS_COMPLETED)
        except RuntimeError as error:
            assert "ownership fence" in str(error)
            return False
        return True

    assert (
        race(
            publish,
            publish,
            lambda: jobs._claim_model_training_run(run.run_id) is not None,
        ).count(True)
        == 1
    )
    run.refresh_from_db()
    assert run.status == Run.STATUS_COMPLETED and run.fencing_token == 1


def test_expired_attempt_cannot_replace_successor(tmp_path: Path) -> None:
    run = _phi_training_run({"_command_name": "train_phi_region_detector"})
    old = jobs._claim_model_training_run(run.run_id)
    assert old is not None
    Run.objects.filter(pk=run.pk).update(lease_expires_at=Now())

    def late_renewal() -> None:
        with pytest.raises(RuntimeError, match="ownership fence"):
            jobs._renew_model_training_fence(old)

    race(late_renewal, jobs._mark_lost_model_training_runs)
    run.refresh_from_db()
    assert run.status == Run.STATUS_LOST
    _redispatch_lost(run)
    new = jobs._claim_model_training_run(run.run_id)
    assert new is not None and new.fencing_token > old.fencing_token
    late_renewal()

    def publish(fence: ModelTrainingFence) -> None:
        output = tmp_path / fence.attempt_id.hex
        output.mkdir(exist_ok=True)
        model = output / "model.onnx"
        model.write_bytes(fence.attempt_id.bytes)
        paths = {"model_path": str(model)}
        jobs._require_model_training_artifacts(paths, paths)
        jobs._finish_model_training_run(
            fence, status=Run.STATUS_COMPLETED, result=paths, artifact_paths=paths
        )

    def stale() -> None:
        with pytest.raises(RuntimeError, match="ownership fence"):
            publish(old)

    race(stale, lambda: publish(new))
    stale()
    run.refresh_from_db()
    model = tmp_path / new.attempt_id.hex / "model.onnx"
    assert run.status == Run.STATUS_COMPLETED
    assert run.fencing_token == new.fencing_token
    assert run.result == run.artifact_paths == {"model_path": str(model)}
    assert model.read_bytes() == new.attempt_id.bytes


def _redispatch_lost(run: Run) -> None:
    jobs._mark_lost_model_training_runs()
    with patch.object(jobs, "_dispatch_model_training_run") as dispatch:
        assert jobs.dispatch_due_model_training_retries() == 1
        dispatch.assert_called_once_with(run.run_key)


def test_disconnect_rolls_back_uncommitted_renewal() -> None:
    assert connection.vendor == "postgresql"
    run = _phi_training_run({"_command_name": "train_phi_region_detector"})
    owner = jobs._claim_model_training_run(run.run_id)
    assert owner
    run.refresh_from_db()
    before = run.lease_expires_at
    try:
        with pytest.raises(OperationalError), transaction.atomic():
            jobs._renew_model_training_fence(owner, lease_seconds=3600)
            # Terminate only this test's own backend, never a peer or a server.
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_terminate_backend(pg_backend_pid())")
    finally:
        connection.close()
    run.refresh_from_db()
    assert run.lease_expires_at == before
    assert run.owner_id == owner.owner_id


def test_late_trainer_cannot_clobber_published_files(tmp_path: Path) -> None:
    from lx_anonymizer.text_detection import phi_region_detector_training as phi

    data = tmp_path / "dataset.yml"
    data.write_text("path: .\ntrain: train\nval: val\n")
    root = tmp_path / "outputs"
    run = _phi_training_run(_phi_training_command_kwargs(data, root))
    started, resume = Event(), Event()

    def train(config: phi.PhiRegionDetectorTrainingConfig) -> dict[str, object]:
        directory = config.output_dir
        assert directory.parent == root
        old = not started.is_set()
        if old:
            started.set()
            assert resume.wait(30)
        directory.mkdir(parents=True, exist_ok=True)
        model = directory / "model.onnx"
        model.write_bytes(b"old" if old else b"winner")
        return {"model_path": str(model), "onnx_path": str(model)}

    def deliver() -> None:
        try:
            jobs._execute_model_training_run(run.run_key, raise_on_error=True)
        finally:
            connections.close_all()

    with (
        override_settings(MODEL_TRAINING_STAGING_ROOT=tmp_path / "staging"),
        patch.object(phi, "train_phi_region_detector", train),
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        late = pool.submit(deliver)
        try:
            assert started.wait(30)
            Run.objects.filter(pk=run.pk).update(lease_expires_at=Now())
            jobs._mark_lost_model_training_runs()
            _redispatch_lost(run)
            jobs._execute_model_training_run(run.run_key, raise_on_error=True)
            run.refresh_from_db()
            assert run.status == Run.STATUS_COMPLETED
            winner = run.artifact_paths
            assert winner is not None
            model = Path(winner["model_path"])
            assert model.read_bytes() == b"winner"
        finally:
            resume.set()
        with pytest.raises(RuntimeError, match="ownership fence"):
            late.result(timeout=30)
    run.refresh_from_db()
    assert run.status == Run.STATUS_COMPLETED and run.artifact_paths == winner
    assert model.read_bytes() == b"winner"
    assert len(list(root.glob("*/model.onnx"))) == 2
