use super::{
    gen_stub_pyfunction, pyfunction, state_transition_error, validation_error, PyResult, StateToken,
};
use super::{state_tokens, Apply, Ignore, Verdict, Vocabulary};
use crate::runtime::retry_policy::next_retry_count;

state_tokens! {
    pub(super) enum UploadJobStatus {
        Pending => "pending",
        Processing => "processing",
        Retrying => "retrying",
        Anonymized => "anonymized",
        Error => "error",
        Lost => "lost",
        CancelRequested => "cancel_requested",
        Cancelled => "cancelled",
    }
}

pub(super) fn upload_job(current: Option<UploadJobStatus>, target: UploadJobStatus) -> Verdict {
    use UploadJobStatus::*;
    match (current, target) {
        (None, Pending) => Some(Apply),
        (Some(previous), next) if previous == next => Some(Ignore),
        (Some(Lost | Cancelled), _) => None,
        // Cancellation intent is irreversible; execution only unwinds.
        (Some(CancelRequested), Error | Lost | Cancelled) => Some(Apply),
        (Some(CancelRequested), _) => None,
        // Claims and cancellation requests, including retries of an outcome.
        (Some(_), Processing | CancelRequested) => Some(Apply),
        (Some(Pending | Processing | Error), Retrying) => Some(Apply),
        (Some(Processing), Anonymized) => Some(Apply),
        (Some(Pending | Processing | Retrying | Anonymized), Error | Lost) => Some(Apply),
        (Some(Pending | Processing | Retrying), Cancelled) => Some(Apply),
        _ => None,
    }
}

/// Return the next counter only when the upload can schedule another retry.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn decide_upload_job_retry(
    current: &str,
    retry_count: i64,
    max_retries: i64,
) -> PyResult<Option<i64>> {
    if max_retries < 1 {
        return Err(validation_error("max_retries must be positive"));
    }
    let current_status = UploadJobStatus::parse(current)
        .ok_or_else(|| validation_error(format!("unknown UploadJob status: {current}")))?;
    let next_count = next_retry_count(retry_count, max_retries)?;
    let target = if next_count.is_some() {
        UploadJobStatus::Retrying
    } else {
        UploadJobStatus::Error
    };
    if upload_job(Some(current_status), target).is_none() {
        return Err(state_transition_error(format!(
            "invalid UploadJob status transition: {current} -> {}",
            target.token()
        )));
    }
    Ok(next_count)
}

/// Transitions forced by an expired import lease owner; status writes still
/// go through `upload_job`.
pub(super) fn upload_job_lease_recovery(
    current: Option<UploadJobStatus>,
    target: UploadJobStatus,
) -> Verdict {
    use UploadJobStatus::*;
    match (current, target) {
        // Fencing the expired owner records the interrupted execution.
        (Some(Processing | CancelRequested), Error) => Some(Apply),
        // A new owner reclaims an attempt whose previous owner expired.
        (Some(Pending | Processing | Retrying), Processing) => Some(Apply),
        _ => None,
    }
}

state_tokens! {
    pub(super) enum ReportImport {
        Idle => "idle",
        Active => "active",
        Succeeded => "succeeded",
        Failed => "failed",
        Lost => "lost",
    }
}

pub(super) fn report_import_attempt(
    current: Option<ReportImport>,
    target: ReportImport,
) -> Verdict {
    use ReportImport::*;
    match (current, target) {
        (None, Idle) => Some(Apply),
        // A claim fences a new attempt; a live attempt is never reclaimed.
        (Some(Idle | Succeeded | Failed | Lost), Active) => Some(Apply),
        (Some(Active), Succeeded | Failed | Lost) => Some(Apply),
        (Some(Idle), Failed | Lost) => Some(Apply),
        (Some(Succeeded), Succeeded) | (Some(Failed), Failed) | (Some(Lost), Lost) => Some(Ignore),
        _ => None,
    }
}

// Only the caller holding the expired attempt fence may use this table.
pub(super) fn report_import_lease_recovery(
    current: Option<ReportImport>,
    target: ReportImport,
) -> Verdict {
    match (current, target) {
        (Some(ReportImport::Active), ReportImport::Active) => Some(Apply),
        (_, ReportImport::Active) => report_import_attempt(current, target),
        _ => None,
    }
}

pub(super) fn vocabularies() -> Vec<Vocabulary> {
    vec![
        ("upload_job_status", UploadJobStatus::tokens()),
        ("report_import_attempt_status", ReportImport::tokens()),
    ]
}
