# pyright: reportPrivateUsage=false
"""Inference weights stay encrypted at rest and are decrypted only in scope."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
import torch
from cryptography.exceptions import InvalidTag
from django.core.files.base import ContentFile
from safetensors.torch import load_file, save  # pyright: ignore[reportUnknownVariableType]

from endoreg_db.models import ModelMeta, VideoFile
from endoreg_db.services.video_files._ai import _materialized_prediction_weights
from endoreg_db.utils.encryption.encrypted import MAGIC, EncryptedStorage
from endoreg_db.utils.paths import get_runtime_paths

KEY = b"k" * 32
OTHER_KEY = b"w" * 32
WEIGHT = torch.arange(6, dtype=torch.float32).reshape(2, 3)
VIDEO = cast(VideoFile, SimpleNamespace(raw_video_hash="weights-test"))


def _model_meta(storage: EncryptedStorage, name: str) -> ModelMeta:
    weights = SimpleNamespace(name=name, storage=storage)
    return cast(ModelMeta, SimpleNamespace(name="model", weights=weights))


def _staged_files() -> set[Path]:
    root = get_runtime_paths().transcoding
    return set(root.iterdir()) if root.exists() else set()


@pytest.fixture
def stored(tmp_path: Path) -> tuple[EncryptedStorage, str, Path]:
    storage = EncryptedStorage(location=str(tmp_path), master_key=KEY)
    name = storage.save("model.safetensors", ContentFile(save({"weight": WEIGHT})))
    path = Path(storage.path(name))
    assert path.read_bytes().startswith(MAGIC)
    return storage, name, path


def test_loader_receives_plaintext_and_ciphertext_is_unchanged(
    stored: tuple[EncryptedStorage, str, Path],
) -> None:
    storage, name, encrypted_path = stored
    ciphertext = encrypted_path.read_bytes()
    before = _staged_files()

    with _materialized_prediction_weights(VIDEO, _model_meta(storage, name)) as path:
        assert path != encrypted_path
        assert path.suffix == ".safetensors"
        assert path.stat().st_mode & 0o777 == 0o600
        assert torch.equal(load_file(path)["weight"], WEIGHT)

    assert not path.exists()
    assert _staged_files() == before
    assert encrypted_path.read_bytes() == ciphertext


def test_loader_failure_removes_plaintext(
    stored: tuple[EncryptedStorage, str, Path],
) -> None:
    storage, name, encrypted_path = stored
    ciphertext = encrypted_path.read_bytes()
    before = _staged_files()

    with pytest.raises(RuntimeError, match="loader failed"):
        with _materialized_prediction_weights(VIDEO, _model_meta(storage, name)):
            raise RuntimeError("loader failed")

    assert _staged_files() == before
    assert encrypted_path.read_bytes() == ciphertext


@pytest.mark.parametrize("damage", ["wrong_key", "tampered", "truncated"])
def test_unauthenticated_weights_never_reach_the_loader(
    stored: tuple[EncryptedStorage, str, Path], tmp_path: Path, damage: str
) -> None:
    storage, name, encrypted_path = stored
    payload = encrypted_path.read_bytes()
    if damage == "wrong_key":
        storage = EncryptedStorage(location=str(tmp_path), master_key=OTHER_KEY)
    else:
        damaged = (
            payload[:-1] + bytes([payload[-1] ^ 1])
            if damage == "tampered"
            else payload[: len(payload) // 2]
        )
        encrypted_path.write_bytes(damaged)
        storage = EncryptedStorage(location=str(tmp_path), master_key=KEY)
    at_rest = encrypted_path.read_bytes()
    before = _staged_files()

    with pytest.raises((InvalidTag, ValueError, EOFError, OSError)):
        with _materialized_prediction_weights(VIDEO, _model_meta(storage, name)):
            pytest.fail("unauthenticated weights were exposed to the loader")

    assert _staged_files() == before
    assert encrypted_path.read_bytes() == at_rest


def test_missing_weights_are_rejected() -> None:
    meta = cast(ModelMeta, SimpleNamespace(name="model", weights=None))

    with pytest.raises(FileNotFoundError, match="not configured"):
        with _materialized_prediction_weights(VIDEO, meta):
            pytest.fail("missing weights were accepted")
