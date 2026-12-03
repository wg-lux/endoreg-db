use super::duplicate_descriptor;
use crate::errors::map_io_error;
use crate::errors::validation_error;
use pyo3::prelude::*;
use pyo3::types::PyInt;
use pyo3_stub_gen::derive::gen_stub_pyfunction;
use std::fs::File;
use std::io::{BufReader, BufWriter, Write};
use std::path::PathBuf;

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn required_disk_capacity<'py>(
    size: &Bound<'py, PyInt>,
    margin: f64,
) -> PyResult<Bound<'py, PyInt>> {
    let required = size.mul(margin)?;
    size.py()
        .get_type_bound::<PyInt>()
        .call1((required,))?
        .downcast_into::<PyInt>()
        .map_err(Into::into)
}

fn copy_file_descriptor_to_path_impl(
    source: File,
    target_path: PathBuf,
    chunk_size: usize,
) -> Result<u64, std::io::Error> {
    let target = File::create(target_path)?;

    let mut reader = BufReader::with_capacity(chunk_size, source);
    let mut writer = BufWriter::with_capacity(chunk_size, target);
    let copied = std::io::copy(&mut reader, &mut writer)?;
    writer.flush()?;
    writer.get_ref().sync_all()?;
    Ok(copied)
}

#[pyfunction]
#[pyo3(signature = (source_fd, target_path, chunk_size=1024 * 1024))]
pub(crate) fn copy_file_descriptor_to_path(
    py: Python<'_>,
    source_fd: i32,
    target_path: PathBuf,
    chunk_size: usize,
) -> PyResult<u64> {
    if source_fd < 0 {
        return Err(validation_error("source_fd must be non-negative"));
    }
    if chunk_size == 0 {
        return Err(validation_error("chunk_size must be greater than zero"));
    }

    // Pin the open file before other Python threads can close or reuse its number.
    let source = duplicate_descriptor(source_fd).map_err(map_io_error)?;
    py.allow_threads(move || copy_file_descriptor_to_path_impl(source, target_path, chunk_size))
        .map_err(map_io_error)
}
