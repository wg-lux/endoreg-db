use pyo3::prelude::*;
use pyo3::types::PyString;
use pyo3_stub_gen::derive::gen_stub_pyfunction;

fn indicates_timestamp_fault(stderr: &str) -> bool {
    let normalized = stderr.to_lowercase();
    ["timestamp", "pts", "dts"]
        .iter()
        .any(|signal| normalized.contains(*signal))
        && [
            "invalid",
            "too large",
            "out of range",
            "non monotonically increasing",
            "overflow",
            "clipping",
        ]
        .iter()
        .any(|signal| normalized.contains(*signal))
}

fn software_fallback_allowed(encoder_type: &Bound<'_, PyString>, force_cpu: bool) -> bool {
    !force_cpu && encoder_type.to_str().is_ok_and(|value| value == "nvenc")
}

fn retry_plan(
    timestamp_fault: bool,
    preserve_timestamps: bool,
    permit_software_fallback: bool,
) -> (bool, bool, bool) {
    let reject_repair = timestamp_fault && preserve_timestamps;
    (
        reject_repair,
        timestamp_fault && !reject_repair,
        permit_software_fallback && !reject_repair,
    )
}

/// Identify the combination of timestamp and fault signals in an FFmpeg diagnostic.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn ffmpeg_stderr_indicates_timestamp_fault(stderr: &Bound<'_, PyString>) -> bool {
    indicates_timestamp_fault(&stderr.to_string_lossy())
}

/// Return (reject timestamp repair, attempt timestamp repair, allow software fallback).
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn ffmpeg_transcode_retry_plan(
    timestamp_fault: bool,
    extra_args: Vec<Bound<'_, PyString>>,
    encoder_type: &Bound<'_, PyString>,
    force_cpu: bool,
) -> (bool, bool, bool) {
    let preserve_timestamps = extra_args
        .iter()
        .any(|arg| arg.to_str().is_ok_and(|value| value == "-copyts"));
    retry_plan(
        timestamp_fault,
        preserve_timestamps,
        software_fallback_allowed(encoder_type, force_cpu),
    )
}

/// Plan the selected-encoder pass followed by an optional software fallback pass.
/// Each item states whether that pass uses the fallback software encoder.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn ffmpeg_timestamp_repair_passes(
    encoder_type: &Bound<'_, PyString>,
    force_cpu: bool,
) -> Vec<bool> {
    let mut passes = vec![false];
    if software_fallback_allowed(encoder_type, force_cpu) {
        passes.push(true);
    }
    passes
}

#[cfg(test)]
mod tests {
    use super::{indicates_timestamp_fault, retry_plan};

    #[test]
    fn matches_fault_and_timing_across_a_diagnostic() {
        assert!(indicates_timestamp_fault(
            "Non monotonically increasing DTS"
        ));
        assert!(indicates_timestamp_fault("PTS reported\nclipping"));
        assert!(!indicates_timestamp_fault("Input has timestamps"));
        assert!(!indicates_timestamp_fault("Invalid pixel format"));
    }

    #[test]
    fn preserves_timing_before_considering_retries() {
        assert_eq!(retry_plan(true, true, true), (true, false, false));
        assert_eq!(retry_plan(true, false, true), (false, true, true));
        assert_eq!(retry_plan(true, false, false), (false, true, false));
        assert_eq!(retry_plan(false, true, true), (false, false, true));
        assert_eq!(retry_plan(false, true, false), (false, false, false));
    }
}
