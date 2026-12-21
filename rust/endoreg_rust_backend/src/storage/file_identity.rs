use super::duplicate_descriptor;
use crate::encryption::format::{
    authentication_failure, chunk_aad, chunk_nonce, invalid_data, read_header, unwrap_data_key,
    validate_chunk_length, AuthenticationFailure, AUTHENTICATION_TAG_BYTES, MAX_CHUNK_BYTES,
};
use crate::encryption::status::has_encryption_magic;
use crate::errors::{integrity_error, map_io_error, validation_error};
use aes_gcm::aead::{AeadInOut, KeyInit};
use aes_gcm::{Aes256Gcm, Nonce, Tag};
use pyo3::exceptions::PyRuntimeError;
use pyo3::prelude::*;
use pyo3::types::PyType;
use pyo3_stub_gen::derive::{gen_stub_pyclass, gen_stub_pyfunction, gen_stub_pymethods};
use rayon::prelude::*;
use rayon::{ThreadPool, ThreadPoolBuilder};
use sha2::{Digest, Sha256};
use std::fs::{File, Metadata};
use std::io::{self, BufRead, BufReader, Read, Take, Write};
use std::os::unix::fs::MetadataExt;
use std::path::PathBuf;

const DEFAULT_CHUNK_SIZE: usize = 1024 * 1024;
#[gen_stub_pyclass]
#[pyclass(frozen)]
pub(crate) struct BatchProcessor {
    worker_count: usize,
    pool: ThreadPool,
}

fn assert_send_sync<T: Send + Sync>() {}
const _: fn() = assert_send_sync::<BatchProcessor>;

#[gen_stub_pymethods]
#[pymethods]
impl BatchProcessor {
    #[new]
    pub(crate) fn new(worker_count: usize) -> PyResult<Self> {
        if worker_count == 0 {
            return Err(validation_error("worker_count must be greater than zero"));
        }
        let pool = ThreadPoolBuilder::new()
            .num_threads(worker_count)
            .thread_name(|index| format!("endoreg-batch-{index}"))
            .build()
            .map_err(|error| {
                PyRuntimeError::new_err(format!("failed to create Rayon batch processor: {error}"))
            })?;
        Ok(Self { worker_count, pool })
    }

    #[getter]
    pub(crate) fn worker_count(&self) -> usize {
        self.worker_count
    }

    #[pyo3(signature = (paths, chunk_size=DEFAULT_CHUNK_SIZE, master_keys=Vec::new()))]
    pub(crate) fn stable_file_identities(
        &self,
        py: Python<'_>,
        paths: Vec<PathBuf>,
        chunk_size: usize,
        master_keys: Vec<Vec<u8>>,
    ) -> PyResult<Vec<(u64, i128, String)>> {
        if chunk_size == 0 || chunk_size as u64 > MAX_CHUNK_BYTES {
            return Err(validation_error("chunk_size must be greater than zero"));
        }

        py.allow_threads(|| {
            self.pool.install(|| {
                paths
                    .into_par_iter()
                    .map(|path| stable_file_identity_impl(path, chunk_size, &master_keys, false))
                    .collect::<Result<Vec<_>, _>>()
            })
        })
        .map_err(map_io_error)
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
struct FileMetadataIdentity {
    device: u64,
    inode: u64,
    size_bytes: u64,
    modified_time_ns: i128,
    changed_time_ns: i128,
}

impl FileMetadataIdentity {
    fn from_metadata(metadata: &Metadata) -> Self {
        Self {
            device: metadata.dev(),
            inode: metadata.ino(),
            size_bytes: metadata.len(),
            modified_time_ns: i128::from(metadata.mtime()) * 1_000_000_000
                + i128::from(metadata.mtime_nsec()),
            changed_time_ns: i128::from(metadata.ctime()) * 1_000_000_000
                + i128::from(metadata.ctime_nsec()),
        }
    }
}

fn changed_during_read_error(path: &PathBuf) -> std::io::Error {
    std::io::Error::new(
        std::io::ErrorKind::InvalidData,
        format!(
            "file changed or was replaced while deriving stable identity: {}",
            path.display()
        ),
    )
}

/// Read the next chunk length, or `None` at a clean end of file.
fn read_chunk_length(reader: &mut impl Read, maximum: u64) -> io::Result<Option<u64>> {
    let mut length = [0_u8; 4];
    match reader.read_exact(&mut length[..1]) {
        Ok(()) => {}
        Err(error) if error.kind() == std::io::ErrorKind::UnexpectedEof => return Ok(None),
        Err(error) => return Err(error),
    }
    reader.read_exact(&mut length[1..])?;
    let size = u64::from(u32::from_be_bytes(length));
    if size > maximum {
        return Err(invalid_data(
            "encrypted chunk length does not match chunk geometry",
        ));
    }
    Ok(Some(size))
}

fn hash_file_contents(
    reader: &mut impl BufRead,
    encrypted: bool,
    master_keys: &[Vec<u8>],
) -> io::Result<String> {
    let mut hasher = Sha256::new();

    if encrypted {
        let (header, header_bytes) = read_header(reader)?;
        let dek = unwrap_data_key(&header, master_keys)?;
        let cipher = Aes256Gcm::new_from_slice(&dek)
            .map_err(|_| invalid_data("unwrapped data encryption key has invalid length"))?;
        let intermediate_aad = chunk_aad(&header, &header_bytes, false);
        let final_aad = chunk_aad(&header, &header_bytes, true);
        let maximum = header.chunk_size + AUTHENTICATION_TAG_BYTES;
        let mut ciphertext = Vec::new();
        let mut counter: u64 = 0;
        // Read one length field ahead so each chunk knows whether it is final.
        let mut pending = read_chunk_length(reader, maximum)?;
        if pending.is_none() && header.authenticates_end() {
            return Err(invalid_data(
                "encrypted file lacks its authenticated terminal chunk",
            ));
        }
        while let Some(size) = pending {
            // Framing bounds the buffer. Reuse it for ciphertext and plaintext.
            let record_len = size as usize;
            if record_len > ciphertext.len() {
                ciphertext
                    .try_reserve_exact(record_len - ciphertext.len())
                    .map_err(|_| io::Error::other("could not allocate encrypted record buffer"))?;
            }
            ciphertext.resize(record_len, 0);
            reader.read_exact(&mut ciphertext)?;
            pending = read_chunk_length(reader, maximum)?;
            let is_final = pending.is_none();
            validate_chunk_length(&header, counter, size, is_final)?;
            let nonce = chunk_nonce(&header, counter)?;
            let aad = if is_final {
                &final_aad
            } else {
                &intermediate_aad
            };
            let (plaintext, tag) =
                ciphertext.split_at_mut(record_len - AUTHENTICATION_TAG_BYTES as usize);
            let nonce = Nonce::try_from(nonce.as_slice())
                .map_err(|_| invalid_data("AES-GCM nonce must contain 12 bytes"))?;
            let tag = Tag::try_from(&*tag)
                .map_err(|_| invalid_data("AES-GCM tag must contain 16 bytes"))?;
            cipher
                .decrypt_inout_detached(&nonce, aad, (&mut *plaintext).into(), &tag)
                .map_err(|_| authentication_failure("AES-GCM authentication failed"))?;
            hasher.update(plaintext);
            counter += 1;
        }
    } else {
        loop {
            let buffer = reader.fill_buf()?;
            if buffer.is_empty() {
                break;
            }
            hasher.update(buffer);
            let consumed = buffer.len();
            reader.consume(consumed);
        }
    }

    Ok(endoreg_crypto::lower_hex(&hasher.finalize()))
}

struct SnapshotReader<'a> {
    source: Take<&'a mut File>,
    destination: &'a mut File,
}

impl Read for SnapshotReader<'_> {
    fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
        let size = self.source.read(buffer)?;
        self.destination.write_all(&buffer[..size])?;
        Ok(size)
    }
}

fn map_encrypted_identity_error(py: Python<'_>, error: io::Error) -> PyErr {
    if let Some(failure) = error
        .get_ref()
        .and_then(|cause| cause.downcast_ref::<AuthenticationFailure>())
    {
        let message = failure.to_string();
        return (|| {
            let exception = py
                .import_bound("cryptography.exceptions")?
                .getattr("InvalidTag")?;
            Ok(PyErr::from_type_bound(
                exception.downcast_into::<PyType>()?,
                message,
            ))
        })()
        .unwrap_or_else(|error| error);
    }
    match error.kind() {
        io::ErrorKind::InvalidData | io::ErrorKind::UnexpectedEof => {
            integrity_error(error.to_string())
        }
        _ => map_io_error(error),
    }
}

fn copy_snapshot(
    mut source: File,
    mut destination: File,
    chunk_size: usize,
    master_keys: &[Vec<u8>],
) -> io::Result<String> {
    let source_metadata = source.metadata()?;
    let destination_metadata = destination.metadata()?;
    if !source_metadata.is_file()
        || !destination_metadata.is_file()
        || destination_metadata.len() != 0
        || (source_metadata.dev(), source_metadata.ino())
            == (destination_metadata.dev(), destination_metadata.ino())
    {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "Snapshot requires a regular source and a distinct empty destination",
        ));
    }

    let encrypted = has_encryption_magic(&mut source)?;
    let expected_size = source_metadata.len();
    let mut reader = BufReader::with_capacity(
        chunk_size,
        SnapshotReader {
            source: Read::by_ref(&mut source).take(expected_size),
            destination: &mut destination,
        },
    );
    let digest = hash_file_contents(&mut reader, encrypted, master_keys)?;
    if reader.get_ref().source.limit() != 0 || destination.metadata()?.len() != expected_size {
        return Err(invalid_data(
            "Report source changed during snapshot creation.",
        ));
    }
    destination.sync_all()?;
    Ok(digest)
}

/// Copy the bounded original bytes and derive their canonical plaintext digest.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn copy_snapshot_and_hash(
    py: Python<'_>,
    source_fd: i32,
    destination_fd: i32,
    chunk_size: usize,
    master_keys: Vec<Vec<u8>>,
) -> PyResult<String> {
    if chunk_size == 0 {
        return Err(validation_error("chunk_size must be greater than zero"));
    }
    // A caller can request a smaller buffer. Large inputs still use bounded scratch space.
    let chunk_size = chunk_size.min(DEFAULT_CHUNK_SIZE);
    let source = duplicate_descriptor(source_fd).map_err(map_io_error)?;
    let destination = duplicate_descriptor(destination_fd).map_err(map_io_error)?;
    py.allow_threads(move || copy_snapshot(source, destination, chunk_size, &master_keys))
        .map_err(map_io_error)
}

pub(crate) fn stable_file_identity_impl(
    path: PathBuf,
    chunk_size: usize,
    master_keys: &[Vec<u8>],
    require_encrypted: bool,
) -> Result<(u64, i128, String), std::io::Error> {
    let mut file = endoreg_platform::open_nonblocking_read(&path, false)?;
    let metadata = file.metadata()?;
    if !metadata.is_file() {
        return Err(std::io::Error::new(
            std::io::ErrorKind::InvalidInput,
            format!(
                "stable identity source is not a regular file: {}",
                path.display()
            ),
        ));
    }
    let before = FileMetadataIdentity::from_metadata(&metadata);
    let encrypted = has_encryption_magic(&mut file)?;
    if require_encrypted && !encrypted {
        return Err(invalid_data("expected an encrypted artifact"));
    }
    // Bound read-ahead and stop at the size of the original descriptor even if
    // another process keeps appending. The metadata check below rejects changes.
    let mut reader = BufReader::with_capacity(
        chunk_size.min(DEFAULT_CHUNK_SIZE),
        file.take(before.size_bytes),
    );
    let digest = hash_file_contents(&mut reader, encrypted, master_keys)?;

    let stream = reader.get_ref();
    let after_read = FileMetadataIdentity::from_metadata(&stream.get_ref().metadata()?);
    let current_path_metadata = std::fs::symlink_metadata(&path)?;
    if !current_path_metadata.is_file() {
        return Err(changed_during_read_error(&path));
    }
    let current_path = FileMetadataIdentity::from_metadata(&current_path_metadata);
    if stream.limit() != 0 || before != after_read || after_read != current_path {
        return Err(changed_during_read_error(&path));
    }

    Ok((after_read.size_bytes, after_read.modified_time_ns, digest))
}

#[pyfunction]
#[pyo3(signature = (path, chunk_size=DEFAULT_CHUNK_SIZE, master_keys=Vec::new(), *, require_encrypted=false))]
pub(crate) fn stable_file_identity(
    py: Python<'_>,
    path: PathBuf,
    chunk_size: usize,
    master_keys: Vec<Vec<u8>>,
    require_encrypted: bool,
) -> PyResult<(u64, i128, String)> {
    if chunk_size == 0 || chunk_size as u64 > MAX_CHUNK_BYTES {
        return Err(validation_error("chunk_size must be greater than zero"));
    }

    py.allow_threads(move || {
        stable_file_identity_impl(path, chunk_size, &master_keys, require_encrypted)
    })
    .map_err(|error| {
        if require_encrypted {
            map_encrypted_identity_error(py, error)
        } else {
            map_io_error(error)
        }
    })
}
