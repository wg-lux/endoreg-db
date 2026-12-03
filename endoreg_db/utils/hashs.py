from __future__ import annotations

import logging
from collections.abc import Buffer
from datetime import date, datetime
from pathlib import Path
from typing import BinaryIO, Literal
from uuid import UUID

from django.conf import settings
from django.db.models.fields.files import FieldFile

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.config.identity_hashing import (
    current_identity_keyring,
    validate_identity_salt,
)
from endoreg_db.config.secret_keyring import configured_master_keys
from endoreg_db.utils.rust_backend import stable_file_identity

logger = logging.getLogger(__name__)

type HubRecordKind = Literal[
    "patient", "examination", "authored_report", "source_document"
]


def get_bytes_hash(payload: Buffer) -> str:
    """Return an unkeyed SHA-256 digest of already serialized bytes.

    Callers own encoding and domain separation. Use get_file_hash for files
    and the keyed identity helpers below for patient or examiner identities.
    """
    return native.hash_bytes_sha256(payload)


def new_streaming_file_digest() -> native.StreamingSha256:
    """Create SHA-256 state for bounded readers already streaming a file."""
    return native.StreamingSha256()


def _get_active_salt_bytes(salt: bytes | str | None = None) -> bytes:
    """Resolve validated UTF-8 material or an enrolled historical generation."""
    ring = current_identity_keyring()
    if ring is not None:
        validate_identity_salt(ring.active)
    if salt is not None:
        candidate = salt.encode("utf-8") if isinstance(salt, str) else salt
        # Retained generations are read-only compatibility material, enrolled
        # through the private manifest rather than accepted as active settings.
        if ring is not None and candidate in ring.retiring:
            return candidate
        return validate_identity_salt(candidate).encode("utf-8")
    return validate_identity_salt(
        ring.active if ring is not None else getattr(settings, "DJANGO_SALT", None)
    ).encode("utf-8")


def get_identity_salt() -> str:
    """Retrieve validated identity salt string."""
    return _get_active_salt_bytes().decode("utf-8")


def _identity_digest(payload: Buffer, *, salt: bytes | str | None = None) -> bytes:
    return native.hmac_sha256_bytes(_get_active_salt_bytes(salt), payload)


def get_identity_hash(payload: Buffer, *, salt: bytes | str | None = None) -> str:
    """Hash a domain-separated identity payload with the validated identity salt."""
    return _identity_digest(payload, salt=salt).hex()


def get_center_key(center_identifier: str) -> str:
    """Resolve a Center instance by name or center_key and return its canonical center_key."""
    from endoreg_db.models.administration.center import Center

    center = Center.resolve_identity(center_identifier)
    if center is None or not center.center_key:
        raise ValueError(
            f"Could not resolve Center with identifier '{center_identifier}' to a valid center_key"
        )
    return str(center.center_key)


def get_identity_salt_fingerprint(salt: bytes | str | None = None) -> str:
    """Public fingerprint for verifying matching salt generations."""
    return get_identity_hash(b"endoreg-identity-salt-v1", salt=salt)


def encode_patient_identity(
    first_name: str,
    last_name: str,
    dob: date,
    center_key: str,
) -> bytes:
    """Canonical v1 JSON/UTF-8 payload; no case folding or Unicode normalization."""
    birthday = dob.date() if isinstance(dob, datetime) else dob
    return native.encode_patient_identity(
        first_name, last_name, birthday.isoformat(), center_key
    )


def encode_examiner_identity(
    first_name: str, last_name: str, center_identifier: str
) -> bytes:
    """Encode supplied examiner fields, including exact historical values."""
    return native.encode_examiner_identity(first_name, last_name, center_identifier)


def get_enrolled_examiner_fingerprint(
    first: str, last: str, center_identifier: str, *, salt: bytes
) -> str:
    """Verify a historical examiner tuple using the rotation workflow's enrolled salt."""
    payload = encode_examiner_identity(first, last, center_identifier)
    return native.hmac_sha256_bytes(salt, payload).hex()


def get_legacy_identity_hash(
    first: str,
    last: str,
    dob: date | None,
    center: str,
    examination: date | None,
    salt: bytes,
    *,
    double_hash: bool = True,
) -> str:
    """Calculate the historical hash for migration and compatibility resolution."""
    birthday = dob.strftime("%Y-%m-%d") if dob and dob != date(1900, 1, 1) else ""
    exam = examination.strftime("%Y-%m-%d") if examination else ""
    return native.hash_legacy_identity(
        first, last, birthday, center, exam, salt, double_hash
    )


def get_patient_identity_fingerprint(
    first_name: str,
    last_name: str,
    dob: date,
    center_key: str,
    *,
    salt: bytes | str | None = None,
) -> str:
    """HMAC-SHA-256 of an unambiguously encoded tuple, not unique human identity."""
    return get_identity_hash(
        encode_patient_identity(first_name, last_name, dob, center_key), salt=salt
    )


def calculate_patient_hash(
    first_name: str,
    last_name: str,
    dob: date,
    center_name: str | None = None,
    *,
    center_key: str | None = None,
    salt: bytes | str | None = None,
) -> str:
    """Calculate the modern deterministic HMAC identity hash for a patient."""
    resolved_key = (
        center_key.strip() if center_key else get_center_key(center_name or "")
    )
    return get_patient_identity_fingerprint(
        first_name=first_name,
        last_name=last_name,
        dob=dob,
        center_key=resolved_key,
        salt=salt,
    )


# Backwards compatibility alias for existing callers
get_patient_hash = calculate_patient_hash


def get_patient_examination_hash(
    first_name: str,
    last_name: str,
    dob: date,
    center_name: str | None = None,
    examination_date: date | None = None,
    *,
    center_key: str | None = None,
    salt: bytes | str | None = None,
) -> str:
    """Calculate a deterministic, collision-safe examination hash."""
    resolved_key = (
        center_key.strip() if center_key else get_center_key(center_name or "")
    )
    salt = _get_active_salt_bytes(salt)
    patient_fp = get_patient_identity_fingerprint(
        first_name=first_name,
        last_name=last_name,
        dob=dob,
        center_key=resolved_key,
        salt=salt,
    )
    exam_date_str = (
        examination_date.isoformat()
        if isinstance(examination_date, (date, datetime))
        else str(examination_date or "")
    )
    payload = native.encode_examination_identity(
        patient_fp, exam_date_str, resolved_key
    )
    return get_identity_hash(payload, salt=salt)


def get_examiner_hash(
    first_name: str,
    last_name: str,
    center_name: str | None = None,
    *,
    center_key: str | None = None,
    salt: bytes | str | None = None,
) -> str:
    """Calculate the deterministic HMAC identity hash for an examiner."""
    resolved_key = (
        center_key.strip() if center_key else get_center_key(center_name or "")
    )
    payload = encode_examiner_identity(
        first_name.strip(), last_name.strip(), resolved_key
    )
    return get_identity_hash(payload, salt=salt)


def _uuid8_from_digest(digest: bytes) -> UUID:
    return UUID(int=native.uuid8_int_from_digest(digest))


def get_patient_uuid(
    patient_hash: str, *, center_key: str, salt: bytes | str | None = None
) -> UUID:
    """Center-scoped, keyed UUIDv8 for new local patient identities.

    Exact nonblank legacy hash strings remain supported by the import facade.
    Persist the result once: rotation and historical aliases must not rekey rows.
    This is a pseudonym, not anonymous data or proof of a unique natural person.
    """
    payload = native.encode_patient_uuid_identity(patient_hash, center_key)
    return _uuid8_from_digest(_identity_digest(payload, salt=salt))


def get_hub_record_pseudonym(
    record_uuid: UUID,
    *,
    kind: HubRecordKind,
    hub_node_key: str,
    salt: bytes | str | None = None,
) -> UUID:
    """Hub-scoped UUIDv8 pseudonym; only the local identity salt relates it to the record.

    The local UUID never leaves the site. Repeated transfers of one record to one
    hub keep the same pseudonym, so follow-ups stay linkable at that hub, while
    pseudonyms for other hubs or salts are unlinkable without the salt.
    """
    payload = native.encode_hub_record_identity(kind, str(record_uuid), hub_node_key)
    return _uuid8_from_digest(_identity_digest(payload, salt=salt))


def get_file_hash(
    file: str | Path | FieldFile | tuple[BinaryIO, int] | None,
    *,
    snapshot_handles: tuple[BinaryIO, BinaryIO] | None = None,
    chunk_size: int = 1024 * 1024,
) -> str:
    """Hash local sources or stream authenticated plaintext from stored files."""
    if file is None:
        raise ValueError("HASH COULD NOT BE CREATED")
    if snapshot_handles is not None:
        source, destination = snapshot_handles
        ring = configured_master_keys()
        return native.copy_snapshot_and_hash(
            source.fileno(),
            destination.fileno(),
            chunk_size,
            list(ring.readers) if ring is not None else [],
        )
    if isinstance(file, tuple):
        source, size = file
        return _hash_open_file(source, size=size, chunk_size=chunk_size)
    storage = getattr(file, "storage", None)
    if storage is not None:
        from endoreg_db.utils.encryption.encrypted import (
            EncryptedStorage,
            LazyEncryptedStorage,
        )
        from endoreg_db.utils.storage_streaming import (
            field_file_size,
            iter_field_file_bytes,
        )

        if isinstance(storage, (EncryptedStorage, LazyEncryptedStorage)):
            name = getattr(file, "name", None)
            if not isinstance(name, str) or not name:
                raise ValueError("field_file.name must be a non-empty string")
            return storage.plaintext_sha256(name, chunk_size=chunk_size)

        digest = new_streaming_file_digest()
        size = field_file_size(file)
        if size < 0:
            raise ValueError("Stored file plaintext size must not be negative")
        consumed = 0
        if size > 0:
            for chunk in iter_field_file_bytes(
                file, start=0, end=size - 1, chunk_size=1024 * 1024
            ):
                consumed += len(chunk)
                if consumed > size:
                    raise ValueError(
                        "Stored file stream exceeds declared plaintext size"
                    )
                digest.update(chunk)
        if consumed != size or field_file_size(file) != size:
            raise ValueError(
                "Stored file plaintext size changed or stream is incomplete"
            )
        return digest.hexdigest()

    path = file if isinstance(file, (str, Path)) else getattr(file, "path", None)
    if not isinstance(path, (str, Path)):
        raise TypeError("Hash source must be a local path or stored file")
    hash_tuple = stable_file_identity(Path(path), chunk_size)
    if hash_tuple is not None:
        size = hash_tuple[0]
        hash_canonical = hash_tuple[2]
        logger.debug("Hash created for %s bytes", size)
        return hash_canonical
    raise ValueError("HASH COULD NOT BE CREATED")


def _hash_open_file(source: BinaryIO, *, size: int, chunk_size: int) -> str:
    """Hash a bounded, already-open binary file and restore its read position."""
    if size < 0 or chunk_size <= 0:
        raise ValueError("File size and chunk size must describe a bounded read")
    digest = new_streaming_file_digest()
    position = source.tell()
    try:
        remaining = size
        while remaining:
            data = source.read(min(remaining, chunk_size))
            if not data:
                raise ValueError("Opened file ended before its declared size")
            digest.update(data)
            remaining -= len(data)
        if source.read(1):
            raise ValueError("Opened file exceeded its declared size")
        return digest.hexdigest()
    finally:
        source.seek(position)
