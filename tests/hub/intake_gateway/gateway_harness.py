"""Black-box harness for the Rust hub intake gateway.

Feature ``hub_intake_gateway``. The tests drive the compiled gateway binary over
real TLS and replace the Django receiver with a recording Unix-socket server.
This file defines the gateway's external contract: configuration variables,
the media upload route, rejection bodies and the receiver handoff.

Upload contract: the sender adds ``X-Hub-Media-Ciphertext-Sha256`` with the
lowercase SHA-256 of the body it sends (its prepared ciphertext). The gateway
rejects a missing, malformed or mismatched digest and stages nothing.

Configuration contract (environment variables read by the gateway):

* ``ENDOREG_HUB_GATEWAY_LISTEN``: ``host:port`` to bind.
* ``ENDOREG_HUB_GATEWAY_SERVER_CERT_FILE`` / ``..._SERVER_KEY_FILE``: server identity.
* ``ENDOREG_HUB_GATEWAY_CLIENT_CA_FILE``: CA that issues site node certificates.
* ``ENDOREG_HUB_GATEWAY_STAGING_DIR``: ciphertext staging root. Temporary files
  live in ``<root>/.incoming`` and are renamed into ``<root>`` when complete.
* ``ENDOREG_HUB_GATEWAY_HANDOFF_SOCKET``: Unix socket of the Django receiver.
* ``ENDOREG_HUB_GATEWAY_MAX_UPLOAD_BYTES``: upper bound for one upload.

Handoff contract: after staging, the gateway sends
``POST /api/media/hub/transfers/<transfer_key>/media/staged/`` over the Unix
socket with JSON ``{transfer_key, source_node_key, media_role, envelope,
staged_name, ciphertext_size, ciphertext_sha256}``. It forwards
``X-Network-Node-Key`` and ``X-Network-Node-Secret`` and adds
``X-Hub-Gateway-Client-Identity`` with the certificate's common name. The
receiver ingests the staged ciphertext through its encrypted storage backend
during that request. The gateway then deletes the staged file whatever the
outcome, and returns the receiver's status code and body to the sender
unchanged. Staging is therefore empty whenever no upload is in flight.

Rejection contract: the gateway answers its own rejections with JSON
``{detail, rejection_code, rejection_phase: "gateway_intake", error_fields}``.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import http.client
import ipaddress
import json
import os
import secrets
import socket
import socketserver
import ssl
import stat
import subprocess
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from lx_dtypes.models.contracts.hub_media_envelope import HubMediaEnvelopeMetadata
from pydantic import TypeAdapter

REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_GATEWAY_BINARY = (
    REPOSITORY_ROOT / "rust" / "target" / "debug" / "endoreg-hub-gateway"
)
MEDIA_PATH = "/api/media/hub/transfers/{transfer_key}/media/"
HANDOFF_PATH = "/api/media/hub/transfers/{transfer_key}/media/staged/"
GATEWAY_REJECTION_PHASE = "gateway_intake"
NODE_KEY = "site-node"
NODE_SECRET = "node-secret-" + "x" * 24
CIPHERTEXT_DIGEST_HEADER = "X-Hub-Media-Ciphertext-Sha256"
STARTUP_TIMEOUT_S = 15.0


def gateway_binary() -> Path:
    return Path(os.environ.get("ENDOREG_HUB_GATEWAY_BIN", DEFAULT_GATEWAY_BINARY))


_JSON_OBJECT = TypeAdapter(dict[str, object])


def json_object(raw: bytes) -> dict[str, object]:
    """Parse a JSON object; anything else raises ``ValueError``."""
    return _JSON_OBJECT.validate_json(raw or b"{}")


# --------------------------------------------------------------------------- PKI


def _b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _write_private(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    path.chmod(0o600)
    return path


@dataclass(frozen=True)
class Identity:
    cert_file: Path
    key_file: Path


@dataclass
class CertificateAuthority:
    name: str
    directory: Path
    key: ec.EllipticCurvePrivateKey = field(init=False)
    certificate: x509.Certificate = field(init=False)

    def __post_init__(self) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, self.name)])
        now = dt.datetime.now(dt.timezone.utc)
        self.certificate = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(subject)
            .public_key(self.key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .sign(self.key, hashes.SHA256())
        )

    @property
    def cert_file(self) -> Path:
        path = self.directory / f"{self.name}-ca.pem"
        if not path.exists():
            path.write_bytes(self.certificate.public_bytes(serialization.Encoding.PEM))
        return path

    def issue(self, common_name: str, *, server: bool) -> Identity:
        key = ec.generate_private_key(ec.SECP256R1())
        now = dt.datetime.now(dt.timezone.utc)
        builder = (
            x509.CertificateBuilder()
            .subject_name(
                x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
            )
            .issuer_name(self.certificate.subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=1))
            .add_extension(
                x509.BasicConstraints(ca=False, path_length=None), critical=True
            )
            .add_extension(
                x509.ExtendedKeyUsage(
                    [
                        ExtendedKeyUsageOID.SERVER_AUTH
                        if server
                        else ExtendedKeyUsageOID.CLIENT_AUTH
                    ]
                ),
                critical=False,
            )
        )
        if server:
            builder = builder.add_extension(
                x509.SubjectAlternativeName(
                    [
                        x509.DNSName("localhost"),
                        x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                    ]
                ),
                critical=False,
            )
        certificate = builder.sign(self.key, hashes.SHA256())
        stem = f"{self.name}-{common_name}"
        cert_file = self.directory / f"{stem}.pem"
        cert_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
        key_file = _write_private(
            self.directory / f"{stem}.key",
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ),
        )
        return Identity(cert_file=cert_file, key_file=key_file)


@dataclass
class GatewayPki:
    hub_ca: CertificateAuthority
    foreign_ca: CertificateAuthority
    server: Identity
    client: Identity
    other_node_client: Identity
    foreign_client: Identity

    @classmethod
    def create(cls, directory: Path) -> "GatewayPki":
        hub_ca = CertificateAuthority("hub", directory)
        foreign_ca = CertificateAuthority("foreign", directory)
        return cls(
            hub_ca=hub_ca,
            foreign_ca=foreign_ca,
            server=hub_ca.issue("localhost", server=True),
            client=hub_ca.issue(NODE_KEY, server=False),
            other_node_client=hub_ca.issue("other-node", server=False),
            foreign_client=foreign_ca.issue(NODE_KEY, server=False),
        )


# ------------------------------------------------------------- fake receiver


@dataclass(frozen=True)
class HandoffRequest:
    method: str
    path: str
    headers: dict[str, str]
    body: dict[str, object]
    staged_bytes: bytes | None
    staged_mode: int | None


class _UnixHttpServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


class FakeReceiver:
    """Records gateway handoffs on a Unix socket and answers with a fixed reply."""

    def __init__(self, socket_path: Path) -> None:
        self.socket_path = socket_path
        self.staging_dir: Path | None = None
        self.requests: list[HandoffRequest] = []
        self.reply_status = 200
        self.reply_body: dict[str, object] = {
            "transfer_status": "applied",
            "processing_decision": "skip_processing_preserved_state",
        }
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def address_string(self) -> str:
                return "unix"

            def log_message(self, format: str, *args: object) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                body = json_object(raw)
                staged_bytes: bytes | None = None
                staged_mode: int | None = None
                staged_name = body.get("staged_name")
                if receiver.staging_dir is not None and isinstance(staged_name, str):
                    candidate = receiver.staging_dir / staged_name
                    # Record what the receiver would ingest, without following links.
                    if candidate.parent == receiver.staging_dir and candidate.is_file():
                        if not candidate.is_symlink():
                            staged_bytes = candidate.read_bytes()
                            staged_mode = stat.S_IMODE(candidate.stat().st_mode)
                receiver.requests.append(
                    HandoffRequest(
                        method="POST",
                        path=self.path,
                        headers={
                            key.lower(): value for key, value in self.headers.items()
                        },
                        body=body,
                        staged_bytes=staged_bytes,
                        staged_mode=staged_mode,
                    )
                )
                payload = json.dumps(receiver.reply_body).encode("utf-8")
                self.send_response(receiver.reply_status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self._server = _UnixHttpServer(str(socket_path), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> "FakeReceiver":
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()


# ------------------------------------------------------------------ gateway


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@dataclass
class GatewayConfig:
    listen_port: int
    server: Identity
    client_ca_file: Path
    staging_dir: Path
    handoff_socket: Path
    max_upload_bytes: int = 1024 * 1024

    def environment(self) -> dict[str, str]:
        return {
            "PATH": os.environ.get("PATH", ""),
            "ENDOREG_HUB_GATEWAY_LISTEN": f"127.0.0.1:{self.listen_port}",
            "ENDOREG_HUB_GATEWAY_SERVER_CERT_FILE": str(self.server.cert_file),
            "ENDOREG_HUB_GATEWAY_SERVER_KEY_FILE": str(self.server.key_file),
            "ENDOREG_HUB_GATEWAY_CLIENT_CA_FILE": str(self.client_ca_file),
            "ENDOREG_HUB_GATEWAY_STAGING_DIR": str(self.staging_dir),
            "ENDOREG_HUB_GATEWAY_HANDOFF_SOCKET": str(self.handoff_socket),
            "ENDOREG_HUB_GATEWAY_MAX_UPLOAD_BYTES": str(self.max_upload_bytes),
        }


class GatewayProcess:
    def __init__(self, config: GatewayConfig, log_dir: Path) -> None:
        self.config = config
        self.stdout_path = log_dir / "gateway.stdout"
        self.stderr_path = log_dir / "gateway.stderr"
        self.process: subprocess.Popen[bytes] | None = None

    def start(
        self, environment: dict[str, str] | None = None
    ) -> subprocess.Popen[bytes]:
        self.process = subprocess.Popen(
            [str(gateway_binary())],
            env=environment if environment is not None else self.config.environment(),
            stdout=self.stdout_path.open("wb"),
            stderr=self.stderr_path.open("wb"),
        )
        return self.process

    def wait_until_ready(self) -> None:
        assert self.process is not None
        deadline = time.monotonic() + STARTUP_TIMEOUT_S
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise AssertionError(
                    f"gateway exited during startup with {self.process.returncode}: {self.stderr()}"
                )
            try:
                with socket.create_connection(
                    ("127.0.0.1", self.config.listen_port), timeout=0.2
                ):
                    return
            except OSError:
                time.sleep(0.05)
        raise AssertionError("gateway did not start listening in time")

    def stop(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=10)

    def stderr(self) -> str:
        return self.stderr_path.read_text(encoding="utf-8", errors="replace")

    def output(self) -> str:
        return (
            self.stdout_path.read_text(encoding="utf-8", errors="replace")
            + self.stderr()
        )

    def json_log_lines(self) -> list[dict[str, object]]:
        records: list[dict[str, object]] = []
        for line in self.output().splitlines():
            line = line.strip()
            if line.startswith("{"):
                records.append(json_object(line.encode("utf-8")))
        return records


# ------------------------------------------------------------------- client


def envelope_json(
    *,
    transfer_key: str,
    plaintext_size: int,
    source_node_key: str = NODE_KEY,
) -> str:
    """A schema-valid processed-media envelope with random AEAD material."""
    digest = hashlib.sha256(secrets.token_bytes(32)).hexdigest()
    metadata = HubMediaEnvelopeMetadata(
        transfer_key=transfer_key,
        source_node_key=source_node_key,
        source_center_key="test-center",
        target_node_key="hub-node",
        resource_kind="video",
        resource_hash=digest,
        processed_media_hash=digest,
        plaintext_sha256=digest,
        plaintext_size=plaintext_size,
        recipient_key_id=hashlib.sha256(b"recipient").hexdigest(),
        ephemeral_public_key=_b64url(secrets.token_bytes(32)),
        wrap_salt=_b64url(secrets.token_bytes(16)),
        wrap_nonce=_b64url(secrets.token_bytes(12)),
        wrapped_data_encryption_key=_b64url(secrets.token_bytes(48)),
        payload_nonce=_b64url(secrets.token_bytes(12)),
        payload_tag=_b64url(secrets.token_bytes(16)),
    )
    return metadata.model_dump_json()


def client_context(pki: GatewayPki, identity: Identity | None) -> ssl.SSLContext:
    context = ssl.create_default_context(
        ssl.Purpose.SERVER_AUTH, cafile=str(pki.hub_ca.cert_file)
    )
    if identity is not None:
        context.load_cert_chain(str(identity.cert_file), str(identity.key_file))
    return context


@dataclass(frozen=True)
class UploadResponse:
    status: int
    body: dict[str, object]
    raw: bytes


def ciphertext_digest(body: bytes) -> str:
    """Lowercase SHA-256 hex, as sent in ``X-Hub-Media-Ciphertext-Sha256``."""
    return hashlib.sha256(body).hexdigest()


def upload_headers(
    *,
    envelope: str | None,
    content_length: int,
    ciphertext_sha256: str | None,
    node_key: str = NODE_KEY,
    media_role: str = "processed",
    content_type: str = "application/octet-stream",
) -> dict[str, str]:
    headers = {
        "Content-Type": content_type,
        "Content-Length": str(content_length),
        "X-Network-Node-Key": node_key,
        "X-Network-Node-Secret": NODE_SECRET,
        "X-Hub-Media-Role": media_role,
    }
    if envelope is not None:
        headers["X-Hub-Media-Envelope"] = envelope
    if ciphertext_sha256 is not None:
        headers[CIPHERTEXT_DIGEST_HEADER] = ciphertext_sha256
    return headers


def send(
    *,
    port: int,
    context: ssl.SSLContext,
    path: str,
    headers: dict[str, str],
    body: bytes,
    method: str = "POST",
) -> UploadResponse:
    connection = http.client.HTTPSConnection(
        "localhost", port, context=context, timeout=10
    )
    try:
        connection.putrequest(method, path, skip_accept_encoding=True)
        for name, value in headers.items():
            connection.putheader(name, value)
        connection.endheaders()
        if body:
            connection.send(body)
        response = connection.getresponse()
        raw = response.read()
    finally:
        connection.close()
    try:
        parsed = json_object(raw)
    except ValueError:
        parsed = {}
    return UploadResponse(status=response.status, body=parsed, raw=raw)


def send_truncated(
    *,
    port: int,
    context: ssl.SSLContext,
    path: str,
    headers: dict[str, str],
    partial_body: bytes,
) -> None:
    """Send headers and part of the declared body, then drop the connection."""
    raw = socket.create_connection(("127.0.0.1", port), timeout=10)
    tls = context.wrap_socket(raw, server_hostname="localhost")
    try:
        lines = [f"POST {path} HTTP/1.1", "Host: localhost"]
        lines += [f"{name}: {value}" for name, value in headers.items()]
        tls.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + partial_body)
    finally:
        tls.close()


# ------------------------------------------------------------------ staging


def published_files(staging_dir: Path) -> list[Path]:
    return sorted(
        path
        for path in staging_dir.iterdir()
        if path.is_file() and not path.name.startswith(".")
    )


def incoming_files(staging_dir: Path) -> list[Path]:
    incoming = staging_dir / ".incoming"
    return sorted(incoming.iterdir()) if incoming.is_dir() else []


def wait_for_empty_staging(staging_dir: Path, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not published_files(staging_dir) and not incoming_files(staging_dir):
            return
        time.sleep(0.05)
    raise AssertionError(
        f"staging not empty: published={published_files(staging_dir)} "
        f"incoming={incoming_files(staging_dir)}"
    )
