# Hub media intake gateway

The gateway serves `POST /api/media/hub/transfers/<transfer_key>/media/` on a
dedicated HTTPS listener. Registration and status continue through the existing
hub endpoint. The site sends the digest of its prepared ciphertext in
`X-Hub-Media-Ciphertext-Sha256` as 64 lowercase hexadecimal characters. The
recipient-encrypted envelope supplies the expected length and identifies the
registered processed generation. Its plaintext SHA-256 field is used by the
receiver after decryption.

## Trust boundary

The Rust listener requires a client certificate from the configured certificate
authority. Its single common name, `X-Network-Node-Key` and the envelope's
`source_node_key` must match. Deploy a certificate profile that issues a unique
common name for each site node. The server verifies request framing, processed
media role, envelope schema, size and ciphertext digest before handing off.

The gateway handles recipient-encrypted ciphertext. It has access to its TLS
server key and the client certificate authority. Django owns the recipient private
key, the storage keyring, decryption, metadata validation, clinical writes and
transfer state transitions. Django verifies the shared node secret and the node's
center scope, validates and rehashes the opened stage, authenticates the envelope
and atomically publishes the processed master and receipt through the existing
receiver workflow. Every retry comes from the sender.

The private receiver listens exclusively on the Unix socket. Limit socket
connection permission to the gateway service user through its dedicated group.
Run the receiver under its existing application identity with read access to the
separate staging group. In the shared deployment, the staging root is mode
`2750`, its temporary subdirectory is private, and published ciphertext is mode
`0640`. A single-user test staging root is mode `0700` with files mode `0600`.
Use the protected encrypted runtime mount at
`$LX_RUNTIME_ROOT/storage/hub_gateway_staging`.

The `endoreg-atomic-stage` crate is the gateway's filesystem boundary. It gives
each attempt a unique temporary file, hashes while streaming, flushes and
synchronizes the file, publishes it without replacement, and synchronizes the
staging directory before calling the receiver. The stage is removed after the
handoff. The gateway holds an exclusive staging lock and sweeps its own orphan
files at startup. Provision a disk quota or sufficient capacity for
`max_connections × max_upload_bytes` per listener.

## Evidence required for local cleanup

The gateway relays Django's response status and body. Site cleanup requires an
authenticated status request with `verify_media=true`. The hub re-reads the
current canonical master and checks its byte length and digest while holding its
publication lock. The response carries the receipt from that same transfer
snapshot and disables caching. The sender validates the exact applied receipt
and checks its local generation and operation leases before cleanup. A missing
master, failed verification, mismatched receipt or unavailable hub leaves the
local files available.

## Configuration

| Setting | Meaning |
| --- | --- |
| `ENDOREG_HUB_GATEWAY_LISTEN` | Dedicated address and port for direct mutual TLS |
| `ENDOREG_HUB_GATEWAY_SERVER_CERT_FILE` | Server certificate chain in PEM format |
| `ENDOREG_HUB_GATEWAY_SERVER_KEY_FILE` | Server TLS private key in PEM format |
| `ENDOREG_HUB_GATEWAY_CLIENT_CA_FILE` | Trust anchors for client certificates in PEM format |
| `ENDOREG_HUB_GATEWAY_STAGING_DIR` | Absolute private gateway staging directory |
| `ENDOREG_HUB_GATEWAY_HANDOFF_SOCKET` | Absolute private receiver socket path |
| `ENDOREG_HUB_GATEWAY_MAX_UPLOAD_BYTES` | Positive per-upload limit |
| `ENDOREG_HUB_GATEWAY_MAX_CONNECTIONS` | Concurrent connections, including handoffs. Defaults to 16 |
| `ENDOREG_HUB_GATEWAY_UPLOAD_TIMEOUT_SECONDS` | Total upload limit. Defaults to six hours. A body with no progress for 30 seconds fails earlier |
| `ENDOREG_HUB_GATEWAY_HANDOFF_TIMEOUT_SECONDS` | Time to complete Django receive and apply. Defaults to one hour |
| `ENDOREG_HUB_GATEWAY_REQUIRED` | Enable the private receiver and require the gateway for media in the public Django process |
| `LX_ANNOTATE_HUB_EXPORT_GATEWAY_ORIGIN` | The sender's HTTPS origin for media uploads, including a port if needed |

Import the optional [LuxNix module](../deployment/luxnix/hub-intake-gateway.nix)
for an explicitly selected hub. Supply the immutable gateway build, the
Gunicorn executable from the released Django environment, and the same settings
and encrypted runtime mount as the normal receiver. The gateway service has its
own filesystem root containing the package store, TLS credentials, staging
directory and socket. Choose an unprivileged listener port and allow only the
intended node networks through the host firewall.

The dedicated receiver application's Gunicorn target is
`endoreg_db.views.media.hub.gateway_wsgi:make_application()`. Its sole entrypoint
is `POST /api/media/hub/transfers/<transfer_key>/media/staged/`. The request
contains the staged basename, transfer and source identity, processed media role,
serialized envelope, ciphertext length and ciphertext checksum. The receiver
opens the basename under its configured staging directory without following
symbolic links. Keep `localhost` in the receiver's allowed host list and retain
the existing authenticated proxy for registration and status.

Rotate certificates by provisioning the new chain and key and restarting the
gateway. For client certificate authority rotation, deploy the overlapping CA
bundle before issuing the new site certificates and remove the retired CA after
the switch. To roll back, restore direct upload on the authenticated hub proxy
and clear the sender's gateway origin. The transfer ledger and receipts require
no migration.

## Responses and logging

| Response | Gateway rejection codes |
| --- | --- |
| 400 | `envelope_missing`, `envelope_too_large`, `envelope_invalid`, `envelope_transfer_key_mismatch`, `media_role_unsupported`, `ciphertext_size_mismatch`, `ciphertext_digest_invalid`, `ciphertext_digest_mismatch`, `upload_interrupted` |
| 403 | `node_identity_mismatch`, `node_secret_missing`, `envelope_source_node_mismatch` |
| 404 or 405 | `route_not_found` or `method_not_allowed` |
| 408 | `upload_timeout` |
| 411 | `content_length_required` |
| 413 | `upload_too_large` |
| 415 | `content_type_unsupported` |
| 502 | `receiver_unavailable` |
| 507 | `staging_failed` |

A TLS certificate failure rejects the connection before an HTTP response.
Receiver failures retain the receiver's original status and response body.
Handoff control and stage validation failures use `gateway_handoff_invalid`,
`gateway_stage_invalid` or `gateway_route_unavailable`.

`hub_gateway.listening` gives the configured connection budget.
`hub_gateway.staged` records the hashed transfer key, staged byte count and
ciphertext digest once per successful stage. `hub_gateway.rejected` records the rejection
code. Staging cleanup records removal success or the filesystem error kind.
Logs omit the shared node secret, envelope and PEM contents.

Acceptance criteria and deployment evidence belong to
[HubIntakeGateway.yml](../feature-tracking/HubIntakeGateway.yml). Record the
source revision, locked deployment inputs, hub identity and artifact digest
before rolling out. Exercise retry after a lost response and fresh verification
of the stored master before treating the rollout as eligible for site cleanup.
