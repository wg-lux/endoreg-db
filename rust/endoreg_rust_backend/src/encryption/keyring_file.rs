use crate::stubs::{annotation, parameter, FUNCTION_STUB};
use std::collections::HashSet;
use std::fs::{File, Metadata};
use std::io::Read;
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};

use base64::engine::general_purpose::{GeneralPurpose, GeneralPurposeConfig};
use base64::Engine;
use pyo3::exceptions::{PyOverflowError, PyUnicodeEncodeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyInt, PySet, PyString, PyTuple};
use pyo3_stub_gen::{derive::gen_stub_pyfunction, inventory, type_info::PyFunctionInfo};

use crate::errors::{validation_error, ErrorKind};
use crate::storage::salt_validation::{has_invalid_secret_line_whitespace, standard_base64_bytes};

const MASTER_KEY_BASE64: GeneralPurpose = GeneralPurpose::new(
    &base64::alphabet::STANDARD,
    GeneralPurposeConfig::new().with_decode_allow_trailing_bits(true),
);

inventory::submit! {
    PyFunctionInfo {
        name: "read_private_keyring_file",
        parameters: &[
            parameter("path", || annotation("str | os.PathLike[str]")),
            parameter("limit", || annotation("int")),
        ],
        r#return: || annotation("bytes"),
        doc: "Validate and read a private keyring input through a single file descriptor.",
        ..FUNCTION_STUB
    }
}

enum ReadError {
    RelativePath,
    NullByte,
    Io(std::io::Error),
    InvalidMetadata,
    InvalidLength,
    LimitOverflow,
}

impl From<std::io::Error> for ReadError {
    fn from(error: std::io::Error) -> Self {
        Self::Io(error)
    }
}

impl From<ReadError> for PyErr {
    fn from(error: ReadError) -> Self {
        let message = match error {
            ReadError::RelativePath => "Secret file paths must be absolute",
            ReadError::NullByte => return PyValueError::new_err("embedded null byte"),
            ReadError::Io(_) => "Cannot read private secret file",
            ReadError::InvalidMetadata => {
                "Secret files must be private regular files owned by root or the service user"
            }
            ReadError::InvalidLength => "Secret file is empty or exceeds its size limit",
            ReadError::LimitOverflow => {
                return PyOverflowError::new_err("cannot fit 'int' into an index-sized integer");
            }
        };
        ErrorKind::Validation.py_err(message)
    }
}

fn open_private_regular_file(path: &Path) -> Result<(File, Metadata), ReadError> {
    if !path.is_absolute() {
        return Err(ReadError::RelativePath);
    }
    if path.as_os_str().as_bytes().contains(&0) {
        return Err(ReadError::NullByte);
    }
    let file = endoreg_platform::open_nonblocking_read(path, false)?;
    let metadata = file.metadata()?;
    if !metadata.is_file() {
        return Err(ReadError::InvalidMetadata);
    }
    Ok((file, metadata))
}

fn read_private_file(path: PathBuf, limit: isize) -> Result<Vec<u8>, ReadError> {
    let (file, metadata) = open_private_regular_file(&path)?;
    let service_uid = endoreg_platform::current_effective_uid();
    if metadata.mode() & 0o077 != 0 || (metadata.uid() != 0 && metadata.uid() != service_uid) {
        return Err(ReadError::InvalidMetadata);
    }
    let read_limit = limit.checked_add(1).ok_or(ReadError::LimitOverflow)?;
    if read_limit <= 1 {
        return Err(ReadError::InvalidLength);
    }
    let mut payload = Vec::new();
    file.take(read_limit as u64).read_to_end(&mut payload)?;
    if payload.is_empty() || payload.len() > limit as usize {
        return Err(ReadError::InvalidLength);
    }
    Ok(payload)
}

/// Validate and read a private keyring input through a single file descriptor.
#[pyfunction]
pub(crate) fn read_private_keyring_file(
    py: Python<'_>,
    path: PathBuf,
    limit: isize,
) -> PyResult<Py<PyBytes>> {
    let payload = py.detach(move || read_private_file(path, limit))?;
    Ok(PyBytes::new(py, &payload).unbind())
}

enum HubRecipientReadError {
    RelativePath,
    NotRegular,
    Owner,
    Mode,
    Invalid,
}

impl From<ReadError> for HubRecipientReadError {
    fn from(error: ReadError) -> Self {
        match error {
            ReadError::RelativePath => Self::RelativePath,
            ReadError::InvalidMetadata | ReadError::NullByte => Self::NotRegular,
            ReadError::Io(error) if endoreg_platform::missing_private_file(&error) => {
                Self::NotRegular
            }
            ReadError::Io(_) | ReadError::InvalidLength | ReadError::LimitOverflow => Self::Invalid,
        }
    }
}

impl From<HubRecipientReadError> for PyErr {
    fn from(error: HubRecipientReadError) -> Self {
        validation_error(match error {
            HubRecipientReadError::RelativePath => "Hub envelope private key paths must be absolute",
            HubRecipientReadError::NotRegular => {
                "Hub envelope private keys must be regular non-symlink files"
            }
            HubRecipientReadError::Owner => "Hub envelope private keys must be owned by the root account",
            HubRecipientReadError::Mode => {
                "Hub envelope private keys must not be accessible by other users or writable by the group"
            }
            HubRecipientReadError::Invalid => "Hub envelope private key is invalid",
        })
    }
}

fn read_hub_recipient_key(
    path: &Path,
    require_root_owner: bool,
) -> Result<Vec<u8>, HubRecipientReadError> {
    let (mut file, metadata) = open_private_regular_file(path)?;
    if require_root_owner && metadata.uid() != 0 {
        return Err(HubRecipientReadError::Owner);
    }
    if metadata.mode() & 0o027 != 0 {
        return Err(HubRecipientReadError::Mode);
    }
    let mut payload = Vec::new();
    file.read_to_end(&mut payload)
        .map_err(|_| HubRecipientReadError::Invalid)?;
    Ok(payload)
}

inventory::submit! {
    PyFunctionInfo {
        name: "read_hub_envelope_recipient_key",
        parameters: &[
            parameter("path", || annotation("str | os.PathLike[str]")),
            parameter("require_root_owner", || annotation("bool")),
        ],
        r#return: || annotation("bytes"),
        doc: "Validate and read a hub envelope recipient key through a single file descriptor.",
        ..FUNCTION_STUB
    }
}

#[pyfunction]
pub(crate) fn read_hub_envelope_recipient_key(
    py: Python<'_>,
    path: PathBuf,
    require_root_owner: bool,
) -> PyResult<Py<PyBytes>> {
    let payload = py.detach(move || read_hub_recipient_key(&path, require_root_owner))?;
    Ok(PyBytes::new(py, &payload).unbind())
}

/// Validate without trimming or converting the supplied secret.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn validate_keyring_secret_line(value: &Bound<'_, PyString>) -> PyResult<()> {
    if !value.as_any().is_truthy()? || has_invalid_secret_line_whitespace(value)? {
        return Err(validation_error(
            "Secret material must be a single nonblank line",
        ));
    }
    Ok(())
}

/// Decode UTF-8 secret material with at most one final LF or CRLF.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn decode_keyring_secret_line<'py>(
    raw: &Bound<'py, PyBytes>,
) -> PyResult<Bound<'py, PyString>> {
    let raw_bytes = raw.as_bytes();
    let material = raw_bytes
        .strip_suffix(b"\r\n")
        .or_else(|| raw_bytes.strip_suffix(b"\n"))
        .unwrap_or(raw_bytes);
    let text = std::str::from_utf8(material)
        .map_err(|_| validation_error("Secret material must be UTF-8"))?;
    let value = PyString::new(raw.py(), text);
    validate_keyring_secret_line(&value)?;
    Ok(value)
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn validate_keyring_salt_material(
    value: &Bound<'_, PyString>,
    allow_legacy: bool,
) -> PyResult<()> {
    validate_keyring_secret_line(value)?;
    if value.as_any().eq("default_salt")? && !allow_legacy {
        return Err(validation_error(
            "default_salt is permitted only as explicitly enrolled retiring identity material",
        ));
    }
    Ok(())
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn validate_keyring_signing_key(value: &Bound<'_, PyString>) -> PyResult<()> {
    validate_keyring_secret_line(value)?;
    if value.len()? < 32
        || value
            .call_method1("startswith", ("django-insecure-",))?
            .is_truthy()?
    {
        return Err(validation_error(
            "Signing keys must be non-development secrets of at least 32 characters",
        ));
    }
    Ok(())
}

/// Decode strict Base64 master material with the established mixed alphabet.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn decode_keyring_master_key<'py>(
    value: &Bound<'py, PyString>,
) -> PyResult<Bound<'py, PyBytes>> {
    validate_keyring_secret_line(value)?;
    let malformed = || validation_error("Master key must contain base64 key material");
    let text = match value.to_str() {
        Ok(text) => text.as_bytes(),
        Err(error) if error.is_instance_of::<PyUnicodeEncodeError>(value.py()) => {
            return Err(malformed());
        }
        Err(error) => return Err(error),
    };
    let decoded = MASTER_KEY_BASE64
        .decode(standard_base64_bytes(text))
        .map_err(|_| malformed())?;
    if !matches!(decoded.len(), 16 | 24 | 32) {
        return Err(validation_error(
            "Master keys must contain 16, 24 or 32 decoded bytes",
        ));
    }
    Ok(PyBytes::new(value.py(), &decoded))
}

inventory::submit! {
    PyFunctionInfo {
        name: "validate_keyring_manifest_policy",
        parameters: &[
            parameter("is_identity", || annotation("bool")),
            parameter("has_center", || annotation("bool")),
            parameter("paths", || annotation("tuple[pathlib.Path, ...]")),
            parameter("allow_legacy", || annotation("bool")),
        ],
        r#return: || annotation("None"),
        doc: "Check manifest metadata and file references before reading key material.",
        ..FUNCTION_STUB
    }
}

#[pyfunction]
pub(crate) fn validate_keyring_manifest_policy(
    is_identity: bool,
    has_center: bool,
    paths: &Bound<'_, PyTuple>,
    allow_legacy: bool,
) -> PyResult<()> {
    if !is_identity && has_center {
        return Err(validation_error(
            "Center generation metadata applies only to identity salts",
        ));
    }
    // Preserve pathlib equality, including its distinct POSIX double-slash root.
    let unique = PySet::empty(paths.py())?;
    for path in paths.iter() {
        unique.add(path)?;
    }
    if unique.len() != paths.len() {
        return Err(validation_error("Keyring file references must be unique"));
    }
    if !is_identity && allow_legacy {
        return Err(validation_error(
            "Legacy salt enrollment applies only to identity salts",
        ));
    }
    Ok(())
}

inventory::submit! {
    PyFunctionInfo {
        name: "keyring_material_is_unique",
        parameters: &[
            parameter("values", || annotation("typing.Sequence[bytes]")),
        ],
        r#return: || annotation("bool"),
        doc: "Compare secret material without exposing which generations match.",
        ..FUNCTION_STUB
    }
}

#[pyfunction]
pub(crate) fn keyring_material_is_unique(values: Vec<Bound<'_, PyBytes>>) -> bool {
    let mut unique = HashSet::with_capacity(values.len());
    values.iter().all(|value| unique.insert(value.as_bytes()))
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn validate_identity_keyring_delivery(
    delivery: &Bound<'_, PyString>,
    has_bundle: bool,
) -> PyResult<()> {
    let injected = delivery.as_any().eq("secretspec")?;
    if !injected && !delivery.as_any().eq("files")? {
        return Err(validation_error("Unknown identity salt delivery mode"));
    }
    if injected || has_bundle {
        return Err(validation_error(
            "Central identity salt provisioning is disabled; retain the established local keyring",
        ));
    }
    Ok(())
}

inventory::submit! {
    PyFunctionInfo {
        name: "validate_identity_keyring_binding",
        parameters: &[
            parameter("center", || annotation("str")),
            parameter("generation", || annotation("str")),
            parameter("actual_center", || annotation("str | None")),
            parameter("actual_generation", || annotation("int | None")),
        ],
        r#return: || annotation("None"),
        doc: "Check the configured center and generation against a loaded identity keyring.",
        ..FUNCTION_STUB
    }
}

#[pyfunction(signature = (center, generation, actual_center, actual_generation))]
pub(crate) fn validate_identity_keyring_binding(
    center: &Bound<'_, PyString>,
    generation: &Bound<'_, PyString>,
    actual_center: Option<&Bound<'_, PyString>>,
    actual_generation: Option<&Bound<'_, PyInt>>,
) -> PyResult<()> {
    if !center.is_empty()?
        && !actual_center.map_or(Ok(false), |actual| center.as_any().eq(actual))?
    {
        return Err(validation_error(
            "Identity keyring does not match the expected center",
        ));
    }
    if generation.is_empty()? {
        return Ok(());
    }
    let invalid_generation =
        || validation_error("Expected identity generation must be a positive integer");
    let text = generation.to_str().map_err(|_| invalid_generation())?;
    if !text.bytes().all(|byte| byte.is_ascii_digit()) {
        return Err(invalid_generation());
    }
    // Keep Python's arbitrary precision and configured decimal conversion limit.
    let expected = generation.py().get_type::<PyInt>().call1((generation,))?;
    if expected.lt(1)? {
        return Err(invalid_generation());
    }
    if !actual_generation.map_or(Ok(false), |actual| expected.eq(actual))? {
        return Err(validation_error(
            "Identity keyring does not match the expected generation",
        ));
    }
    Ok(())
}
