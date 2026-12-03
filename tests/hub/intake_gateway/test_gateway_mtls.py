"""Client certificates are verified by the gateway itself.

Criteria ``gateway_mtls_intake`` and ``gateway_fail_closed``. The certificate's
common name is the site node key; it must match both the request header and
the envelope before the body is read.
"""

from __future__ import annotations

import http.client
import ssl

import pytest

from tests.hub.intake_gateway.gateway_harness import (
    GATEWAY_REJECTION_PHASE,
    MEDIA_PATH,
    NODE_KEY,
    FakeReceiver,
    GatewayConfig,
    GatewayPki,
    GatewayProcess,
    UploadResponse,
    ciphertext_digest,
    client_context,
    envelope_json,
    send,
    upload_headers,
    wait_for_empty_staging,
)

TRANSFER_KEY = "site-node__video__abc__processed_v1"
BODY = b"c" * 64

_TLS_REFUSAL = (
    ssl.SSLError,
    ConnectionResetError,
    BrokenPipeError,
    http.client.RemoteDisconnected,
)


def _upload(
    gateway_config: GatewayConfig, context: ssl.SSLContext, **header_overrides: str
) -> UploadResponse:
    headers = upload_headers(
        envelope=envelope_json(transfer_key=TRANSFER_KEY, plaintext_size=len(BODY)),
        content_length=len(BODY),
        ciphertext_sha256=ciphertext_digest(BODY),
    )
    headers.update(header_overrides)
    return send(
        port=gateway_config.listen_port,
        context=context,
        path=MEDIA_PATH.format(transfer_key=TRANSFER_KEY),
        headers=headers,
        body=BODY,
    )


def test_connection_without_client_certificate_is_refused(
    gateway: GatewayProcess,
    gateway_config: GatewayConfig,
    pki: GatewayPki,
    receiver: FakeReceiver,
) -> None:
    with pytest.raises(_TLS_REFUSAL):
        _upload(gateway_config, client_context(pki, None))
    assert receiver.requests == []
    wait_for_empty_staging(gateway_config.staging_dir)


def test_certificate_from_another_ca_is_refused(
    gateway: GatewayProcess,
    gateway_config: GatewayConfig,
    pki: GatewayPki,
    receiver: FakeReceiver,
) -> None:
    with pytest.raises(_TLS_REFUSAL):
        _upload(gateway_config, client_context(pki, pki.foreign_client))
    assert receiver.requests == []
    wait_for_empty_staging(gateway_config.staging_dir)


def test_certificate_must_match_node_key_header(
    gateway: GatewayProcess,
    gateway_config: GatewayConfig,
    pki: GatewayPki,
    receiver: FakeReceiver,
) -> None:
    response = _upload(gateway_config, client_context(pki, pki.other_node_client))

    assert response.status == 403
    assert response.body["rejection_code"] == "node_identity_mismatch"
    assert response.body["rejection_phase"] == GATEWAY_REJECTION_PHASE
    assert receiver.requests == []
    wait_for_empty_staging(gateway_config.staging_dir)


def test_envelope_source_node_must_match_certificate(
    gateway: GatewayProcess,
    gateway_config: GatewayConfig,
    pki: GatewayPki,
    receiver: FakeReceiver,
) -> None:
    foreign_envelope = envelope_json(
        transfer_key=TRANSFER_KEY,
        plaintext_size=len(BODY),
        source_node_key="other-node",
    )

    response = _upload(
        gateway_config,
        client_context(pki, pki.client),
        **{"X-Hub-Media-Envelope": foreign_envelope},
    )

    assert response.status == 403
    assert response.body["rejection_code"] == "envelope_source_node_mismatch"
    assert receiver.requests == []
    wait_for_empty_staging(gateway_config.staging_dir)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/media/hub/transfers/"),
        ("GET", f"/api/media/hub/transfers/{TRANSFER_KEY}/status/"),
        ("GET", MEDIA_PATH.format(transfer_key=TRANSFER_KEY)),
        ("POST", f"/api/media/hub/transfers/{TRANSFER_KEY}/media/staged/"),
        ("POST", "/admin/"),
    ],
)
def test_gateway_serves_only_the_media_upload_route(
    gateway: GatewayProcess,
    gateway_config: GatewayConfig,
    pki: GatewayPki,
    receiver: FakeReceiver,
    method: str,
    path: str,
) -> None:
    response = send(
        port=gateway_config.listen_port,
        context=client_context(pki, pki.client),
        path=path,
        headers={"X-Network-Node-Key": NODE_KEY, "Content-Length": "0"},
        body=b"",
        method=method,
    )

    assert response.status in {404, 405}
    assert receiver.requests == []
