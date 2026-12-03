"""The Rust gateway's envelope fixture must track lx_dtypes.

This runs without the gateway binary. It fails when lx_dtypes changes how it
judges an envelope, so the Rust parser and its fixture are updated together.
Feature ``hub_intake_gateway``, criterion ``gateway_mtls_intake``.
"""

from __future__ import annotations

import json

import pytest

from tests.hub.intake_gateway.envelope_cases import (
    CASES_FIXTURE,
    VALID_FIXTURE,
    build_cases,
)

pytestmark = pytest.mark.no_db


def test_committed_cases_match_current_lx_dtypes_verdicts() -> None:
    committed = json.loads(CASES_FIXTURE.read_text(encoding="utf-8"))
    current = build_cases()
    assert [case["name"] for case in committed] == [case["name"] for case in current]
    drift = [
        case["name"]
        for case, fresh in zip(committed, current, strict=True)
        if case["valid"] != fresh["valid"] or case["raw"] != fresh["raw"]
    ]
    assert not drift, (
        f"lx_dtypes verdicts changed for {drift}. Update the Rust parser, then run "
        "python -m tests.hub.intake_gateway.envelope_cases --write"
    )


def test_fixture_covers_both_outcomes() -> None:
    cases = json.loads(CASES_FIXTURE.read_text(encoding="utf-8"))
    assert any(case["valid"] for case in cases)
    assert sum(not case["valid"] for case in cases) >= 40
    assert (
        json.loads(VALID_FIXTURE.read_text(encoding="utf-8"))["media_role"]
        == "processed"
    )
