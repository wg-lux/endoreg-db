from __future__ import annotations

import json
from pathlib import Path
from typing import cast

from django.core.management.base import BaseCommand, CommandError, CommandParser
from pydantic import ValidationError

from endoreg_db.services.datasets.export_video_verification import (
    ExportVideoCheck,
    verify_export_videos,
)


def _candidate(value: str) -> tuple[int, Path]:
    video_id, separator, path = value.partition("=")
    if not separator or not video_id.isdigit() or not path:
        raise ValueError(f"Expected VIDEO_ID=PATH, got {value!r}")
    return int(video_id), Path(path)


def _as_json(check: ExportVideoCheck) -> dict[str, object]:
    comparison = check.comparison
    return {
        "video_id": check.video_id,
        "status": check.status,
        "detail": check.detail,
        "candidate": str(check.candidate) if check.candidate else None,
        "quarantined_to": str(check.quarantined_to) if check.quarantined_to else None,
        "in_export": check.in_export,
        "comparison": None
        if comparison is None
        else {
            "expected_frame_count": comparison.expected_frame_count,
            "candidate_frame_count": comparison.candidate_frame_count,
            "expected_time_base": str(comparison.expected_time_base),
            "candidate_time_base": str(comparison.candidate_time_base),
            "differing_frames": comparison.differing_frames,
            "max_abs_difference_seconds": comparison.max_abs_difference_seconds,
        },
    }


class Command(BaseCommand):
    help = (
        "Check that the videos paired with a pts_dataset_v1 export are the "
        "processed artifacts its manifest names. Mismatching files in videos/ "
        "are moved to videos/unverified/ and replaced by the verified master."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("manifest", type=Path, help="Path to export_manifest.json")
        parser.add_argument(
            "--candidate",
            action="append",
            default=[],
            metavar="VIDEO_ID=PATH",
            help=(
                "Check a video outside the export folder, such as a backup copy. "
                "It is never moved. May be repeated."
            ),
        )
        parser.add_argument(
            "--videos-dir",
            type=Path,
            default=None,
            help="Folder holding the exported videos (default: <manifest dir>/videos).",
        )
        parser.add_argument(
            "--check-only",
            action="store_true",
            help="Report without moving files, copying masters or rewriting the manifest.",
        )
        parser.add_argument("--json", action="store_true", help="Write JSON.")

    def handle(self, *args: object, **options: object) -> None:
        manifest = options["manifest"]
        assert isinstance(manifest, Path)
        raw_candidates = cast(list[str], options["candidate"])
        videos_dir = options["videos_dir"]
        assert videos_dir is None or isinstance(videos_dir, Path)
        try:
            candidates = dict(_candidate(value) for value in raw_candidates)
            checks = verify_export_videos(
                manifest,
                candidates=candidates,
                videos_dir=videos_dir,
                repair=not options["check_only"],
            )
        except (OSError, ValueError, ValidationError) as exc:
            raise CommandError(str(exc)) from exc

        if options["json"]:
            self.stdout.write(json.dumps([_as_json(c) for c in checks], indent=2))
        else:
            for check in checks:
                self.stdout.write(
                    f"video {check.video_id}: {check.status} - {check.detail}"
                )
                if check.quarantined_to is not None:
                    self.stdout.write(
                        f"  kept mismatching file at {check.quarantined_to}"
                    )
        unresolved = [check.video_id for check in checks if check.status == "mismatch"]
        if unresolved:
            raise CommandError(f"Unresolved video mismatches: {unresolved}")
