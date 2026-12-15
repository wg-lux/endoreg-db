"""Regression cases for native service decisions without database writes."""

import pytest

from endoreg_db import endoreg_rust_backend as native

pytestmark = pytest.mark.no_db


def test_retirement_modes_do_not_share_deletion_authority() -> None:
    current = ("raw", "current", "hash")
    receipts = [("old", "middle", "prior", True), ("middle", "current", "hash", True)]
    assert native.retirement_sources(current, receipts, False) is None
    assert native.retirement_sources(current, receipts, True) == [
        (0, False),
        (0, True),
        (1, False),
    ]
    assert native.retirement_sources(current, receipts[1:], False) == [(0, False)]
    assert native.retirement_playback_matches(current[1:], "hash", ("current", "hash"))
    assert not native.retirement_playback_matches(current[1:], "hash", ("old", "hash"))


def test_import_and_playback_decisions_reject_stale_attempts() -> None:
    with pytest.raises(RuntimeError, match="different processing stack"):
        native.admit_import_checkpoint(
            True, ("a", "video", 1, None), ("a", "video", 1, None)
        )
    with pytest.raises(RuntimeError, match="own"):
        native.admit_hls_claim((True, True, False), (True, True, True))
    assert not native.admit_hls_claim((True, True, True), (True, False, True))
    assert native.temporal_reservation_action("pending", True) == "redispatch"
    assert native.temporal_rebuild_blocker([True, False], False) == (1, True)
    assert native.preanonymized_report_events(True)[-2:] == ["bind", "approve"]
    assert native.blackening_retry_cap(0, 100, 100, 200) == 45
    assert native.blackening_retry_cap(2, 100, 100, 200) is None
    with pytest.raises(ValueError):
        native.transcode_stage("materializing", "publishing")


def test_historical_reader_scope_and_ambiguous_generation() -> None:
    readers = [("legacy", "modern")]
    normal = native.identity_reader_candidates(readers, False)
    offline = native.identity_reader_candidates(readers, True)
    assert normal == [("legacy", 0, False), ("modern", 0, True)]
    assert len(offline) == 3
    with pytest.raises(ValueError, match="uniquely"):
        native.unique_identity_reader(normal, False, offline[1][0])
    with pytest.raises(ValueError, match="uniquely"):
        native.unique_identity_reader(
            native.identity_reader_candidates(readers * 2, False), False, "modern"
        )
    with pytest.raises(ValueError, match="Partial migration"):
        native.validate_identity_rotation(True, True, True, True, (True, True))
    assert native.identity_rotation_rollback(True, False, 0, 1, 0)
    assert native.rotation_ciphertext_action(True, 2) == "unmanaged"


def test_worker_result_admission() -> None:
    assert native.matching_completion(1, "single_match", 2, 1) == ("single_match", 1)
    with pytest.raises(ValueError, match="index"):
        native.matching_completion(1, "single_match", 2, 2)
    with pytest.raises(ValueError, match="source completion"):
        native.matching_completion(0, "no_match", 2, None)


def test_transfer_identity_and_evidence_limits() -> None:
    assert native.outbound_resource_error("video", False, True) is not None
    with pytest.raises(ValueError, match="processed"):
        native.inbound_processed_video(
            "video", "metadata_and_processed_media", "raw", False, False
        )
    assert not native.exact_envelope_replay(True, ("a", 10), ("a", 11))
    evidence = (10, "hash", "source", "target", 1)
    assert not native.rotation_evidence_matches(evidence, evidence, [True, False, True])
    assert native.upload_disposition_action("symlink") == "source_symlink"


def test_capacity_order_and_consumed_retry_before_cut() -> None:
    rows = [
        (10, "video", "b", 1, "2"),
        (10, "video", "a", 1, "1"),
        (20, "video", "c", 1, "3"),
    ]
    assert native.balance_node_order(rows, False, 25) == [2, 1]
    assert native.balance_node_order(rows, True, 25) == [1, 0, 2]
    assert native.balance_work_order(
        [
            (False, "a", 2, "video", "a", 1, "1", None),
            (True, "b", 1, "video", "b", 1, "2", "old"),
        ],
        {"old"},
        1,
    ) == [0]


def test_conflicts_are_absorbing_and_runs_stay_distinct() -> None:
    tracks, excluded, _, count = native.annotation_tracks(
        [("a", 1, "label", x, False) for x in (True, False, True)]
    )
    assert count == 1 and tracks == {"a": {}}
    assert native.annotation_predictions(
        [(2, "label", 1, 2), (None, "label", 0, 2)], excluded["a"]
    ) == [(None, {(0, "label"): True}), (2, {})]
    assert native.finding_presence({"present", "absent"}) == "uncertain"
    assert native.matched_finding_labels({"x"}, set(), [("x", ["frame"], "f")]) == []


def test_archive_cross_row_identity() -> None:
    index = native.AnnotationIdentityIndex()
    clock = ("artifact", 1, 30)
    index.annotation(2, 1, 4, "raw", (2, "source"), (3, "label"), clock, clock)
    with pytest.raises(ValueError, match="row 3"):
        index.annotation(3, 2, 4, "other", (2, "source"), (3, "label"), clock, clock)
    with pytest.raises(ValueError, match="segment"):
        index.segment(1, (3, "changed"), (1, 30), (1, 30))


def test_package_resolution_and_case_grouping() -> None:
    assert native.study_package_action("id", "a", None, ("b", True)) == "missing"
    assert native.study_package_action("id", "a", None, ("a", True)) == "substitute"
    assert native.sap_case_start_indices(
        [(1, "a", 9), (2, "a", 6), (1, "a", 5), (1, "a", 5)]
    ) == [2, 1, 2, 2]
