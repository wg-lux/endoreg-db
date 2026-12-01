use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyString};
use pyo3_stub_gen::{inventory, type_info::PyFunctionInfo, TypeInfo};

const PROCESS_SCOPED_PREFIXES: &[&[u8]] = &[
    b"endoreg-fieldfile-",
    b"upload-source-",
    b"report-",
    b"frame-provenance-",
    b"processed-transcode-source-",
    b"sap_ish_import_",
];

pub(super) enum StagingOwner {
    HlsBuild,
    ProcessedTranscode,
    VideoRawHash,
    ProcessScoped,
    Unknown,
}

impl StagingOwner {
    pub(super) fn token(&self) -> &'static str {
        match self {
            Self::HlsBuild => "hls_build",
            Self::ProcessedTranscode => "processed_transcode",
            Self::VideoRawHash => "video_raw_hash",
            Self::ProcessScoped => "process_scoped",
            Self::Unknown => "unknown",
        }
    }
}

fn is_lower_hex_digit(byte: u8) -> bool {
    matches!(byte, b'0'..=b'9' | b'a'..=b'f')
}

fn is_lower_hex(value: &[u8]) -> bool {
    value.iter().copied().all(is_lower_hex_digit)
}

fn raw_video_hash(name: &[u8]) -> Option<&str> {
    let name = name.strip_prefix(b"anonymizing_").unwrap_or(name);
    let (hash, suffix) = name.split_at_checked(64)?;
    if is_lower_hex(hash)
        && (matches!(suffix, b"" | b"\n") || matches!(suffix.first(), Some(b'.' | b'_')))
    {
        return std::str::from_utf8(hash).ok();
    }
    None
}

fn is_process_scoped(name: &[u8]) -> bool {
    if PROCESS_SCOPED_PREFIXES
        .iter()
        .any(|prefix| name.starts_with(prefix))
    {
        return true;
    }
    // The original Python regular expressions match `$` before one final newline.
    let name = name.strip_suffix(b"\n").unwrap_or(name);
    let Some((uuid, suffix)) = name.split_at_checked(32) else {
        return false;
    };
    is_lower_hex(uuid)
        && (suffix.is_empty()
            || suffix.strip_prefix(b".").is_some_and(|extension| {
                !extension.is_empty() && extension.iter().all(u8::is_ascii_alphanumeric)
            }))
}

pub(super) fn classify_transient_staging_name(name: &[u8]) -> (StagingOwner, Option<&str>) {
    match raw_video_hash(name) {
        Some(hash) => (StagingOwner::VideoRawHash, Some(hash)),
        None if is_process_scoped(name) => (StagingOwner::ProcessScoped, None),
        None => (StagingOwner::Unknown, None),
    }
}

pub(super) fn canonical_upload_staging_uuid<'a>(name: &'a [u8], prefix: &[u8]) -> Option<&'a str> {
    if name.len() != 36 || &name[..2] != prefix {
        return None;
    }
    let canonical = name.iter().enumerate().all(|(index, byte)| match index {
        8 | 13 | 18 | 23 => *byte == b'-',
        _ => is_lower_hex_digit(*byte),
    });
    if canonical {
        std::str::from_utf8(name).ok()
    } else {
        None
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "inspect_transient_staging_name",
        args: &[],
        r#return: || TypeInfo::with_module(
            "tuple[typing.Literal['video_raw_hash', 'process_scoped', 'unknown'], str | None]",
            "typing".into(),
        ),
        doc: "Classify a transient staging basename and return its raw video hash when present.",
        signature: Some("name: bytes"),
        module: None,
    }
}

#[pyfunction]
pub(crate) fn inspect_transient_staging_name<'py>(
    name: &Bound<'py, PyBytes>,
) -> (&'static str, Option<Bound<'py, PyString>>) {
    let (owner, hash) = classify_transient_staging_name(name.as_bytes());
    (
        owner.token(),
        hash.map(|hash| PyString::new_bound(name.py(), hash)),
    )
}
