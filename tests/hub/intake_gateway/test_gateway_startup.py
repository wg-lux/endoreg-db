"""The gateway refuses to start without complete mTLS material.

Criterion ``gateway_fail_closed``. Mirrors the gc-09 finding of 12 October 2026,
where a node lacked its CA files.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from tests.hub.intake_gateway.gateway_harness import GatewayConfig, GatewayProcess

SETTING_BY_FILE = {
    "server_cert": "ENDOREG_HUB_GATEWAY_SERVER_CERT_FILE",
    "server_key": "ENDOREG_HUB_GATEWAY_SERVER_KEY_FILE",
    "client_ca": "ENDOREG_HUB_GATEWAY_CLIENT_CA_FILE",
}


def _exit_code(process: subprocess.Popen[bytes]) -> int:
    try:
        return process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)
        pytest.fail("gateway kept running with invalid mTLS material")


@pytest.mark.parametrize("setting", sorted(SETTING_BY_FILE.values()))
@pytest.mark.parametrize("defect", ["missing", "directory", "empty_setting"])
def test_startup_fails_closed_for_unusable_tls_files(
    gateway_executable: Path,
    gateway_config: GatewayConfig,
    tmp_path: Path,
    setting: str,
    defect: str,
) -> None:
    environment = gateway_config.environment()
    if defect == "missing":
        environment[setting] = str(tmp_path / "absent.pem")
    elif defect == "directory":
        directory = tmp_path / "not-a-file"
        directory.mkdir()
        environment[setting] = str(directory)
    else:
        environment[setting] = ""
    process = GatewayProcess(gateway_config, tmp_path)

    exit_code = _exit_code(process.start(environment))

    assert exit_code != 0
    output = process.output()
    assert setting in output
    assert "BEGIN" not in output, "startup errors must never echo PEM material"


@pytest.mark.parametrize(
    "setting",
    [
        "ENDOREG_HUB_GATEWAY_STAGING_DIR",
        "ENDOREG_HUB_GATEWAY_HANDOFF_SOCKET",
        "ENDOREG_HUB_GATEWAY_MAX_UPLOAD_BYTES",
        "ENDOREG_HUB_GATEWAY_LISTEN",
    ],
)
def test_startup_fails_for_missing_required_setting(
    gateway_executable: Path,
    gateway_config: GatewayConfig,
    tmp_path: Path,
    setting: str,
) -> None:
    environment = gateway_config.environment()
    del environment[setting]
    process = GatewayProcess(gateway_config, tmp_path)

    assert _exit_code(process.start(environment)) != 0
    assert setting in process.output()


@pytest.mark.parametrize("mode", [0o777, 0o755, 0o750, 0o770, 0o2770, 0o2755])
def test_startup_rejects_shared_staging_directory(
    gateway_executable: Path,
    gateway_config: GatewayConfig,
    tmp_path: Path,
    mode: int,
) -> None:
    """Only 0700, or 02750 for a dedicated receiver group, is accepted."""
    gateway_config.staging_dir.chmod(mode)
    process = GatewayProcess(gateway_config, tmp_path)

    assert _exit_code(process.start()) != 0
    assert "ENDOREG_HUB_GATEWAY_STAGING_DIR" in process.output()


def test_startup_rejects_group_or_world_readable_private_key(
    gateway_executable: Path,
    gateway_config: GatewayConfig,
    tmp_path: Path,
) -> None:
    gateway_config.server.key_file.chmod(0o644)
    process = GatewayProcess(gateway_config, tmp_path)

    assert _exit_code(process.start()) != 0
    output = process.output()
    assert "ENDOREG_HUB_GATEWAY_SERVER_KEY_FILE" in output
    assert "BEGIN" not in output


def test_configuration_never_references_key_material(
    gateway_config: GatewayConfig,
) -> None:
    """The gateway is configured without the master key or the hub recipient key."""
    names = " ".join(gateway_config.environment()).upper()
    for forbidden in ("MASTER_KEY", "KEYRING", "RECIPIENT_PRIVATE", "DJANGO_SALT"):
        assert forbidden not in names
