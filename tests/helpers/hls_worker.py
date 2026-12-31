"""Private prefork worker for the HLS crash and Redis redelivery test."""

from __future__ import annotations

import os
import signal
import sys
from pathlib import Path


def main() -> None:
    import django
    from django.conf import settings

    socket, database, user, port, target = sys.argv[1:]
    if (
        os.environ["DJANGO_SETTINGS_MODULE"] != "endoreg_db.config.settings.test"
        or not database.startswith("test_")
        or not Path(socket).is_socket()
        or os.environ["CELERY_BROKER_URL"] != f"redis+socket://{socket}"
    ):
        raise RuntimeError("HLS worker requires the private pytest runtime")
    settings.DATABASES["default"].update(NAME=database, USER=user, PORT=port)
    settings.CELERY_BROKER_URL = os.environ["CELERY_BROKER_URL"]
    settings.CELERY_TASK_ALWAYS_EAGER = False
    django.setup()

    from celery import current_app, current_task
    from django.db import transaction
    from django.db.models.signals import post_save
    from django.dispatch import receiver

    from endoreg_db.models.media.video.hls_artifact import VideoHlsArtifact
    from endoreg_db.services.streaming.hls_media import hls_materialization_stale_before

    parent = os.getpid()

    @receiver(post_save, sender=VideoHlsArtifact, weak=False)
    def after_claim(*, instance: VideoHlsArtifact, **kwargs: object) -> None:
        if (
            os.getpid() == parent
            or str(instance.key_id) != target
            or instance.status != VideoHlsArtifact.Status.MATERIALIZING
        ):
            return
        if (current_task.request.delivery_info or {}).get("redelivered"):
            Path(socket + ".redelivered").touch()
            return

        def crash_once() -> None:
            marker = Path(socket + ".claimed")
            if marker.exists():
                return
            marker.touch(exist_ok=False)
            # Advance only this test lease, leaving the worker timeout policy intact.
            VideoHlsArtifact.objects.filter(pk=instance.pk, key_id=target).update(
                updated_at=hls_materialization_stale_before()
            )
            os.kill(os.getpid(), signal.SIGKILL)

        transaction.on_commit(crash_once)

    current_app.worker_main(
        [
            "worker",
            "--pool=prefork",
            "--concurrency=1",
            "--max-tasks-per-child=1",
            "--without-gossip",
            "--without-mingle",
            "--without-heartbeat",
            "--queues",
            settings.CELERY_FFMPEG_MEDIA_QUEUE,
        ]
    )


if __name__ == "__main__":
    main()
