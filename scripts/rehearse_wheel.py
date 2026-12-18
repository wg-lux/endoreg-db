"""Run only from release_wheel.sh, in a disposable directory and PostgreSQL cluster."""

import base64
import os
import secrets
import subprocess
import sys
from importlib.metadata import distributions
from io import StringIO
from pathlib import Path
from typing import Protocol, cast

import django


class _Page(Protocol):
    def insert_text(self, _point: tuple[int, int], text: str, /) -> int: ...


class _Document(Protocol):
    def new_page(self) -> _Page: ...
    def save(self, filename: Path, /) -> None: ...


def _write_report(document: _Document, pdf: Path) -> None:
    document.new_page().insert_text(
        (72, 72), "Koloskopie bis Zökum, Schleimhaut unauffällig, keine Polypen."
    )
    document.save(pdf)


def upgrade() -> None:
    from django.core.management import call_command
    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor

    target = ("endoreg_db", "0127_media_recovery")
    historical = MigrationExecutor(connection).migrate([target]).apps
    finding = historical.get_model("endoreg_db", "Finding").objects.create(
        name="synthetic"
    )
    payload = {
        "bindings": [{"model": "Finding", "name": finding.name, "row_id": finding.pk}],
        "snapshot": {
            "concepts": {"finding": [{"name": finding.name, "tags": ["review"]}]}
        },
    }
    receipt = historical.get_model(
        "endoreg_db", "ClinicalReferenceImport"
    ).objects.create(
        module="synthetic",
        version="1",
        snapshot_id="sha256:" + "0" * 64,
        payload=payload,
    )
    call_command("migrate", interactive=False, verbosity=0)
    from django.apps import apps

    assert (
        apps.get_model("endoreg_db", "ClinicalReferenceImport")
        .objects.get(pk=receipt.pk)
        .payload
        == payload
    )
    assignment = apps.get_model("endoreg_db", "FindingTagAssignment").objects.get(
        finding_id=finding.pk
    )
    assert (assignment.finding.name, assignment.tag.name, assignment.source) == (
        "synthetic",
        "review",
        "system",
    )


def exercise_imports() -> None:
    import pymupdf

    from endoreg_db.helpers.default_objects import (
        get_default_center,
        get_default_processor,
    )
    from endoreg_db.import_files.report_import_service import ReportImportService
    from endoreg_db.services.raw_pdf_files.integrity import (
        verify_processed_report_artifact,
    )
    from endoreg_db.services.video_files.direct_import import VideoImportService
    from endoreg_db.services.video_storage.probes import probe_video_artifact

    center = get_default_center()
    processor = get_default_processor()
    pdf = Path.cwd() / "synthetic.pdf"
    with pymupdf.open() as document:
        _write_report(document, pdf)
    report = ReportImportService().import_and_anonymize(pdf, center_name=center.name)
    report.refresh_from_db()
    assert report.state and report.state.anonymized
    verify_processed_report_artifact(report)
    print("Processed report retrieved", flush=True)

    source = Path.cwd() / "synthetic.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=c=maroon:size={processor.image_width}x{processor.image_height}:rate=25,"
            "drawbox=x=20:y=20:w=240:h=40:color=white:t=fill",
            "-t",
            "2",
            "-c:v",
            "libx264",
            "-threads",
            "2",
            str(source),
        ],
        check=True,
        timeout=60,
    )
    video = VideoImportService().import_and_anonymize(
        source, center.name, processor.name
    )
    video.refresh_from_db()
    assert video.state and video.state.anonymized
    with video.ensure_local_processed_file() as processed:
        probe_video_artifact(processed)
    print("Processed video retrieved")


def main(mode: str) -> None:
    root = Path.cwd()
    if not (root / ".s.PGSQL.5432").is_socket():
        raise RuntimeError("Private PostgreSQL socket missing")
    os.environ.update(
        DJANGO_SETTINGS_MODULE="endoreg_db.config.settings.test",
        LX_RUNTIME_ROOT=str(root / mode),
        LX_ANNOTATE_MASTER_KEY=base64.b64encode(secrets.token_bytes(32)).decode(),
        DJANGO_SALT=secrets.token_hex(32),
        LX_ANONYMIZER_RAPIDOCR_ACCELERATION="cpu",
        OMP_NUM_THREADS="2",
        OPENBLAS_NUM_THREADS="2",
    )
    from django.conf import settings

    settings.DATABASES["default"].update(
        NAME=mode, HOST=str(root), USER="rehearsal", PORT="5432"
    )
    django.setup()
    from django.core.management import call_command

    if mode == "upgrade":
        upgrade()
    else:
        call_command("migrate", interactive=False, verbosity=0)
        call_command("load_base_db_data", verbosity=0, stdout=StringIO())
    call_command("migrate", check=True, interactive=False, verbosity=0)
    call_command("check", databases=["default"])
    from celery import Celery

    from endoreg_db.celery import app as configured_app

    app = cast(Celery, configured_app)

    app.autodiscover_tasks(["endoreg_db"], force=True)
    recovery = app.tasks["endoreg_db.recover_stale_media_recovery"]
    assert recovery.apply(throw=True).result == 0
    if mode == "clinical":
        assert "onnxruntime-gpu" not in {d.name for d in distributions()}
        exercise_imports()
    else:
        assert not [
            d.name
            for d in distributions()
            if d.name.lower().startswith(("torch", "nvidia-", "onnxruntime-gpu"))
        ]
    print(f"Installed wheel {mode} passed")


if __name__ == "__main__":
    main(sys.argv[1])
