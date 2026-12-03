//! Shared validation for the chunked encrypted media format (versions one and two).
//!
//! Version two authenticates the final chunk, so whole-chunk truncation or
//! extension fails; selects the wrapping key by an explicit key identifier; and
//! binds the wrapped data key to an authenticated random file identifier.
use aes::{Aes128, Aes192, Aes256};
use aes_gcm::aead::consts::U12;
use aes_gcm::aead::{Aead, KeyInit, Payload};
use aes_gcm::{AesGcm, Nonce};
use base64::engine::general_purpose::URL_SAFE;
use base64::Engine;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::io::Read;

pub const LX_ENCRYPTED_MAGIC: &[u8; 8] = b"LXENC01\n";
pub const WRAP_AAD: &[u8] = b"lx-annotate:dek-wrap:v1";
pub const WRAP_AAD_V2_PREFIX: &[u8] = b"lx-annotate:dek-wrap:v2";
pub const CHUNK_AAD_V2_PREFIX: &[u8] = b"lx-annotate:chunk:v2";
pub const KEY_ID_DOMAIN: &[u8] = b"lx-annotate:master-key-id:v2\x00";
pub const MAX_HEADER_BYTES: usize = 64 * 1024;
pub const MAX_CHUNK_BYTES: u64 = 64 * 1024 * 1024;
pub const AUTHENTICATION_TAG_BYTES: u64 = 16;
pub const ALGORITHM_V1: &str = "AESGCM-chunked-v1";
pub const ALGORITHM_V2: &str = "AESGCM-chunked-v2";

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

pub fn encode_header(header: &EncryptedHeader) -> Result<Vec<u8>, serde_json::Error> {
    let wrapped_dek = URL_SAFE.encode(header.wrapped_dek);
    let nonce_prefix = URL_SAFE.encode(header.nonce_prefix);
    let wrap_nonce = URL_SAFE.encode(header.wrap_nonce);
    match (header.key_id, header.file_id) {
        (Some(key_id), Some(file_id)) => serde_json::to_vec(&HeaderPayloadV2 {
            algorithm: ALGORITHM_V2.into(),
            chunk_size: header.chunk_size,
            file_id: URL_SAFE.encode(file_id),
            key_id: URL_SAFE.encode(key_id),
            nonce_prefix,
            version: header.version,
            wrap_nonce,
            wrapped_dek,
        }),
        _ => serde_json::to_vec(&HeaderPayloadV1 {
            algorithm: ALGORITHM_V1.into(),
            chunk_size: header.chunk_size,
            nonce_prefix,
            version: header.version,
            wrap_nonce,
            wrapped_dek,
        }),
    }
}

#[derive(Debug)]
pub struct EncryptedHeader {
    pub version: u64,
    pub chunk_size: u64,
    pub wrapped_dek: [u8; 48],
    pub wrap_nonce: [u8; 12],
    pub nonce_prefix: [u8; 8],
    pub key_id: Option<[u8; 16]>,
    pub file_id: Option<[u8; 16]>,
}

impl EncryptedHeader {
    /// Version two requires an authenticated terminal chunk.
    pub fn authenticates_end(&self) -> bool {
        self.version == 2
    }
}

pub fn invalid_data(message: impl Into<String>) -> std::io::Error {
    std::io::Error::new(std::io::ErrorKind::InvalidData, message.into())
}

#[derive(Debug)]
pub struct AuthenticationFailure(&'static str);

impl std::fmt::Display for AuthenticationFailure {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str(self.0)
    }
}

impl std::error::Error for AuthenticationFailure {}

pub fn authentication_failure(message: &'static str) -> std::io::Error {
    std::io::Error::new(
        std::io::ErrorKind::InvalidData,
        AuthenticationFailure(message),
    )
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

pub fn validate_chunk_size(chunk_size: u64) -> std::io::Result<()> {
    if chunk_size == 0 || chunk_size > MAX_CHUNK_BYTES {
        return Err(invalid_data(
            "encrypted chunk size exceeds the bounded contract",
        ));
    }
    Ok(())
}

pub fn bounded_header_length(length: [u8; 4]) -> std::io::Result<usize> {
    let size = u32::from_be_bytes(length) as usize;
    if size == 0 || size > MAX_HEADER_BYTES {
        return Err(invalid_data("encrypted header length is invalid"));
    }
    Ok(size)
}

pub fn parse_header(data: &[u8]) -> std::io::Result<EncryptedHeader> {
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

pub fn read_header(source: &mut impl Read) -> std::io::Result<(EncryptedHeader, Vec<u8>)> {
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
pub fn master_key_id(key: &[u8]) -> [u8; 16] {
    let mut hasher = Sha256::new();
    hasher.update(KEY_ID_DOMAIN);
    hasher.update(key);
    let digest = hasher.finalize();
    let mut identifier = [0_u8; 16];
    identifier.copy_from_slice(&digest[..16]);
    identifier
}

/// Associated data for one chunk; version two authenticates whether it is final.
pub fn chunk_aad(header: &EncryptedHeader, header_bytes: &[u8], is_final: bool) -> Vec<u8> {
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
pub fn validate_chunk_length(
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

pub fn chunk_nonce(header: &EncryptedHeader, counter: u64) -> std::io::Result<Vec<u8>> {
    let sequence =
        u32::try_from(counter).map_err(|_| invalid_data("encrypted chunk counter overflowed"))?;
    let mut nonce = header.nonce_prefix.to_vec();
    nonce.extend_from_slice(&sequence.to_be_bytes());
    Ok(nonce)
}

pub enum AesGcmMode {
    Encrypt,
    Decrypt,
}

pub fn transform_aes_gcm(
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

pub fn decrypt_aes_gcm(
    key: &[u8],
    nonce: &[u8],
    ciphertext: &[u8],
    aad: &[u8],
) -> std::io::Result<Vec<u8>> {
    transform_aes_gcm(key, nonce, ciphertext, aad, AesGcmMode::Decrypt)?
        .map_err(|_| invalid_data("AES-GCM authentication failed"))
}

pub fn validated_chunk_context(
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

pub fn file_wrapping_aad(key_id: &[u8; 16], file_id: &[u8; 16]) -> Vec<u8> {
    let mut aad = Vec::with_capacity(WRAP_AAD_V2_PREFIX.len() + 32);
    aad.extend_from_slice(WRAP_AAD_V2_PREFIX);
    aad.extend_from_slice(key_id);
    aad.extend_from_slice(file_id);
    aad
}

pub enum KeyAuthentication {
    Authenticated(Vec<u8>),
    WrongGeneration,
    InvalidTag,
}

pub fn authenticate_wrapped_data_key(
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
pub fn unwrap_data_key_with(header: &EncryptedHeader, key: &[u8]) -> std::io::Result<Vec<u8>> {
    match authenticate_wrapped_data_key(header, key)? {
        KeyAuthentication::Authenticated(dek) => Ok(dek),
        KeyAuthentication::WrongGeneration => Err(authentication_failure(
            "No configured generation authenticated the file",
        )),
        KeyAuthentication::InvalidTag => {
            Err(authentication_failure("AES-GCM authentication failed"))
        }
    }
}

/// Unwrap with the configured generations. Version two selects exactly one key
/// by identifier; version one keeps its legacy trial authentication.
pub fn unwrap_data_key(header: &EncryptedHeader, keys: &[Vec<u8>]) -> std::io::Result<Vec<u8>> {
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
    Err(authentication_failure(
        "No configured generation authenticated the file",
    ))
}
