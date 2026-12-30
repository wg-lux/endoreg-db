use crate::stubs::{annotation, parameter, with_default, FUNCTION_STUB};
use pyo3::exceptions::PyKeyError;
use pyo3::prelude::*;
use pyo3::types::{PyInt, PyString};
use pyo3_stub_gen::{
    derive::gen_stub_pyfunction, inventory, type_info::PyFunctionInfo, PyStubType,
};

fn literals<'py>(py: Python<'py>, values: &[&str]) -> Vec<Bound<'py, PyString>> {
    values
        .iter()
        .map(|value| PyString::new(py, value))
        .collect()
}

fn ffmpeg_input<'py>(
    executable: Bound<'py, PyString>,
    input_options: &[&str],
    input: Bound<'py, PyString>,
) -> Vec<Bound<'py, PyString>> {
    let py = executable.py();
    let mut args = vec![executable];
    args.extend(literals(py, &["-nostdin", "-hide_banner"]));
    args.extend(literals(py, input_options));
    args.push(PyString::new(py, "-i"));
    args.push(input);
    args
}

fn timestamp_repair_input(mode: &str) -> PyResult<&'static [&'static str]> {
    match mode {
        "none" => Ok(&[]),
        "generate_pts" => Ok(&["-fflags", "+genpts"]),
        "ignore_dts" | "reset_to_zero" => {
            Ok(&["-fflags", "+genpts+igndts", "-err_detect", "ignore_err"])
        }
        _ => Err(PyKeyError::new_err(mode.to_owned())),
    }
}

fn timestamp_repair_output(mode: &str) -> &'static [&'static str] {
    if mode == "reset_to_zero" {
        &["-avoid_negative_ts", "make_zero", "-muxdelay", "0"]
    } else {
        &[]
    }
}

/// Return the arguments before input selection for presentation timestamp repair.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn ffmpeg_timestamp_repair_input_args(mode: &str) -> PyResult<Vec<&'static str>> {
    Ok(timestamp_repair_input(mode)?.to_vec())
}

/// Return the arguments after encoder options for resetting a timeline origin.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn ffmpeg_timestamp_repair_output_args(mode: &str) -> Vec<&'static str> {
    timestamp_repair_output(mode).to_vec()
}

/// Plan the transcode command and always disable audio output.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn ffmpeg_transcode_command<'py>(
    executable: Bound<'py, PyString>,
    input: Bound<'py, PyString>,
    output: Bound<'py, PyString>,
    encoder_args: Vec<Bound<'py, PyString>>,
    extra_args: Vec<Bound<'py, PyString>>,
    repair_mode: &str,
) -> PyResult<Vec<Bound<'py, PyString>>> {
    let py = executable.py();
    let mut args = ffmpeg_input(executable, timestamp_repair_input(repair_mode)?, input);
    args.extend(encoder_args);
    args.extend(literals(py, timestamp_repair_output(repair_mode)));
    args.push(PyString::new(py, "-y"));
    args.extend(extra_args);
    args.push(PyString::new(py, "-an"));
    args.push(output);
    Ok(args)
}

/// Plan the filter transcode command with extra arguments before the overwrite flag.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn ffmpeg_filter_transcode_command<'py>(
    executable: Bound<'py, PyString>,
    input: Bound<'py, PyString>,
    output: Bound<'py, PyString>,
    encoder_args: Vec<Bound<'py, PyString>>,
    extra_args: Vec<Bound<'py, PyString>>,
) -> Vec<Bound<'py, PyString>> {
    let py = executable.py();
    let mut args = ffmpeg_input(executable, &[], input);
    args.extend(encoder_args);
    args.extend(extra_args);
    args.extend(literals(py, &["-y", "-an"]));
    args.push(output);
    args
}

/// Plan a stream metadata probe; broaden input extensions only for trusted local playlists.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn ffprobe_stream_info_command<'py>(
    executable: Bound<'py, PyString>,
    input: Bound<'py, PyString>,
    input_policy: &str,
) -> PyResult<Vec<Bound<'py, PyString>>> {
    let py = executable.py();
    let input_args: &[&str] = match input_policy {
        "default" => &[],
        "trusted_local_hls" => &["-allowed_extensions", "ALL"],
        _ => return Err(PyKeyError::new_err(input_policy.to_owned())),
    };

    let mut args = vec![executable];
    args.extend(literals(
        py,
        &[
            "-hide_banner",
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_streams",
            "-show_format",
        ],
    ));
    args.extend(literals(py, input_args));
    args.push(input);
    Ok(args)
}

/// Use lossless, uncompressed Portable Network Graphics or the supplied image quality.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn ffmpeg_frame_image_encoder_args<'py>(
    extension: &Bound<'py, PyString>,
    quality: &Bound<'py, PyInt>,
) -> PyResult<Vec<Bound<'py, PyString>>> {
    let py = extension.py();
    if extension.to_str().is_ok_and(|extension| {
        extension
            .trim_start_matches('.')
            .eq_ignore_ascii_case("png")
    }) {
        Ok(literals(py, &["-compression_level", "0"]))
    } else {
        Ok(vec![PyString::new(py, "-qscale:v"), quality.str()?])
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "ffmpeg_extract_frames_command",
        parameters: &[
            parameter("executable", || annotation("str")),
            parameter("input", || annotation("str")),
            parameter("output", || annotation("str")),
            parameter("extension", || annotation("str")),
            parameter("quality", || annotation("int")),
            with_default(parameter("frame_rate", || annotation("str | None")), || "None".into()),
        ],
        r#return: <Vec<Bound<'_, PyString>> as PyStubType>::type_output,
        doc: "Plan full extraction with optional explicit frame-rate sampling.",
        ..FUNCTION_STUB
    }
}

#[pyfunction(signature = (executable, input, output, extension, quality, frame_rate=None))]
pub(crate) fn ffmpeg_extract_frames_command<'py>(
    executable: Bound<'py, PyString>,
    input: Bound<'py, PyString>,
    output: Bound<'py, PyString>,
    extension: &Bound<'py, PyString>,
    quality: &Bound<'py, PyInt>,
    frame_rate: Option<&str>,
) -> PyResult<Vec<Bound<'py, PyString>>> {
    let py = executable.py();
    let mut args = ffmpeg_input(executable, &[], input);
    args.extend(literals(py, &["-start_number", "0", "-an"]));
    if let Some(frame_rate) = frame_rate {
        args.extend(literals(py, &["-vf", &format!("fps={frame_rate}")]));
    } else {
        args.extend(literals(py, &["-fps_mode", "passthrough"]));
    }
    args.extend(ffmpeg_frame_image_encoder_args(extension, quality)?);
    args.push(output);
    Ok(args)
}

/// Plan extraction of an inclusive ordinal range with its original frame numbering.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn ffmpeg_extract_frame_range_command<'py>(
    executable: Bound<'py, PyString>,
    input: Bound<'py, PyString>,
    output: Bound<'py, PyString>,
    start_frame: &str,
    end_frame_inclusive: &str,
    extension: &Bound<'py, PyString>,
    quality: &Bound<'py, PyInt>,
) -> PyResult<Vec<Bound<'py, PyString>>> {
    let py = executable.py();
    let mut args = ffmpeg_input(executable, &[], input);
    let select = format!("select='between(n,{start_frame},{end_frame_inclusive})'");
    args.extend(literals(py, &["-vf", &select, "-fps_mode", "passthrough"]));
    args.extend(ffmpeg_frame_image_encoder_args(extension, quality)?);
    args.extend(literals(
        py,
        &["-copyts", "-start_number", start_frame, "-an"],
    ));
    args.push(output);
    Ok(args)
}

/// Plan sparse extraction with one output per selected frame and no cadence change.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn ffmpeg_extract_selected_frames_command<'py>(
    executable: Bound<'py, PyString>,
    input: Bound<'py, PyString>,
    output: Bound<'py, PyString>,
    expression: &str,
    selected_count: &str,
    extension: &Bound<'py, PyString>,
    quality: &Bound<'py, PyInt>,
) -> PyResult<Vec<Bound<'py, PyString>>> {
    let py = executable.py();
    let mut args = ffmpeg_input(executable, &["-v", "error"], input);
    let select = format!("select='{expression}'");
    args.extend(literals(
        py,
        &[
            "-map",
            "0:v:0",
            "-an",
            "-sn",
            "-dn",
            "-vf",
            &select,
            "-fps_mode",
            "passthrough",
            "-frames:v",
            selected_count,
        ],
    ));
    args.extend(ffmpeg_frame_image_encoder_args(extension, quality)?);
    args.extend(literals(py, &["-start_number", "0", "-y"]));
    args.push(output);
    Ok(args)
}
