#![forbid(unsafe_code)]

mod intake;

use endoreg_atomic_stage::StageDirectory;
use hyper::server::conn::http1;
use hyper::service::service_fn;
use hyper_util::rt::{TokioIo, TokioTimer};
use rustls::pki_types::pem::PemObject;
use rustls::pki_types::{CertificateDer, PrivateKeyDer};
use rustls::server::WebPkiClientVerifier;
use rustls::{RootCertStore, ServerConfig};
use serde_json::json;
use std::env;
use std::fs::File;
use std::io::{BufReader, Error, Result};
use std::net::SocketAddr;
use std::os::unix::fs::PermissionsExt;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;
use tokio::net::TcpListener;
use tokio::sync::Semaphore;
use tokio::time::timeout;
use tokio_rustls::TlsAcceptor;
use x509_parser::prelude::*;

const LISTEN: &str = "ENDOREG_HUB_GATEWAY_LISTEN";
const SERVER_CERT: &str = "ENDOREG_HUB_GATEWAY_SERVER_CERT_FILE";
const SERVER_KEY: &str = "ENDOREG_HUB_GATEWAY_SERVER_KEY_FILE";
const CLIENT_CA: &str = "ENDOREG_HUB_GATEWAY_CLIENT_CA_FILE";
const STAGING_DIR: &str = "ENDOREG_HUB_GATEWAY_STAGING_DIR";
const HANDOFF_SOCKET: &str = "ENDOREG_HUB_GATEWAY_HANDOFF_SOCKET";
const MAX_UPLOAD_BYTES: &str = "ENDOREG_HUB_GATEWAY_MAX_UPLOAD_BYTES";
const MAX_CONNECTIONS: &str = "ENDOREG_HUB_GATEWAY_MAX_CONNECTIONS";
const UPLOAD_TIMEOUT: &str = "ENDOREG_HUB_GATEWAY_UPLOAD_TIMEOUT_SECONDS";
const HANDOFF_TIMEOUT: &str = "ENDOREG_HUB_GATEWAY_HANDOFF_TIMEOUT_SECONDS";

fn setting(name: &str) -> Result<String> {
    env::var(name)
        .ok()
        .filter(|value| !value.trim().is_empty())
        .ok_or_else(|| Error::other(format!("{name}: setting is required")))
}

fn duration_setting(name: &str, default_seconds: u64) -> Result<Duration> {
    let seconds = match env::var(name) {
        Err(env::VarError::NotPresent) => Some(default_seconds),
        value => value.ok().and_then(|value| value.parse::<u64>().ok()),
    };
    seconds
        .filter(|seconds| (1..=86400).contains(seconds))
        .map(Duration::from_secs)
        .ok_or_else(|| Error::other(format!("{name}: expected 1 to 86400 seconds")))
}

fn pem(name: &str) -> Result<BufReader<File>> {
    let path = PathBuf::from(setting(name)?);
    let error = || Error::other(format!("{name}: expected a readable regular file"));
    if !path.metadata().is_ok_and(|metadata| metadata.is_file()) {
        return Err(error());
    }
    let file = endoreg_platform::open_nonblocking_read(&path, true).map_err(|_| error())?;
    let metadata = file.metadata().map_err(|_| error())?;
    if !metadata.is_file() {
        return Err(error());
    }
    if name == SERVER_KEY && metadata.permissions().mode() & 0o077 != 0 {
        return Err(Error::other(format!(
            "{name}: private key permissions are unsafe"
        )));
    }
    Ok(BufReader::new(file))
}

fn tls() -> Result<TlsAcceptor> {
    let server_chain = CertificateDer::pem_reader_iter(pem(SERVER_CERT)?)
        .collect::<std::result::Result<Vec<_>, _>>()
        .map_err(|_| Error::other(format!("{SERVER_CERT}: invalid PEM certificate")))?;
    if server_chain.is_empty() {
        return Err(Error::other(format!("{SERVER_CERT}: no certificates")));
    }
    let server_key = PrivateKeyDer::from_pem_reader(pem(SERVER_KEY)?)
        .map_err(|_| Error::other(format!("{SERVER_KEY}: invalid PEM private key")))?;
    let mut roots = RootCertStore::empty();
    for cert in CertificateDer::pem_reader_iter(pem(CLIENT_CA)?) {
        roots
            .add(cert.map_err(|_| Error::other(format!("{CLIENT_CA}: invalid PEM certificate")))?)
            .map_err(|_| Error::other(format!("{CLIENT_CA}: invalid certificate")))?;
    }
    #[expect(
        deprecated,
        reason = "ring stays the reviewed provider until the gateway moves to a post-quantum capable one"
    )]
    let provider = Arc::new(rustls::crypto::ring::default_provider());
    let verifier =
        WebPkiClientVerifier::builder_with_provider(Arc::new(roots), Arc::clone(&provider))
            .build()
            .map_err(|_| Error::other(format!("{CLIENT_CA}: no valid trust anchors")))?;
    let mut settings = ServerConfig::builder_with_provider(provider)
        .with_safe_default_protocol_versions()
        .map_err(Error::other)?
        .with_client_cert_verifier(verifier)
        .with_single_cert(server_chain, server_key)
        .map_err(|_| {
            Error::other(format!(
                "{SERVER_CERT} / {SERVER_KEY}: invalid TLS identity"
            ))
        })?;
    settings.alpn_protocols = vec![b"http/1.1".to_vec()];
    Ok(TlsAcceptor::from(Arc::new(settings)))
}

fn client_identity(certificate: &[u8]) -> Option<String> {
    let (remainder, certificate) = X509Certificate::from_der(certificate).ok()?;
    let mut names = certificate.subject().iter_common_name();
    let name = names.next()?.as_str().ok()?;
    (remainder.is_empty() && names.next().is_none() && intake::identifier(name, 253))
        .then(|| name.to_owned())
}

async fn run() -> Result<()> {
    let listen: SocketAddr = setting(LISTEN)?
        .parse()
        .map_err(|_| Error::other(format!("{LISTEN}: invalid socket address")))?;
    let limit = setting(MAX_UPLOAD_BYTES)?
        .parse::<u64>()
        .ok()
        .filter(|size| *size > 0)
        .ok_or_else(|| {
            Error::other(format!(
                "{MAX_UPLOAD_BYTES}: expected a positive byte limit"
            ))
        })?;
    let concurrency = match env::var(MAX_CONNECTIONS) {
        Ok(value) => value
            .parse::<usize>()
            .ok()
            .filter(|count| (1..=256).contains(count))
            .ok_or_else(|| {
                Error::other(format!("{MAX_CONNECTIONS}: expected a count from 1 to 256"))
            })?,
        Err(env::VarError::NotPresent) => 16,
        Err(_) => return Err(Error::other(format!("{MAX_CONNECTIONS}: invalid setting"))),
    };
    let socket = PathBuf::from(setting(HANDOFF_SOCKET)?);
    if !socket.is_absolute() {
        return Err(Error::other(format!(
            "{HANDOFF_SOCKET}: expected an absolute path"
        )));
    }
    let upload_timeout = duration_setting(UPLOAD_TIMEOUT, 21600)?;
    let handoff_timeout = duration_setting(HANDOFF_TIMEOUT, 3600)?;
    let acceptor = tls()?;
    let stage = StageDirectory::open(PathBuf::from(setting(STAGING_DIR)?))
        .map_err(|error| Error::other(format!("{STAGING_DIR}: {error}")))?;
    let gateway = Arc::new(intake::Gateway::new(
        stage,
        socket,
        limit,
        upload_timeout,
        handoff_timeout,
    )?);
    let listener = TcpListener::bind(listen)
        .await
        .map_err(|error| Error::other(format!("{LISTEN}: {error}")))?;
    let slots = Arc::new(Semaphore::new(concurrency));
    println!(
        "{}",
        json!({"event": "hub_gateway.listening", "max_connections": concurrency})
    );

    loop {
        let permit = Arc::clone(&slots)
            .acquire_owned()
            .await
            .map_err(Error::other)?;
        let (socket, _) = listener.accept().await?;
        let acceptor = acceptor.clone();
        let gateway = Arc::clone(&gateway);
        tokio::spawn(async move {
            let _permit = permit;
            let Ok(Ok(stream)) = timeout(Duration::from_secs(10), acceptor.accept(socket)).await
            else {
                println!(
                    "{}",
                    json!({"event": "hub_gateway.rejected", "rejection_code": "tls_client_authentication_failed"})
                );
                return;
            };
            let identity = stream
                .get_ref()
                .1
                .peer_certificates()
                .and_then(|certs| certs.first())
                .and_then(|cert| client_identity(cert.as_ref()));
            let connection = http1::Builder::new()
                .keep_alive(false)
                .max_buf_size(16384)
                .timer(TokioTimer::new())
                .header_read_timeout(Duration::from_secs(10))
                .serve_connection(
                    TokioIo::new(stream),
                    service_fn(|request| gateway.handle(request, identity.as_deref())),
                );
            if connection.await.is_err() {
                println!("{}", json!({"event": "hub_gateway.connection_closed"}));
            }
        });
    }
}

#[tokio::main]
async fn main() -> std::process::ExitCode {
    match run().await {
        Ok(()) => std::process::ExitCode::SUCCESS,
        Err(error) => {
            eprintln!(
                "{}",
                json!({"event": "hub_gateway.startup_failed", "detail": error.to_string()})
            );
            std::process::ExitCode::FAILURE
        }
    }
}
