# pyright: reportPrivateUsage=false
from __future__ import annotations

import subprocess
from fractions import Fraction
from pathlib import Path
from unittest.mock import Mock

import pytest
from lx_dtypes.models.contracts.video_provenance import (
    ElectricalTimestampSeries,
    RecordingSynchronization,
    SynchronizationAnchor,
    VideoFrameProvenancePayload,
    VideoFrameTimeline,
    VideoProvenanceBundle,
)
from pydantic import ValidationError

from endoreg_db.models.media.video.frame_provenance import VideoFrameProvenance
from endoreg_db.services.hub.video_provenance import electrical_sample_indices
from endoreg_db.services.video_storage.frame_provenance import (
    persist_frame_provenance,
    provenance_chain,
    read_encoder_provenance,
)
from endoreg_db.services.video_storage import frame_provenance, probes
from endoreg_db.utils import ffmpeg_wrapper
from endoreg_db.utils.transcode_execution import (
    _run_ffmpeg_command,
)
from endoreg_db.utils.transcode_execution import (
    get_stream_info as real_stream_info,
)
from endoreg_db.utils.video.executable_discovery import resolve_ffmpeg_executable


@pytest.mark.no_db
@pytest.mark.ffmpeg
@pytest.mark.parametrize("irregular", [False, True])
@pytest.mark.parametrize("origin", [0, 17])
def test_parallel_timestamp_probes_preserve_complete_decoded_sequence(
    tmp_path: Path, irregular: bool, origin: int
) -> None:
    ffmpeg = resolve_ffmpeg_executable()
    ffprobe = ffmpeg_wrapper.resolve_ffprobe_executable()
    assert ffmpeg is not None and ffprobe is not None
    source = tmp_path / "timestamps.mp4"
    cadence = "N+floor(N/3)" if irregular else "N"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=64x64:rate=60:duration=1",
            "-vf",
            f"setpts=({cadence})/60/TB+{origin}/TB",
            "-fps_mode",
            "passthrough",
            "-enc_time_base",
            "demux",
            "-c:v",
            "libx264",
            "-bf",
            "3",
            "-an",
            str(source),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    for build_command in (
        probes._build_frame_timestamp_probe_command,
        probes._build_streaming_frame_timestamp_probe_command,
    ):
        parallel = build_command(ffprobe, source)
        serial = parallel.copy()
        serial[serial.index("-threads") + 1] = "1"
        expected = subprocess.run(
            serial, check=True, capture_output=True, text=True, timeout=30
        ).stdout
        actual = subprocess.run(
            parallel, check=True, capture_output=True, text=True, timeout=30
        ).stdout
        assert actual == expected
    frames = probes.probe_video_frame_timestamps(source, require_original_pts=True)
    assert len(frames) == 60
    assert frames[0].presentation_time_seconds == origin
    assert all(
        before.presentation_timestamp < after.presentation_timestamp
        for before, after in zip(frames, frames[1:])
    )


def timeline(digest: str, ticks: list[int]) -> VideoFrameTimeline:
    return VideoFrameTimeline(
        content_hash=digest * 64,
        time_base_num=1,
        time_base_den=1000,
        presentation_timestamps=ticks,
    )


def proof() -> VideoFrameProvenancePayload:
    return VideoFrameProvenancePayload(
        source=timeline("a", [100, 120, 150, 180]),
        output=timeline("b", [0, 40, 80]),
        source_frame_indices=[0, 2, 3],
    )


def synchronized_bundle() -> VideoProvenanceBundle:
    return VideoProvenanceBundle(
        transformations=[proof()],
        synchronization=RecordingSynchronization(
            session_id="1" * 32,
            video_clock_id="2" * 32,
            electrical_clock_id="3" * 32,
            source_content_hash="a" * 64,
            electrical_time_base_num=1,
            electrical_time_base_den=1000,
            method="shared_hardware_event",
            uncertainty_num=1,
            uncertainty_den=1000,
            anchors=[
                SynchronizationAnchor(video_timestamp=100, electrical_timestamp=1000),
                SynchronizationAnchor(video_timestamp=180, electrical_timestamp=1160),
            ],
        ),
    )


@pytest.mark.parametrize(
    "indices", [[0, 2], [0, -1, 3], [0, 2, 4], [2, 1, 3], [False, 2, 3]]
)
def test_invalid_output_source_indices_fail(indices: list[int]) -> None:
    with pytest.raises(ValidationError):
        VideoFrameProvenancePayload(
            source=proof().source, output=proof().output, source_frame_indices=indices
        )


def test_no_nearest_timestamp_guess_and_round_trip(tmp_path: Path) -> None:
    stats = tmp_path / "encoder.txt"
    stats.write_text(
        "0 0 0 1/1000 100 1/1000\n1 2 40 1/1000 150 1/1000\n2 3 80 1/1000 180 1/1000\n"
    )
    captured = read_encoder_provenance(
        stats, source=proof().source, output=proof().output
    )
    assert captured.source_frame_indices == [0, 2, 3]
    assert (
        VideoFrameProvenancePayload.model_validate_json(captured.model_dump_json())
        == proof()
    )


@pytest.mark.parametrize(
    "row",
    [
        "0 -1 0 1/1000 100 1/1000",
        "0 0 0 1/1000 101 1/1000",
        "0 0 1 1/1000 100 1/1000",
        "0 0 0 1/1000 9223372036854775807 0/1",
        "1 0 0 1/1000 100 1/1000",
    ],
)
def test_corrupt_encoder_provenance_fails(tmp_path: Path, row: str) -> None:
    stats = tmp_path / "encoder.txt"
    stats.write_text(row + "\n")
    with pytest.raises(ValueError):
        read_encoder_provenance(stats, source=proof().source, output=proof().output)


@pytest.mark.no_db
@pytest.mark.parametrize(
    ("encoded_tick", "input_tick", "error"),
    [
        (83, 149, None),
        (84, 149, "Encoded frame does not match decoded output presentation timestamp"),
        (83, 148, "Encoder source timestamp disagrees with ffprobe"),
    ],
)
def test_encoder_clock_offsets_are_independent_and_preserve_half_tick_limit(
    tmp_path: Path,
    encoded_tick: int,
    input_tick: int,
    error: str | None,
) -> None:
    stats = tmp_path / "encoder.txt"
    stats.write_text(
        f"０ ０ 2 1/2000 99 1/1000\n"
        f"1 2 {encoded_tick} 1/2000 {input_tick} 1/1000\n"
        "2 3 81 1/1000 358 1/2000\n",
        encoding="utf-8",
    )
    expected = proof()

    def capture() -> VideoFrameProvenancePayload:
        return read_encoder_provenance(
            stats,
            source=expected.source,
            output=expected.output,
            allow_decoder_offset=True,
            allow_container_offset=True,
        )

    if error is not None:
        with pytest.raises(ValueError, match=error):
            capture()
        return

    assert capture() == expected.model_copy(
        update={
            "decoder_timestamp_offset_num": 1,
            "decoder_timestamp_offset_den": 1000,
            "encoder_timestamp_offset_num": -1,
            "encoder_timestamp_offset_den": 1000,
        }
    )


@pytest.mark.no_db
@pytest.mark.parametrize(
    ("row", "error", "message"),
    [
        ("bad 0 0 1/1000 100 1/1000", ValueError, "invalid literal for int"),
        ("0 0 0 bad 100 1/1000", ValueError, "Invalid literal for Fraction"),
        ("0 0 0 1/0 100 1/1000", ZeroDivisionError, "Fraction"),
        ("0 0 0 1/1000 100", ValueError, "Invalid encoder frame provenance length"),
        (
            "0 0 0 1/1000 100 1/1000\n1 2 40 1/1000 150 1/0",
            ZeroDivisionError,
            "Fraction",
        ),
    ],
)
def test_encoder_provenance_preserves_malformed_row_diagnostics(
    tmp_path: Path, row: str, error: type[Exception], message: str
) -> None:
    stats = tmp_path / "encoder.txt"
    stats.write_text(row + "\n", encoding="utf-8")
    with pytest.raises(error, match=message):
        read_encoder_provenance(stats, source=proof().source, output=proof().output)


@pytest.mark.django_db
def test_persistence_is_idempotent_and_conflicts_fail() -> None:
    captured = proof()
    persist_frame_provenance(captured)
    persist_frame_provenance(captured)
    assert VideoFrameProvenance.objects.count() == 1
    assert provenance_chain(
        source_hash="a" * 64, output_hash="b" * 64
    ).transformations == [captured]
    with pytest.raises(ValueError, match="Conflicting"):
        persist_frame_provenance(
            captured.model_copy(update={"source_frame_indices": [0, 1, 3]})
        )
    row = VideoFrameProvenance.objects.get()
    with pytest.raises(ValueError, match="immutable"):
        row.save()


@pytest.mark.no_db
def test_electrical_alignment_uses_selected_source_frames_and_measured_drift() -> None:
    bundle = synchronized_bundle()
    assert electrical_sample_indices(
        bundle,
        samples=ElectricalTimestampSeries(
            session_id="1" * 32,
            clock_id="3" * 32,
            time_base_num=1,
            time_base_den=1000,
            presentation_timestamps=[1000, 1040, 1100, 1160],
        ),
        max_error_seconds=Fraction(1, 1000),
    ) == [0, 2, 3]


@pytest.mark.no_db
def test_electrical_alignment_preserves_repeated_ancestry_in_output_order() -> None:
    bundle = synchronized_bundle()
    intermediate = bundle.transformations[-1].output
    repeated = VideoFrameProvenancePayload(
        source=intermediate,
        output=VideoFrameTimeline(
            content_hash="c" * 64,
            time_base_num=intermediate.time_base_num,
            time_base_den=intermediate.time_base_den,
            presentation_timestamps=[0, 40, 80, 120],
        ),
        source_frame_indices=[0, 1, 1, 2],
    )
    bundle = VideoProvenanceBundle(
        transformations=[*bundle.transformations, repeated],
        synchronization=bundle.synchronization,
    )
    assert electrical_sample_indices(
        bundle,
        samples=ElectricalTimestampSeries(
            session_id="1" * 32,
            clock_id="3" * 32,
            time_base_num=1,
            time_base_den=1000,
            presentation_timestamps=[1000, 1040, 1100, 1160],
        ),
        max_error_seconds=Fraction(1, 1000),
    ) == [0, 2, 2, 3]


@pytest.mark.no_db
def test_electrical_alignment_preserves_first_frame_failure_order() -> None:
    bundle = synchronized_bundle()
    assert bundle.synchronization is not None
    synchronization = bundle.synchronization.model_copy(
        update={
            "anchors": [
                SynchronizationAnchor(video_timestamp=100, electrical_timestamp=1000),
                SynchronizationAnchor(video_timestamp=179, electrical_timestamp=1158),
            ]
        }
    )
    bundle = VideoProvenanceBundle(
        transformations=bundle.transformations, synchronization=synchronization
    )
    # The first frame has no sample in range and the last frame lacks an anchor.
    with pytest.raises(ValueError, match="outside the electrical recording"):
        electrical_sample_indices(
            bundle,
            samples=ElectricalTimestampSeries(
                session_id="1" * 32,
                clock_id="3" * 32,
                time_base_num=1,
                time_base_den=1000,
                presentation_timestamps=[1040, 1100, 1160],
            ),
            max_error_seconds=Fraction(1),
        )


@pytest.mark.no_db
@pytest.mark.parametrize("budget", [Fraction(5, 4000), Fraction(1, 1000)])
def test_electrical_alignment_preserves_piecewise_fractional_budget(
    budget: Fraction,
) -> None:
    bundle = synchronized_bundle()
    assert bundle.synchronization is not None
    synchronization = bundle.synchronization.model_copy(
        update={
            "anchors": [
                SynchronizationAnchor(video_timestamp=100, electrical_timestamp=1000),
                SynchronizationAnchor(video_timestamp=140, electrical_timestamp=1081),
                SynchronizationAnchor(video_timestamp=180, electrical_timestamp=1160),
            ]
        }
    )
    bundle = bundle.model_copy(update={"synchronization": synchronization})
    samples = ElectricalTimestampSeries(
        session_id="1" * 32,
        clock_id="3" * 32,
        time_base_num=1,
        time_base_den=1000,
        presentation_timestamps=[1000, 1081, 1101, 1160],
    )
    # Recording tick 150 maps to 1100.75 device ticks. The nearest sample is
    # 0.25 ticks away, plus one millisecond of measured synchronization uncertainty.
    if budget < Fraction(5, 4000):
        with pytest.raises(ValueError, match="error budget"):
            electrical_sample_indices(bundle, samples=samples, max_error_seconds=budget)
    else:
        assert electrical_sample_indices(
            bundle, samples=samples, max_error_seconds=budget
        ) == [0, 2, 3]


@pytest.mark.no_db
@pytest.mark.parametrize("first_anchor,last_anchor", [(101, 180), (100, 179)])
def test_electrical_alignment_rejects_recording_anchor_extrapolation(
    first_anchor: int, last_anchor: int
) -> None:
    bundle = synchronized_bundle()
    assert bundle.synchronization is not None
    bundle = bundle.model_copy(
        update={
            "synchronization": bundle.synchronization.model_copy(
                update={
                    "anchors": [
                        SynchronizationAnchor(
                            video_timestamp=first_anchor, electrical_timestamp=1000
                        ),
                        SynchronizationAnchor(
                            video_timestamp=last_anchor, electrical_timestamp=1160
                        ),
                    ]
                }
            )
        }
    )
    with pytest.raises(
        ValueError, match="outside the measured synchronization interval"
    ):
        electrical_sample_indices(
            bundle,
            samples=ElectricalTimestampSeries(
                session_id="1" * 32,
                clock_id="3" * 32,
                time_base_num=1,
                time_base_den=1000,
                presentation_timestamps=[1000, 1040, 1100, 1160],
            ),
            max_error_seconds=Fraction(1, 1),
        )


@pytest.mark.no_db
@pytest.mark.parametrize(
    "failure",
    [
        "session",
        "clock",
        "units",
        "unsynchronized",
        "budget",
        "negative_budget",
        "outside",
        "ties",
        "uncertainty",
        "reset",
    ],
)
def test_electrical_alignment_rejects_unproven_associations(failure: str) -> None:
    bundle = synchronized_bundle()
    samples = [1000, 1040, 1100, 1160]
    if failure == "unsynchronized":
        bundle = VideoProvenanceBundle(transformations=bundle.transformations)
    if failure == "outside":
        samples = [1040, 1100, 1160]
    if failure == "ties":
        samples = [1000, 1090, 1110, 1160]
    if failure == "uncertainty":
        samples = [1000, 1099, 1102, 1160]
    if failure == "reset":
        samples = [1000, 1100, 900]
    with pytest.raises(ValueError):
        electrical_sample_indices(
            bundle,
            samples=ElectricalTimestampSeries(
                session_id=("4" if failure == "session" else "1") * 32,
                clock_id=("4" if failure == "clock" else "3") * 32,
                time_base_num=1,
                time_base_den=100 if failure == "units" else 1000,
                presentation_timestamps=samples,
            ),
            max_error_seconds=Fraction(
                -1 if failure == "negative_budget" else 0 if failure == "budget" else 1,
                1,
            ),
        )


@pytest.mark.django_db
@pytest.mark.ffmpeg
@pytest.mark.parametrize(
    ("origin", "copy_timestamps"), [(0, True), (17, True), (17, False)]
)
def test_real_resampling_keeps_actual_pixel_ancestry(
    tmp_path: Path, origin: int, copy_timestamps: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ffmpeg_wrapper, "get_stream_info", real_stream_info)
    ffmpeg = resolve_ffmpeg_executable()
    assert ffmpeg is not None
    source, output = tmp_path / "source.nut", tmp_path / "output.nut"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "nullsrc=size=16x16:rate=60:duration=1,geq=lum='N*3':cb=128:cr=128",
            "-vf",
            f"setpts=PTS+{origin}/TB",
            "-c:v",
            "ffv1",
            str(source),
        ],
        check=True,
        capture_output=True,
    )
    result = _run_ffmpeg_command(
        [
            ffmpeg,
            "-v",
            "error",
            *(["-copyts"] if copy_timestamps else []),
            "-i",
            str(source),
            "-vf",
            "fps=50",
            "-fps_mode",
            "passthrough",
            "-c:v",
            "ffv1",
            str(output),
        ]
    )
    assert result[0] == 0, result[1]
    captured = VideoFrameProvenancePayload.model_validate(
        VideoFrameProvenance.objects.get().payload
    )
    assert len(captured.source.presentation_timestamps) == 60
    assert len(captured.source_frame_indices) == 50

    def pixels(path: Path) -> list[bytes]:
        raw = subprocess.run(
            [
                ffmpeg,
                "-v",
                "error",
                "-i",
                str(path),
                "-f",
                "rawvideo",
                "-pix_fmt",
                "yuv420p",
                "pipe:1",
            ],
            check=True,
            capture_output=True,
        ).stdout
        return [raw[index : index + 384] for index in range(0, len(raw), 384)]

    source_pixels, output_pixels = pixels(source), pixels(output)
    assert output_pixels == [
        source_pixels[index] for index in captured.source_frame_indices
    ]
    assert not list(tmp_path.glob("*provenance*"))


@pytest.mark.django_db
@pytest.mark.ffmpeg
@pytest.mark.parametrize(
    "operation", ["mask", "mask_full", "mask_offset", "detector", "remove"]
)
def test_library_cleaner_records_each_real_encoding_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    from lx_anonymizer.frame_cleaner import FrameCleaner
    from lx_anonymizer.runtime_types import VideoExecutionHooks
    from lx_anonymizer.video_processing.video_encoder import VideoEncoder
    from lx_dtypes.models.contracts.video_processing import (
        VideoEncoderConfig,
        VideoMaskConfig,
    )

    from endoreg_db.services.video_storage import provenance_cleaner as adapter

    monkeypatch.setattr(VideoEncoder, "_detect_nvenc_support", Mock(return_value=False))

    monkeypatch.setattr(ffmpeg_wrapper, "get_stream_info", real_stream_info)
    ffmpeg = resolve_ffmpeg_executable()
    assert ffmpeg is not None
    source, output = tmp_path / "input.mp4", tmp_path / "masked.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=64x64:rate=10:duration=1",
            "-vf",
            "setpts=PTS+3/TB" if operation == "mask_offset" else "null",
            "-fps_mode",
            "passthrough",
            "-c:v",
            "libx264",
            str(source),
        ],
        check=True,
        capture_output=True,
    )
    cleaner = FrameCleaner.__new__(FrameCleaner)
    cleaner.execution_hooks = VideoExecutionHooks(
        run_encoder=adapter._run_encoder,
        observe_decoded_frames=adapter._observe_decoded_frames,
    )
    cleaner.preferred_encoder = VideoEncoderConfig(
        name="libx264",
        preset_param="-preset",
        preset_value="fast",
        quality_param="-crf",
        quality_value="23",
        type="cpu",
        fallback_preset="fast",
    )
    if operation in {"mask", "mask_full", "mask_offset"}:
        cleaner._init_masking()
        masker = cleaner.mask_application
        assert masker is not None
        config = VideoMaskConfig(
            x=0 if operation == "mask_full" else 8,
            y=0 if operation == "mask_full" else 8,
            width=64 if operation == "mask_full" else 48,
            height=64 if operation == "mask_full" else 48,
            image_width=64,
            image_height=64,
        )
        assert masker.mask_video_streaming(source, config.model_dump(), output)
    else:
        if operation == "detector":
            cleaner.region_detector = None

            def detect_regions(*_args: object) -> list[tuple[int, int, int, int]]:
                return [(0, 0, 8, 8)]

            monkeypatch.setattr(
                "lx_anonymizer.frame_cleaner.cleaner.detect_phi_regions", detect_regions
            )
            assert (
                cleaner.mask_video_with_phi_detector(source, output).frames_processed
                == 10
            )
        else:
            cleaner.build_encoder_cmd = lambda *_args, **_kwargs: ["-c:v", "libx264"]
            assert cleaner.remove_frames_from_video_streaming(
                source, [2, 5], output, 10
            )
    receipt = VideoFrameProvenancePayload.model_validate(
        VideoFrameProvenance.objects.get().payload
    )
    assert receipt.source_frame_indices == (
        [0, 1, 3, 4, 6, 7, 8, 9] if operation == "remove" else list(range(10))
    )
    assert receipt.method == (
        "opencv_decoder_input_v1"
        if operation == "detector"
        else "ffmpeg_encoder_input_v1"
    )
    # Every encoding path keeps the recorded ticks of each retained frame; frame
    # removal leaves a gap instead of re-timing later frames.
    assert (receipt.output.time_base_num, receipt.output.time_base_den) == (
        receipt.source.time_base_num,
        receipt.source.time_base_den,
    )
    assert receipt.output.presentation_timestamps == [
        receipt.source.presentation_timestamps[index]
        for index in receipt.source_frame_indices
    ]
    if operation.startswith("mask"):
        if operation == "mask_offset":
            assert receipt.source.presentation_timestamps[0] > 0
        if operation != "mask_full":
            pixels = subprocess.run(
                [
                    ffmpeg,
                    "-v",
                    "error",
                    "-i",
                    str(output),
                    "-frames:v",
                    "1",
                    "-f",
                    "rawvideo",
                    "-pix_fmt",
                    "rgb24",
                    "-",
                ],
                check=True,
                capture_output=True,
            ).stdout
            assert sum(pixels[: 64 * 3]) < 64 * 3 * 3
            assert max(pixels[(32 * 64 + 16) * 3 : (32 * 64 + 48) * 3]) > 40


def test_canonical_cleaner_rejects_unobserved_empty_frame_removal() -> None:
    from lx_anonymizer.frame_cleaner import FrameCleaner
    from lx_anonymizer.runtime_types import VideoExecutionHooks

    from endoreg_db.services.video_storage import provenance_cleaner as adapter

    cleaner = FrameCleaner.__new__(FrameCleaner)
    cleaner.execution_hooks = VideoExecutionHooks(
        adapter._run_encoder, adapter._observe_decoded_frames
    )
    with pytest.raises(ValueError, match="at least one selected frame"):
        cleaner.remove_frames_from_video_streaming(
            Path("input.mp4"), [], Path("output.mp4")
        )


def test_canonical_mask_rejects_dimension_changing_crop() -> None:
    from lx_anonymizer.anonymization.masking import MaskApplication, MaskMode
    from lx_anonymizer.runtime_types import VideoExecutionHooks

    from endoreg_db.services.video_storage import provenance_cleaner as adapter

    masker = MaskApplication.__new__(MaskApplication)
    masker.execution_hooks = VideoExecutionHooks(
        adapter._run_encoder, adapter._observe_decoded_frames
    )
    with pytest.raises(ValueError, match="preserve image dimensions"):
        masker.mask_video_streaming(
            Path("input.mp4"), {}, Path("output.mp4"), mode=MaskMode.CROP
        )


@pytest.mark.parametrize("indices", [[0], [0, 0], [1, 0]])
def test_detector_observer_rejects_incomplete_or_reordered_frames(
    monkeypatch: pytest.MonkeyPatch, indices: list[int]
) -> None:
    from endoreg_db.services.video_storage import provenance_cleaner as adapter

    monkeypatch.setattr(adapter, "probe_video_artifact", Mock())
    monkeypatch.setattr(
        adapter, "capture_canonical_timeline", Mock(return_value=timeline("a", [0, 40]))
    )
    persist = Mock()
    monkeypatch.setattr(adapter, "persist_frame_provenance", persist)
    with (
        pytest.raises(ValueError, match="complete source frame sequence"),
        adapter._observe_decoded_frames(
            Path("input.mp4"), Path("output.mp4")
        ) as observe,
    ):
        for index in indices:
            observe(index)
    persist.assert_not_called()


@pytest.mark.parametrize(
    "failure", ["decoder", "source_changed", "output_missing_frame"]
)
def test_detector_observer_never_persists_failed_output(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from endoreg_db.services.video_storage import provenance_cleaner as adapter

    monkeypatch.setattr(adapter, "probe_video_artifact", Mock())
    monkeypatch.setattr(
        adapter,
        "capture_canonical_timeline",
        Mock(
            side_effect=[
                timeline("a", [0, 40]),
                timeline("b", [0]),
            ]
        ),
    )
    monkeypatch.setattr(
        adapter,
        "get_file_hash",
        Mock(return_value=("b" if failure == "source_changed" else "a") * 64),
    )
    persist = Mock()
    monkeypatch.setattr(adapter, "persist_frame_provenance", persist)
    with (
        pytest.raises((ValueError, RuntimeError)),
        adapter._observe_decoded_frames(
            Path("input.mp4"), Path("output.mp4")
        ) as observe,
    ):
        observe(0)
        observe(1)
        if failure == "decoder":
            raise RuntimeError("decoder failed")
    persist.assert_not_called()


def test_cleaner_factory_passes_attempt_local_hooks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from endoreg_db.services.video_storage import provenance_cleaner as adapter

    constructor = Mock()
    monkeypatch.setattr(adapter, "FrameCleaner", constructor)
    first = adapter.create_frame_cleaner(quality_profile="exhaustive")
    second = adapter.create_frame_cleaner()
    assert first is constructor.return_value and second is constructor.return_value
    first_arguments = constructor.call_args_list[0].kwargs
    second_arguments = constructor.call_args_list[1].kwargs
    assert first_arguments["quality_profile"] == "exhaustive"
    assert second_arguments["quality_profile"] is None
    assert first_arguments["execution_hooks"] is not second_arguments["execution_hooks"]


def test_missing_original_timestamps_use_decoded_coordinates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from endoreg_db.services.video_storage import probes

    monkeypatch.setattr(ffmpeg_wrapper, "resolve_ffprobe_executable", lambda: "ffprobe")

    def fake_probe(
        *_args: object, **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=json.dumps(
                {
                    "frames": [
                        {
                            "best_effort_timestamp": 0,
                            "best_effort_timestamp_time": "0.0",
                        }
                    ]
                }
            ),
        )

    monkeypatch.setattr(probes.subprocess, "run", fake_probe)
    result = probes.probe_video_frame_timestamps(
        Path("video.mp4"), require_original_pts=True
    )
    assert len(result) == 1
    assert result[0].presentation_timestamp == 0
    assert result[0].presentation_time_seconds == 0.0


def _timeline(time_base: tuple[int, int], ticks: list[int]) -> VideoFrameTimeline:
    return VideoFrameTimeline(
        content_hash="a" * 64,
        time_base_num=time_base[0],
        time_base_den=time_base[1],
        presentation_timestamps=ticks,
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("output", "indices", "expected"),
    [
        (_timeline((1, 600), [0, 20, 40]), [0, 1, 2], "identical_ticks"),
        # Removed frames leave a gap; retained frames keep their ticks.
        (_timeline((1, 600), [0, 40]), [0, 2], "identical_ticks"),
        (_timeline((1, 19_200), [0, 640, 1280]), [0, 1, 2], "identical_instants"),
        # Closing a removal gap re-times later frames.
        (_timeline((1, 600), [0, 20]), [0, 2], "changed"),
    ],
)
def test_presentation_timestamp_identity(
    output: VideoFrameTimeline, indices: list[int], expected: str
) -> None:
    source = _timeline((1, 600), [0, 20, 40])

    assert frame_provenance.presentation_timestamp_identity(
        source, output, indices
    ) == (expected)


@pytest.mark.unit
def test_presentation_timestamp_identity_rejects_incomplete_ancestry() -> None:
    source = _timeline((1, 600), [0, 20, 40])
    with pytest.raises(ValueError, match="ancestry"):
        frame_provenance.presentation_timestamp_identity(source, source, [0, 1])


@pytest.mark.unit
def test_presentation_timestamp_identity_retains_arbitrary_precision() -> None:
    tick = 2**80 + 1
    source = _timeline((1, 600), [tick, tick + 2])
    same_instants = _timeline((2, 1200), [tick, tick + 2])
    changed = _timeline((2, 1200), [tick, tick + 3])
    assert (
        frame_provenance.presentation_timestamp_identity(source, same_instants, (0, 1))
        == "identical_instants"
    )
    assert (
        frame_provenance.presentation_timestamp_identity(source, changed, (0, 1))
        == "changed"
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("time_base", "expected"), [((1, 600), 600), ((1, 90_000), 90_000), ((2, 50), 25)]
)
def test_mp4_track_timescale_keeps_source_ticks(
    time_base: tuple[int, int], expected: int
) -> None:
    assert frame_provenance._mp4_track_timescale(_timeline(time_base, [0])) == expected


@pytest.mark.unit
def test_unrepresentable_time_base_fails_closed() -> None:
    with pytest.raises(frame_provenance.PresentationTimestampChangedError):
        frame_provenance._mp4_track_timescale(_timeline((1001, 30_000), [0]))


@pytest.mark.unit
@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (["ffmpeg", "-copyts", "-i", "a", "-fps_mode", "passthrough", "b.mp4"], True),
        (["ffmpeg", "-i", "a", "-fps_mode", "passthrough", "b.mp4"], False),
        (["ffmpeg", "-copyts", "-i", "a", "-fpsmax", "50", "b.mp4"], False),
        (
            [
                "ffmpeg",
                "-copyts",
                "-i",
                "a",
                "-fps_mode",
                "passthrough",
                "-fpsmax",
                "50",
                "b.mp4",
            ],
            False,
        ),
    ],
)
def test_only_timestamp_passthrough_commands_must_keep_ticks(
    command: list[str], expected: bool
) -> None:
    assert frame_provenance._is_timestamp_passthrough(command) is expected


@pytest.mark.django_db
@pytest.mark.ffmpeg
@pytest.mark.parametrize("timescale", [600, 1000, 90_000])
def test_passthrough_transcode_keeps_coarse_source_ticks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, timescale: int
) -> None:
    monkeypatch.setattr(ffmpeg_wrapper, "get_stream_info", real_stream_info)
    ffmpeg = resolve_ffmpeg_executable()
    assert ffmpeg is not None
    source, output = tmp_path / "source.mp4", tmp_path / "output.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=64x64:rate=30000/1001:duration=1",
            "-c:v",
            "libx264",
            "-video_track_timescale",
            str(timescale),
            str(source),
        ],
        check=True,
        capture_output=True,
    )

    returncode, _stderr = _run_ffmpeg_command(
        [
            ffmpeg,
            "-nostdin",
            "-y",
            "-copyts",
            "-i",
            str(source),
            "-c:v",
            "libx264",
            "-fps_mode",
            "passthrough",
            "-enc_time_base",
            "demux",
            str(output),
        ]
    )

    assert returncode == 0
    receipt = VideoFrameProvenancePayload.model_validate(
        VideoFrameProvenance.objects.get().payload
    )
    assert (receipt.output.time_base_num, receipt.output.time_base_den) == (
        1,
        timescale,
    )
    assert (
        receipt.output.presentation_timestamps == receipt.source.presentation_timestamps
    )


def _processed_timeline_meta(content_hash: str) -> dict[str, object]:
    from datetime import UTC, datetime

    from endoreg_db.schemas.video_storage import (
        VideoArtifactProbe,
        VideoSourceTimelineEvidence,
        VideoTimelineContract,
    )
    from endoreg_db.services.video_storage.contracts import evidence_as_json

    evidence = VideoSourceTimelineEvidence(
        persisted_at=datetime.now(UTC),
        source=VideoArtifactProbe(
            codec_name="h264",
            pixel_format="yuv420p",
            width=64,
            height=64,
            size_bytes=1024,
            timeline=VideoTimelineContract(
                fps_num=30,
                fps_den=1,
                duration_seconds=1.0,
                frame_count=20,
                time_base_num=1,
                time_base_den=90_000,
            ),
        ),
        timestamp_mapping="ffprobe_pts",
        artifact_kind="processed",
        content_hash=content_hash,
    )
    return {"source_timeline": evidence_as_json(evidence)}


def _variable_rate_source(ffmpeg: str, path: Path) -> None:
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=64x64:rate=30",
            "-vf",
            "setpts='if(lt(N,10),N/30,10/30+(N-10)/24)/TB'",
            "-frames:v",
            "20",
            "-fps_mode",
            "passthrough",
            "-c:v",
            "libx264",
            "-video_track_timescale",
            "90000",
            str(path),
        ],
        check=True,
        capture_output=True,
    )


def _retiming_command(ffmpeg: str, source: Path, output: Path) -> list[str]:
    # A constant-rate re-timing filter changes every timestamp after frame 10.
    return [
        ffmpeg,
        "-nostdin",
        "-y",
        "-copyts",
        "-i",
        str(source),
        "-vf",
        "setpts=N/(30*TB)",
        "-c:v",
        "libx264",
        "-fps_mode",
        "passthrough",
        "-enc_time_base",
        "demux",
        str(output),
    ]


@pytest.mark.django_db
@pytest.mark.ffmpeg
def test_retiming_without_stored_timestamps_never_fails_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(ffmpeg_wrapper, "get_stream_info", real_stream_info)
    ffmpeg = resolve_ffmpeg_executable()
    assert ffmpeg is not None
    source, output = tmp_path / "raw.mp4", tmp_path / "anonymized.mp4"
    _variable_rate_source(ffmpeg, source)

    with caplog.at_level("WARNING"):
        returncode, _stderr = _run_ffmpeg_command(
            _retiming_command(ffmpeg, source, output)
        )

    assert returncode == 0
    assert "transcode_presentation_timestamps_changed" in caplog.text
    receipt = VideoFrameProvenancePayload.model_validate(
        VideoFrameProvenance.objects.get().payload
    )
    # The change stays visible in provenance for later export reporting.
    assert (
        frame_provenance.presentation_timestamp_identity(
            receipt.source, receipt.output, receipt.source_frame_indices
        )
        == "changed"
    )


@pytest.mark.django_db
@pytest.mark.ffmpeg
def test_retiming_stored_processed_timestamps_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from endoreg_db.models import Center, VideoFile
    from endoreg_db.utils.hashs import get_file_hash

    monkeypatch.setattr(ffmpeg_wrapper, "get_stream_info", real_stream_info)
    ffmpeg = resolve_ffmpeg_executable()
    assert ffmpeg is not None
    source, output = tmp_path / "processed.mp4", tmp_path / "renormalized.mp4"
    _variable_rate_source(ffmpeg, source)
    processed_hash = get_file_hash(source)
    VideoFile.objects.create(
        center=Center.objects.create(name="stored-pts-center"),
        raw_video_hash="stored-pts-recording",
        processed_video_hash=processed_hash,
        meta=_processed_timeline_meta(processed_hash),
    )

    with pytest.raises(frame_provenance.PresentationTimestampChangedError):
        _run_ffmpeg_command(_retiming_command(ffmpeg, source, output))
    assert not VideoFrameProvenance.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("processed_hash", "timeline_hash", "expected"),
    [
        ("a" * 64, "a" * 64, True),
        # A published video whose stored timeline belongs to another generation.
        ("a" * 64, "b" * 64, False),
        ("b" * 64, "a" * 64, False),
    ],
)
def test_presentation_timestamps_are_stored_only_for_published_timeline(
    processed_hash: str, timeline_hash: str, expected: bool
) -> None:
    from endoreg_db.models import Center, VideoFile

    VideoFile.objects.create(
        center=Center.objects.create(
            name=f"stored-check-{processed_hash[0]}{timeline_hash[0]}"
        ),
        raw_video_hash=f"stored-check-{processed_hash[0]}{timeline_hash[0]}",
        processed_video_hash=processed_hash,
        meta=_processed_timeline_meta(timeline_hash),
    )

    assert (
        frame_provenance.presentation_timestamps_are_stored(
            VideoFrameTimeline(
                content_hash="a" * 64,
                time_base_num=1,
                time_base_den=600,
                presentation_timestamps=[0],
            )
        )
        is expected
    )
