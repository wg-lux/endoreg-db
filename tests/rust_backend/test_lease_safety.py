"""Cross-check the real extension independently of Django's persistence layer."""

from concurrent.futures import ThreadPoolExecutor
from itertools import product
from random import Random
from typing import Any

import pytest

from endoreg_db import endoreg_rust_backend as native


def _exercise(seed: int) -> int:
    random = Random(seed)
    for _ in range(512):
        remaining = random.choice([None, -1, 0, 1, random.randint(-(2**63), 2**63 - 1)])
        token = random.randrange(2**63 - 1)
        row = ("worker", token, "attempt")
        caller = (
            random.choice(["worker", "other"]),
            token + random.randrange(2),
            random.choice(["attempt", "old"]),
        )
        expected = (
            "owned"
            if remaining is not None and remaining > 0 and row == caller
            else "stale"
        )
        assert native.decide_lease(remaining, row, caller, None, False) == expected
        assert native.decide_lease(None, row, caller, None, True) == (
            "owned" if row == caller else "stale"
        )
    return seed


def test_binding_threads_and_repeated_pool_shutdown() -> None:
    for _ in range(2):
        with ThreadPoolExecutor(max_workers=8) as pool:
            assert list(pool.map(_exercise, range(16))) == list(range(16))


def test_claim_decisions_match_reference() -> None:
    for owner, remaining, reservation in product(
        ["worker", "queued-task:a"], [None, -1, 0, 1], [None, "queued-task:a", "other"]
    ):
        expected = (
            "takeover"
            if remaining is None or remaining <= 0
            else ("handoff" if reservation == owner else "busy")
        )
        assert native.propose_lease_claim(remaining, owner, 7, reservation) == (
            expected,
            None if expected == "busy" else 8,
        )
        assert (
            native.decide_lease(remaining, (owner, 7, ""), None, reservation, False)
            == expected
        )


@pytest.mark.parametrize("token", [-1, 2**63 - 1, 2**63, None, "1", object()])
def test_claim_rejects_malformed_or_exhausted_epoch(token: Any) -> None:
    with pytest.raises((ValueError, TypeError, OverflowError)):
        native.decide_lease(0, ("worker", token, ""), None, None, False)
    with pytest.raises((ValueError, TypeError, OverflowError)):
        native.propose_lease_claim(0, "worker", token, None)


def test_claim_at_epoch_limit() -> None:
    maximum = 2**63 - 1
    assert native.propose_lease_claim(None, "", maximum - 1, None) == ("free", maximum)
    assert native.propose_lease_claim(1, "worker", maximum, None) == ("busy", None)


@pytest.mark.parametrize("time", [2**63, -(2**63) - 1, "1", 1.5])
def test_bad_clock_is_a_python_error(time: Any) -> None:
    with pytest.raises((TypeError, OverflowError)):
        native.decide_lease(time, None, None, None, False)


def test_media_progress_failure_and_reset_matrix() -> None:
    vocabulary = dict(native.native_state_vocabularies())
    all_flags = set(vocabulary["video_progress_flag"]) | set(
        vocabulary["report_progress_flag"]
    )
    for video, failed, reset, flag, value in product(
        (True, False),
        (True, False),
        (True, False),
        all_flags | {"unknown"},
        (True, False),
    ):
        supported = vocabulary[
            "video_progress_flag" if video else "report_progress_flag"
        ]
        if flag == "processing_error" and reset:
            continue  # Mapping-based callers cannot repeat the same key.
        changes = [("processing_error", False)] if reset else []
        changes.append((flag, value))
        permitted = (
            not failed
            or not value
            or flag == "processing_error"
            or (reset and flag in {"processing_started", "was_created", "anonymized"})
        )
        if flag not in supported:
            with pytest.raises(ValueError, match="Unknown media progress flag"):
                native.validate_media_flags(video, failed, changes)
        elif not permitted:
            with pytest.raises(native.NativeStateTransitionError):
                native.validate_media_flags(video, failed, changes)
        else:
            native.validate_media_flags(video, failed, changes)
