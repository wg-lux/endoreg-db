use std::borrow::Cow;

use crate::errors::validation_error;
use base64::engine::general_purpose::{GeneralPurpose, GeneralPurposeConfig};
use base64::engine::DecodePaddingMode;
use base64::{alphabet, Engine};
use pyo3::exceptions::PyUnicodeEncodeError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyList, PySet, PyString};
use pyo3_stub_gen::derive::gen_stub_pyfunction;

const MIN_KEY_BYTES: usize = 32;
const MIN_ENTROPY: f64 = 3.5;
const BLOCKED_PATTERNS: [&str; 9] = [
    "default",
    "change",
    "secret",
    "password",
    "django-insecure",
    "endoreg",
    "test",
    "sample",
    "placeholder",
];
const SALT_BASE64: GeneralPurpose = GeneralPurpose::new(
    &alphabet::STANDARD,
    GeneralPurposeConfig::new()
        .with_decode_padding_mode(DecodePaddingMode::Indifferent)
        .with_decode_allow_trailing_bits(true),
);

pub(crate) fn standard_base64_bytes(value: &[u8]) -> Cow<'_, [u8]> {
    if !value.iter().any(|&byte| matches!(byte, b'-' | b'_')) {
        return Cow::Borrowed(value);
    }
    Cow::Owned(
        value
            .iter()
            .map(|&byte| match byte {
                b'-' => b'+',
                b'_' => b'/',
                _ => byte,
            })
            .collect(),
    )
}

fn decode_base64(value: &[u8]) -> PyResult<Vec<u8>> {
    let malformed = || validation_error("Identity salt contains malformed base64 material.");
    let data_length = value
        .iter()
        .position(|&byte| byte == b'=')
        .unwrap_or(value.len());
    let expected_padding = (4 - data_length % 4) % 4;
    if value.len() - data_length > expected_padding
        || !value[data_length..].iter().all(|&byte| byte == b'=')
    {
        return Err(malformed());
    }
    SALT_BASE64
        .decode(standard_base64_bytes(&value[..data_length]))
        .map_err(|_| malformed())
}

fn decode_encoded_material(value: &[u8]) -> PyResult<Option<Vec<u8>>> {
    if value.len() >= 64 && value.iter().all(u8::is_ascii_hexdigit) {
        let hex_digit = |byte: u8| {
            if byte.is_ascii_digit() {
                byte - b'0'
            } else {
                byte.to_ascii_lowercase() - b'a' + 10
            }
        };
        let (pairs, remainder) = value.as_chunks::<2>();
        if !remainder.is_empty() {
            return Err(validation_error(
                "Identity salt contains malformed hex material.",
            ));
        }
        return Ok(Some(
            pairs
                .iter()
                .map(|[high, low]| hex_digit(*high) << 4 | hex_digit(*low))
                .collect(),
        ));
    }
    if value.len() >= 44
        && value
            .iter()
            .all(|byte| byte.is_ascii_alphanumeric() || b"+/=_-".contains(byte))
    {
        return decode_base64(value).map(Some);
    }
    Ok(None)
}

fn validate_entropy(py: Python<'_>, data: &[u8]) -> PyResult<()> {
    if data.len() < MIN_KEY_BYTES {
        return Err(validation_error(format!(
            "Identity salt is cryptographically too short: decoded to {} bytes; minimum required is {MIN_KEY_BYTES} bytes (256 bits).",
            data.len()
        )));
    }
    let mut counts = [0usize; 256];
    let mut first_seen = Vec::new();
    for &byte in data {
        let count = &mut counts[usize::from(byte)];
        if *count == 0 {
            first_seen.push(byte);
        }
        *count += 1;
    }
    let distinct = first_seen.len();
    if distinct < 16 {
        return Err(validation_error(format!(
            "Identity salt lacks byte diversity: contains only {distinct} distinct byte values. A CSPRNG-generated key is required."
        )));
    }
    // Preserve the original CPython set iteration order and float summation
    // at the acceptance threshold. The histogram requires one pass over data.
    let order = PySet::new(py, &first_seen)?;
    let terms: Vec<f64> = order
        .iter()
        .map(|byte| {
            let index = byte.extract::<u8>()?;
            let probability = counts[usize::from(index)] as f64 / data.len() as f64;
            Ok(probability * probability.log2())
        })
        .collect::<PyResult<_>>()?;
    let entropy = -py
        .import("builtins")?
        .getattr("sum")?
        .call1((PyList::new(py, terms)?,))?
        .extract::<f64>()?;
    if entropy < MIN_ENTROPY {
        return Err(validation_error(format!(
            "Identity salt failed entropy threshold (measured {entropy:.2} bits/byte, minimum required: 3.50). Rejecting predictable or patterned key."
        )));
    }
    Ok(())
}

/// Validate salt strength without replacing the supplied key text.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn validate_identity_salt_strength(value: &Bound<'_, PyString>) -> PyResult<()> {
    if value.is_empty()? || has_invalid_secret_line_whitespace(value)? {
        return Err(validation_error(
            "Identity salt must be a single nonblank line.",
        ));
    }
    let lower = value.call_method0("lower")?;
    for pattern in BLOCKED_PATTERNS {
        if lower.contains(pattern)? {
            return Err(validation_error(
                "Identity salt contains a forbidden default or insecure placeholder pattern.",
            ));
        }
    }
    match value.to_str() {
        Ok(text) => {
            if let Some(data) = decode_encoded_material(text.as_bytes())? {
                return validate_entropy(value.py(), &data);
            }
        }
        Err(error) if error.is_instance_of::<PyUnicodeEncodeError>(value.py()) => (),
        Err(error) => return Err(error),
    }
    let utf8 = value.call_method0("encode")?.cast_into::<PyBytes>()?;
    validate_entropy(value.py(), utf8.as_bytes())
}

pub(crate) fn has_invalid_secret_line_whitespace(value: &Bound<'_, PyString>) -> PyResult<bool> {
    // Python treats U+001C through U+001F as whitespace and preserves lone surrogates.
    Ok(
        PyAnyMethods::ne(value.as_any(), value.call_method0("strip")?)?
            || value.contains("\n")?
            || value.contains("\r")?,
    )
}
