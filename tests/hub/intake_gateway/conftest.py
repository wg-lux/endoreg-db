"""Fixtures for the hub intake gateway contract tests.

These tests run the compiled gateway binary. They are opt-in, like the video
tests: set ``RUN_HUB_GATEWAY_TESTS=true``. When opted in, a missing binary is a
test failure, never a skip.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.hub.intake_gateway.gateway_harness import (
    FakeReceiver,
    GatewayConfig,
    GatewayProcess,
    GatewayPki,
    free_port,
    gateway_binary,
)

RUN_HUB_GATEWAY_TESTS = os.environ.get("RUN_HUB_GATEWAY_TESTS", "").strip().lower() in {
    "1",
    "true",
    "yes",
}


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    here = Path(__file__).parent
    for item in items:
        if Path(str(item.fspath)).parent != here:
            continue
        item.add_marker(pytest.mark.no_db)
        # Contract checks that need no binary (envelope parity, settings
        # names) always run; only tests that start the gateway are opt-in.
        needs_binary = "gateway_executable" in getattr(item, "fixturenames", ())
        if needs_binary and not RUN_HUB_GATEWAY_TESTS:
            item.add_marker(
                pytest.mark.skip(
                    reason="Hub gateway contract tests disabled (RUN_HUB_GATEWAY_TESTS=false)"
                )
            )


@pytest.fixture(scope="session")
def gateway_executable() -> Path:
    binary = gateway_binary()
    if not binary.is_file() or not os.access(binary, os.X_OK):
        pytest.fail(
            f"RUN_HUB_GATEWAY_TESTS is enabled but the gateway binary is missing: {binary}. "
            "Build it with: cargo build --manifest-path rust/Cargo.toml -p endoreg-hub-gateway"
        )
    return binary


@pytest.fixture
def pki(tmp_path: Path) -> GatewayPki:
    directory = tmp_path / "pki"
    directory.mkdir()
    return GatewayPki.create(directory)


@pytest.fixture
def staging_dir(tmp_path: Path) -> Path:
    path = tmp_path / "staging"
    path.mkdir(mode=0o700)
    return path


@pytest.fixture
def receiver(tmp_path: Path) -> Iterator[FakeReceiver]:
    # Unix socket paths are limited to about 100 bytes; keep it short.
    socket_dir = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp"))
    socket_path = socket_dir / f"gw-{os.getpid()}-{id(tmp_path)}.sock"
    with FakeReceiver(socket_path) as fake:
        yield fake
    socket_path.unlink(missing_ok=True)


@pytest.fixture
def gateway_config(
    pki: GatewayPki, staging_dir: Path, receiver: FakeReceiver
) -> GatewayConfig:
    receiver.staging_dir = staging_dir
    return GatewayConfig(
        listen_port=free_port(),
        server=pki.server,
        client_ca_file=pki.hub_ca.cert_file,
        staging_dir=staging_dir,
        handoff_socket=receiver.socket_path,
    )


@pytest.fixture
def gateway(
    gateway_executable: Path, gateway_config: GatewayConfig, tmp_path: Path
) -> Iterator[GatewayProcess]:
    process = GatewayProcess(gateway_config, tmp_path)
    process.start()
    try:
        process.wait_until_ready()
        yield process
    finally:
        process.stop()
