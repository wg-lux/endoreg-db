//! Shared validation for the chunked encrypted media format (versions one and two).
//!
//! Version two authenticates the final chunk, so whole-chunk truncation or
//! extension fails; selects the wrapping key by an explicit key identifier; and
//! binds the wrapped data key to an authenticated random file identifier.
use crate::errors::{integrity_error, validation_error};
pub(crate) use endoreg_crypto::format::*;
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use pyo3_stub_gen::derive::gen_stub_pyfunction;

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
    let bad_key_material = |_| integrity_error("Malformed encrypted file key material");
    let wrapped_dek = wrapped_dek
        .as_bytes()
        .try_into()
        .map_err(bad_key_material)?;
    let wrap_nonce = wrap_nonce.as_bytes().try_into().map_err(bad_key_material)?;
    let nonce_prefix = nonce_prefix
        .as_bytes()
        .try_into()
        .map_err(bad_key_material)?;
    let malformed = |_| integrity_error("Encrypted file header identifiers are malformed");
    let (key_id, file_id) = match (version, key_id, file_id) {
        (1, None, None) => (None, None),
        (2, Some(key_id), Some(file_id)) => (
            Some(key_id.as_bytes().try_into().map_err(malformed)?),
            Some(file_id.as_bytes().try_into().map_err(malformed)?),
        ),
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
    };
    let encoded = encode_header(&EncryptedHeader {
        version,
        chunk_size,
        wrapped_dek,
        wrap_nonce,
        nonce_prefix,
        key_id,
        file_id,
    })
    .map_err(|error| integrity_error(error.to_string()))?;
    Ok(PyBytes::new_bound(py, &encoded).unbind())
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
