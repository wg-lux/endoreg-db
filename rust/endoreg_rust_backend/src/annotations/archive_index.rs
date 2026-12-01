//! Index validated Full Export ZIP members in central-directory order.

use crate::errors::validation_error;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyIterator, PySet, PyString};
use pyo3_stub_gen::{
    inventory,
    type_info::{ArgInfo, PyFunctionInfo},
    TypeInfo,
};

// ZIP external attributes store the Unix mode in the high 16 bits.
const UNIX_FILE_TYPE: u32 = 0o170000;
const UNIX_DIRECTORY: u32 = 0o040000;
const UNIX_REGULAR_FILE: u32 = 0o100000;
const ZIP_ENCRYPTED: u16 = 1;
const ZIP_STORED: u16 = 0;
const ZIP_DEFLATED: u16 = 8;

#[pyfunction]
pub(crate) fn index_annotation_export_members<'py>(
    py: Python<'py>,
    entries: &Bound<'py, PyIterator>,
    manifest_name: &str,
) -> PyResult<(Bound<'py, PyDict>, String)> {
    let names = PySet::empty_bound(py)?;
    let members = PyDict::new_bound(py);
    let mut manifest_prefix = None;
    let mut invalid_manifest = false;
    for item in entries.clone() {
        let (name, entry): (Bound<'_, PyString>, Bound<'_, PyAny>) = item?.extract()?;
        let attributes = entry.getattr("external_attr")?.extract::<u32>()?;
        let mode = attributes >> 16 & UNIX_FILE_TYPE;
        if names.contains(&name)? || !matches!(mode, 0 | UNIX_DIRECTORY | UNIX_REGULAR_FILE) {
            return Err(validation_error(
                "The export contains a duplicate or special ZIP member",
            ));
        }
        let flags = entry.getattr("flag_bits")?.extract::<u16>()?;
        if flags & ZIP_ENCRYPTED != 0
            || !matches!(
                entry.getattr("compress_type")?.extract::<u16>()?,
                ZIP_STORED | ZIP_DEFLATED
            )
        {
            return Err(validation_error(
                "The export ZIP uses unsupported encryption or compression",
            ));
        }
        names.add(&name)?;
        if entry.call_method0("is_dir")?.is_truthy()? {
            continue;
        }
        members.set_item(&name, entry)?;
        let name = name.to_str()?;
        if name.rsplit('/').next() == Some(manifest_name) {
            let prefix = &name[..name.len() - manifest_name.len()];
            if manifest_prefix.is_some() || prefix.trim_end_matches('/').contains('/') {
                invalid_manifest = true;
            } else {
                manifest_prefix = Some(prefix.to_owned());
            }
        }
    }
    match manifest_prefix {
        Some(prefix) if !invalid_manifest => Ok((members, prefix)),
        _ => Err(validation_error(
            "Expected one Full Export manifest in the ZIP",
        )),
    }
}

fn stub_entries() -> TypeInfo {
    let mut annotation = TypeInfo::with_module(
        "typing.Iterator[tuple[str, zipfile.ZipInfo]]",
        "typing".into(),
    );
    annotation.import.insert("zipfile".into());
    annotation
}

fn stub_manifest_name() -> TypeInfo {
    TypeInfo::builtin("str")
}

fn stub_result() -> TypeInfo {
    TypeInfo::with_module("tuple[dict[str, zipfile.ZipInfo], str]", "zipfile".into())
}

inventory::submit! {
    PyFunctionInfo {
        name: "index_annotation_export_members",
        args: &[
            ArgInfo { name: "entries", r#type: stub_entries },
            ArgInfo { name: "manifest_name", r#type: stub_manifest_name },
        ],
        r#return: stub_result,
        doc: "Index validated Full Export ZIP members in archive order.",
        signature: None,
        module: None,
    }
}
