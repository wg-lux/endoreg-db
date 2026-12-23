use crate::errors::validation_error;
use endoreg_crypto::{sha256_hex as core_sha256_hex, StreamingSha256 as CoreSha256};
use hmac::{Hmac, KeyInit, Mac};
use pyo3::exceptions::{PyBufferError, PyTypeError};
use pyo3::ffi;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyString};
use pyo3_stub_gen::derive::{gen_stub_pyclass, gen_stub_pyfunction, gen_stub_pymethods};
use pyo3_stub_gen::{
    inventory,
    type_info::{ArgInfo, PyFunctionInfo},
    PyStubType, TypeInfo,
};
use sha2::Sha256;

const LARGE_DIGEST_PAYLOAD_BYTES: usize = 2048;

/// Incrementally hash ordered chunks without retaining plaintext buffers.
#[gen_stub_pyclass]
#[pyclass]
pub(crate) struct StreamingSha256 {
    digest: CoreSha256,
}

#[gen_stub_pymethods]
#[pymethods]
impl StreamingSha256 {
    #[new]
    fn new() -> Self {
        Self {
            digest: CoreSha256::new(),
        }
    }

    /// Append one chunk of authenticated plaintext.
    fn update(&mut self, payload: DigestBuffer<'_>) -> PyResult<()> {
        let py = payload.0.py();
        with_contiguous_payload(&payload.0, |data| {
            if data.len() >= LARGE_DIGEST_PAYLOAD_BYTES {
                py.allow_threads(|| self.digest.update(data));
            } else {
                self.digest.update(data);
            }
        })
    }

    /// Return the current digest; later updates can extend the same stream.
    fn hexdigest(&self) -> String {
        self.digest.hexdigest()
    }
}

struct DigestBuffer<'py>(Bound<'py, PyAny>);

impl<'py> FromPyObject<'py> for DigestBuffer<'py> {
    fn extract_bound(payload: &Bound<'py, PyAny>) -> PyResult<Self> {
        Ok(Self(payload.clone()))
    }
}

impl PyStubType for DigestBuffer<'_> {
    fn type_output() -> TypeInfo {
        stub_buffer_input()
    }
}

struct SimpleBuffer<'py> {
    view: Box<ffi::Py_buffer>,
    py: Python<'py>,
}

impl<'py> SimpleBuffer<'py> {
    fn acquire(payload: &Bound<'py, PyAny>) -> PyResult<Self> {
        // The object pointer is alive under the GIL.
        if unsafe { ffi::PyObject_CheckBuffer(payload.as_ptr()) } == 0 {
            return Err(PyTypeError::new_err(
                "object supporting the buffer API required",
            ));
        }
        let py = payload.py();
        let mut view = Box::<ffi::Py_buffer>::new_uninit();
        // The boxed view has a stable address through its complete export lifetime.
        if unsafe {
            ffi::PyObject_GetBuffer(payload.as_ptr(), view.as_mut_ptr(), ffi::PyBUF_SIMPLE)
        } != 0
        {
            return Err(PyErr::fetch(py));
        }
        // A successful export has initialized the Py_buffer.
        Ok(Self {
            view: unsafe { view.assume_init() },
            py,
        })
    }

    fn copy_bytes(&self) -> PyResult<Bound<'py, PyBytes>> {
        let size = usize::try_from(self.view.len)
            .map_err(|_| PyBufferError::new_err("invalid buffer length"))?;
        PyBytes::new_bound_with(self.py, size, |data| {
            // The destination owns len bytes. The live view and GIL protect the export
            // while CPython copies it, without Rust references into exporter memory.
            if size != 0
                && unsafe {
                    ffi::PyBuffer_ToContiguous(
                        data.as_mut_ptr().cast(),
                        self.view.as_ref(),
                        self.view.len,
                        b'C' as _,
                    )
                } != 0
            {
                return Err(PyErr::fetch(self.py));
            }
            Ok(())
        })
    }
}

impl Drop for SimpleBuffer<'_> {
    fn drop(&mut self) {
        // The Python token keeps the GIL held, and this is the sole release for
        // the still-live exporter and pinned view.
        unsafe { ffi::PyBuffer_Release(self.view.as_mut()) };
    }
}

fn stub_buffer_input() -> TypeInfo {
    TypeInfo::with_module("collections.abc.Buffer", "collections.abc".into())
}

inventory::submit! {
    PyFunctionInfo {
        name: "hash_bytes_sha256",
        args: &[ArgInfo { name: "payload", r#type: stub_buffer_input }],
        r#return: String::type_output,
        doc: "Return the lowercase SHA-256 digest of a C-contiguous Python buffer.",
        signature: None,
        module: None,
    }
}

#[pyfunction]
pub(crate) fn hash_bytes_sha256(payload: &Bound<'_, PyAny>) -> PyResult<String> {
    let py = payload.py();
    with_contiguous_payload(payload, |data| sha256_hex(py, data))
}

fn with_contiguous_payload<T>(
    payload: &Bound<'_, PyAny>,
    operation: impl FnOnce(&[u8]) -> T,
) -> PyResult<T> {
    if let Ok(data) = payload.downcast::<PyBytes>() {
        return Ok(operation(data.as_bytes()));
    }
    if payload.is_instance_of::<PyString>() {
        return Err(PyTypeError::new_err(
            "Strings must be encoded before hashing",
        ));
    }
    let data = SimpleBuffer::acquire(payload)?.copy_bytes()?;
    Ok(operation(data.as_bytes()))
}

fn sha256_hex(py: Python<'_>, data: &[u8]) -> String {
    // Match hashlib's large-input GIL release threshold.
    let digest = || core_sha256_hex(data);
    if data.len() >= LARGE_DIGEST_PAYLOAD_BYTES {
        py.allow_threads(digest)
    } else {
        digest()
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "hmac_sha256_bytes",
        args: &[
            ArgInfo { name: "key", r#type: PyBytes::type_input },
            ArgInfo { name: "payload", r#type: || stub_buffer_input() | TypeInfo::none() },
        ],
        r#return: PyBytes::type_output,
        doc: "Compute HMAC-SHA-256 over the supplied key and serialized payload bytes.",
        signature: None,
        module: None,
    }
}

#[pyfunction]
pub(crate) fn hmac_sha256_bytes<'py>(
    key: &Bound<'py, PyBytes>,
    payload: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyBytes>> {
    let py = key.py();
    let mut mac = Hmac::<Sha256>::new_from_slice(key.as_bytes())
        .map_err(|_| validation_error("invalid HMAC key length"))?;
    let digest = if payload.is_none() {
        mac.finalize().into_bytes()
    } else {
        with_contiguous_payload(payload, |data| {
            let digest = move || {
                mac.update(data);
                mac.finalize().into_bytes()
            };
            if data.len() >= LARGE_DIGEST_PAYLOAD_BYTES {
                py.allow_threads(digest)
            } else {
                digest()
            }
        })?
    };
    Ok(PyBytes::new_bound(py, &digest))
}

/// Project the first sixteen digest bytes into the Python UUIDv8 integer.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn uuid8_int_from_digest(digest: &Bound<'_, PyBytes>) -> u128 {
    let digest = digest.as_bytes();
    let prefix = &digest[..digest.len().min(16)];
    let mut bytes = [0_u8; 16];
    bytes[16 - prefix.len()..].copy_from_slice(prefix);
    // RFC 9562: version nibble 8 and variant bits 10.
    bytes[6] = (bytes[6] & 0x0f) | 0x80;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    u128::from_be_bytes(bytes)
}

#[cfg(test)]
mod tests {
    use super::hmac_sha256_bytes;
    use pyo3::prelude::*;
    use pyo3::types::PyBytes;

    fn hex(bytes: &[u8]) -> String {
        bytes.iter().map(|byte| format!("{byte:02x}")).collect()
    }

    /// Identity hashes depend on these bytes: RFC 4231 cases must stay exact.
    #[test]
    fn hmac_sha256_matches_rfc_4231() {
        pyo3::prepare_freethreaded_python();
        Python::with_gil(|py| {
            let cases: [(&[u8], &[u8], &str); 2] = [
                (
                    &[0x0b; 20],
                    b"Hi There",
                    "b0344c61d8db38535ca8afceaf0bf12b881dc200c9833da726e9376c2e32cff7",
                ),
                (
                    b"Jefe",
                    b"what do ya want for nothing?",
                    "5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843",
                ),
            ];
            for (key, message, expected) in cases {
                let key = PyBytes::new_bound(py, key);
                let message = PyBytes::new_bound(py, message);
                let digest = hmac_sha256_bytes(&key, message.as_any()).unwrap();
                assert_eq!(hex(digest.as_bytes()), expected);
            }
            // A missing payload is the HMAC of the empty message.
            let key = PyBytes::new_bound(py, b"key");
            let digest = hmac_sha256_bytes(&key, &py.None().into_bound(py)).unwrap();
            assert_eq!(
                hex(digest.as_bytes()),
                "5d5d139563c95b5967b9bd9a8c9b233a9dedb45072794cd232dc1b74832607d0"
            );
        });
    }
}
