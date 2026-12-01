//! Project the first video stream and classify its compatibility encoding.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyFloat, PyList, PyString, PyTuple};
use pyo3_stub_gen::derive::{gen_stub_pyclass, gen_stub_pyfunction};

#[gen_stub_pyclass]
#[pyclass(frozen)]
#[derive(Default)]
pub(crate) struct VideoFormatProjection {
    #[pyo3(get)]
    error: &'static str,
    #[pyo3(get)]
    codec_name: Option<Py<PyString>>,
    #[pyo3(get)]
    pixel_format: Option<Py<PyString>>,
    #[pyo3(get)]
    color_range: Option<Py<PyString>>,
    #[pyo3(get)]
    fps: Option<f64>,
    #[pyo3(get)]
    reasons: Vec<Py<PyString>>,
}

fn optional_string<'py>(
    stream: &Bound<'py, PyDict>,
    key: &str,
) -> PyResult<Option<Bound<'py, PyString>>> {
    stream
        .get_item(key)?
        .filter(|value| !value.is_none())
        .map(|value| value.str())
        .transpose()
}

fn parse_rate_text(text: &Bound<'_, PyString>) -> PyResult<f64> {
    let py = text.py();
    let parse = |value: &Bound<'_, PyAny>| -> PyResult<f64> {
        py.get_type_bound::<PyFloat>().call1((value,))?.extract()
    };
    let parts = text
        .call_method1("partition", ("/",))?
        .downcast_into::<PyTuple>()?;
    if !parts.get_item(1)?.is_truthy()? {
        return parse(&parts.get_item(0)?);
    }
    let denominator = parse(&parts.get_item(2)?)?;
    if denominator == 0.0 {
        return Ok(0.0);
    }
    Ok(parse(&parts.get_item(0)?)? / denominator)
}

fn stream_frame_rate(stream: &Bound<'_, PyDict>) -> PyResult<Option<f64>> {
    // Preserve Python's truthy-average selection, Unicode numeric parsing and
    // decimal ratios. A malformed truthy average suppresses the nominal rate.
    let value = match stream.get_item("avg_frame_rate")? {
        Some(value) if value.is_truthy()? => Some(value),
        _ => stream.get_item("r_frame_rate")?,
    };
    let Some(value) = value.filter(|value| !value.is_none()) else {
        return Ok(None);
    };
    let text = value
        .str()?
        .call_method0("strip")?
        .downcast_into::<PyString>()?;
    match parse_rate_text(&text) {
        Ok(rate) => Ok((rate.is_finite() && rate > 0.0).then_some(rate)),
        Err(error) if error.is_instance_of::<PyValueError>(value.py()) => Ok(None),
        Err(error) => Err(error),
    }
}

fn projection_error(error: &'static str) -> VideoFormatProjection {
    VideoFormatProjection {
        error,
        ..Default::default()
    }
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn project_video_format(
    stream_info: &Bound<'_, PyAny>,
    suffix: &Bound<'_, PyString>,
    required_codec: &str,
    required_pixel_format: &str,
    required_color_range: &str,
    accepted_pixel_formats: Vec<String>,
) -> PyResult<VideoFormatProjection> {
    let py = stream_info.py();
    if !stream_info.is_truthy()? || !stream_info.contains("streams")? {
        return Ok(projection_error("ffprobe returned no stream metadata"));
    }
    let streams = stream_info.call_method1("get", ("streams",))?;
    let Ok(streams) = streams.downcast::<PyList>() else {
        return Ok(projection_error(
            "ffprobe returned malformed stream metadata",
        ));
    };
    for stream in streams.iter() {
        let Ok(stream) = stream.downcast::<PyDict>() else {
            continue;
        };
        if let Some(codec_type) = stream.get_item("codec_type")? {
            if !codec_type.eq("video")? {
                continue;
            }
        } else {
            continue;
        }

        let codec_name = optional_string(stream, "codec_name")?;
        let pixel_format = optional_string(stream, "pix_fmt")?;
        let color_range = match optional_string(stream, "color_range")? {
            Some(value) if value.as_any().is_truthy()? => value,
            _ => PyString::new_bound(py, "tv"),
        };
        let fps = stream_frame_rate(stream)?;

        let matches = |value: Option<&Bound<'_, PyString>>, expected: &str| match value {
            Some(value) => value.as_any().eq(expected),
            None => Ok(false),
        };
        let mismatch = |kind: &str, actual: Option<&Bound<'_, PyString>>, expected: &str| {
            let actual = actual
                .cloned()
                .unwrap_or_else(|| PyString::new_bound(py, "None"));
            PyString::intern_bound(py, "{}_mismatch:{}!={}")
                .call_method1("format", (kind, actual, expected))?
                .downcast_into::<PyString>()
                .map(Bound::unbind)
                .map_err(PyErr::from)
        };
        let mut reasons = Vec::new();
        if !suffix.call_method0("lower")?.eq(".mp4")? {
            reasons.push(PyString::new_bound(py, "container_suffix_not_mp4").unbind());
        }
        if !matches(codec_name.as_ref(), required_codec)? {
            reasons.push(mismatch("codec", codec_name.as_ref(), required_codec)?);
        }
        let has_required_pixel_format = accepted_pixel_formats
            .iter()
            .map(|format| matches(pixel_format.as_ref(), format))
            .try_fold(false, |found, result| {
                result.map(|candidate| found || candidate)
            })?;
        if !has_required_pixel_format {
            reasons.push(mismatch(
                "pixel_format",
                pixel_format.as_ref(),
                required_pixel_format,
            )?);
        } else if !matches(Some(&color_range), required_color_range)? {
            reasons.push(mismatch(
                "color_range",
                Some(&color_range),
                required_color_range,
            )?);
        }
        if fps.is_none() {
            reasons.push(PyString::new_bound(py, "fps_missing").unbind());
        }

        return Ok(VideoFormatProjection {
            codec_name: codec_name.map(Bound::unbind),
            pixel_format: pixel_format.map(Bound::unbind),
            color_range: Some(color_range.unbind()),
            fps,
            reasons,
            ..Default::default()
        });
    }
    Ok(projection_error("ffprobe returned no video stream"))
}
