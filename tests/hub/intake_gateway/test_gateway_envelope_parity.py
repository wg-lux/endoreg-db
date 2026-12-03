"""The running gateway judges every envelope exactly like lx_dtypes.

Criterion ``gateway_mtls_intake``. Each case in
``rust/endoreg_hub_gateway/tests/fixtures/envelope_cases.json`` (generated from
``HubMediaEnvelopeMetadata`` and kept current by
``test_envelope_parity_fixture.py``) is sent as ``X-Hub-Media-Envelope`` with
otherwise valid headers. A case lx_dtypes rejects must end in
``envelope_invalid``; a case it accepts must pass envelope validation (it may
still be rejected later, for example for a different transfer key).
"""

from __future__ import annotations

import json
import secrets

from pydantic import TypeAdapter

from tests.hub.intake_gateway.envelope_cases import (
    CASES_FIXTURE,
    VALID_FIXTURE,
    EnvelopeCase,
)
from tests.hub.intake_gateway.gateway_harness import (
    GATEWAY_REJECTION_PHASE,
    MEDIA_PATH,
    FakeReceiver,
    GatewayConfig,
    GatewayPki,
    GatewayProcess,
    ciphertext_digest,
    client_context,
    json_object,
    send,
    upload_headers,
    wait_for_empty_staging,
)


def _header_value(raw: str) -> str:
    """Senders serialize envelopes as ASCII JSON; escape non-ASCII the same way."""
    if raw.isascii():
        return raw
    return json.dumps(json.loads(raw))


def test_gateway_envelope_verdicts_match_lx_dtypes(
    gateway: GatewayProcess,
    gateway_config: GatewayConfig,
    pki: GatewayPki,
    receiver: FakeReceiver,
) -> None:
    base = json_object(VALID_FIXTURE.read_bytes())
    transfer_key = str(base["transfer_key"])
    plaintext_size = base["plaintext_size"]
    assert isinstance(plaintext_size, int)
    assert plaintext_size <= gateway_config.max_upload_bytes
    body = secrets.token_bytes(plaintext_size)
    cases = TypeAdapter(list[EnvelopeCase]).validate_json(CASES_FIXTURE.read_bytes())

    disagreements: list[str] = []
    for case in cases:
        name, raw, valid = case["name"], case["raw"], case["valid"]
        response = send(
            port=gateway_config.listen_port,
            context=client_context(pki, pki.client),
            path=MEDIA_PATH.format(transfer_key=transfer_key),
            headers=upload_headers(
                envelope=_header_value(raw),
                content_length=len(body),
                ciphertext_sha256=ciphertext_digest(body),
            ),
            body=body,
        )
        code = response.body.get("rejection_code")
        if code is not None:
            assert response.body.get("rejection_phase") in {
                GATEWAY_REJECTION_PHASE,
                None,
            }, (name, response.raw)
        gateway_rejected_envelope = code in {"envelope_invalid", "envelope_missing"}
        if gateway_rejected_envelope == valid:
            disagreements.append(
                f"{name}: lx_dtypes valid={valid}, gateway {response.status} {code}"
            )

    assert not disagreements, "\n".join(disagreements)
    wait_for_empty_staging(gateway_config.staging_dir)
