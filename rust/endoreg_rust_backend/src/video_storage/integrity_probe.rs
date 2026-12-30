//! FFmpeg probe metadata projection for media integrity reconciliation.

use super::timeline_validation::FrameRate;
use crate::stubs::{annotation, parameter, FUNCTION_STUB};
use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyFloat, PyInt, PyList, PyString};
use pyo3::PyTypeInfo;
use pyo3_stub_gen::{
    derive::{gen_stub_pyclass, gen_stub_pyfunction},
    inventory,
    type_info::PyFunctionInfo,
    PyStubType,
};

/// Compare an observed content digest with the persisted value, if one exists.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn compare_recorded_media_digest(recorded: &str, observed: &str) -> Option<bool> {
    (!recorded.is_empty()).then_some(recorded == observed)
}

fn optional_number<'py, T: PyTypeInfo>(
    value: &Bound<'py, PyAny>,
) -> PyResult<Option<Bound<'py, T>>> {
    let py = value.py();
    match py.get_type::<T>().call1((value,)) {
        Ok(number) => Ok(Some(number.cast_into::<T>()?)),
        Err(error)
            if error.is_instance_of::<PyTypeError>(py)
                || error.is_instance_of::<PyValueError>(py) =>
        {
            Ok(None)
        }
        Err(error) => Err(error),
    }
}

fn parse_ratio<'py>(
    value: &Bound<'py, PyAny>,
) -> PyResult<Option<(Bound<'py, PyInt>, Bound<'py, PyInt>)>> {
    let Ok(text) = value.cast::<PyString>() else {
        return Ok(None);
    };
    if !text.contains("/")? {
        return Ok(None);
    }
    // Python's integer constructor preserves Unicode digits, arbitrary precision,
    // and the interpreter's integer string length limit.
    let parts = text
        .call_method1("split", ("/", 1))?
        .cast_into::<PyList>()?;
    let Some(numerator) = optional_number::<PyInt>(&parts.get_item(0)?)? else {
        return Ok(None);
    };
    let Some(denominator) = optional_number::<PyInt>(&parts.get_item(1)?)? else {
        return Ok(None);
    };
    if denominator.as_any().eq(0)? {
        return Ok(None);
    }
    Ok(Some((numerator, denominator)))
}

fn is_positive_rate(value: f64) -> bool {
    value.is_finite() && value > 0.0
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn is_positive_integrity_fps(value: &Bound<'_, PyAny>) -> PyResult<bool> {
    Ok(optional_number::<PyFloat>(value)?.is_some_and(|rate| is_positive_rate(rate.value())))
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn select_integrity_probe_fps(
    average_rate: &Bound<'_, PyAny>,
    nominal_rate: &Bound<'_, PyAny>,
) -> PyResult<Option<f64>> {
    for value in [average_rate, nominal_rate] {
        if let Some((numerator, denominator)) = parse_ratio(value)? {
            let rate = FrameRate::from_parts(numerator.extract()?, denominator.extract()?)
                .frames_per_second()?;
            if is_positive_rate(rate) {
                return Ok(Some(rate));
            }
        }
    }
    Ok(None)
}

#[gen_stub_pyclass]
#[pyclass(frozen)]
pub(crate) struct IntegrityProbeMetadata {
    #[pyo3(get)]
    width: Option<Py<PyInt>>,
    #[pyo3(get)]
    height: Option<Py<PyInt>>,
    #[pyo3(get)]
    duration: Option<f64>,
    #[pyo3(get)]
    frame_rate_num: Option<Py<PyInt>>,
    #[pyo3(get)]
    frame_rate_den: Option<Py<PyInt>>,
    #[pyo3(get)]
    bit_rate: Option<Py<PyInt>>,
}

fn metadata_value<'py>(data: &Bound<'py, PyDict>, key: &str) -> PyResult<Bound<'py, PyAny>> {
    Ok(data
        .get_item(key)?
        .unwrap_or_else(|| data.py().None().into_bound(data.py())))
}

fn stream_or_format<'py>(
    stream: &Bound<'py, PyDict>,
    format: Option<&Bound<'py, PyDict>>,
    key: &str,
) -> PyResult<Bound<'py, PyAny>> {
    let value = metadata_value(stream, key)?;
    if value.is_none() {
        if let Some(format) = format {
            return metadata_value(format, key);
        }
    }
    Ok(value)
}

inventory::submit! {
    PyFunctionInfo {
        name: "project_integrity_probe_metadata",
        parameters: &[
            parameter("video_stream", || annotation("dict[str, object]")),
            parameter("format_data", || annotation("object")),
        ],
        r#return: IntegrityProbeMetadata::type_output,
        doc: "Project typed probe metadata from the first video stream and its container.",
        ..FUNCTION_STUB
    }
}

#[pyfunction]
pub(crate) fn project_integrity_probe_metadata(
    video_stream: &Bound<'_, PyDict>,
    format_data: &Bound<'_, PyAny>,
) -> PyResult<IntegrityProbeMetadata> {
    let format = format_data.cast::<PyDict>().ok();
    let duration = stream_or_format(video_stream, format, "duration")?;
    let mut nominal_rate = metadata_value(video_stream, "r_frame_rate")?;
    if !nominal_rate.is_truthy()? || nominal_rate.eq("0/0")? {
        nominal_rate = metadata_value(video_stream, "avg_frame_rate")?;
    }
    let (frame_rate_num, frame_rate_den) = parse_ratio(&nominal_rate)?
        .map_or((None, None), |(num, den)| {
            (Some(num.unbind()), Some(den.unbind()))
        });
    let bit_rate = stream_or_format(video_stream, format, "bit_rate")?;

    Ok(IntegrityProbeMetadata {
        width: optional_number::<PyInt>(&metadata_value(video_stream, "width")?)?
            .map(Bound::unbind),
        height: optional_number::<PyInt>(&metadata_value(video_stream, "height")?)?
            .map(Bound::unbind),
        duration: optional_number::<PyFloat>(&duration)?.map(|value| value.value()),
        frame_rate_num,
        frame_rate_den,
        bit_rate: optional_number::<PyInt>(&bit_rate)?.map(Bound::unbind),
    })
}
