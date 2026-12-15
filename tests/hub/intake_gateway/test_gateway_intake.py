"""Ciphertext intake, staging and handoff to the Django receiver.

Criteria ``gateway_mtls_intake``, ``gateway_fail_closed`` and
``gateway_regression_tests``. Rejection bodies use the receiver's shape
(``detail``, ``rejection_code``, ``rejection_phase``, ``error_fields``) so the
lx-annotate sender records them without changes.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import stat
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from tests.hub.intake_gateway.gateway_harness import (
    CIPHERTEXT_DIGEST_HEADER,
    GATEWAY_REJECTION_PHASE,
    HANDOFF_PATH,
    MEDIA_PATH,
    NODE_KEY,
    NODE_SECRET,
    FakeReceiver,
    GatewayConfig,
    GatewayPki,
    GatewayProcess,
    UploadResponse,
    ciphertext_digest,
    client_context,
    envelope_json,
    send,
    send_truncated,
    upload_headers,
    wait_for_empty_staging,
)

TRANSFER_KEY = "site-node__video__abc__processed_v1"


def _post(
    gateway_config: GatewayConfig,
    pki: GatewayPki,
    body: bytes,
    *,
    transfer_key: str = TRANSFER_KEY,
    **header_overrides: str,
) -> UploadResponse:
    headers = upload_headers(
        envelope=envelope_json(transfer_key=transfer_key, plaintext_size=len(body)),
        content_length=len(body),
        ciphertext_sha256=ciphertext_digest(body),
    )
    headers.update(header_overrides)
    return send(
        port=gateway_config.listen_port,
        context=client_context(pki, pki.client),
        path=MEDIA_PATH.format(transfer_key=transfer_key),
        headers=headers,
        body=body,
    )


def _assert_rejection(response: UploadResponse, *, status: int, code: str) -> None:
    assert response.status == status, response.raw
    assert response.body["rejection_code"] == code
    assert response.body["rejection_phase"] == GATEWAY_REJECTION_PHASE
    assert isinstance(response.body["detail"], str) and response.body["detail"]
    assert isinstance(response.body.get("error_fields", []), list)


# ----------------------------------------------------------------- success


def test_valid_upload_is_staged_and_handed_off(
    gateway: GatewayProcess,
    gateway_config: GatewayConfig,
    pki: GatewayPki,
    receiver: FakeReceiver,
) -> None:
    ciphertext = secrets.token_bytes(4096)

    response = _post(gateway_config, pki, ciphertext)

    assert response.status == 200
    assert response.body == receiver.reply_body
    [handoff] = receiver.requests
    assert handoff.path == HANDOFF_PATH.format(transfer_key=TRANSFER_KEY)
    assert handoff.headers["x-network-node-key"] == NODE_KEY
    assert handoff.headers["x-network-node-secret"] == NODE_SECRET
    assert handoff.headers["x-hub-gateway-client-identity"] == NODE_KEY
    assert handoff.body["transfer_key"] == TRANSFER_KEY
    assert handoff.body["source_node_key"] == NODE_KEY
    assert handoff.body["media_role"] == "processed"
    assert handoff.body["ciphertext_size"] == len(ciphertext)
    assert handoff.body["ciphertext_sha256"] == hashlib.sha256(ciphertext).hexdigest()
    assert handoff.body["ciphertext_sha256"] == ciphertext_digest(ciphertext)
    envelope = json.loads(str(handoff.body["envelope"]))
    assert envelope["transfer_key"] == TRANSFER_KEY

    staged_name = str(handoff.body["staged_name"])
    assert "/" not in staged_name and not staged_name.startswith(".")
    # The receiver saw the exact ciphertext, privately readable, during handoff.
    assert handoff.staged_bytes == ciphertext
    assert handoff.staged_mode == 0o600
    # The gateway removes the staged file once the handoff has returned.
    wait_for_empty_staging(gateway_config.staging_dir)


def test_setgid_staging_root_stages_group_readable_files(
    gateway_executable: Path,
    gateway_config: GatewayConfig,
    pki: GatewayPki,
    receiver: FakeReceiver,
    tmp_path: Path,
) -> None:
    """A set-group-ID root (02750) lets a separate receiver user read via its group."""
    gateway_config.staging_dir.chmod(0o2750)
    assert stat.S_IMODE(gateway_config.staging_dir.stat().st_mode) == 0o2750
    process = GatewayProcess(gateway_config, tmp_path)
    process.start()
    try:
        process.wait_until_ready()
        ciphertext = secrets.token_bytes(512)

        response = _post(gateway_config, pki, ciphertext)

        assert response.status == 200
        [handoff] = receiver.requests
        assert handoff.staged_bytes == ciphertext
        assert handoff.staged_mode == 0o640
        wait_for_empty_staging(gateway_config.staging_dir)
    finally:
        process.stop()


def test_staged_file_is_removed_after_a_receiver_rejection(
    gateway: GatewayProcess,
    gateway_config: GatewayConfig,
    pki: GatewayPki,
    receiver: FakeReceiver,
) -> None:
    receiver.reply_status = 400
    receiver.reply_body = {
        "detail": "Encrypted media envelope validation failed.",
        "rejection_code": "envelope_authentication_failed",
        "rejection_phase": "media_attachment",
        "error_fields": ["envelope"],
    }

    response = _post(gateway_config, pki, secrets.token_bytes(256))

    assert response.status == 400
    assert response.body == receiver.reply_body
    assert receiver.requests[0].staged_bytes is not None
    wait_for_empty_staging(gateway_config.staging_dir)


def test_receiver_rejection_is_relayed_unchanged(
    gateway: GatewayProcess,
    gateway_config: GatewayConfig,
    pki: GatewayPki,
    receiver: FakeReceiver,
) -> None:
    receiver.reply_status = 409
    receiver.reply_body = {
        "detail": "Conflicting replay of an applied media envelope.",
        "rejection_code": "media_envelope_replay_conflict",
        "rejection_phase": "media_attachment",
    }

    response = _post(gateway_config, pki, secrets.token_bytes(128))

    assert response.status == 409
    assert response.body == receiver.reply_body


def test_each_staged_upload_emits_one_structured_log_line_without_secrets(
    gateway: GatewayProcess,
    gateway_config: GatewayConfig,
    pki: GatewayPki,
    receiver: FakeReceiver,
) -> None:
    ciphertext = secrets.token_bytes(256)
    assert _post(gateway_config, pki, ciphertext).status == 200
    time.sleep(0.2)

    staged_events = [
        record
        for record in gateway.json_log_lines()
        if record.get("event") == "hub_gateway.staged"
    ]
    assert len(staged_events) == 1
    assert staged_events[0]["transfer_key_sha256"] == ciphertext_digest(
        TRANSFER_KEY.encode("ascii")
    )
    assert (
        staged_events[0]["ciphertext_sha256"] == hashlib.sha256(ciphertext).hexdigest()
    )
    output = gateway.output()
    assert TRANSFER_KEY not in output
    assert NODE_SECRET not in output
    assert "BEGIN" not in output


# --------------------------------------------------------------- rejections


@pytest.mark.parametrize(
    ("overrides", "status", "code"),
    [
        ({"Content-Type": "multipart/form-data"}, 415, "content_type_unsupported"),
        ({"X-Hub-Media-Role": "raw"}, 400, "media_role_unsupported"),
        ({"X-Hub-Media-Envelope": ""}, 400, "envelope_missing"),
        ({"X-Hub-Media-Envelope": "{" + " " * 4096 + "}"}, 400, "envelope_too_large"),
        ({"X-Hub-Media-Envelope": '{"transfer_key": "x"}'}, 400, "envelope_invalid"),
        ({"X-Hub-Media-Envelope": "not json"}, 400, "envelope_invalid"),
    ],
)
def test_invalid_upload_headers_are_rejected_before_staging(
    gateway: GatewayProcess,
    gateway_config: GatewayConfig,
    pki: GatewayPki,
    receiver: FakeReceiver,
    overrides: dict[str, str],
    status: int,
    code: str,
) -> None:
    response = _post(gateway_config, pki, secrets.token_bytes(64), **overrides)

    _assert_rejection(response, status=status, code=code)
    assert receiver.requests == []
    wait_for_empty_staging(gateway_config.staging_dir)


def test_envelope_for_another_transfer_is_rejected(
    gateway: GatewayProcess,
    gateway_config: GatewayConfig,
    pki: GatewayPki,
    receiver: FakeReceiver,
) -> None:
    body = secrets.token_bytes(64)
    other = envelope_json(
        transfer_key="site-node__video__other__processed_v1", plaintext_size=len(body)
    )

    response = _post(gateway_config, pki, body, **{"X-Hub-Media-Envelope": other})

    _assert_rejection(response, status=400, code="envelope_transfer_key_mismatch")
    assert receiver.requests == []
    wait_for_empty_staging(gateway_config.staging_dir)


def test_content_length_must_equal_envelope_plaintext_size(
    gateway: GatewayProcess,
    gateway_config: GatewayConfig,
    pki: GatewayPki,
    receiver: FakeReceiver,
) -> None:
    body = secrets.token_bytes(64)
    mismatched = envelope_json(transfer_key=TRANSFER_KEY, plaintext_size=len(body) + 1)

    response = _post(gateway_config, pki, body, **{"X-Hub-Media-Envelope": mismatched})

    _assert_rejection(response, status=400, code="ciphertext_size_mismatch")
    assert receiver.requests == []
    wait_for_empty_staging(gateway_config.staging_dir)


def test_upload_above_the_configured_limit_is_rejected(
    gateway: GatewayProcess,
    gateway_config: GatewayConfig,
    pki: GatewayPki,
    receiver: FakeReceiver,
) -> None:
    response = _post(
        gateway_config, pki, secrets.token_bytes(gateway_config.max_upload_bytes + 1)
    )

    _assert_rejection(response, status=413, code="upload_too_large")
    assert receiver.requests == []
    wait_for_empty_staging(gateway_config.staging_dir)


def test_missing_content_length_is_rejected(
    gateway: GatewayProcess,
    gateway_config: GatewayConfig,
    pki: GatewayPki,
    receiver: FakeReceiver,
) -> None:
    headers = upload_headers(
        envelope=envelope_json(transfer_key=TRANSFER_KEY, plaintext_size=64),
        content_length=64,
        ciphertext_sha256=ciphertext_digest(b"c" * 64),
    )
    del headers["Content-Length"]
    headers["Transfer-Encoding"] = "chunked"

    response = send(
        port=gateway_config.listen_port,
        context=client_context(pki, pki.client),
        path=MEDIA_PATH.format(transfer_key=TRANSFER_KEY),
        headers=headers,
        body=b"40\r\n" + b"c" * 64 + b"\r\n0\r\n\r\n",
    )

    _assert_rejection(response, status=411, code="content_length_required")
    assert receiver.requests == []
    wait_for_empty_staging(gateway_config.staging_dir)


# --------------------------------------------------------- ciphertext digest


@pytest.mark.parametrize(
    ("digest", "code"),
    [
        (None, "ciphertext_digest_invalid"),
        ("", "ciphertext_digest_invalid"),
        ("A" * 64, "ciphertext_digest_invalid"),
        ("a" * 63, "ciphertext_digest_invalid"),
        ("g" * 64, "ciphertext_digest_invalid"),
    ],
    ids=["missing", "empty", "uppercase", "short", "not_hex"],
)
def test_malformed_ciphertext_digest_is_rejected_before_staging(
    gateway: GatewayProcess,
    gateway_config: GatewayConfig,
    pki: GatewayPki,
    receiver: FakeReceiver,
    digest: str | None,
    code: str,
) -> None:
    body = secrets.token_bytes(64)
    headers = upload_headers(
        envelope=envelope_json(transfer_key=TRANSFER_KEY, plaintext_size=len(body)),
        content_length=len(body),
        ciphertext_sha256=digest,
    )

    response = send(
        port=gateway_config.listen_port,
        context=client_context(pki, pki.client),
        path=MEDIA_PATH.format(transfer_key=TRANSFER_KEY),
        headers=headers,
        body=body,
    )

    _assert_rejection(response, status=400, code=code)
    assert receiver.requests == []
    wait_for_empty_staging(gateway_config.staging_dir)


def test_uppercase_digest_of_the_right_body_is_still_rejected(
    gateway: GatewayProcess,
    gateway_config: GatewayConfig,
    pki: GatewayPki,
    receiver: FakeReceiver,
) -> None:
    body = secrets.token_bytes(64)

    response = _post(
        gateway_config,
        pki,
        body,
        **{CIPHERTEXT_DIGEST_HEADER: ciphertext_digest(body).upper()},
    )

    _assert_rejection(response, status=400, code="ciphertext_digest_invalid")
    assert receiver.requests == []


def test_ciphertext_differing_from_the_sender_digest_is_never_handed_off(
    gateway: GatewayProcess,
    gateway_config: GatewayConfig,
    pki: GatewayPki,
    receiver: FakeReceiver,
) -> None:
    body = secrets.token_bytes(4096)
    tampered = bytes([body[0] ^ 0x01]) + body[1:]

    response = _post(
        gateway_config,
        pki,
        tampered,
        **{CIPHERTEXT_DIGEST_HEADER: ciphertext_digest(body)},
    )

    _assert_rejection(response, status=400, code="ciphertext_digest_mismatch")
    assert receiver.requests == []
    wait_for_empty_staging(gateway_config.staging_dir)


# ------------------------------------------------------- failure cleanup


def test_interrupted_upload_leaves_no_staged_file(
    gateway: GatewayProcess,
    gateway_config: GatewayConfig,
    pki: GatewayPki,
    receiver: FakeReceiver,
) -> None:
    declared = 64 * 1024
    full_body = secrets.token_bytes(declared)
    send_truncated(
        port=gateway_config.listen_port,
        context=client_context(pki, pki.client),
        path=MEDIA_PATH.format(transfer_key=TRANSFER_KEY),
        headers=upload_headers(
            envelope=envelope_json(transfer_key=TRANSFER_KEY, plaintext_size=declared),
            content_length=declared,
            ciphertext_sha256=ciphertext_digest(full_body),
        ),
        partial_body=full_body[: declared // 2],
    )

    wait_for_empty_staging(gateway_config.staging_dir)
    assert receiver.requests == []


def test_unavailable_receiver_fails_closed_and_removes_the_staged_file(
    gateway: GatewayProcess,
    gateway_config: GatewayConfig,
    pki: GatewayPki,
    receiver: FakeReceiver,
) -> None:
    gateway_config.handoff_socket.unlink()

    response = _post(gateway_config, pki, secrets.token_bytes(256))

    _assert_rejection(response, status=502, code="receiver_unavailable")
    wait_for_empty_staging(gateway_config.staging_dir)


def test_receiver_server_error_is_not_reported_as_success(
    gateway: GatewayProcess,
    gateway_config: GatewayConfig,
    pki: GatewayPki,
    receiver: FakeReceiver,
) -> None:
    receiver.reply_status = 500
    receiver.reply_body = {"detail": "Internal error."}

    response = _post(gateway_config, pki, secrets.token_bytes(256))

    assert response.status == 500
    assert response.body == receiver.reply_body
    wait_for_empty_staging(gateway_config.staging_dir)


def test_concurrent_uploads_stage_to_distinct_files(
    gateway: GatewayProcess,
    gateway_config: GatewayConfig,
    pki: GatewayPki,
    receiver: FakeReceiver,
) -> None:
    keys = [f"site-node__video__{index}__processed_v1" for index in range(4)]
    bodies = {key: secrets.token_bytes(2048) for key in keys}

    def upload(key: str) -> UploadResponse:
        return _post(gateway_config, pki, bodies[key], transfer_key=key)

    with ThreadPoolExecutor(max_workers=len(keys)) as pool:
        responses = list(pool.map(upload, keys))

    assert [response.status for response in responses] == [200] * len(keys)
    by_key = {
        str(request.body["transfer_key"]): request for request in receiver.requests
    }
    assert set(by_key) == set(keys)
    assert len(
        {str(request.body["staged_name"]) for request in receiver.requests}
    ) == len(keys)
    for key, request in by_key.items():
        assert request.staged_bytes == bodies[key]
    wait_for_empty_staging(gateway_config.staging_dir)
