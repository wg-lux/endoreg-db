"""Private, reloadable key-file manifests for explicitly staged rotations."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, cast
from collections.abc import Callable

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from django.views.decorators.debug import sensitive_variables

from endoreg_db import endoreg_rust_backend as native


class KeyringManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: int = Field(strict=True, ge=1, le=1)
    active: Path
    retiring: tuple[Path, ...] = Field(default=())
    allow_legacy_default_salt: bool = Field(default=False, strict=True)
    center_id: str | None = Field(
        default=None,
        strict=True,
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$",
    )
    generation: int | None = Field(default=None, strict=True, gt=0)

    @model_validator(mode="after")
    def paired_identity_metadata(self) -> KeyringManifest:
        if (self.center_id is None) != (self.generation is None):
            raise ValueError(
                "Identity center and generation metadata must be supplied together"
            )
        return self


@dataclass(frozen=True)
class SecretKeyring:
    active: bytes = field(repr=False)
    retiring: tuple[bytes, ...] = field(default=(), repr=False)
    center_id: str | None = None
    generation: int | None = None

    @property
    def readers(self) -> tuple[bytes, ...]:
        return (self.active, *self.retiring)


class IdentitySaltBundle(BaseModel):
    """The authoritative center bundle, delivered only in process memory."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    schema_version: int = Field(strict=True, ge=1, le=1)
    center_id: str = Field(
        strict=True,
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$",
    )
    generation: int = Field(strict=True, gt=0)
    active: str = Field(strict=True, repr=False, exclude=True)
    retiring: list[str] = Field(repr=False, exclude=True, strict=True)
    allow_legacy_default_salt: bool = Field(strict=True)


def _unique_json_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate identity bundle field")
        result[key] = value
    return result


@sensitive_variables()
def load_identity_bundle(payload: str) -> SecretKeyring:
    """Validate an injected bundle without opening or creating secret files."""
    from endoreg_db.utils.verify_salt import validate_identity_salt

    try:
        if not payload or len(payload.encode("utf-8")) > 65536:
            raise ValueError("Invalid bundle size")
        bundle = IdentitySaltBundle.model_validate(
            json.loads(payload, object_pairs_hook=_unique_json_fields), strict=True
        )
        active = validate_identity_salt(bundle.active).encode("utf-8")
        retiring = tuple(
            validate_salt_material(
                value, allow_legacy=bundle.allow_legacy_default_salt
            ).encode("utf-8")
            for value in bundle.retiring
        )
        if not native.keyring_material_is_unique((active, *retiring)):
            raise ValueError("Duplicate identity generations")
    except (ValueError, UnicodeError):
        raise ValueError("Invalid injected identity salt bundle") from None
    return SecretKeyring(active, retiring, bundle.center_id, bundle.generation)


def read_private_file(path: Path, *, limit: int = 65536) -> bytes:
    """Reject links, devices, oversized files, and group/world-readable secrets."""
    return native.read_private_keyring_file(path, limit)


def validate_secret_line(value: str) -> str:
    native.validate_keyring_secret_line(value)
    return value


def read_secret_line(path: Path) -> str:
    """Read one UTF-8 secret line without normalizing its secret material."""
    return native.decode_keyring_secret_line(read_private_file(path, limit=4096))


def validate_salt_material(value: str, *, allow_legacy: bool = False) -> str:
    native.validate_keyring_salt_material(value, allow_legacy)
    return value


def validate_signing_key(value: str) -> str:
    native.validate_keyring_signing_key(value)
    return value


def decode_master_key(value: str) -> bytes:
    return native.decode_keyring_master_key(value)


def load_keyring(
    path: Path, *, kind: Literal["master", "identity", "signing"]
) -> SecretKeyring:
    try:
        manifest = _parse_manifest(read_private_file(path))
    except (yaml.YAMLError, ValidationError):
        raise ValueError("Invalid private keyring manifest") from None
    paths = (manifest.active, *manifest.retiring)
    native.validate_keyring_manifest_policy(
        kind == "identity",
        manifest.center_id is not None,
        paths,
        manifest.allow_legacy_default_salt,
    )
    values: list[bytes] = []
    for index, secret_path in enumerate(paths):
        text = read_secret_line(secret_path)
        if kind == "master":
            value = decode_master_key(text)
        elif kind == "identity":
            from endoreg_db.utils.verify_salt import validate_identity_salt

            value = validate_salt_material(
                text, allow_legacy=index > 0 and manifest.allow_legacy_default_salt
            ).encode("utf-8")
            if index == 0:
                validate_identity_salt(value)
        else:
            value = validate_signing_key(text).encode("utf-8")
        values.append(value)
    if not native.keyring_material_is_unique(values):
        raise ValueError("Keyring generations must have distinct secret material")
    return SecretKeyring(
        values[0], tuple(values[1:]), manifest.center_id, manifest.generation
    )


def _parse_manifest(payload: bytes) -> KeyringManifest:
    loader = yaml.SafeLoader(payload)
    try:
        node = loader.get_single_node()
        if not isinstance(node, yaml.MappingNode):
            raise ValueError("Invalid private keyring manifest")
        names = [key.value for key, _ in node.value if isinstance(key, yaml.ScalarNode)]
        if (
            len(names) != len(node.value)
            or len(set(names)) != len(names)
            or "<<" in names
        ):
            raise ValueError(
                "Keyring manifest fields must be unique without YAML merges"
            )
        return KeyringManifest.model_validate(loader.construct_mapping(node, deep=True))
    finally:
        cast(Callable[[], None], getattr(loader, "dispose"))()


def configured_master_keyring() -> SecretKeyring | None:
    path = os.environ.get("LX_ANNOTATE_MASTER_KEYRING_FILE", "")
    return load_keyring(Path(path), kind="master") if path else None


@sensitive_variables()
def configured_master_keys(*, allow_inline: bool = True) -> SecretKeyring | None:
    """Resolve one immutable key snapshot; inline material is test-profile only."""
    from endoreg_db.config.env import inline_master_key_allowed

    value = os.environ.get("LX_ANNOTATE_MASTER_KEY", "")
    if value and (not allow_inline or not inline_master_key_allowed()):
        raise ValueError(
            "Inline master keys are permitted only in explicit test profiles; "
            "configure a private master-key file or keyring"
        )
    ring = configured_master_keyring()
    if ring is not None:
        return ring
    path = os.environ.get("LX_ANNOTATE_MASTER_KEY_FILE", "")
    if not value and path:
        value = read_secret_line(Path(path))
    return SecretKeyring(decode_master_key(value)) if value else None


@sensitive_variables()
def configured_identity_keyring() -> SecretKeyring | None:
    path = os.environ.get("DJANGO_IDENTITY_SALT_KEYRING_FILE", "")
    center = os.environ.get("DJANGO_IDENTITY_CENTER_ID", "")
    generation = os.environ.get("DJANGO_IDENTITY_SALT_GENERATION", "")
    delivery = os.environ.get("DJANGO_IDENTITY_SALT_DELIVERY", "files")
    native.validate_identity_keyring_delivery(
        delivery, "DJANGO_IDENTITY_SALT_BUNDLE" in os.environ
    )
    ring = load_keyring(Path(path), kind="identity") if path else None
    native.validate_identity_keyring_binding(
        center,
        generation,
        ring.center_id if ring is not None else None,
        ring.generation if ring is not None else None,
    )
    return ring


def configured_signing_keys() -> tuple[str, list[str]] | None:
    """Resolve the active signing key without trusting retired credentials.

    Consumer reload invalidates previous signatures, including planned rotations.
    Historical media and identity readers do not authorize signing fallbacks.
    """
    path = os.environ.get("DJANGO_SIGNING_KEYRING_FILE", "")
    if not path:
        secret_path = os.environ.get("DJANGO_SECRET_KEY_FILE", "")
        value = (
            read_secret_line(Path(secret_path))
            if secret_path
            else os.environ.get("DJANGO_SECRET_KEY", "")
        )
        return (validate_signing_key(value), []) if value else None
    ring = load_keyring(Path(path), kind="signing")
    return ring.active.decode("utf-8"), []
