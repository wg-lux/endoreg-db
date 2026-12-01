//! Shared validation for the chunked encrypted media format (versions one and two).
//!
//! Version two authenticates the final chunk, so whole-chunk truncation or
//! extension fails; selects the wrapping key by an explicit key identifier; and
//! binds the wrapped data key to an authenticated random file identifier.
use crate::encryption::status::LX_ENCRYPTED_MAGIC;
use crate::errors::{integrity_error, validation_error};
use aes::{Aes128, Aes192, Aes256};
use aes_gcm::aead::consts::U12;
use aes_gcm::aead::{Aead, KeyInit, Payload};
use aes_gcm::{AesGcm, Nonce};
use base64::engine::general_purpose::URL_SAFE;
use base64::Engine;
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use pyo3_stub_gen::derive::gen_stub_pyfunction;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::io::Read;

pub(crate) const WRAP_AAD: &[u8] = b"lx-annotate:dek-wrap:v1";
pub(crate) const WRAP_AAD_V2_PREFIX: &[u8] = b"lx-annotate:dek-wrap:v2";
pub(crate) const CHUNK_AAD_V2_PREFIX: &[u8] = b"lx-annotate:chunk:v2";
pub(crate) const KEY_ID_DOMAIN: &[u8] = b"lx-annotate:master-key-id:v2\x00";
pub(crate) const MAX_HEADER_BYTES: usize = 64 * 1024;
pub(crate) const MAX_CHUNK_BYTES: u64 = 64 * 1024 * 1024;
pub(crate) const AUTHENTICATION_TAG_BYTES: u64 = 16;
const ALGORITHM_V1: &str = "AESGCM-chunked-v1";
const ALGORITHM_V2: &str = "AESGCM-chunked-v2";

// Field order is the canonical sorted JSON order authenticated by the records.
#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct HeaderPayloadV1 {
    algorithm: String,
    chunk_size: u64,
    nonce_prefix: String,
    version: u64,
    wrap_nonce: String,
    wrapped_dek: String,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct HeaderPayloadV2 {
    algorithm: String,
    chunk_size: u64,
    file_id: String,
    key_id: String,
    nonce_prefix: String,
    version: u64,
    wrap_nonce: String,
    wrapped_dek: String,
}

#[derive(Debug)]
pub(crate) struct EncryptedHeader {
    pub(crate) version: u64,
    pub(crate) chunk_size: u64,
    pub(crate) wrapped_dek: [u8; 48],
    pub(crate) wrap_nonce: [u8; 12],
    pub(crate) nonce_prefix: [u8; 8],
    pub(crate) key_id: Option<[u8; 16]>,
    pub(crate) file_id: Option<[u8; 16]>,
}

impl EncryptedHeader {
    /// Version two requires an authenticated terminal chunk.
    pub(crate) fn authenticates_end(&self) -> bool {
        self.version == 2
    }
}

pub(crate) fn invalid_data(message: impl Into<String>) -> std::io::Error {
    std::io::Error::new(std::io::ErrorKind::InvalidData, message.into())
}

fn decode_field<const N: usize>(value: &str) -> std::io::Result<[u8; N]> {
    let decoded = URL_SAFE
        .decode(value)
        .map_err(|_| invalid_data("encrypted header base64 is invalid"))?;
    if URL_SAFE.encode(&decoded) != value {
        return Err(invalid_data("encrypted header base64 is not canonical"));
    }
    decoded
        .try_into()
        .map_err(|_| invalid_data("encrypted header key material has invalid length"))
}

fn validate_chunk_size(chunk_size: u64) -> std::io::Result<()> {
    if chunk_size == 0 || chunk_size > MAX_CHUNK_BYTES {
        return Err(invalid_data(
            "encrypted chunk size exceeds the bounded contract",
        ));
    }
    Ok(())
}

fn bounded_header_length(length: [u8; 4]) -> std::io::Result<usize> {
    let size = u32::from_be_bytes(length) as usize;
    if size == 0 || size > MAX_HEADER_BYTES {
        return Err(invalid_data("encrypted header length is invalid"));
    }
    Ok(size)
}

/// Decode the bounded big-endian header length read from the caller's stream.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn encrypted_header_byte_length(length: &Bound<'_, PyBytes>) -> PyResult<usize> {
    let length = length
        .as_bytes()
        .try_into()
        .map_err(|_| integrity_error("Encrypted file header length is truncated"))?;
    bounded_header_length(length)
        .map_err(|_| integrity_error("Encrypted file header exceeds its size limit"))
}

/// Serialize a validated LXENC header in its canonical compact JSON byte form.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn serialize_encrypted_header<'py>(
    py: Python<'py>,
    version: u64,
    chunk_size: u64,
    key_material: (
        Bound<'py, PyBytes>,
        Bound<'py, PyBytes>,
        Bound<'py, PyBytes>,
    ),
    identifiers: (Option<Bound<'py, PyBytes>>, Option<Bound<'py, PyBytes>>),
) -> PyResult<Py<PyBytes>> {
    validate_chunk_size(chunk_size).map_err(|error| validation_error(error.to_string()))?;
    let (wrapped_dek, wrap_nonce, nonce_prefix) = key_material;
    let (key_id, file_id) = identifiers;
    if wrapped_dek.as_bytes().len() != 48
        || wrap_nonce.as_bytes().len() != 12
        || nonce_prefix.as_bytes().len() != 8
    {
        return Err(integrity_error("Malformed encrypted file key material"));
    }
    let wrapped_dek = URL_SAFE.encode(wrapped_dek.as_bytes());
    let wrap_nonce = URL_SAFE.encode(wrap_nonce.as_bytes());
    let nonce_prefix = URL_SAFE.encode(nonce_prefix.as_bytes());
    let encoded = match (version, key_id, file_id) {
        (1, None, None) => serde_json::to_vec(&HeaderPayloadV1 {
            algorithm: ALGORITHM_V1.into(),
            chunk_size,
            nonce_prefix,
            version,
            wrap_nonce,
            wrapped_dek,
        }),
        (2, Some(key_id), Some(file_id))
            if key_id.as_bytes().len() == 16 && file_id.as_bytes().len() == 16 =>
        {
            serde_json::to_vec(&HeaderPayloadV2 {
                algorithm: ALGORITHM_V2.into(),
                chunk_size,
                file_id: URL_SAFE.encode(file_id.as_bytes()),
                key_id: URL_SAFE.encode(key_id.as_bytes()),
                nonce_prefix,
                version,
                wrap_nonce,
                wrapped_dek,
            })
        }
        (1, _, _) => {
            return Err(integrity_error(
                "Version one encrypted headers carry no identifiers",
            ))
        }
        (2, _, _) => {
            return Err(integrity_error(
                "Encrypted file header identifiers are malformed",
            ))
        }
        _ => {
            return Err(integrity_error(
                "Unsupported encrypted file header version or algorithm",
            ))
        }
    }
    .map_err(|error| integrity_error(error.to_string()))?;
    Ok(PyBytes::new_bound(py, &encoded).unbind())
}

pub(crate) fn parse_header(data: &[u8]) -> std::io::Result<EncryptedHeader> {
    if data.is_empty() || data.len() > MAX_HEADER_BYTES {
        return Err(invalid_data("encrypted header length is invalid"));
    }
    // Each version is a closed schema: unknown, missing or duplicate fields fail.
    if let Ok(payload) = serde_json::from_slice::<HeaderPayloadV2>(data) {
        if payload.version != 2 || payload.algorithm != ALGORITHM_V2 {
            return Err(invalid_data("unsupported encrypted header contract"));
        }
        validate_chunk_size(payload.chunk_size)?;
        return Ok(EncryptedHeader {
            version: 2,
            chunk_size: payload.chunk_size,
            wrapped_dek: decode_field(&payload.wrapped_dek)?,
            wrap_nonce: decode_field(&payload.wrap_nonce)?,
            nonce_prefix: decode_field(&payload.nonce_prefix)?,
            key_id: Some(decode_field(&payload.key_id)?),
            file_id: Some(decode_field(&payload.file_id)?),
        });
    }
    let payload: HeaderPayloadV1 = serde_json::from_slice(data)
        .map_err(|_| invalid_data("encrypted header JSON is invalid"))?;
    if payload.version != 1 || payload.algorithm != ALGORITHM_V1 {
        return Err(invalid_data("unsupported encrypted header contract"));
    }
    validate_chunk_size(payload.chunk_size)?;
    Ok(EncryptedHeader {
        version: 1,
        chunk_size: payload.chunk_size,
        wrapped_dek: decode_field(&payload.wrapped_dek)?,
        wrap_nonce: decode_field(&payload.wrap_nonce)?,
        nonce_prefix: decode_field(&payload.nonce_prefix)?,
        key_id: None,
        file_id: None,
    })
}

pub(crate) fn read_header(source: &mut impl Read) -> std::io::Result<(EncryptedHeader, Vec<u8>)> {
    let mut magic = [0_u8; 8];
    source.read_exact(&mut magic)?;
    if &magic != LX_ENCRYPTED_MAGIC {
        return Err(invalid_data("unsupported encrypted file format"));
    }
    let mut length = [0_u8; 4];
    source.read_exact(&mut length)?;
    let size = bounded_header_length(length)?;
    let mut encoded = vec![0_u8; size];
    source.read_exact(&mut encoded)?;
    Ok((parse_header(&encoded)?, encoded))
}

/// Non-secret identifier of a master key: a domain-separated SHA-256 prefix.
pub(crate) fn master_key_id(key: &[u8]) -> [u8; 16] {
    let mut hasher = Sha256::new();
    hasher.update(KEY_ID_DOMAIN);
    hasher.update(key);
    let digest = hasher.finalize();
    let mut identifier = [0_u8; 16];
    identifier.copy_from_slice(&digest[..16]);
    identifier
}

/// Associated data for one chunk; version two authenticates whether it is final.
pub(crate) fn chunk_aad(header: &EncryptedHeader, header_bytes: &[u8], is_final: bool) -> Vec<u8> {
    if !header.authenticates_end() {
        return header_bytes.to_vec();
    }
    let mut aad = Vec::with_capacity(CHUNK_AAD_V2_PREFIX.len() + 1 + header_bytes.len());
    aad.extend_from_slice(CHUNK_AAD_V2_PREFIX);
    aad.push(u8::from(is_final));
    aad.extend_from_slice(header_bytes);
    aad
}

/// Validate a chunk's ciphertext length for its position.
///
/// Every non-final chunk is full. A final chunk carries at least one byte, except
/// that a version-two empty file consists of exactly one empty terminal chunk.
pub(crate) fn validate_chunk_length(
    header: &EncryptedHeader,
    counter: u64,
    ciphertext_length: u64,
    is_final: bool,
) -> std::io::Result<()> {
    let full = header.chunk_size + AUTHENTICATION_TAG_BYTES;
    let valid = if is_final {
        let minimum = if header.authenticates_end() && counter == 0 {
            AUTHENTICATION_TAG_BYTES
        } else {
            AUTHENTICATION_TAG_BYTES + 1
        };
        (minimum..=full).contains(&ciphertext_length)
    } else {
        ciphertext_length == full
    };
    if !valid {
        return Err(invalid_data(
            "encrypted chunk length does not match chunk geometry",
        ));
    }
    Ok(())
}

pub(crate) fn chunk_nonce(header: &EncryptedHeader, counter: u64) -> std::io::Result<Vec<u8>> {
    let sequence =
        u32::try_from(counter).map_err(|_| invalid_data("encrypted chunk counter overflowed"))?;
    let mut nonce = header.nonce_prefix.to_vec();
    nonce.extend_from_slice(&sequence.to_be_bytes());
    Ok(nonce)
}

enum AesGcmMode {
    Encrypt,
    Decrypt,
}

fn transform_aes_gcm(
    key: &[u8],
    nonce: &[u8],
    message: &[u8],
    aad: &[u8],
    mode: AesGcmMode,
) -> std::io::Result<Result<Vec<u8>, aes_gcm::Error>> {
    fn transform<C: Aead<NonceSize = U12> + KeyInit>(
        key: &[u8],
        nonce: &Nonce<U12>,
        payload: Payload<'_, '_>,
        mode: AesGcmMode,
    ) -> std::io::Result<Result<Vec<u8>, aes_gcm::Error>> {
        let cipher = C::new_from_slice(key).map_err(|_| invalid_data("invalid key"))?;
        Ok(match mode {
            AesGcmMode::Encrypt => cipher.encrypt(nonce, payload),
            AesGcmMode::Decrypt => cipher.decrypt(nonce, payload),
        })
    }
    if nonce.len() != 12 {
        return Err(invalid_data("AES-GCM nonce must contain 12 bytes"));
    }
    let nonce = Nonce::from_slice(nonce);
    let payload = Payload { msg: message, aad };
    match key.len() {
        16 => transform::<AesGcm<Aes128, U12>>(key, nonce, payload, mode),
        24 => transform::<AesGcm<Aes192, U12>>(key, nonce, payload, mode),
        32 => transform::<AesGcm<Aes256, U12>>(key, nonce, payload, mode),
        _ => Err(invalid_data("AES-GCM key must contain 16, 24, or 32 bytes")),
    }
}

pub(crate) fn decrypt_aes_gcm(
    key: &[u8],
    nonce: &[u8],
    ciphertext: &[u8],
    aad: &[u8],
) -> std::io::Result<Vec<u8>> {
    transform_aes_gcm(key, nonce, ciphertext, aad, AesGcmMode::Decrypt)?
        .map_err(|_| invalid_data("AES-GCM authentication failed"))
}

fn validated_chunk_context(
    data: &[u8],
    counter: u64,
    ciphertext_length: u64,
    is_final: bool,
) -> std::io::Result<(Vec<u8>, Vec<u8>)> {
    let header = parse_header(data)?;
    validate_chunk_length(&header, counter, ciphertext_length, is_final)?;
    let nonce = chunk_nonce(&header, counter)?;
    let aad = chunk_aad(&header, data, is_final);
    Ok((nonce, aad))
}

fn file_wrapping_aad(key_id: &[u8; 16], file_id: &[u8; 16]) -> Vec<u8> {
    let mut aad = Vec::with_capacity(WRAP_AAD_V2_PREFIX.len() + 32);
    aad.extend_from_slice(WRAP_AAD_V2_PREFIX);
    aad.extend_from_slice(key_id);
    aad.extend_from_slice(file_id);
    aad
}

enum KeyAuthentication {
    Authenticated(Vec<u8>),
    WrongGeneration,
    InvalidTag,
}

fn authenticate_wrapped_data_key(
    header: &EncryptedHeader,
    key: &[u8],
) -> std::io::Result<KeyAuthentication> {
    let scoped_aad;
    let aad = match (header.key_id, header.file_id) {
        (Some(key_id), Some(file_id)) => {
            if master_key_id(key) != key_id {
                return Ok(KeyAuthentication::WrongGeneration);
            }
            scoped_aad = file_wrapping_aad(&key_id, &file_id);
            scoped_aad.as_slice()
        }
        _ => WRAP_AAD,
    };
    match transform_aes_gcm(
        key,
        &header.wrap_nonce,
        &header.wrapped_dek,
        aad,
        AesGcmMode::Decrypt,
    )? {
        Ok(dek) if dek.len() == 32 => Ok(KeyAuthentication::Authenticated(dek)),
        Ok(_) => Err(invalid_data(
            "unwrapped data encryption key has invalid length",
        )),
        Err(_) => Ok(KeyAuthentication::InvalidTag),
    }
}

/// Unwrap with one explicit key; version two requires its key identifier to match.
pub(crate) fn unwrap_data_key_with(
    header: &EncryptedHeader,
    key: &[u8],
) -> std::io::Result<Vec<u8>> {
    match authenticate_wrapped_data_key(header, key)? {
        KeyAuthentication::Authenticated(dek) => Ok(dek),
        KeyAuthentication::WrongGeneration => Err(invalid_data(
            "No configured generation authenticated the file",
        )),
        KeyAuthentication::InvalidTag => Err(invalid_data("AES-GCM authentication failed")),
    }
}

/// Unwrap with the configured generations. Version two selects exactly one key
/// by identifier; version one keeps its legacy trial authentication.
pub(crate) fn unwrap_data_key(
    header: &EncryptedHeader,
    keys: &[Vec<u8>],
) -> std::io::Result<Vec<u8>> {
    if let Some(key_id) = header.key_id {
        if let Some(key) = keys.iter().find(|key| master_key_id(key) == key_id) {
            return unwrap_data_key_with(header, key);
        }
    } else {
        for key in keys {
            if let Ok(dek) = unwrap_data_key_with(header, key) {
                return Ok(dek);
            }
        }
    }
    Err(invalid_data(
        "No configured generation authenticated the file",
    ))
}

type ParsedHeaderTuple = (
    u64,
    String,
    u64,
    Py<PyBytes>,
    Py<PyBytes>,
    Py<PyBytes>,
    Option<Py<PyBytes>>,
    Option<Py<PyBytes>>,
);

/// Validate the shared encrypted header contract including versioned identifiers.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn parse_encrypted_header_metadata(
    py: Python<'_>,
    data: &Bound<'_, PyBytes>,
) -> PyResult<ParsedHeaderTuple> {
    let header =
        parse_header(data.as_bytes()).map_err(|error| integrity_error(error.to_string()))?;
    let algorithm = if header.version == 2 {
        ALGORITHM_V2
    } else {
        ALGORITHM_V1
    };
    Ok((
        header.version,
        algorithm.into(),
        header.chunk_size,
        PyBytes::new_bound(py, &header.wrapped_dek).unbind(),
        PyBytes::new_bound(py, &header.wrap_nonce).unbind(),
        PyBytes::new_bound(py, &header.nonce_prefix).unbind(),
        header
            .key_id
            .map(|value| PyBytes::new_bound(py, &value).unbind()),
        header
            .file_id
            .map(|value| PyBytes::new_bound(py, &value).unbind()),
    ))
}

/// Validate the shared encrypted header contract.
// Preserve the original six-field API while sharing the same parser.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn parse_encrypted_header(
    py: Python<'_>,
    data: &Bound<'_, PyBytes>,
) -> PyResult<(u64, String, u64, Py<PyBytes>, Py<PyBytes>, Py<PyBytes>)> {
    let (version, algorithm, size, dek, wrap_nonce, nonce_prefix, _, _) =
        parse_encrypted_header_metadata(py, data)?;
    Ok((version, algorithm, size, dek, wrap_nonce, nonce_prefix))
}

/// Validate chunk geometry and return the shared nonce and associated data.
#[pyfunction]
pub(crate) fn encrypted_chunk_context(
    py: Python<'_>,
    data: &Bound<'_, PyBytes>,
    counter: u64,
    ciphertext_length: u64,
    r#final: bool,
) -> PyResult<(Py<PyBytes>, Py<PyBytes>)> {
    let (nonce, aad) =
        validated_chunk_context(data.as_bytes(), counter, ciphertext_length, r#final)
            .map_err(|error| integrity_error(error.to_string()))?;
    Ok((
        PyBytes::new_bound(py, &nonce).unbind(),
        PyBytes::new_bound(py, &aad).unbind(),
    ))
}

/// Encrypt one bounded chunk and return its length-prefixed record.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn encrypt_encrypted_chunk(
    py: Python<'_>,
    header_bytes: &Bound<'_, PyBytes>,
    data_key: &Bound<'_, PyBytes>,
    plaintext: &Bound<'_, PyBytes>,
    counter: u64,
    is_final: bool,
) -> PyResult<Py<PyBytes>> {
    let header_bytes = header_bytes.as_bytes();
    let data_key = data_key.as_bytes();
    let plaintext = plaintext.as_bytes();
    let ciphertext = py
        .allow_threads(|| {
            let length = plaintext.len() as u64 + AUTHENTICATION_TAG_BYTES;
            let (nonce, aad) = validated_chunk_context(header_bytes, counter, length, is_final)?;
            transform_aes_gcm(data_key, &nonce, plaintext, &aad, AesGcmMode::Encrypt)?
                .map_err(|_| invalid_data("AES-GCM encryption failed"))
        })
        .map_err(|error| integrity_error(error.to_string()))?;
    let size = u32::try_from(ciphertext.len())
        .map_err(|_| integrity_error("encrypted chunk length overflowed"))?;
    let length_prefix = size.to_be_bytes();
    PyBytes::new_bound_with(py, length_prefix.len() + ciphertext.len(), |record| {
        let (prefix, body) = record.split_at_mut(length_prefix.len());
        prefix.copy_from_slice(&length_prefix);
        body.copy_from_slice(&ciphertext);
        Ok(())
    })
    .map(Bound::unbind)
}

/// Decrypt one bounded chunk. None indicates failed authentication.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn decrypt_encrypted_chunk(
    py: Python<'_>,
    header_bytes: &Bound<'_, PyBytes>,
    data_key: &Bound<'_, PyBytes>,
    ciphertext: &Bound<'_, PyBytes>,
    counter: u64,
    is_final: bool,
) -> PyResult<Option<Py<PyBytes>>> {
    let header_bytes = header_bytes.as_bytes();
    let data_key = data_key.as_bytes();
    let ciphertext = ciphertext.as_bytes();
    let plaintext = py
        .allow_threads(|| {
            let (nonce, aad) =
                validated_chunk_context(header_bytes, counter, ciphertext.len() as u64, is_final)?;
            transform_aes_gcm(data_key, &nonce, ciphertext, &aad, AesGcmMode::Decrypt)
        })
        .map_err(|error| integrity_error(error.to_string()))?;
    Ok(plaintext
        .ok()
        .map(|data| PyBytes::new_bound(py, &data).unbind()))
}

fn validate_media_master_key(key: &[u8]) -> PyResult<()> {
    if matches!(key.len(), 16 | 24 | 32) {
        Ok(())
    } else {
        Err(validation_error(
            "master_key must be 16, 24, or 32 bytes for AES-GCM.",
        ))
    }
}

/// Derive the non-secret LXENC version-two identifier of a valid local key.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn encrypted_master_key_id(
    py: Python<'_>,
    master_key: &Bound<'_, PyBytes>,
) -> PyResult<Py<PyBytes>> {
    let master_key = master_key.as_bytes();
    validate_media_master_key(master_key)?;
    Ok(PyBytes::new_bound(py, &master_key_id(master_key)).unbind())
}

/// Wrap one data key for a new version-two file.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn wrap_encrypted_file_data_key(
    py: Python<'_>,
    master_key: &Bound<'_, PyBytes>,
    data_key: &Bound<'_, PyBytes>,
    wrap_nonce: &Bound<'_, PyBytes>,
    file_id: &Bound<'_, PyBytes>,
) -> PyResult<Py<PyBytes>> {
    let master_key = master_key.as_bytes();
    validate_media_master_key(master_key)?;
    let data_key = data_key.as_bytes();
    if data_key.len() != 32 {
        return Err(validation_error("File data key must contain 32 bytes"));
    }
    let file_id = file_id
        .as_bytes()
        .try_into()
        .map_err(|_| validation_error("File identifier must contain 16 bytes"))?;
    let aad = file_wrapping_aad(&master_key_id(master_key), file_id);
    let wrapped = transform_aes_gcm(
        master_key,
        wrap_nonce.as_bytes(),
        data_key,
        &aad,
        AesGcmMode::Encrypt,
    )
    .map_err(|error| integrity_error(error.to_string()))?
    .map_err(|_| integrity_error("AES-GCM encryption failed"))?;
    Ok(PyBytes::new_bound(py, &wrapped).unbind())
}

/// Authenticate a version-one or version-two wrapped data key. Failure to authenticate returns None.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn unwrap_encrypted_file_data_key(
    py: Python<'_>,
    header_bytes: &Bound<'_, PyBytes>,
    master_key: &Bound<'_, PyBytes>,
) -> PyResult<Option<Py<PyBytes>>> {
    let value_error = |error: std::io::Error| integrity_error(error.to_string());
    let header = parse_header(header_bytes.as_bytes()).map_err(value_error)?;
    let master_key = master_key.as_bytes();
    validate_file_wrapping_key(&header, master_key)?;
    match authenticate_wrapped_data_key(&header, master_key).map_err(value_error)? {
        KeyAuthentication::Authenticated(dek) => Ok(Some(PyBytes::new_bound(py, &dek).unbind())),
        KeyAuthentication::WrongGeneration | KeyAuthentication::InvalidTag => Ok(None),
    }
}

fn validate_file_wrapping_key(header: &EncryptedHeader, key: &[u8]) -> PyResult<()> {
    if header.authenticates_end() {
        validate_media_master_key(key)
    } else if matches!(key.len(), 16 | 24 | 32) {
        Ok(())
    } else {
        Err(validation_error(
            "AESGCM key must be 128, 192, or 256 bits.",
        ))
    }
}

/// Return the first authenticated candidate index and whether a named generation
/// failed authentication under strict identifier selection.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn resolve_encrypted_file_master_key(
    header_bytes: &Bound<'_, PyBytes>,
    master_keys: Vec<Py<PyBytes>>,
    stop_at_identifier_match: bool,
) -> PyResult<(Option<usize>, bool)> {
    let value_error = |error: std::io::Error| integrity_error(error.to_string());
    let header = parse_header(header_bytes.as_bytes()).map_err(value_error)?;
    let py = header_bytes.py();
    for (index, key) in master_keys.iter().enumerate() {
        let key = key.bind(py).as_bytes();
        validate_file_wrapping_key(&header, key)?;
        match authenticate_wrapped_data_key(&header, key).map_err(value_error)? {
            KeyAuthentication::Authenticated(_) => return Ok((Some(index), false)),
            KeyAuthentication::InvalidTag
                if stop_at_identifier_match && header.authenticates_end() =>
            {
                return Ok((None, true));
            }
            KeyAuthentication::WrongGeneration | KeyAuthentication::InvalidTag => {}
        }
    }
    Ok((None, false))
}
