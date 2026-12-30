//! Sequential record progression over bounded Python streams.

use crate::stubs::{annotation, parameter};
use pyo3::class::{PyTraverseError, PyVisit};
use pyo3::types::{PyBytes, PyIterator};
use pyo3::{prelude::*, Borrowed};
use pyo3_stub_gen::derive::{gen_stub_pyclass, gen_stub_pymethods};
use pyo3_stub_gen::{
    inventory,
    type_info::{MethodInfo, MethodType, PyMethodsInfo},
    PyStubType, TypeInfo,
};

use super::format::{AUTHENTICATION_TAG_BYTES, MAX_CHUNK_BYTES};
use crate::errors::integrity_error;

type Record<'py> = (Bound<'py, PyBytes>, u64, bool);

enum Pending<T> {
    Unread,
    Record(T),
    Done,
}

struct SequentialRecords<T> {
    pending: Pending<T>,
    counter: u64,
}

impl<T> SequentialRecords<T> {
    fn new() -> Self {
        Self {
            pending: Pending::Unread,
            counter: 0,
        }
    }

    fn take(&mut self, first: impl FnOnce() -> PyResult<Option<T>>) -> PyResult<Option<T>> {
        match std::mem::replace(&mut self.pending, Pending::Done) {
            Pending::Unread => first(),
            Pending::Record(pending) => Ok(Some(pending)),
            Pending::Done => Ok(None),
        }
    }

    fn advance<'py>(
        &mut self,
        data: Bound<'py, PyBytes>,
        following: Option<T>,
    ) -> PyResult<Record<'py>> {
        let counter = self.counter;
        self.counter = counter
            .checked_add(1)
            .ok_or_else(|| integrity_error("encrypted chunk counter overflowed"))?;
        let final_record = following.is_none();
        self.pending = following.map_or(Pending::Done, Pending::Record);
        Ok((data, counter, final_record))
    }
}

struct PlaintextChunks<'py>(Bound<'py, PyIterator>);

impl<'py> FromPyObject<'_, 'py> for PlaintextChunks<'py> {
    type Error = PyErr;

    fn extract(value: Borrowed<'_, 'py, PyAny>) -> PyResult<Self> {
        Ok(Self(value.try_iter()?))
    }
}

impl PyStubType for PlaintextChunks<'_> {
    fn type_output() -> TypeInfo {
        annotation("typing.Iterable[bytes]")
    }
}

/// Keep one plaintext chunk of lookahead to identify the terminal record.
#[gen_stub_pyclass]
#[pyclass]
pub(crate) struct EncryptedChunkWriteCursor {
    chunks: Option<Py<PyIterator>>,
    records: SequentialRecords<Py<PyAny>>,
    authenticates_end: bool,
}

// The stub generator would publish the interpreter-only garbage collection slots.
inventory::submit! {
    PyMethodsInfo {
        struct_id: std::any::TypeId::of::<EncryptedChunkWriteCursor>,
        attrs: &[],
        getters: &[],
        setters: &[],
        methods: &[
            MethodInfo {
                name: "__new__",
                parameters: &[
                    parameter("chunks", PlaintextChunks::type_output),
                    parameter("authenticates_end", bool::type_output),
                ],
                r#return: EncryptedChunkWriteCursor::type_output,
                doc: "",
                r#type: MethodType::New,
                is_async: false,
                deprecated: None,
                type_ignored: None,
                is_overload: false,
            },
            MethodInfo {
                name: "next_record",
                parameters: &[],
                r#return: Option::<Record<'_>>::type_output,
                doc: "",
                r#type: MethodType::Instance,
                is_async: false,
                deprecated: None,
                type_ignored: None,
                is_overload: false,
            },
        ],
        file: file!(),
        line: line!(),
        column: column!(),
    }
}

#[pymethods]
impl EncryptedChunkWriteCursor {
    #[new]
    fn new(chunks: PlaintextChunks<'_>, authenticates_end: bool) -> Self {
        Self {
            chunks: Some(chunks.0.unbind()),
            records: SequentialRecords::new(),
            authenticates_end,
        }
    }

    fn next_record<'py>(&mut self, py: Python<'py>) -> PyResult<Option<Record<'py>>> {
        let Some(chunks) = &self.chunks else {
            return Ok(None);
        };
        let mut chunks = chunks.bind(py).clone();
        let mut next_chunk = || {
            chunks
                .next()
                .transpose()
                .map(|value| value.filter(|item| !item.is_none()).map(Bound::unbind))
        };
        let authenticates_end = self.authenticates_end;
        let Some(current) = self.records.take(|| {
            Ok(next_chunk()?
                .or_else(|| authenticates_end.then(|| PyBytes::new(py, b"").into_any().unbind())))
        })?
        else {
            return Ok(None);
        };
        let following = next_chunk()?;
        self.records
            .advance(current.into_bound(py).cast_into::<PyBytes>()?, following)
            .map(Some)
    }

    fn __traverse__(&self, visit: PyVisit<'_>) -> Result<(), PyTraverseError> {
        visit.call(&self.chunks)?;
        if let Pending::Record(ref chunk) = self.records.pending {
            visit.call(chunk)?;
        }
        Ok(())
    }

    fn __clear__(&mut self) {
        self.chunks = None;
        self.records.pending = Pending::Done;
    }
}

#[derive(FromPyObject)]
#[pyo3(transparent)]
struct BoundedRead<'py>(Bound<'py, PyAny>);

impl PyStubType for BoundedRead<'_> {
    fn type_output() -> TypeInfo {
        annotation("typing.Callable[[int], bytes]")
    }
}

impl<'py> BoundedRead<'py> {
    fn bytes(&self, size: u64) -> PyResult<Bound<'py, PyBytes>> {
        Ok(self.0.call1((size,))?.cast_into()?)
    }

    fn length(&self, maximum: u64) -> PyResult<Option<u64>> {
        let encoded = self.bytes(std::mem::size_of::<u32>() as u64)?;
        let bytes = encoded.as_bytes();
        if bytes.is_empty() {
            return Ok(None);
        }
        let length = bytes
            .try_into()
            .map(u32::from_be_bytes)
            .map_err(|_| integrity_error("Encrypted chunk length is truncated"))?;
        let length = u64::from(length);
        if length > maximum {
            return Err(integrity_error(
                "Encrypted chunk length exceeds its declared size",
            ));
        }
        Ok(Some(length))
    }
}

/// Read a bounded ciphertext record and validate the following length before authentication.
#[gen_stub_pyclass]
#[pyclass]
pub(crate) struct EncryptedChunkReadCursor {
    records: SequentialRecords<u64>,
    maximum: u64,
    authenticates_end: bool,
}

#[gen_stub_pymethods]
#[pymethods]
impl EncryptedChunkReadCursor {
    #[new]
    fn new(chunk_size: u64, authenticates_end: bool) -> PyResult<Self> {
        if !(1..=MAX_CHUNK_BYTES).contains(&chunk_size) {
            return Err(integrity_error(
                "encrypted chunk size exceeds the bounded contract",
            ));
        }
        Ok(Self {
            records: SequentialRecords::new(),
            maximum: chunk_size + AUTHENTICATION_TAG_BYTES,
            authenticates_end,
        })
    }

    fn next_record<'py>(&mut self, read_up_to: BoundedRead<'py>) -> PyResult<Option<Record<'py>>> {
        let maximum = self.maximum;
        let authenticates_end = self.authenticates_end;
        let Some(length) = self.records.take(|| {
            let length = read_up_to.length(maximum)?;
            if length.is_none() && authenticates_end {
                return Err(integrity_error(
                    "Encrypted file lacks its authenticated terminal chunk",
                ));
            }
            Ok(length)
        })?
        else {
            return Ok(None);
        };
        let ciphertext = read_up_to.bytes(length)?;
        if ciphertext.as_bytes().len() as u64 != length {
            return Err(integrity_error("Encrypted chunk payload is truncated"));
        }
        let following = read_up_to.length(maximum)?;
        self.records.advance(ciphertext, following).map(Some)
    }
}
