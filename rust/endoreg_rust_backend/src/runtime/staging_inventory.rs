use super::transient_staging_name::{
    canonical_upload_staging_uuid, classify_transient_staging_name, StagingOwner,
};
use crate::errors::{map_path_io_error, validation_error};
use pyo3::exceptions::{PyFileNotFoundError, PyOSError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyFloat, PyInt, PyList, PyModule, PySet, PyString};
use pyo3_stub_gen::{
    derive::gen_stub_pyfunction,
    inventory,
    type_info::{ArgInfo, PyFunctionInfo},
    PyStubType, TypeInfo,
};
use std::ffi::{CStr, CString, OsStr, OsString};
use std::fs::{self, File, OpenOptions};
use std::io;
use std::mem::MaybeUninit;
use std::os::fd::{AsRawFd, FromRawFd};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};

// Stub generator 0.6 emits an unparameterized os.PathLike for PathBuf.
const STAGING_PATH_STUB: fn() -> TypeInfo =
    || TypeInfo::with_module("str | os.PathLike[str]", "os".into());

inventory::submit! {
    PyFunctionInfo {
        name: "runtime_staging_entries",
        args: &[ArgInfo { name: "root", r#type: STAGING_PATH_STUB }],
        r#return: <Vec<OsString> as PyStubType>::type_output,
        doc: "Read basenames in filesystem order, preserving undecodable filename bytes.",
        signature: None,
        module: None,
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "runtime_staging_file_identity",
        args: &[ArgInfo { name: "path", r#type: STAGING_PATH_STUB }],
        r#return: <Option<(u64, u64, u64, i128)> as PyStubType>::type_output,
        doc: "Read the device, inode, byte size and nanosecond mtime of a regular file without following links.",
        signature: None,
        module: None,
    }
}

/// Read basenames in filesystem order, preserving undecodable filename bytes.
#[pyfunction]
pub(crate) fn runtime_staging_entries(py: Python<'_>, root: PathBuf) -> PyResult<Vec<OsString>> {
    py.allow_threads(|| {
        fs::read_dir(&root)?
            .map(|entry| entry.map(|entry| entry.file_name()))
            .collect::<io::Result<_>>()
    })
    .map_err(|error| map_path_io_error(py, error, &root))
}

/// Read the device, inode, byte size and nanosecond mtime of a regular file without following links.
#[pyfunction]
pub(crate) fn runtime_staging_file_identity(
    py: Python<'_>,
    path: PathBuf,
) -> PyResult<Option<(u64, u64, u64, i128)>> {
    let metadata = py
        .allow_threads(|| fs::symlink_metadata(&path))
        .map_err(|error| map_path_io_error(py, error, &path))?;
    Ok(metadata.is_file().then(|| {
        let mtime_ns =
            i128::from(metadata.mtime()) * 1_000_000_000 + i128::from(metadata.mtime_nsec());
        (metadata.dev(), metadata.ino(), metadata.size(), mtime_ns)
    }))
}

struct StagingDirectory {
    path: PathBuf,
    file: File,
}

fn absent_directory(error: &io::Error) -> bool {
    matches!(
        error.raw_os_error(),
        Some(libc::ENOENT | libc::ENOTDIR | libc::EBADF | libc::ELOOP)
    )
}

fn entry_c_name(py: Python<'_>, name: &OsStr, path: &Path) -> PyResult<CString> {
    CString::new(name.as_bytes())
        .map_err(|_| map_path_io_error(py, io::Error::from_raw_os_error(libc::EINVAL), path))
}

fn encode_staging_path(os: &Bound<'_, PyModule>, path: &Bound<'_, PyAny>) -> PyResult<PathBuf> {
    let bytes = os
        .call_method1("fsencode", (path,))?
        .downcast_into::<PyBytes>()?;
    Ok(PathBuf::from(OsStr::from_bytes(bytes.as_bytes())))
}

fn decode_staging_units<'py, Owner>(
    os: &Bound<'py, PyModule>,
    units: Vec<(OsString, Owner)>,
) -> PyResult<Vec<(Bound<'py, PyString>, Owner)>> {
    let fsdecode = os.getattr("fsdecode")?;
    units
        .into_iter()
        .map(|(path, owner)| {
            // The raw bytes may be valid UTF-8 under a different filesystem encoding.
            let bytes = PyBytes::new_bound(os.py(), path.as_bytes());
            let name = fsdecode.call1((bytes,))?.downcast_into::<PyString>()?;
            Ok((name, owner))
        })
        .collect()
}

impl StagingDirectory {
    fn open_root(py: Python<'_>, path: PathBuf) -> PyResult<Option<Self>> {
        // The configured root may be a symlink. Pin its target before looking
        // at child names, and retain the configured path for ownership lookup.
        match py.allow_threads(|| {
            OpenOptions::new()
                .read(true)
                .custom_flags(libc::O_DIRECTORY)
                .open(&path)
        }) {
            Ok(file) => Ok(Some(Self { path, file })),
            Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(None),
            Err(error) => Err(map_path_io_error(py, error, &path)),
        }
    }

    fn is_directory_entry(&self, py: Python<'_>, name: &CStr, path: &Path) -> PyResult<bool> {
        let result = py.allow_threads(|| {
            let mut metadata = MaybeUninit::<libc::stat>::uninit();
            // SAFETY: The directory descriptor and name live through the call.
            // fstatat initializes the writable stat buffer on success.
            let status = unsafe {
                libc::fstatat(
                    self.file.as_raw_fd(),
                    name.as_ptr(),
                    metadata.as_mut_ptr(),
                    libc::AT_SYMLINK_NOFOLLOW,
                )
            };
            if status < 0 {
                return Err(io::Error::last_os_error());
            }
            // SAFETY: A successful fstatat initialized the buffer.
            Ok(unsafe { metadata.assume_init() }.st_mode & libc::S_IFMT == libc::S_IFDIR)
        });
        match result {
            Ok(is_directory) => Ok(is_directory),
            Err(error) if absent_directory(&error) => Ok(false),
            Err(error) => Err(map_path_io_error(py, error, path)),
        }
    }

    fn open_child(&self, py: Python<'_>, name: &CStr, path: PathBuf) -> PyResult<Option<Self>> {
        let result = py.allow_threads(|| {
            // SAFETY: The descriptor and name live through the call. A
            // successful openat returns an owned descriptor.
            let descriptor = unsafe {
                libc::openat(
                    self.file.as_raw_fd(),
                    name.as_ptr(),
                    libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC,
                )
            };
            if descriptor < 0 {
                return Err(io::Error::last_os_error());
            }
            // SAFETY: This process owns the descriptor returned by openat.
            Ok(unsafe { File::from_raw_fd(descriptor) })
        });
        match result {
            Ok(file) => Ok(Some(Self { path, file })),
            Err(error) if absent_directory(&error) => Ok(None),
            Err(error) => Err(map_path_io_error(py, error, &path)),
        }
    }

    fn sorted_names<'py>(&self, listdir: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyList>> {
        let py = listdir.py();
        let names = match listdir.call1((self.file.as_raw_fd(),)) {
            Ok(names) => names.downcast_into::<PyList>()?,
            Err(error) if error.is_instance_of::<PyFileNotFoundError>(py) => {
                return Ok(PyList::empty_bound(py));
            }
            Err(error) => {
                if error.is_instance_of::<PyOSError>(py) {
                    if let Some(errno) = error.value_bound(py).getattr("errno")?.extract()? {
                        return Err(map_path_io_error(
                            py,
                            io::Error::from_raw_os_error(errno),
                            &self.path,
                        ));
                    }
                }
                return Err(error);
            }
        };
        // listdir decodes filesystem names using CPython's filesystem
        // encoding. Sorting these strings preserves pathlib's ordering.
        names.sort()?;
        Ok(names)
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "ordered_staging_names",
        args: &[ArgInfo { name: "directory", r#type: STAGING_PATH_STUB }],
        r#return: <Vec<String> as PyStubType>::type_output,
        doc: "Return directory basenames in pathlib order, or no names for a removed directory.",
        signature: None,
        module: None,
    }
}

#[pyfunction]
pub(crate) fn ordered_staging_names<'py>(
    py: Python<'py>,
    directory: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyList>> {
    let os = py.import_bound("os")?;
    let Some(directory) = StagingDirectory::open_root(py, encode_staging_path(&os, directory)?)?
    else {
        return Ok(PyList::empty_bound(py));
    };
    directory.sorted_names(&os.getattr("listdir")?)
}

inventory::submit! {
    PyFunctionInfo {
        name: "plan_transient_staging_units",
        args: &[],
        r#return: || TypeInfo::with_module(
            "list[tuple[str, typing.Literal['hls_build', 'processed_transcode', 'video_raw_hash', 'process_scoped', 'unknown']]]",
            "typing".into(),
        ),
        doc: "List typed transient staging units in pathlib order without following child links.",
        signature: Some("root: str | os.PathLike[str], hls_roles: tuple[str, ...], processed_role: str"),
        module: None,
    }
}

type StagingUnit = (OsString, &'static str);

fn append_units(
    units: &mut Vec<StagingUnit>,
    directory: &StagingDirectory,
    listdir: &Bound<'_, PyAny>,
    owner: StagingOwner,
) -> PyResult<()> {
    for name in directory.sorted_names(listdir)?.iter() {
        let path = directory.path.join(name.extract::<OsString>()?);
        units.push((path.into_os_string(), owner.token()));
    }
    Ok(())
}

fn append_hls_units(
    units: &mut Vec<StagingUnit>,
    role: &StagingDirectory,
    listdir: &Bound<'_, PyAny>,
) -> PyResult<()> {
    for name in role.sorted_names(listdir)?.iter() {
        let name = name.extract::<OsString>()?;
        let path = role.path.join(&name);
        let c_name = entry_c_name(listdir.py(), &name, &path)?;
        match role.open_child(listdir.py(), &c_name, path.clone())? {
            Some(video) => append_units(units, &video, listdir, StagingOwner::HlsBuild)?,
            None => units.push((path.into_os_string(), StagingOwner::Unknown.token())),
        }
    }
    Ok(())
}

#[pyfunction]
pub(crate) fn plan_transient_staging_units<'py>(
    py: Python<'py>,
    root: &Bound<'py, PyAny>,
    hls_roles: Vec<OsString>,
    processed_role: OsString,
) -> PyResult<Vec<(Bound<'py, PyString>, &'static str)>> {
    let os = py.import_bound("os")?;
    let Some(root) = StagingDirectory::open_root(py, encode_staging_path(&os, root)?)? else {
        return Ok(Vec::new());
    };
    let listdir = os.getattr("listdir")?;
    let mut units = Vec::new();
    for basename in root.sorted_names(&listdir)?.iter() {
        let name = basename.extract::<OsString>()?;
        let path = root.path.join(&name);
        let c_name = entry_c_name(py, &name, &path)?;
        let is_directory = root.is_directory_entry(py, &c_name, &path)?;
        let is_hls_role = hls_roles.contains(&name);
        if is_directory && (is_hls_role || name == processed_role) {
            if let Some(role) = root.open_child(py, &c_name, path)? {
                if is_hls_role {
                    append_hls_units(&mut units, &role, &listdir)?;
                } else {
                    append_units(
                        &mut units,
                        &role,
                        &listdir,
                        StagingOwner::ProcessedTranscode,
                    )?;
                }
            }
            continue;
        }
        let encoded = basename
            .call_method1("encode", ("utf-8", "surrogatepass"))?
            .downcast_into::<PyBytes>()?;
        let (owner, _) = classify_transient_staging_name(encoded.as_bytes());
        units.push((path.into_os_string(), owner.token()));
    }
    decode_staging_units(&os, units)
}

inventory::submit! {
    PyFunctionInfo {
        name: "plan_upload_staging_units",
        args: &[ArgInfo { name: "root", r#type: STAGING_PATH_STUB }],
        r#return: <Vec<(String, Option<String>)> as PyStubType>::type_output,
        doc: "List upload staging units and canonical job identifiers in pathlib order.",
        signature: None,
        module: None,
    }
}

#[pyfunction]
pub(crate) fn plan_upload_staging_units<'py>(
    py: Python<'py>,
    root: &Bound<'py, PyAny>,
) -> PyResult<Vec<(Bound<'py, PyString>, Option<String>)>> {
    let os = py.import_bound("os")?;
    let Some(root) = StagingDirectory::open_root(py, encode_staging_path(&os, root)?)? else {
        return Ok(Vec::new());
    };
    let listdir = os.getattr("listdir")?;
    let mut units = Vec::new();
    for basename in root.sorted_names(&listdir)?.iter() {
        let name = basename.extract::<OsString>()?;
        let path = root.path.join(&name);
        let c_name = entry_c_name(py, &name, &path)?;
        let Some(prefix) = root.open_child(py, &c_name, path.clone())? else {
            units.push((path.into_os_string(), None));
            continue;
        };
        for job_basename in prefix.sorted_names(&listdir)?.iter() {
            let job_name = job_basename.extract::<OsString>()?;
            let job_path = prefix.path.join(&job_name);
            let c_job_name = entry_c_name(py, &job_name, &job_path)?;
            let job_id = if prefix.is_directory_entry(py, &c_job_name, &job_path)? {
                canonical_upload_staging_uuid(job_name.as_bytes(), name.as_bytes())
                    .map(ToOwned::to_owned)
            } else {
                None
            };
            units.push((job_path.into_os_string(), job_id));
        }
    }
    decode_staging_units(&os, units)
}

inventory::submit! {
    PyFunctionInfo {
        name: "plan_runtime_wheel_staging_inventory",
        args: &[],
        r#return: || TypeInfo::builtin("tuple[int, list[tuple[str, int, int, int, int]]]"),
        doc: "Validate and order runtime wheel candidates, using the packaging parser at the Python boundary.",
        signature: Some("root: str | os.PathLike[str], keep_names: list[str], max_entries: int, validate_name: typing.Callable[[str], None]"),
        module: None,
    }
}

type WheelCandidate = (OsString, u64, u64, u64, i128);

#[pyfunction]
pub(crate) fn plan_runtime_wheel_staging_inventory<'py>(
    py: Python<'py>,
    root: PathBuf,
    keep_names: Vec<Bound<'py, PyString>>,
    max_entries: &Bound<'py, PyInt>,
    validate_name: &Bound<'py, PyAny>,
) -> PyResult<(usize, Vec<WheelCandidate>)> {
    if max_entries.le(0)? {
        return Err(validation_error("max_entries must be positive"));
    }
    let keep_names = PySet::new_bound(py, keep_names.iter())?;
    let entries = runtime_staging_entries(py, root.clone())?;
    let scanned_entries = entries.len();
    let mut candidates = Vec::new();

    for (index, name) in entries.into_iter().enumerate() {
        if max_entries.lt(index + 1)? {
            return Err(validation_error(format!(
                "Runtime root contains more than the bounded {} entries",
                max_entries.str()?.to_str()?,
            )));
        }

        let bytes = name.as_bytes();
        if !bytes.ends_with(b".whl")
            || !(bytes.starts_with(b"lx_annotate-") || bytes.starts_with(b"lx-annotate-"))
        {
            continue;
        }

        let python_name = name.to_object(py);
        if keep_names.contains(python_name.bind(py))? {
            continue;
        }
        validate_name.call1((python_name.bind(py),))?;
        let Some((device, inode, size_bytes, mtime_ns)) =
            runtime_staging_file_identity(py, root.join(&name))?
        else {
            let message = PyString::new_bound(
                py,
                "LX-Annotate wheel staging candidate is not a regular file: ",
            )
            .as_any()
            .add(python_name.bind(py))?;
            return Err(validation_error(message.unbind()));
        };
        // Surrogate-pass UTF-8 sorts in Python code-point order, including names
        // with filesystem bytes decoded by Python's surrogate-escape handler.
        let sort_key = python_name
            .bind(py)
            .call_method1("encode", ("utf-8", "surrogatepass"))?
            .downcast_into::<PyBytes>()?
            .as_bytes()
            .to_vec();
        candidates.push((sort_key, (name, device, inode, size_bytes, mtime_ns)));
    }

    candidates.sort_unstable_by(|(left, _), (right, _)| left.cmp(right));
    Ok((
        scanned_entries,
        candidates
            .into_iter()
            .map(|(_, candidate)| candidate)
            .collect(),
    ))
}

inventory::submit! {
    PyFunctionInfo {
        name: "snapshot_runtime_staging_tree",
        args: &[ArgInfo { name: "path", r#type: STAGING_PATH_STUB }],
        r#return: <(i128, f64, bool) as PyStubType>::type_output,
        doc: "Measure staging bytes, newest mtime and link presence with the existing no-follow walk.",
        signature: None,
        module: None,
    }
}

fn lstat_if_present<'py>(
    lstat: &Bound<'py, PyAny>,
    path: &Bound<'py, PyAny>,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    match lstat.call1((path,)) {
        Ok(metadata) => Ok(Some(metadata)),
        Err(error) if error.is_instance_of::<PyFileNotFoundError>(path.py()) => Ok(None),
        Err(error) => Err(error),
    }
}

fn wall_time(py: Python<'_>) -> PyResult<f64> {
    py.import_bound("time")?.call_method0("time")?.extract()
}

#[pyfunction]
pub(crate) fn snapshot_runtime_staging_tree(
    py: Python<'_>,
    path: &Bound<'_, PyAny>,
) -> PyResult<(i128, f64, bool)> {
    let os = py.import_bound("os")?;
    let lstat = os.getattr("lstat")?;
    let Some(root) = lstat_if_present(&lstat, path)? else {
        return Ok((0, wall_time(py)?, false));
    };

    let path_type = py.import_bound("pathlib")?.getattr("Path")?;
    let root_path = path_type.call1((path,))?;
    let mut newest_mtime: f64 = root.getattr("st_mtime")?.extract()?;
    if root_path.call_method0("is_symlink")?.is_truthy()? {
        return Ok((0, newest_mtime, true));
    }
    if !root_path.call_method0("is_dir")?.is_truthy()? {
        return Ok((root.getattr("st_size")?.extract()?, newest_mtime, false));
    }

    // Preserve Python's filesystem iteration, error handling and directory-first
    // order. The native pass owns accumulation and the early link rejection.
    let mut size_bytes = 0;
    let walk_options = PyDict::new_bound(py);
    walk_options.set_item("followlinks", false)?;
    for row in os
        .call_method("walk", (path,), Some(&walk_options))?
        .iter()?
    {
        let (directory, subdirectories, files): (Bound<PyString>, Bound<PyList>, Bound<PyList>) =
            row?.extract()?;
        let directory = path_type.call1((directory,))?;
        for name in subdirectories.iter().chain(files.iter()) {
            let entry = directory.call_method1("joinpath", (name,))?;
            let Some(metadata) = lstat_if_present(&lstat, &entry)? else {
                newest_mtime = wall_time(py)?;
                continue;
            };
            if entry.call_method0("is_symlink")?.is_truthy()? {
                return Ok((size_bytes, newest_mtime, true));
            }
            let mtime: f64 = metadata.getattr("st_mtime")?.extract()?;
            newest_mtime = newest_mtime.max(mtime);
            if !entry.call_method0("is_dir")?.is_truthy()? {
                size_bytes += metadata.getattr("st_size")?.extract::<i128>()?;
            }
        }
    }
    Ok((size_bytes, newest_mtime, false))
}

/// Check the grace period with the same strict cutoff and integer precision as Python.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn runtime_staging_is_too_recent(
    now: f64,
    newest_mtime: f64,
    grace_seconds: &Bound<'_, PyInt>,
) -> PyResult<bool> {
    PyFloat::new_bound(grace_seconds.py(), now - newest_mtime)
        .as_any()
        .lt(grace_seconds)
}
