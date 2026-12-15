"""Envelope parity cases shared by the Python contract and the Rust gateway.

The gateway parses ``X-Hub-Media-Envelope`` in Rust. Its verdict must equal
``lx_dtypes`` ``HubMediaEnvelopeMetadata.model_validate_json`` for every case
here. ``rust/endoreg_hub_gateway/tests/envelope_parity.rs`` checks each
committed case against ``EnvelopeValidator`` and
``test_gateway_envelope_parity.py`` sends it through the running gateway; the
drift test in ``test_envelope_parity_fixture.py`` fails
when lx_dtypes changes a verdict.

Regenerate after an intentional contract change:

    .devenv/state/venv/bin/python -m tests.hub.intake_gateway.envelope_cases --write
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import TypedDict

from lx_dtypes.models.contracts.hub_media_envelope import HubMediaEnvelopeMetadata
from pydantic import ValidationError

REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
FIXTURE_DIR = REPOSITORY_ROOT / "rust" / "endoreg_hub_gateway" / "tests" / "fixtures"
VALID_FIXTURE = FIXTURE_DIR / "envelope_valid.json"
CASES_FIXTURE = FIXTURE_DIR / "envelope_cases.json"

REQUIRED_FIELDS = (
    "transfer_key",
    "source_node_key",
    "source_center_key",
    "target_node_key",
    "resource_kind",
    "resource_hash",
    "processed_media_hash",
    "plaintext_sha256",
    "plaintext_size",
    "recipient_key_id",
    "ephemeral_public_key",
    "wrap_salt",
    "wrap_nonce",
    "wrapped_data_encryption_key",
    "payload_nonce",
    "payload_tag",
)
DEFAULTED_FIELDS = ("contract_version", "profile", "transfer_mode", "media_role")
BASE64URL_FIELDS = (
    "ephemeral_public_key",
    "wrap_salt",
    "wrap_nonce",
    "wrapped_data_encryption_key",
    "payload_nonce",
    "payload_tag",
)


class EnvelopeCase(TypedDict):
    name: str
    raw: str
    valid: bool


def _base() -> dict[str, object]:
    return json.loads(VALID_FIXTURE.read_text(encoding="utf-8"))


def _with(**changes: object) -> dict[str, object]:
    value = _base()
    value.update(changes)
    return value


def _without(field: str) -> dict[str, object]:
    value = _base()
    del value[field]
    return value


def _flip_padding_bits(encoded: str) -> str:
    """Return a non-canonical encoding of the same bytes (unused low bits set)."""
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    last = alphabet.index(encoded[-1])
    return encoded[:-1] + alphabet[last | 1 if last % 2 == 0 else last]


def _candidates() -> list[tuple[str, object]]:
    base = _base()
    digest = str(base["plaintext_sha256"])
    cases: list[tuple[str, object]] = [("valid", base)]
    cases += [(f"missing_{field}", _without(field)) for field in REQUIRED_FIELDS]
    cases += [
        (f"default_{field}_omitted", _without(field)) for field in DEFAULTED_FIELDS
    ]
    cases += [
        ("extra_field", _with(unexpected="x")),
        ("null_transfer_key", _with(transfer_key=None)),
        ("size_as_string", _with(plaintext_size="4096")),
        ("size_as_float", _with(plaintext_size=4096.0)),
        ("size_as_bool", _with(plaintext_size=True)),
        ("size_zero", _with(plaintext_size=0)),
        ("size_negative", _with(plaintext_size=-1)),
        ("size_large", _with(plaintext_size=50 * 1024**3)),
        ("contract_version_other", _with(contract_version="hub_media_envelope_v2")),
        ("profile_other", _with(profile="x25519-aes128")),
        ("resource_kind_report", _with(resource_kind="report")),
        ("resource_kind_other", _with(resource_kind="image")),
        ("media_role_raw", _with(media_role="raw")),
        ("transfer_mode_other", _with(transfer_mode="metadata_only")),
        ("transfer_key_leading_dash", _with(transfer_key="-bad")),
        ("transfer_key_space", _with(transfer_key="a b")),
        ("transfer_key_slash", _with(transfer_key="a/b")),
        ("transfer_key_empty", _with(transfer_key="")),
        ("transfer_key_allowed_punctuation", _with(transfer_key="a._:-b")),
        ("transfer_key_255", _with(transfer_key="a" * 255)),
        ("transfer_key_256", _with(transfer_key="a" * 256)),
        ("source_node_key_253", _with(source_node_key="a" * 253)),
        ("source_node_key_254", _with(source_node_key="a" * 254)),
        ("target_node_key_254", _with(target_node_key="a" * 254)),
        ("source_center_key_256", _with(source_center_key="a" * 256)),
        ("transfer_key_non_ascii", _with(transfer_key="aé")),
        ("resource_hash_space", _with(resource_hash="a b")),
        ("resource_hash_symbols", _with(resource_hash="sha256:ab/cd+ef")),
        ("resource_hash_256", _with(resource_hash="a" * 256)),
        (
            "plaintext_sha256_uppercase",
            _with(plaintext_sha256=digest.upper(), processed_media_hash=digest.upper()),
        ),
        (
            "plaintext_sha256_short",
            _with(plaintext_sha256=digest[:-1], processed_media_hash=digest[:-1]),
        ),
        ("processed_hash_mismatch", _with(processed_media_hash="0" * 64)),
        ("recipient_key_id_not_hex", _with(recipient_key_id="z" * 64)),
    ]
    for field in BASE64URL_FIELDS:
        encoded = str(base[field])
        cases += [
            (f"{field}_padded", _with(**{field: encoded + "="})),
            (f"{field}_standard_alphabet", _with(**{field: "+" + encoded[1:]})),
            (f"{field}_too_short", _with(**{field: encoded[:-4]})),
        ]
        # Only lengths that are not a multiple of three bytes have spare bits.
        if len(encoded) % 4:
            cases.append(
                (
                    f"{field}_non_canonical",
                    _with(**{field: _flip_padding_bits(encoded)}),
                )
            )
    cases += [
        ("not_an_object", [base]),
        ("not_json", "{not json"),
    ]
    return cases


def build_cases() -> list[EnvelopeCase]:
    results: list[EnvelopeCase] = []
    for name, value in _candidates():
        raw = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        try:
            HubMediaEnvelopeMetadata.model_validate_json(raw)
        except ValidationError:
            valid = False
        else:
            valid = True
        results.append({"name": name, "raw": raw, "valid": valid})
    return results


def write_cases() -> None:
    CASES_FIXTURE.write_text(
        json.dumps(build_cases(), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write", action="store_true", help="Regenerate the committed fixture."
    )
    if parser.parse_args().write:
        write_cases()
    else:
        print(json.dumps(build_cases(), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
