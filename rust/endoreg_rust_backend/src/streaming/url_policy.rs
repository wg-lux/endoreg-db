use crate::errors::validation_error;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyString};
use pyo3_stub_gen::derive::gen_stub_pyfunction;

fn encode<'py>(value: &Bound<'py, PyString>) -> PyResult<Bound<'py, PyBytes>> {
    Ok(value
        .call_method1("encode", ("utf-8", "surrogatepass"))?
        .cast_into()?)
}

fn decode<'py>(py: Python<'py>, value: &[u8]) -> PyResult<Bound<'py, PyString>> {
    Ok(PyBytes::new(py, value)
        .call_method1("decode", ("utf-8", "surrogatepass"))?
        .cast_into()?)
}

fn trim_left(bytes: &[u8]) -> &[u8] {
    let start = bytes
        .iter()
        .position(|&byte| byte != b'/')
        .unwrap_or(bytes.len());
    &bytes[start..]
}

fn trim_right(bytes: &[u8]) -> &[u8] {
    let end = bytes
        .iter()
        .rposition(|&byte| byte != b'/')
        .map_or(0, |index| index + 1);
    &bytes[..end]
}

fn prefix_bytes(prefix: &[u8], django: bool) -> PyResult<Vec<u8>> {
    let mount = trim_right(trim_left(prefix));
    if mount.is_empty() {
        return Err(validation_error("API prefix must not be empty"));
    }
    let leading: &[u8] = if django { b"" } else { b"/" };
    Ok([leading, mount, b"/"].concat())
}

/// Select the configured origin for a protected response.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn select_response_origin<'py>(
    allowed: Vec<Bound<'py, PyString>>,
    request_origin: &Bound<'py, PyString>,
) -> PyResult<Option<Bound<'py, PyString>>> {
    let Some(default_origin) = allowed.first() else {
        return Ok(None);
    };
    let origin = request_origin
        .call_method0("strip")?
        .cast_into::<PyString>()?;
    if origin.is_truthy()? {
        for candidate in &allowed {
            if candidate.as_any().eq(&origin)? {
                return Ok(Some(origin));
            }
        }
    }
    Ok(Some(default_origin.clone()))
}

/// Normalize a configured API mount for Django route registration or public URLs.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn normalize_api_url_prefix<'py>(
    prefix: &Bound<'py, PyString>,
    django: bool,
) -> PyResult<Bound<'py, PyString>> {
    let prefix_bytes = prefix_bytes(encode(prefix)?.as_bytes(), django)?;
    decode(prefix.py(), &prefix_bytes)
}

/// Join a registered API mount and relative public route without URL re-encoding.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn build_prefixed_api_url<'py>(
    prefix: &Bound<'py, PyString>,
    relative_path: &Bound<'py, PyString>,
) -> PyResult<Bound<'py, PyString>> {
    let mut path = prefix_bytes(encode(prefix)?.as_bytes(), false)?;
    path.extend_from_slice(trim_left(encode(relative_path)?.as_bytes()));
    decode(prefix.py(), &path)
}

fn processed_hls_argument(
    file_type: Option<&Bound<'_, PyString>>,
) -> PyResult<Option<&'static [u8]>> {
    let Some(file_type) = file_type else {
        return Ok(None);
    };
    let token = file_type.call_method0("strip")?.call_method0("lower")?;
    if token.eq("")? || token.eq("processed")? {
        Ok(Some(b"processed"))
    } else {
        Err(validation_error(
            "Video HLS playlist URLs are only available for processed video.",
        ))
    }
}

fn append_query(path: &mut Vec<u8>, first: &mut bool, key: &[u8], value: Option<&[u8]>) {
    if let Some(value) = value {
        path.push(if std::mem::replace(first, false) {
            b'?'
        } else {
            b'&'
        });
        path.extend_from_slice(key);
        path.push(b'=');
        path.extend_from_slice(value);
    }
}

/// Construct the established public media route and ordered query arguments.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn build_public_media_url<'py>(
    prefix: &Bound<'py, PyString>,
    route: &str,
    identifier: &Bound<'py, PyString>,
    options: (
        Option<Bound<'py, PyString>>,
        Option<Bound<'py, PyString>>,
        bool,
    ),
) -> PyResult<Bound<'py, PyString>> {
    let (detail, file_type, download) = options;
    if route == "video_stream" && download {
        return Err(validation_error(
            "Video stream URLs do not support download mode.",
        ));
    }
    let mut path = prefix_bytes(encode(prefix)?.as_bytes(), false)?;
    let identifier = encode(identifier)?;
    let identifier = identifier.as_bytes();
    let detail = detail.as_ref().map(encode).transpose()?;
    let detail = detail.as_ref().map(|value| value.as_bytes());
    let detail_path =
        || detail.ok_or_else(|| validation_error("Media URL route requires a detail identifier"));
    let file_type_bytes = || file_type.as_ref().map(encode).transpose();
    let mut first = true;
    match route {
        "video_stream" | "hls_playlist" => {
            let suffix: &[u8] = if route == "video_stream" {
                b"/stream/"
            } else {
                b"/hls/playlist.m3u8"
            };
            path.extend([b"media/videos/", identifier, suffix].concat());
            append_query(
                &mut path,
                &mut first,
                b"type",
                processed_hls_argument(file_type.as_ref())?,
            );
        }
        "pdf_stream" => {
            path.extend([b"media/pdfs/", identifier, b"/stream/"].concat());
            let file_type = file_type_bytes()?;
            append_query(
                &mut path,
                &mut first,
                b"type",
                file_type.as_ref().map(|value| value.as_bytes()),
            );
            append_query(&mut path, &mut first, b"download", download.then_some(b"1"));
        }
        "patient_timeline" => {
            path.extend([b"media/patients/", identifier, b"/timeline/"].concat());
            append_query(&mut path, &mut first, b"patient_examination_id", detail);
        }
        "video_frame" | "video_frame_decoded" => {
            let suffix: &[u8] = if route == "video_frame" {
                b"/stream/"
            } else {
                b"/decoded-stream/"
            };
            path.extend(
                [
                    b"media/videos/",
                    identifier,
                    b"/frames/",
                    detail_path()?,
                    suffix,
                ]
                .concat(),
            );
            let file_type = file_type_bytes()?;
            append_query(
                &mut path,
                &mut first,
                b"file_type",
                file_type.as_ref().map(|value| value.as_bytes()),
            );
        }
        "hls_key" | "hls_segments" => {
            let suffix: &[u8] = if route == "hls_key" {
                b"/hls/key/"
            } else {
                b"/hls/segments/"
            };
            path.extend([b"media/videos/", identifier, suffix, detail_path()?, b"/"].concat());
        }
        _ => return Err(validation_error("Unknown public media URL route")),
    }
    decode(prefix.py(), &path)
}

type AccelHeaders<'py> = (
    Bound<'py, PyString>,
    Option<&'static str>,
    Option<Bound<'py, PyString>>,
);

/// Format offload values once the protected relative path has been validated.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn nginx_accel_header_values<'py>(
    mount: &Bound<'py, PyString>,
    relative_path: &Bound<'py, PyString>,
    options: (
        Option<Bound<'py, PyString>>,
        Option<Bound<'py, PyString>>,
        bool,
    ),
) -> PyResult<AccelHeaders<'py>> {
    let (filename, disposition, accept_ranges) = options;
    let mount_bytes = encode(mount)?;
    let base = trim_right(mount_bytes.as_bytes());
    let relative_bytes = encode(relative_path)?;
    let relative = relative_bytes.as_bytes();
    let redirect = if base.is_empty() || relative.starts_with(b"/") {
        relative.to_vec()
    } else {
        [base, b"/", relative].concat()
    };
    let disposition = if let (Some(name), Some(kind)) = (filename, disposition) {
        let name = encode(&name)?;
        let kind = encode(&kind)?;
        let value = [kind.as_bytes(), b"; filename=\"", name.as_bytes(), b"\""].concat();
        Some(decode(mount.py(), &value)?)
    } else {
        None
    };
    Ok((
        decode(mount.py(), &redirect)?,
        accept_ranges.then_some("bytes"),
        disposition,
    ))
}
