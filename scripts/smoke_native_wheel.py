"""Verify the installed wheel's native API and authenticated LXENC file format."""

import inspect
import json
import sys
import tempfile
from hashlib import sha256
from pathlib import Path
from typing import cast

from endoreg_db import endoreg_rust_backend as native


def main(snapshot_path: Path) -> None:
    snapshot: dict[str, dict[str, dict[str, object]]] = json.loads(
        snapshot_path.read_text(encoding="utf-8")
    )
    for name in snapshot["functions"]:
        assert callable(getattr(native, name)), name
    for name, spec in snapshot["classes"].items():
        cls = getattr(native, name)
        assert inspect.isclass(cls), name
        members = cast(dict[str, dict[str, object]], spec["members"])
        for member, attributes in members.items():
            if attributes["kind"] != "attribute":
                assert hasattr(cls, member), f"{name}.{member}"

    assert native.propose_lease_claim(0, "worker", 7, None) == ("takeover", 8)
    assert native.propose_lease_claim(1, "worker", 7, None) == ("busy", None)
    try:
        native.propose_lease_claim(0, "worker", 2**63 - 1, None)
    except native.NativeValidationError:
        pass
    else:
        raise AssertionError("Exhausted fencing token was accepted")

    payload = b"wheel smoke"
    assert native.hash_bytes_sha256(payload) == sha256(payload).hexdigest()
    master_key, data_key = b"m" * 32, b"d" * 32
    file_id, wrap_nonce, nonce_prefix = b"f" * 16, b"w" * 12, b"n" * 8
    wrapped_key = native.wrap_encrypted_file_data_key(
        master_key, data_key, wrap_nonce, file_id
    )
    header = native.serialize_encrypted_header(
        2,
        32,
        (wrapped_key, wrap_nonce, nonce_prefix),
        (native.encrypted_master_key_id(master_key), file_id),
    )
    record = native.encrypt_encrypted_chunk(header, data_key, payload, 0, True)
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / "smoke.lxenc"
        path.write_bytes(
            b"LXENC01\n" + len(header).to_bytes(4, "big") + header + record
        )
        assert (
            native.decrypt_encrypted_file_range(path, master_key, 0, len(payload) - 1)
            == payload
        )
        try:
            native.decrypt_encrypted_file_range(path, b"x" * 32, 0, len(payload) - 1)
        except native.NativeIntegrityError:
            pass
        else:
            raise AssertionError("Wrong LXENC key was accepted")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
