use endoreg_atomic_stage::{StageDirectory, StageError, StagedFile};
use endoreg_crypto::sha256_hex;
use endoreg_hub_gateway::envelope::EnvelopeValidator;
use http_body_util::{BodyExt, Full, Limited};
use hyper::body::{Bytes, Incoming};
use hyper::header::{HeaderMap, HeaderValue, CONTENT_LENGTH, CONTENT_TYPE};
use hyper::{Method, Request, Response, StatusCode};
use hyper_util::rt::TokioIo;
use serde::Serialize;
use serde_json::json;
use std::convert::Infallible;
use std::io;
use std::path::PathBuf;
use std::time::Duration;
use tokio::net::UnixStream;
use tokio::time::timeout;

const ROUTE_PREFIX: &str = "/api/media/hub/transfers/";
const NODE_KEY: &str = "x-network-node-key";
const NODE_SECRET: &str = "x-network-node-secret";
const ENVELOPE: &str = "x-hub-media-envelope";
const MEDIA_ROLE: &str = "x-hub-media-role";
const CIPHERTEXT_DIGEST: &str = "x-hub-media-ciphertext-sha256";
const MAX_ENVELOPE_BYTES: usize = 4096;
const MAX_REPLY_BYTES: usize = 1024 * 1024;
const BODY_IDLE_TIMEOUT: Duration = Duration::from_secs(30);

type Reply = Response<Full<Bytes>>;

pub struct Gateway {
    staging: StageDirectory,
    socket: PathBuf,
    max_upload_bytes: u64,
    upload_timeout: Duration,
    handoff_timeout: Duration,
    schema: EnvelopeValidator,
}

#[derive(Serialize)]
#[serde(rename_all = "snake_case")]
enum MediaRole {
    Processed,
}

struct Upload<'a> {
    transfer_key: &'a str,
    node: &'a str,
    secret: &'a str,
    envelope: &'a str,
    size: u64,
    sha256: &'a str,
    role: MediaRole,
}

#[derive(Serialize)]
struct Handoff<'a> {
    transfer_key: &'a str,
    source_node_key: &'a str,
    media_role: &'a MediaRole,
    envelope: &'a str,
    staged_name: &'a str,
    ciphertext_size: u64,
    ciphertext_sha256: &'a str,
}

struct Rejection(StatusCode, &'static str, &'static str);

impl Rejection {
    fn invalid(code: &'static str, detail: &'static str) -> Self {
        Self(StatusCode::BAD_REQUEST, code, detail)
    }

    fn receiver() -> Self {
        Self(
            StatusCode::BAD_GATEWAY,
            "receiver_unavailable",
            "Receiver did not complete the handoff.",
        )
    }

    fn response(self) -> Reply {
        let Self(status, code, detail) = self;
        println!(
            "{}",
            json!({"event": "hub_gateway.rejected", "rejection_code": code})
        );
        let body = json!({
            "detail": detail, "rejection_code": code, "rejection_phase": "gateway_intake"
        });
        let mut reply = Response::new(Full::new(Bytes::from(body.to_string())));
        *reply.status_mut() = status;
        reply
            .headers_mut()
            .insert(CONTENT_TYPE, HeaderValue::from_static("application/json"));
        reply
    }
}

impl From<StageError> for Rejection {
    fn from(error: StageError) -> Self {
        match error {
            StageError::LengthMismatch => Self::invalid(
                "ciphertext_size_mismatch",
                "Ciphertext length differs from the envelope.",
            ),
            StageError::DigestMismatch => Self::invalid(
                "ciphertext_digest_mismatch",
                "Ciphertext checksum differs from the sender checksum.",
            ),
            StageError::Io(error) => {
                println!(
                    "{}",
                    json!({"event": "hub_gateway.staging_error", "error_kind": format!("{:?}", error.kind())})
                );
                Self(
                    StatusCode::INSUFFICIENT_STORAGE,
                    "staging_failed",
                    "Ciphertext staging failed.",
                )
            }
        }
    }
}

pub fn identifier(value: &str, limit: usize) -> bool {
    let mut bytes = value.bytes();
    value.len() <= limit
        && bytes
            .next()
            .is_some_and(|byte| byte.is_ascii_alphanumeric())
        && bytes.all(|byte| byte.is_ascii_alphanumeric() || b"._:-".contains(&byte))
}

fn single_header<'a>(headers: &'a HeaderMap, key: &str) -> Option<&'a str> {
    let values = headers.get_all(key);
    let mut values = values.iter();
    let value = values.next()?.to_str().ok()?;
    values.next().is_none().then_some(value)
}

fn route(request: &Request<()>) -> Result<&str, Rejection> {
    let key = request
        .uri()
        .path()
        .strip_prefix(ROUTE_PREFIX)
        .and_then(|path| path.strip_suffix("/media/"))
        .filter(|key| request.uri().query().is_none() && identifier(key, 255))
        .ok_or(Rejection(
            StatusCode::NOT_FOUND,
            "route_not_found",
            "Upload route was not found.",
        ))?;
    if request.method() != Method::POST {
        return Err(Rejection(
            StatusCode::METHOD_NOT_ALLOWED,
            "method_not_allowed",
            "Upload requires POST.",
        ));
    }
    Ok(key)
}

impl Gateway {
    pub fn new(
        staging: StageDirectory,
        socket: PathBuf,
        max_upload_bytes: u64,
        upload_timeout: Duration,
        handoff_timeout: Duration,
    ) -> io::Result<Self> {
        let schema = EnvelopeValidator::from_contract()?;
        Ok(Self {
            staging,
            socket,
            max_upload_bytes,
            upload_timeout,
            handoff_timeout,
            schema,
        })
    }

    fn validate<'a>(
        &self,
        request: &'a Request<()>,
        identity: Option<&str>,
    ) -> Result<Upload<'a>, Rejection> {
        let transfer_key = route(request)?;
        let headers = request.headers();
        let node = single_header(headers, NODE_KEY)
            .filter(|node| Some(*node) == identity)
            .ok_or(Rejection(
                StatusCode::FORBIDDEN,
                "node_identity_mismatch",
                "Certificate identity must match the source node.",
            ))?;
        let secret = single_header(headers, NODE_SECRET)
            .filter(|secret| !secret.is_empty() && secret.len() <= 1024)
            .ok_or(Rejection(
                StatusCode::FORBIDDEN,
                "node_secret_missing",
                "Node credentials are required.",
            ))?;
        let content_type = single_header(headers, "content-type")
            .and_then(|value| value.split(';').next())
            .map(str::trim);
        if !content_type.is_some_and(|value| value.eq_ignore_ascii_case("application/octet-stream"))
        {
            return Err(Rejection(
                StatusCode::UNSUPPORTED_MEDIA_TYPE,
                "content_type_unsupported",
                "Upload requires application/octet-stream.",
            ));
        }
        let role = single_header(headers, MEDIA_ROLE)
            .filter(|role| role.eq_ignore_ascii_case("processed"))
            .map(|_| MediaRole::Processed)
            .ok_or_else(|| {
                Rejection::invalid(
                    "media_role_unsupported",
                    "Only processed media may be uploaded.",
                )
            })?;
        let envelope = single_header(headers, ENVELOPE)
            .filter(|value| !value.is_empty())
            .ok_or_else(|| {
                Rejection::invalid(
                    "envelope_missing",
                    "An encrypted media envelope is required.",
                )
            })?;
        if envelope.len() > MAX_ENVELOPE_BYTES {
            return Err(Rejection::invalid(
                "envelope_too_large",
                "Encrypted media envelope is too large.",
            ));
        }
        let invalid_envelope =
            || Rejection::invalid("envelope_invalid", "Encrypted media envelope is invalid.");
        let fields = self.schema.parse(envelope).ok_or_else(invalid_envelope)?;
        if fields.transfer_key != transfer_key {
            return Err(Rejection::invalid(
                "envelope_transfer_key_mismatch",
                "Envelope belongs to another transfer.",
            ));
        }
        if fields.source_node_key != node {
            return Err(Rejection(
                StatusCode::FORBIDDEN,
                "envelope_source_node_mismatch",
                "Envelope belongs to another source node.",
            ));
        }
        let size = single_header(headers, "content-length")
            .and_then(|value| value.parse::<u64>().ok())
            .filter(|size| *size > 0 && !headers.contains_key("transfer-encoding"))
            .ok_or(Rejection(
                StatusCode::LENGTH_REQUIRED,
                "content_length_required",
                "A positive fixed ciphertext length is required.",
            ))?;
        if size > self.max_upload_bytes {
            return Err(Rejection(
                StatusCode::PAYLOAD_TOO_LARGE,
                "upload_too_large",
                "Upload exceeds the configured limit.",
            ));
        }
        if size != fields.plaintext_size {
            return Err(Rejection::invalid(
                "ciphertext_size_mismatch",
                "Ciphertext length differs from the envelope.",
            ));
        }
        let sha256 = single_header(headers, CIPHERTEXT_DIGEST)
            .filter(|value| {
                value.len() == 64
                    && value
                        .bytes()
                        .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
            })
            .ok_or_else(|| {
                Rejection::invalid(
                    "ciphertext_digest_invalid",
                    "A lowercase ciphertext SHA-256 is required.",
                )
            })?;
        Ok(Upload {
            transfer_key,
            node,
            secret,
            envelope,
            size,
            sha256,
            role,
        })
    }

    async fn stage(
        &self,
        body: &mut Incoming,
        size: u64,
        digest: &str,
    ) -> Result<StagedFile, Rejection> {
        let mut writer = self.staging.writer(size).map_err(StageError::Io)?;
        while let Some(frame) = timeout(BODY_IDLE_TIMEOUT, body.frame())
            .await
            .map_err(|_| {
                Rejection(
                    StatusCode::REQUEST_TIMEOUT,
                    "upload_timeout",
                    "Upload made no progress.",
                )
            })?
        {
            let frame = frame
                .map_err(|_| Rejection::invalid("upload_interrupted", "Upload was interrupted."))?;
            if let Some(data) = frame.data_ref() {
                writer.write(data).await?;
            }
        }
        Ok(writer.publish(digest).await?)
    }

    async fn handoff(&self, upload: &Upload<'_>, staged: &StagedFile) -> Option<Reply> {
        let data = serde_json::to_vec(&Handoff {
            transfer_key: upload.transfer_key,
            source_node_key: upload.node,
            media_role: &upload.role,
            envelope: upload.envelope,
            staged_name: &staged.name,
            ciphertext_size: staged.size,
            ciphertext_sha256: &staged.digest,
        })
        .ok()?;
        let request = Request::post(format!(
            "{ROUTE_PREFIX}{}/media/staged/",
            upload.transfer_key
        ))
        .header("Host", "localhost")
        .header("Connection", "close")
        .header(CONTENT_TYPE, "application/json")
        .header(CONTENT_LENGTH, data.len().to_string())
        .header(NODE_KEY, upload.node)
        .header(NODE_SECRET, upload.secret)
        .header("x-hub-gateway-client-identity", upload.node)
        .body(Full::new(Bytes::from(data)))
        .ok()?;
        let stream = UnixStream::connect(&self.socket).await.ok()?;
        let (mut client, connection) = hyper::client::conn::http1::handshake(TokioIo::new(stream))
            .await
            .ok()?;
        let driver = tokio::spawn(connection);
        struct Driver(tokio::task::JoinHandle<hyper::Result<()>>);
        impl Drop for Driver {
            fn drop(&mut self) {
                self.0.abort();
            }
        }
        let _driver = Driver(driver);
        let (head, body) = client.send_request(request).await.ok()?.into_parts();
        let bytes = Limited::new(body, MAX_REPLY_BYTES)
            .collect()
            .await
            .ok()?
            .to_bytes();
        let mut reply = Response::new(Full::new(bytes));
        *reply.status_mut() = head.status;
        if let Some(content_type) = head.headers.get(CONTENT_TYPE) {
            reply
                .headers_mut()
                .insert(CONTENT_TYPE, content_type.clone());
        }
        Some(reply)
    }

    async fn process(
        &self,
        request: Request<Incoming>,
        identity: Option<&str>,
    ) -> Result<Reply, Rejection> {
        let (parts, mut body) = request.into_parts();
        // Keep header storage separate so references remain valid while streaming the body.
        let head = Request::from_parts(parts, ());
        let upload = self.validate(&head, identity)?;
        let staged = timeout(
            self.upload_timeout,
            self.stage(&mut body, upload.size, upload.sha256),
        )
        .await
        .map_err(|_| {
            Rejection(
                StatusCode::REQUEST_TIMEOUT,
                "upload_timeout",
                "Upload exceeded the total time limit.",
            )
        })??;
        println!(
            "{}",
            json!({
            "event": "hub_gateway.staged",
            "transfer_key_sha256": sha256_hex(upload.transfer_key.as_bytes()),
                "ciphertext_size": staged.size, "ciphertext_sha256": staged.digest
            })
        );
        timeout(self.handoff_timeout, self.handoff(&upload, &staged))
            .await
            .ok()
            .flatten()
            .ok_or_else(Rejection::receiver)
    }

    pub async fn handle(
        &self,
        request: Request<Incoming>,
        identity: Option<&str>,
    ) -> Result<Reply, Infallible> {
        Ok(self
            .process(request, identity)
            .await
            .unwrap_or_else(Rejection::response))
    }
}
