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
    fn bitrate_reduction_preserves_full_width_products() {
        let cap = u64::MAX;
        assert_eq!(
            super::blackening_retry_cap(0, cap, cap - 1, cap),
            Some(cap / 5 * 4)
        );
        assert_eq!(super::blackening_retry_cap(0, cap, 1, cap), Some(1));
        assert_eq!(super::blackening_retry_cap(1, 1, 1, 2), None);
    }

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

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn blackening_retry_cap(
    attempt: usize,
    previous: u64,
    maximum: u64,
    observed: u64,
) -> Option<u64> {
    if attempt >= 2 || previous <= 1 || observed == 0 {
        return None;
    }
    let cap = u128::from(previous);
    let scaled = cap * u128::from(maximum);
    // Divide before scaling the remainder so full-width inputs stay exact.
    let divisor = u128::from(observed) * 10;
    let reduced = (scaled / divisor).min(cap) * 9 + (scaled % divisor) * 9 / divisor;
    Some(reduced.min(cap * 4 / 5).max(1) as u64)
}
