from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings

from endoreg_db.config.identity_hashing import (
    load_identity_salt,
    validate_identity_salt,
)
from endoreg_db.utils.file_operations import atomic_write_file
from endoreg_db.utils.hashs import (
    calculate_patient_hash,
    encode_examiner_identity,
    encode_patient_identity,
    get_examiner_hash,
    get_identity_hash,
    get_identity_salt,
    get_identity_salt_fingerprint,
    get_legacy_identity_hash,
    get_patient_examination_hash,
    get_patient_identity_fingerprint,
)
from endoreg_db.utils.verify_salt import (
    validate_identity_salt as validate_salt_material,
)

pytestmark = pytest.mark.no_db


def test_identity_tuples_match_persisted_json_bytes_and_digests() -> None:
    def reference(fields: list[str]) -> bytes:
        return json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()

    first = '\u2003Ada\x00\x1f\u2028"\\\n姓\u2003'
    last = "\u001cLovelace\x7f\U0001f600"
    center = "  Centre\u0301 "
    offset = timezone(timedelta(hours=2))
    birthday = datetime(1980, 1, 2, 0, 30, tzinfo=offset)
    examination = datetime(2026, 2, 3, 23, 59, 2, 123456, tzinfo=offset)
    salt = bytes(range(32)).hex()

    patient = reference(
        [
            "patient-identity-v1",
            first.strip(),
            last.strip(),
            "1980-01-02",
            center.strip(),
        ]
    )
    assert encode_patient_identity(first, last, birthday, center) == patient
    patient_digest = hmac.new(salt.encode(), patient, hashlib.sha256).hexdigest()
    assert (
        get_patient_identity_fingerprint(first, last, birthday, center, salt=salt)
        == patient_digest
    )
    exam = reference(
        [
            "patient-examination-v1",
            patient_digest,
            examination.isoformat(),
            center.strip(),
        ]
    )
    assert (
        get_patient_examination_hash(
            first,
            last,
            birthday,
            center_key=center,
            examination_date=examination,
            salt=salt,
        )
        == hmac.new(salt.encode(), exam, hashlib.sha256).hexdigest()
    )

    assert encode_examiner_identity(first, last, center) == reference(
        ["examiner-identity-v1", first, last, center]
    )
    examiner = reference(
        ["examiner-identity-v1", first.strip(), last.strip(), center.strip()]
    )
    assert (
        get_examiner_hash(first, last, center_key=center, salt=salt)
        == hmac.new(salt.encode(), examiner, hashlib.sha256).hexdigest()
    )


def test_identity_encoding_rejects_surrogates_at_the_persisted_tuple_position() -> None:
    first = "É\ud800\ud801"
    with pytest.raises(UnicodeEncodeError) as legacy:
        json.dumps(
            ["patient-identity-v1", first, "B", "1980-01-02", "center"],
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
    with pytest.raises(UnicodeEncodeError) as native:
        encode_patient_identity(first, "B", date(1980, 1, 2), "center")
    assert native.value.args == legacy.value.args


@pytest.mark.parametrize("double_hash", [False, True])
@pytest.mark.parametrize("birthday", [None, date(1900, 1, 1), date(1980, 4, 5)])
def test_identity_recovery_preserves_historical_hash_bytes(
    birthday: date | None, double_hash: bool
) -> None:
    name = "Äda\\\u2003"
    last = "姓"
    center = " center "
    exam = date(2026, 10, 3)
    salt = b"retiring\x00salt"
    old_date = "1980-04-05" if birthday == date(1980, 4, 5) else ""
    old_payload = f"{name}{last}{old_date}{center}{old_date}2026-10-03".encode() + salt
    expected = hashlib.sha256(old_payload).hexdigest()
    if double_hash:
        expected = hashlib.sha256(expected.encode()).hexdigest()
    assert (
        get_legacy_identity_hash(
            name, last, birthday, center, exam, salt, double_hash=double_hash
        )
        == expected
    )


@pytest.mark.parametrize("source", ["inline", "file", "generated"])
def test_test_profile_identity_salt_across_processes(
    source: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for name in tuple(os.environ):
        if name.startswith("DJANGO_IDENTITY_") or name in {
            "DJANGO_SALT",
            "DJANGO_SALT_FILE",
        }:
            monkeypatch.delenv(name)
    monkeypatch.setenv("DJANGO_SETTINGS_MODULE", "endoreg_db.config.settings.test")
    salt = secrets.token_hex(32)
    if source == "inline":
        monkeypatch.setenv("DJANGO_SALT", salt)
    elif source == "file":
        path = atomic_write_file(
            destination=tmp_path / "salt", content=(salt.encode(),), file_mode=0o600
        )
        monkeypatch.setenv("DJANGO_SALT_FILE", str(path))
        monkeypatch.setenv("DJANGO_SALT", secrets.token_hex(32))
    script = """
from datetime import date
from endoreg_db.utils.hashs import get_patient_identity_fingerprint
print(get_patient_identity_fingerprint('Ada', 'Lovelace', date(1980, 12, 10), 'site-a'))
"""
    # A configured salt is proven stable by matching the in-process value from
    # one child; only the generated case needs two children to compare.
    hashes: list[str] = []
    for _ in range(2 if source == "generated" else 1):
        child = subprocess.run(
            [sys.executable, "-c", script],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert child.returncode == 0, child.stderr
        hashes.append(child.stdout.strip())
    assert all(len(value) == 64 for value in hashes)
    if source == "generated":
        assert hashes[0] != hashes[1]
    else:
        assert hashes[0] == get_patient_identity_fingerprint(
            "Ada", "Lovelace", date(1980, 12, 10), "site-a", salt=salt
        )


@pytest.mark.parametrize(
    "value", [None, "", "default_salt", " salt", "salt ", "a\nb", 12]
)
def test_invalid_identity_salts_fail_without_disclosing_values(value: object) -> None:
    with pytest.raises(ImproperlyConfigured):
        validate_identity_salt(value)


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (b"\xff", "Identity salt must be UTF-8 text or bytes."),
        (
            "\x1f" + bytes(range(32)).hex(),
            "Identity salt must be a single nonblank line.",
        ),
        (
            "SAmPle" + bytes(range(32)).hex(),
            "Identity salt contains a forbidden default or insecure placeholder pattern.",
        ),
        (
            bytes(range(32)).hex() + "f",
            "Identity salt contains malformed hex material.",
        ),
        (
            "ABCDEFGHIJKLMNOPQRSTUVWXYZ=abcdefghijklmnopq",
            "Identity salt contains malformed base64 material.",
        ),
        (
            bytes(32).hex(),
            "Identity salt lacks byte diversity: contains only 1 distinct byte values. A CSPRNG-generated key is required.",
        ),
        (
            (bytes(17) + bytes(range(1, 16))).hex(),
            "Identity salt failed entropy threshold (measured 2.83 bits/byte, minimum required: 3.50). Rejecting predictable or patterned key.",
        ),
    ],
)
def test_salt_policy_preserves_legacy_rejection(
    value: str | bytes, message: str
) -> None:
    with pytest.raises(ValueError) as raised:
        validate_salt_material(value)
    assert str(raised.value) == message


def test_salt_policy_preserves_raw_unicode_and_legacy_base64() -> None:
    raw = "Äéß-Öüç-åîØ-ÂñÚ-İĞЖ-¡Ñ¿-中文øß"
    # The last unused base64 bits are nonzero, which the legacy parser accepts.
    base64 = "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh9="
    for salt in (raw, base64, base64.removesuffix("=")):
        assert validate_salt_material(salt) == salt


def test_identity_hash_uses_current_typed_setting() -> None:
    args = ("Ada", "Lovelace", date(1980, 12, 10))
    with override_settings(DJANGO_SALT=secrets.token_hex(32)):
        first = calculate_patient_hash(*args, center_key="center")
        assert first == calculate_patient_hash(*args, center_key="center")
    with override_settings(DJANGO_SALT=secrets.token_hex(32)):
        assert calculate_patient_hash(*args, center_key="center") != first
    with override_settings(DJANGO_SALT=""):
        with pytest.raises(ImproperlyConfigured):
            calculate_patient_hash(*args, center_key="center")


def test_private_file_precedes_inline_salt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    salt = secrets.token_hex(32)
    path = atomic_write_file(
        destination=tmp_path / "salt",
        content=((salt + "\n").encode(),),
        file_mode=0o600,
    )
    monkeypatch.setenv("DJANGO_SALT_FILE", str(path))
    monkeypatch.setenv("DJANGO_SALT", "inline-test-salt")
    assert load_identity_salt(required=True, allow_inline=False) == salt


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o666])
def test_shared_salt_file_permissions_fail_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: int
) -> None:
    path = atomic_write_file(
        destination=tmp_path / "salt", content=(b"file-test-salt",), file_mode=mode
    )
    monkeypatch.setenv("DJANGO_SALT_FILE", str(path))
    monkeypatch.setenv("DJANGO_SALT", "inline-test-salt")
    with pytest.raises(ImproperlyConfigured, match="private"):
        load_identity_salt(required=True)


@pytest.mark.parametrize("payload", [b"", b"default_salt", b"\xff", b"x" * 4097])
def test_bad_salt_files_never_fall_back_to_inline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, payload: bytes
) -> None:
    path = atomic_write_file(
        destination=tmp_path / "salt", content=(payload,), file_mode=0o600
    )
    monkeypatch.setenv("DJANGO_SALT_FILE", str(path))
    monkeypatch.setenv("DJANGO_SALT", "inline-test-salt")
    with pytest.raises(ImproperlyConfigured):
        load_identity_salt(required=True)


def test_missing_salt_file_is_explicit_and_redacted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "secret-path"
    monkeypatch.setenv("DJANGO_SALT_FILE", str(path))
    monkeypatch.setenv("DJANGO_SALT", "inline-test-salt")
    with pytest.raises(ImproperlyConfigured) as raised:
        load_identity_salt(required=True)
    assert str(path) not in str(raised.value)
    assert "inline-test-salt" not in str(raised.value)


def test_production_requires_file_and_optional_config_does_not_invent_salt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DJANGO_SALT_FILE", raising=False)
    monkeypatch.setenv("DJANGO_SALT", "inline-test-salt")
    with pytest.raises(ImproperlyConfigured, match="DJANGO_SALT_FILE"):
        load_identity_salt(required=True, allow_inline=False)
    monkeypatch.delenv("DJANGO_SALT")
    assert load_identity_salt() == ""


@pytest.mark.parametrize("encoding", ["hex", "base64", "urlsafe"])
def test_validation_preserves_key_material(encoding: str) -> None:
    import base64

    raw = secrets.token_bytes(32)
    salt = (
        raw.hex()
        if encoding == "hex"
        else (
            base64.b64encode(raw)
            if encoding == "base64"
            else base64.urlsafe_b64encode(raw)
        ).decode()
    )
    assert validate_identity_salt(salt) == salt
    assert validate_identity_salt(salt.encode()) == salt
    assert validate_identity_salt(validate_identity_salt(salt)) == salt
    with override_settings(DJANGO_SALT=salt):
        assert get_identity_salt() == salt
        assert get_identity_salt_fingerprint() == get_identity_salt_fingerprint(
            salt.encode()
        )
        assert (
            get_identity_salt_fingerprint()
            == hmac.new(
                salt.encode(), b"endoreg-identity-salt-v1", hashlib.sha256
            ).hexdigest()
        )


def test_identity_hash_preserves_long_keys_and_contiguous_buffers() -> None:
    salt = bytes(range(64)).hex()
    payload = memoryview(bytearray(range(256))).cast("I", (8, 8))
    expected = hmac.new(salt.encode(), payload, hashlib.sha256).hexdigest()

    with override_settings(DJANGO_SALT=salt):
        assert get_identity_hash(payload) == expected
        assert get_identity_hash(payload, salt=salt.encode()) == expected


@pytest.mark.parametrize(
    "salt", ["default_salt", "a" * 64, "0123456789abcdef" * 4, b"short"]
)
def test_every_identity_helper_rejects_invalid_setting_and_explicit_salt(
    salt: str | bytes,
) -> None:
    from collections.abc import Callable

    calls: tuple[Callable[[str | bytes | None], str], ...] = (
        lambda candidate: calculate_patient_hash(
            "Ada", "Lovelace", date(1980, 1, 2), center_key="center", salt=candidate
        ),
        lambda candidate: get_patient_identity_fingerprint(
            "Ada", "Lovelace", date(1980, 1, 2), "center", salt=candidate
        ),
        lambda candidate: get_patient_examination_hash(
            "Ada", "Lovelace", date(1980, 1, 2), center_key="center", salt=candidate
        ),
        lambda candidate: get_examiner_hash(
            "Ada", "Lovelace", center_key="center", salt=candidate
        ),
        get_identity_salt_fingerprint,
    )
    with override_settings(DJANGO_SALT=salt):
        for call in calls:
            with pytest.raises(ImproperlyConfigured):
                call(None)
    with override_settings(DJANGO_SALT=secrets.token_hex(32)):
        for call in calls:
            with pytest.raises(ImproperlyConfigured):
                call(salt)


def test_keyring_validates_active_but_retains_enrolled_historical_material() -> None:
    from endoreg_db.config.identity_hashing import identity_keyring_snapshot
    from endoreg_db.config.secret_keyring import SecretKeyring

    old = b"default_salt"
    active = secrets.token_hex(32).encode()
    token = identity_keyring_snapshot.set(SecretKeyring(active, (old,)))
    try:
        assert get_identity_salt() == active.decode()
        assert get_identity_salt_fingerprint(old) != get_identity_salt_fingerprint()
    finally:
        identity_keyring_snapshot.reset(token)
    token = identity_keyring_snapshot.set(SecretKeyring(old))
    try:
        with pytest.raises(ImproperlyConfigured):
            get_identity_salt()
    finally:
        identity_keyring_snapshot.reset(token)


def test_rotation_fingerprint_honors_explicit_generation() -> None:
    from endoreg_db.services.secret_rotation.identity import (
        IdentitySource,
        identity_fingerprint,
    )

    source = IdentitySource(
        first_name="Ada", last_name="Lovelace", dob=date(1980, 1, 2)
    )
    old, active = secrets.token_hex(32), secrets.token_hex(32)
    with override_settings(DJANGO_SALT=active):
        assert identity_fingerprint(
            source, "center", old.encode()
        ) == get_patient_identity_fingerprint(
            source.first_name, source.last_name, source.dob, "center", salt=old
        )
        assert identity_fingerprint(
            source, "center", old.encode()
        ) != identity_fingerprint(source, "center")


def test_sensitive_meta_delegates_salt_without_changing_key_material() -> None:
    from endoreg_db.models import Center, SensitiveMeta

    center = Center(name="center", center_key="center")
    meta = SensitiveMeta(
        patient_first_name="Ada",
        patient_last_name="Lovelace",
        patient_dob=date(1980, 1, 2),
        examination_date=date(2026, 1, 2),
        center=center,
    )
    salt = secrets.token_hex(32)
    with override_settings(DJANGO_SALT=salt):
        assert meta.calculate_patient_hash() == meta.calculate_patient_hash(salt=salt)
        assert meta.get_patient_examination_hash() == meta.get_patient_examination_hash(
            salt=salt
        )
        assert meta.calculate_patient_hash() == calculate_patient_hash(
            "Ada", "Lovelace", date(1980, 1, 2), center_key="center", salt=salt
        )
        with pytest.raises(ImproperlyConfigured):
            meta.calculate_patient_hash(salt="default_salt")
        with pytest.raises(ImproperlyConfigured):
            meta.get_patient_examination_hash(salt="default_salt")


@pytest.mark.parametrize("salt", ["default_salt", "x" * 64])
def test_private_keyring_cannot_activate_weak_salt(tmp_path: Path, salt: str) -> None:
    import yaml

    from endoreg_db.config.secret_keyring import load_keyring

    secret = atomic_write_file(
        destination=tmp_path / "salt", content=[salt.encode()], file_mode=0o600
    )
    manifest = atomic_write_file(
        destination=tmp_path / "ring.yml",
        content=[
            yaml.safe_dump(
                {
                    "schema_version": 1,
                    "active": str(secret),
                    "allow_legacy_default_salt": True,
                }
            ).encode()
        ],
        file_mode=0o600,
    )
    with pytest.raises(ValueError):
        load_keyring(manifest, kind="identity")


@pytest.mark.parametrize("failure", ["wrong_center", "stale_generation", "missing"])
def test_settings_salt_rejects_mismatched_keyring_binding(
    failure: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import yaml

    salt = secrets.token_hex(32)
    secret = atomic_write_file(
        destination=tmp_path / "salt", content=[salt.encode()], file_mode=0o600
    )
    manifest = tmp_path / "ring.yml"
    if failure != "missing":
        atomic_write_file(
            destination=manifest,
            content=[
                yaml.safe_dump(
                    {
                        "schema_version": 1,
                        "active": str(secret),
                        "center_id": (
                            "other-center" if failure == "wrong_center" else "center"
                        ),
                        "generation": 1 if failure == "stale_generation" else 2,
                    }
                ).encode()
            ],
            file_mode=0o600,
        )
    monkeypatch.setenv("DJANGO_IDENTITY_SALT_KEYRING_FILE", str(manifest))
    monkeypatch.setenv("DJANGO_IDENTITY_CENTER_ID", "center")
    monkeypatch.setenv("DJANGO_IDENTITY_SALT_GENERATION", "2")
    monkeypatch.delenv("DJANGO_IDENTITY_SALT_DELIVERY", raising=False)
    monkeypatch.delenv("DJANGO_IDENTITY_SALT_BUNDLE", raising=False)

    with pytest.raises(ImproperlyConfigured) as raised:
        load_identity_salt(required=True, allow_inline=False)

    assert salt not in str(raised.value)
    assert raised.value.__cause__ is None
