use crate::errors::validation_error;
use crate::stubs::{annotation, parameter, with_default, FUNCTION_STUB};
use pyo3::exceptions::PyKeyError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyInt, PyString};
use pyo3_stub_gen::{
    derive::gen_stub_pyfunction, inventory, type_info::PyFunctionInfo, PyStubType,
};

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn normalize_transcode_quality_mode(
    value: &Bound<'_, PyString>,
) -> PyResult<&'static str> {
    let normalized = value.call_method0("strip")?.call_method0("lower")?;
    for mode in ["balanced", "fast", "quality"] {
        if normalized.eq(mode)? {
            return Ok(mode);
        }
    }
    Err(validation_error(
        "FFMPEG_TRANSCODE_QUALITY_MODE must be one of: balanced, fast, quality",
    ))
}

struct EncoderConfiguration {
    name: &'static str,
    preset_param: &'static str,
    preset_value: &'static str,
    quality_param: &'static str,
    quality_value: &'static str,
    encoder_type: &'static str,
    fallback_preset: &'static str,
}

const NVIDIA_ENCODER: EncoderConfiguration = EncoderConfiguration {
    name: "h264_nvenc",
    preset_param: "-preset",
    preset_value: "p4",
    quality_param: "-cq",
    quality_value: "20",
    encoder_type: "nvenc",
    fallback_preset: "p1",
};

const SOFTWARE_ENCODER: EncoderConfiguration = EncoderConfiguration {
    name: "libx264",
    preset_param: "-preset",
    preset_value: "medium",
    quality_param: "-crf",
    quality_value: "23",
    encoder_type: "cpu",
    fallback_preset: "ultrafast",
};

fn uses_nvidia(value: &Bound<'_, PyString>) -> bool {
    value
        .to_str()
        .is_ok_and(|value| value == NVIDIA_ENCODER.encoder_type)
}

fn config_value<'py>(
    config: &Bound<'py, PyDict>,
    key: &'static str,
) -> PyResult<Bound<'py, PyString>> {
    Ok(config
        .get_item(key)?
        .ok_or_else(|| PyKeyError::new_err(key))?
        .cast_into()?)
}

fn quality_override<'py>(
    custom_quality: Option<&Bound<'py, PyInt>>,
    quality: Bound<'py, PyString>,
) -> PyResult<Bound<'py, PyString>> {
    match custom_quality {
        Some(custom_quality) => custom_quality.str(),
        None => Ok(quality),
    }
}

/// Return the ordered default configuration for the existing encoder selection.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn ffmpeg_encoder_config(
    encoder_type: &Bound<'_, PyString>,
) -> Vec<(&'static str, &'static str)> {
    let config = if uses_nvidia(encoder_type) {
        &NVIDIA_ENCODER
    } else {
        &SOFTWARE_ENCODER
    };
    vec![
        ("name", config.name),
        ("preset_param", config.preset_param),
        ("preset_value", config.preset_value),
        ("quality_param", config.quality_param),
        ("quality_value", config.quality_value),
        ("type", config.encoder_type),
        ("fallback_preset", config.fallback_preset),
    ]
}

inventory::submit! {
    PyFunctionInfo {
        name: "ffmpeg_encoder_arguments",
        parameters: &[
            parameter("encoder_type", || annotation("str")),
            parameter("quality_mode", || annotation("str")),
            parameter("fallback", || annotation("bool")),
            parameter("config", || annotation("dict[str, str]")),
            with_default(parameter("custom_quality", || annotation("int | None")), || "None".into()),
        ],
        r#return: <(Vec<Bound<'_, PyString>>, &'static str) as PyStubType>::type_output,
        doc: "Plan encoder arguments using the detected or explicitly selected video encoder.",
        ..FUNCTION_STUB
    }
}

#[pyfunction(signature = (encoder_type, quality_mode, fallback, config, custom_quality=None))]
pub(crate) fn ffmpeg_encoder_arguments<'py>(
    encoder_type: &Bound<'py, PyString>,
    quality_mode: &Bound<'py, PyString>,
    fallback: bool,
    config: &Bound<'py, PyDict>,
    custom_quality: Option<&Bound<'py, PyInt>>,
) -> PyResult<(Vec<Bound<'py, PyString>>, &'static str)> {
    let py = encoder_type.py();
    let arg = |value: &str| PyString::new(py, value);
    let mode = quality_mode.to_str().ok();

    if uses_nvidia(encoder_type) {
        let (preset, quality) = match (fallback, mode) {
            (true, _) => (config_value(config, "fallback_preset")?, arg("28")),
            (false, Some("fast")) => (arg("p2"), arg("25")),
            (false, Some("quality")) => (arg("p6"), arg("18")),
            (false, _) => (
                config_value(config, "preset_value")?,
                config_value(config, "quality_value")?,
            ),
        };
        let quality = quality_override(custom_quality, quality)?;
        return Ok((
            vec![
                arg("-c"),
                config_value(config, "name")?,
                config_value(config, "preset_param")?,
                preset,
                config_value(config, "quality_param")?,
                quality,
                arg("-gpu"),
                arg("0"),
                arg("-rc"),
                arg("vbr"),
                arg("-vf"),
                arg("format=yuv420p"),
                arg("-profile:v"),
                arg("high"),
            ],
            NVIDIA_ENCODER.encoder_type,
        ));
    }

    let (preset, quality) = match (fallback, mode) {
        (true, _) => (SOFTWARE_ENCODER.fallback_preset, "28"),
        (false, Some("fast")) => ("faster", "20"),
        (false, Some("quality")) => ("slow", "18"),
        (false, _) => (
            SOFTWARE_ENCODER.preset_value,
            SOFTWARE_ENCODER.quality_value,
        ),
    };

    Ok((
        vec![
            arg("-c:v"),
            arg(SOFTWARE_ENCODER.name),
            arg(SOFTWARE_ENCODER.preset_param),
            arg(preset),
            arg(SOFTWARE_ENCODER.quality_param),
            quality_override(custom_quality, arg(quality))?,
            arg("-profile:v"),
            arg("high"),
        ],
        SOFTWARE_ENCODER.encoder_type,
    ))
}
