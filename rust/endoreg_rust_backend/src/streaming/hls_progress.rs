//! Read encoder progress from one HTTP Live Streaming attempt directory.

use std::fs;
use std::io;
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3_stub_gen::{inventory, type_info::PyFunctionInfo, TypeInfo};

use crate::errors::map_path_io_error;

inventory::submit! {
    PyFunctionInfo {
        name: "scan_hls_output_progress",
        args: &[],
        r#return: || TypeInfo::builtin("tuple[int, int, int]"),
        doc: "Count regular segment and playlist files and return their total bytes and newest modification time in nanoseconds.",
        signature: Some("segment_dir: str | os.PathLike[str], playlist_path: str | os.PathLike[str]"),
        module: None,
    }
}

#[derive(Default)]
struct OutputProgress {
    file_count: u128,
    total_bytes: u128,
    latest_modified_nanoseconds: i128,
}

impl OutputProgress {
    fn observe_file(&mut self, path: &Path) -> io::Result<()> {
        // The watchdog observes filesystem progress. Artifact validation separately
        // checks confinement and ownership before files are published.
        let metadata = match fs::metadata(path) {
            Ok(metadata) if metadata.is_file() => metadata,
            Ok(_) => return Ok(()),
            Err(error) if error.raw_os_error() == Some(libc::ENOENT) => return Ok(()),
            Err(error) => return Err(error),
        };
        self.file_count += 1;
        self.total_bytes += u128::from(metadata.len());
        let modified_nanoseconds =
            i128::from(metadata.mtime()) * 1_000_000_000 + i128::from(metadata.mtime_nsec());
        self.latest_modified_nanoseconds =
            self.latest_modified_nanoseconds.max(modified_nanoseconds);
        Ok(())
    }
}

type PathError = (io::Error, PathBuf);

fn scan_segments(segment_dir: &Path) -> Result<OutputProgress, PathError> {
    let mut progress = OutputProgress::default();
    if segment_dir.as_os_str().as_bytes().contains(&0) {
        return Ok(progress);
    }
    match fs::metadata(segment_dir) {
        Ok(metadata) if metadata.is_dir() => (),
        Ok(_) => return Ok(progress),
        Err(error)
            if matches!(
                error.raw_os_error(),
                Some(libc::ENOENT | libc::ENOTDIR | libc::EBADF | libc::ELOOP)
            ) =>
        {
            return Ok(progress);
        }
        Err(error) => return Err((error, segment_dir.to_path_buf())),
    }

    // Match CPython's flat glob: directory iteration failures suppress the
    // entire segment scan, but stat failures for matched names propagate.
    let Ok(entries) = fs::read_dir(segment_dir) else {
        return Ok(progress);
    };
    let mut first_stat_error = None;
    for entry in entries {
        let Ok(entry) = entry else {
            return Ok(OutputProgress::default());
        };
        if first_stat_error.is_none() {
            let name = entry.file_name();
            let bytes = name.as_bytes();
            if bytes.starts_with(b"seg_") && bytes.ends_with(b".ts") {
                let path = segment_dir.join(name);
                if let Err(error) = progress.observe_file(&path) {
                    first_stat_error = Some((error, path));
                }
            }
        }
    }
    first_stat_error.map_or(Ok(progress), Err)
}

#[pyfunction]
pub(crate) fn scan_hls_output_progress(
    py: Python<'_>,
    segment_dir: PathBuf,
    playlist_path: PathBuf,
) -> PyResult<(u128, u128, i128)> {
    let mut progress = py
        .allow_threads(|| scan_segments(&segment_dir))
        .map_err(|(error, path)| map_path_io_error(py, error, &path))?;
    if playlist_path.as_os_str().as_bytes().contains(&0) {
        return Err(PyValueError::new_err("embedded null byte"));
    }
    py.allow_threads(|| progress.observe_file(&playlist_path))
        .map_err(|error| map_path_io_error(py, error, &playlist_path))?;
    Ok((
        progress.file_count,
        progress.total_bytes,
        progress.latest_modified_nanoseconds,
    ))
}
