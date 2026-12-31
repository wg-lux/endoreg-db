from decimal import Decimal
from pathlib import Path

import pytest
from lx_dtypes.models.contracts.electrosurgical_activations import (
    parse_electrosurgical_activation_csv,
)

from endoreg_db.services.electrical.activation_science import analyze_activations
from endoreg_db.utils.file_operations import atomic_create_file, staged_output_directory

pytestmark = pytest.mark.no_db
SOURCE = b""",t,hfmode,hfmode_options,effect,duration_s,P_avg_W,E_tot_J,slot_number,instrument
0,2026-01-01 23:59:58.000000,A,,1,0,20,2,1,unit
1,2026-01-01 23:59:59.000000,A,,1,0.2,30,6,1,unit
2,2026-01-02 00:01:00.000000,B,,1,0.1,20,2,1,unit
3,2026-01-02 00:02:00.000000,B,,1,0,0,0,1,unit
"""


def test_figure_write_failure_removes_partial_output_and_allows_retry(
    tmp_path: Path,
) -> None:
    output = tmp_path / "figure"
    with pytest.raises(FileExistsError), staged_output_directory(output) as staging:
        first = staging / "analysis.json"
        atomic_create_file(destination=first, content=[b"{}"], file_mode=0o600)
        assert not output.exists()
        atomic_create_file(destination=first, content=[b"duplicate"])
    assert not list(tmp_path.iterdir())
    with staged_output_directory(output) as staging:
        atomic_create_file(
            destination=staging / "analysis.json", content=[b"{}"], file_mode=0o600
        )
    assert (output / "analysis.json").read_bytes() == b"{}"
    assert output.stat().st_mode & 0o777 == 0o700
    assert (output / "analysis.json").stat().st_mode & 0o777 == 0o600


def test_figure_never_replaces_existing_empty_directory(tmp_path: Path) -> None:
    with pytest.raises(FileExistsError), staged_output_directory(tmp_path) as staging:
        atomic_create_file(destination=staging / "analysis.json", content=[b"{}"])
    assert not list(tmp_path.iterdir())


def test_unequal_date_totals_and_display_intervals() -> None:
    log = parse_electrosurgical_activation_csv(SOURCE, source_timezone="Etc/GMT-1")
    study = analyze_activations(log)
    assert (study.events, study.dates, study.energy_j, study.reconstructed_j) == (
        4,
        2,
        10,
        8,
    )
    assert (
        study.zero_duration,
        study.zero_duration_positive_energy,
        study.zero_energy,
    ) == (2, 1, 1)
    assert study.incompatible_by_shift_ms[0] == 1
    assert study.incompatible_by_shift_ms[50] == 0
    assert study.cumulative_energy_pct == (60, 80, 100, 100)
    first, second = study.modes
    assert (first.q1_j, first.median_j, first.q3_j) == (3, 4, 5)
    assert (first.energy_pct, first.equal_date_pct, second.equal_date_pct) == (
        80,
        50,
        50,
    )
    assert (first.omit_date_min_pct, first.omit_date_max_pct) == (0, 100)


def test_one_date_does_not_create_spurious_uncertainty() -> None:
    log = parse_electrosurgical_activation_csv(
        SOURCE.splitlines(keepends=True)[0] + SOURCE.splitlines(keepends=True)[1],
        source_timezone="UTC",
    )
    (only,) = analyze_activations(log).modes
    assert only.omit_date_min_pct is only.omit_date_max_pct is None
    assert only.median_j == Decimal(2)


@pytest.mark.parametrize("energy", [b"0", b"0.25"])
def test_undefined_shares_and_unsupported_precision_fail(energy: bytes) -> None:
    source = b"\n".join(SOURCE.splitlines()[:2]).replace(
        b",20,2,", b",20," + energy + b","
    )
    log = parse_electrosurgical_activation_csv(source, source_timezone="UTC")
    with pytest.raises(ValueError, match="Energy shares|Display model"):
        analyze_activations(log)


@pytest.mark.parametrize(
    ("name", "day", "expected"),
    [
        ("20260101_235900.mp4", 2, "confirmed"),
        ("20260101_235900.mp4", 3, "no_overlap"),
        ("2026-01-02.mp4", 1, "conflict"),
        ("20260230.mp4", 1, "conflict"),
        ("20260101_20260102.mp4", 1, "conflict"),
        ("/20260103/video.mp4", 1, "metadata_only"),
    ],
)
def test_recording_date_boundaries(name: str, day: int, expected: str) -> None:
    from datetime import UTC, date, datetime
    from zoneinfo import ZoneInfo

    from endoreg_db.models import VideoFile
    from endoreg_db.services.electrical.activation_matching import match_recording_date
    from endoreg_db.services.video_storage.recording_time import recording_time_evidence

    evidence = recording_time_evidence(
        recording_hash="b" * 64,
        recording_started_at=datetime(2026, 1, 1, 23, 59, tzinfo=UTC),
        duration_seconds=120,
    )
    video = VideoFile(
        original_file_name=name,
        raw_video_hash="b" * 64,
        meta={"recording_time": evidence.model_dump(mode="json")},
    )
    dates = {date(2026, 1, day)}
    assert match_recording_date(video, ZoneInfo("UTC"), dates) == expected
    video.raw_video_hash = "a" * 64
    assert match_recording_date(video, ZoneInfo("UTC"), dates) == "conflict"
