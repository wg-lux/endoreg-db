"""Fail-closed receiver boundary for site-to-hub media envelopes."""

from __future__ import annotations

from endoreg_db.utils.hashs import get_bytes_hash, get_file_hash

import base64
import hashlib
import io
import uuid
from collections.abc import Buffer, Generator, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Literal, cast

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.conf import settings
from lx_dtypes.models.contracts.hub_media_envelope import HubMediaEnvelopeMetadata
from lx_dtypes.models.contracts.json_types import JsonObject

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.models.hub.transfer_job import TransferJob
from endoreg_db.utils.file_operations import (
    atomic_handoff_file,
    safe_unlink_file,
)
from endoreg_db.utils.paths import get_runtime_paths

_CHUNK_SIZE = 1024 * 1024
_WRAP_INFO = b"lx-hub-media-envelope-wrap-v1"


HubMediaEnvelopeRejectionCode = Literal[
    "ciphertext_digest_mismatch",
    "ciphertext_size_mismatch",
    "envelope_identity_mismatch",
    "envelope_metadata_invalid",
    "envelope_payload_authentication_failed",
    "envelope_plaintext_integrity_mismatch",
    "envelope_stream_incomplete",
    "recipient_key_authentication_failed",
    "recipient_key_configuration_invalid",
    "recipient_key_unavailable",
    "replay_conflict",
]
HubMediaEnvelopeRejectionPhase = Literal[
    "ciphertext_staging",
    "envelope_identity",
    "envelope_metadata",
    "payload_authentication",
    "plaintext_integrity",
    "recipient_key_configuration",
    "recipient_key_unwrap",
    "replay_validation",
]


class HubMediaEnvelopeError(ValueError):
    """An inbound envelope failed identity, key, or integrity validation."""

    def __init__(
        self,
        message: str,
        *,
        rejection_code: HubMediaEnvelopeRejectionCode = "envelope_metadata_invalid",
        rejection_phase: HubMediaEnvelopeRejectionPhase = "envelope_metadata",
    ) -> None:
        super().__init__(message)
        self.rejection_code = rejection_code
        self.rejection_phase = rejection_phase


class HubMediaEnvelopeReplayConflict(HubMediaEnvelopeError):
    """An applied transfer received a different envelope or ciphertext."""

    def __init__(self, message: str) -> None:
        super().__init__(
            message,
            rejection_code="replay_conflict",
            rejection_phase="replay_validation",
        )


def _decode_base64url(value: str, *, expected_size: int, field_name: str) -> bytes:
    try:
        decoded = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (TypeError, ValueError) as exc:
        raise HubMediaEnvelopeError(f"{field_name} must be base64url encoded") from exc
    if len(decoded) != expected_size:
        raise HubMediaEnvelopeError(
            f"{field_name} must decode to exactly {expected_size} bytes"
        )
    return decoded


def _private_key_identifier(private_key: X25519PrivateKey) -> str:
    public_bytes = private_key.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    return get_bytes_hash(public_bytes)


def _load_recipient_private_key(path: Path) -> X25519PrivateKey:
    require_root_owner = bool(
        getattr(
            settings,
            "ENDOREG_HUB_TRANSFER_REQUIRE_ROOT_OWNED_PRIVATE_KEYS",
            True,
        )
    )
    try:
        key_bytes = native.read_hub_envelope_recipient_key(path, require_root_owner)
    except native.NativeValidationError as exc:
        raise HubMediaEnvelopeError(
            str(exc),
            rejection_code="recipient_key_configuration_invalid",
            rejection_phase="recipient_key_configuration",
        ) from exc
    try:
        key = serialization.load_pem_private_key(key_bytes, password=None)
    except (TypeError, ValueError) as exc:
        raise HubMediaEnvelopeError(
            "Hub envelope private key is invalid",
            rejection_code="recipient_key_configuration_invalid",
            rejection_phase="recipient_key_configuration",
        ) from exc
    if not isinstance(key, X25519PrivateKey):
        raise HubMediaEnvelopeError(
            "Hub envelope private key must use X25519",
            rejection_code="recipient_key_configuration_invalid",
            rejection_phase="recipient_key_configuration",
        )
    return key


def _configured_recipient_private_keys() -> dict[str, X25519PrivateKey]:
    configured = cast(
        Sequence[str | Path],
        getattr(settings, "ENDOREG_HUB_TRANSFER_RECIPIENT_PRIVATE_KEY_FILES", ()),
    )
    if not configured:
        raise HubMediaEnvelopeError(
            "Hub media envelope recipient private key files are not configured",
            rejection_code="recipient_key_configuration_invalid",
            rejection_phase="recipient_key_configuration",
        )
    keyring: dict[str, X25519PrivateKey] = {}
    for configured_path in configured:
        private_key = _load_recipient_private_key(Path(configured_path))
        key_identifier = _private_key_identifier(private_key)
        if key_identifier in keyring:
            raise HubMediaEnvelopeError(
                "Hub envelope recipient key identifiers must be unique",
                rejection_code="recipient_key_configuration_invalid",
                rejection_phase="recipient_key_configuration",
            )
        keyring[key_identifier] = private_key
    return keyring


def _expected_processed_media_hash(transfer_job: TransferJob) -> str:
    resource_rows = cast(JsonObject, transfer_job.resource_rows)
    if transfer_job.resource_kind == TransferJob.ResourceKind.VIDEO.value:
        video_file = resource_rows.get("video_file")
        return (
            str(video_file.get("processed_video_hash") or "").strip()
            if isinstance(video_file, dict)
            else ""
        )
    raw_pdf_state = resource_rows.get("raw_pdf_state")
    return (
        str(raw_pdf_state.get("processed_file_sha256") or "").strip()
        if isinstance(raw_pdf_state, dict)
        else ""
    )


def validate_envelope_identity(
    metadata: HubMediaEnvelopeMetadata,
    *,
    transfer_job: TransferJob,
    media_role: str,
) -> None:
    source_center = transfer_job.source_center
    expected_processed_hash = _expected_processed_media_hash(transfer_job)
    expected = {
        "transfer_key": transfer_job.transfer_key,
        "source_node_key": transfer_job.source_node.node_key,
        "target_node_key": transfer_job.target_node.node_key,
        "source_center_key": (
            source_center.center_key if source_center is not None else ""
        ),
        "resource_kind": transfer_job.resource_kind,
        "resource_hash": transfer_job.resource_hash,
        "processed_media_hash": expected_processed_hash,
        "transfer_mode": transfer_job.transfer_mode,
        "media_role": media_role,
        "plaintext_sha256": expected_processed_hash,
    }
    mismatches = [
        field_name
        for field_name, expected_value in expected.items()
        if not expected_value
        or str(getattr(metadata, field_name, "") or "") != str(expected_value)
    ]
    if mismatches:
        raise HubMediaEnvelopeError(
            "Hub media envelope identity mismatch for: "
            + ", ".join(sorted(mismatches)),
            rejection_code="envelope_identity_mismatch",
            rejection_phase="envelope_identity",
        )


class _AuthenticatedEnvelopeReader(io.RawIOBase):
    def __init__(
        self,
        *,
        ciphertext_source: BinaryIO,
        data_encryption_key: bytes,
        metadata: HubMediaEnvelopeMetadata,
    ) -> None:
        super().__init__()
        self._source = ciphertext_source
        self._metadata = metadata
        self._decryptor = Cipher(
            algorithms.AES(data_encryption_key),
            modes.GCM(
                _decode_base64url(
                    metadata.payload_nonce,
                    expected_size=12,
                    field_name="payload_nonce",
                ),
                _decode_base64url(
                    metadata.payload_tag,
                    expected_size=16,
                    field_name="payload_tag",
                ),
            ),
        ).decryptor()
        self._decryptor.authenticate_additional_data(metadata.authenticated_data())
        self._pending = bytearray()
        self._plaintext_digest = hashlib.sha256()
        self._plaintext_size = 0
        self._finalized = False
        self.verified = False

    def readable(self) -> bool:
        return True

    def _observe_plaintext(self, plaintext: bytes) -> None:
        self._plaintext_digest.update(plaintext)
        self._plaintext_size += len(plaintext)
        self._pending.extend(plaintext)

    def _read_next(self) -> None:
        ciphertext = self._source.read(_CHUNK_SIZE)
        if ciphertext:
            self._observe_plaintext(self._decryptor.update(ciphertext))
            return
        try:
            self._observe_plaintext(self._decryptor.finalize())
        except InvalidTag as exc:
            raise HubMediaEnvelopeError(
                "Hub media envelope authentication failed",
                rejection_code="envelope_payload_authentication_failed",
                rejection_phase="payload_authentication",
            ) from exc
        self._finalized = True
        if (
            self._plaintext_size != self._metadata.plaintext_size
            or self._plaintext_digest.hexdigest() != self._metadata.plaintext_sha256
        ):
            raise HubMediaEnvelopeError(
                "Hub media envelope plaintext digest or size mismatch",
                rejection_code="envelope_plaintext_integrity_mismatch",
                rejection_phase="plaintext_integrity",
            )
        self.verified = True

    def readinto(self, buffer: Buffer) -> int:
        buffer_view = memoryview(buffer)
        requested = buffer_view.nbytes
        while len(self._pending) < requested and not self._finalized:
            self._read_next()
        count = min(requested, len(self._pending))
        if count:
            buffer_view[:count] = self._pending[:count]
            del self._pending[:count]
        return count


@dataclass
class PreparedInboundHubEnvelope:
    metadata: HubMediaEnvelopeMetadata
    plaintext_stream: BinaryIO
    ciphertext_sha256: str
    ciphertext_size: int
    envelope_fingerprint_sha256: str
    receiver_node_key: str
    _reader: _AuthenticatedEnvelopeReader
    replay_accepted: bool = False

    def require_verified(self) -> None:
        if not self._reader.verified and not self.replay_accepted:
            raise HubMediaEnvelopeError(
                "Hub media envelope plaintext stream was not fully authenticated",
                rejection_code="envelope_stream_incomplete",
                rejection_phase="payload_authentication",
            )

    def accept_exact_replay(self) -> None:
        self.replay_accepted = True


def derive_hub_media_wrapping_key(
    *, private_key: X25519PrivateKey, peer_key: X25519PublicKey, wrap_salt: bytes
) -> bytes:
    """Derive the v1 wrapping key on either side of a hub media transfer."""
    if len(wrap_salt) != 16:
        raise ValueError("Hub media envelope v1 requires a 16-byte wrap salt")
    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=wrap_salt, info=_WRAP_INFO
    ).derive(private_key.exchange(peer_key))


def _unwrap_data_encryption_key(
    metadata: HubMediaEnvelopeMetadata,
) -> bytes:
    keyring = _configured_recipient_private_keys()
    private_key = keyring.get(metadata.recipient_key_id)
    if private_key is None:
        raise HubMediaEnvelopeError(
            "Hub media envelope recipient key is not available on this receiver",
            rejection_code="recipient_key_unavailable",
            rejection_phase="recipient_key_unwrap",
        )
    ephemeral_public_key = X25519PublicKey.from_public_bytes(
        _decode_base64url(
            metadata.ephemeral_public_key,
            expected_size=32,
            field_name="ephemeral_public_key",
        )
    )
    wrapping_key = derive_hub_media_wrapping_key(
        private_key=private_key,
        peer_key=ephemeral_public_key,
        wrap_salt=_decode_base64url(
            metadata.wrap_salt,
            expected_size=16,
            field_name="wrap_salt",
        ),
    )
    try:
        data_encryption_key = AESGCM(wrapping_key).decrypt(
            _decode_base64url(
                metadata.wrap_nonce,
                expected_size=12,
                field_name="wrap_nonce",
            ),
            _decode_base64url(
                metadata.wrapped_data_encryption_key,
                expected_size=48,
                field_name="wrapped_data_encryption_key",
            ),
            metadata.authenticated_data(),
        )
    except InvalidTag as exc:
        raise HubMediaEnvelopeError(
            "Hub media envelope data-encryption key authentication failed",
            rejection_code="recipient_key_authentication_failed",
            rejection_phase="recipient_key_unwrap",
        ) from exc
    if len(data_encryption_key) != 32:
        raise HubMediaEnvelopeError(
            "Hub media envelope data-encryption key has an invalid length",
            rejection_code="recipient_key_authentication_failed",
            rejection_phase="recipient_key_unwrap",
        )
    return data_encryption_key


def _ciphertext_chunks(ciphertext_stream: BinaryIO) -> Iterator[bytes]:
    while True:
        chunk = ciphertext_stream.read(_CHUNK_SIZE)
        if not chunk:
            return
        yield bytes(chunk)


@contextmanager
def prepare_inbound_hub_envelope(
    *,
    transfer_job: TransferJob,
    ciphertext_stream: BinaryIO,
    ciphertext_size: int,
    envelope_json: str,
    media_role: str,
    staged_ciphertext_sha256: str | None = None,
) -> Generator[PreparedInboundHubEnvelope]:
    try:
        metadata = HubMediaEnvelopeMetadata.model_validate_json(envelope_json)
    except ValueError as exc:
        raise HubMediaEnvelopeError("Hub media envelope metadata is invalid") from exc
    validate_envelope_identity(
        metadata,
        transfer_job=transfer_job,
        media_role=media_role,
    )
    if ciphertext_size <= 0 or ciphertext_size != metadata.plaintext_size:
        raise HubMediaEnvelopeError(
            "Hub media envelope ciphertext size does not match declared plaintext size",
            rejection_code="ciphertext_size_mismatch",
            rejection_phase="ciphertext_staging",
        )

    with ExitStack() as stack:
        if staged_ciphertext_sha256 is None:
            destination = (
                get_runtime_paths().transcoding
                / f"hub-envelope-{uuid.uuid4().hex}.ciphertext"
            )
            atomic_handoff_file(
                destination=destination,
                content=_ciphertext_chunks(ciphertext_stream),
                required_bytes=ciphertext_size,
                file_mode=0o600,
                dir_mode=0o700,
            )
            stack.callback(safe_unlink_file, destination, missing_ok=True)
            ciphertext_sha256 = get_file_hash(destination)
            source = stack.enter_context(destination.open("rb"))
        else:
            source = ciphertext_stream
            ciphertext_sha256 = get_file_hash((source, ciphertext_size))
            if ciphertext_sha256 != staged_ciphertext_sha256:
                raise HubMediaEnvelopeError(
                    "Gateway stage ciphertext digest mismatch",
                    rejection_code="ciphertext_digest_mismatch",
                    rejection_phase="ciphertext_staging",
                )
        data_encryption_key = _unwrap_data_encryption_key(metadata)
        reader = _AuthenticatedEnvelopeReader(
            ciphertext_source=source,
            data_encryption_key=data_encryption_key,
            metadata=metadata,
        )
        buffered_reader = stack.enter_context(
            io.BufferedReader(reader, buffer_size=_CHUNK_SIZE)
        )
        prepared = PreparedInboundHubEnvelope(
            metadata=metadata,
            plaintext_stream=buffered_reader,
            ciphertext_sha256=ciphertext_sha256,
            ciphertext_size=ciphertext_size,
            envelope_fingerprint_sha256=metadata.envelope_fingerprint_sha256(),
            receiver_node_key=transfer_job.target_node.node_key,
            _reader=reader,
        )
        yield prepared
        prepared.require_verified()


__all__ = [
    "HubMediaEnvelopeError",
    "HubMediaEnvelopeRejectionCode",
    "HubMediaEnvelopeRejectionPhase",
    "HubMediaEnvelopeReplayConflict",
    "PreparedInboundHubEnvelope",
    "derive_hub_media_wrapping_key",
    "prepare_inbound_hub_envelope",
    "validate_envelope_identity",
]
