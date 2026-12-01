use pyo3::prelude::*;
use pyo3_stub_gen::derive::gen_stub_pyfunction;

/// Return the updated retry flag and whether a report needs an owned processing run.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn plan_report_import_attempt(
    processed: bool,
    needs_processing: bool,
    retry_requested: bool,
    already_retrying: bool,
) -> (bool, bool) {
    let retry = retry_requested || already_retrying || (processed && needs_processing);
    (retry, needs_processing || retry)
}

/// Return whether to inspect validation before a reset, and whether to reuse the video.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn plan_video_import_attempt(
    needs_processing: bool,
    force_reprocess: bool,
) -> (bool, bool) {
    (
        force_reprocess && needs_processing,
        !needs_processing && !force_reprocess,
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn report_failure_history_and_explicit_retries_preserve_processing() {
        assert_eq!(
            plan_report_import_attempt(true, true, false, false),
            (true, true)
        );
        assert_eq!(
            plan_report_import_attempt(true, false, false, false),
            (false, false)
        );
        assert_eq!(
            plan_report_import_attempt(false, false, true, false),
            (true, true)
        );
        assert_eq!(
            plan_report_import_attempt(false, false, false, true),
            (true, true)
        );
    }

    #[test]
    fn video_reset_admission_requires_a_forced_attempt_with_work() {
        assert_eq!(plan_video_import_attempt(true, true), (true, false));
        assert_eq!(plan_video_import_attempt(false, true), (false, false));
        assert_eq!(plan_video_import_attempt(true, false), (false, false));
        assert_eq!(plan_video_import_attempt(false, false), (false, true));
    }
}
