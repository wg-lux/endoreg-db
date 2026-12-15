use super::{
    gen_stub_pyfunction, pyfunction, state_transition_error, validation_error, PyResult, StateToken,
};
use super::{state_tokens, Apply, Ignore, Verdict, Vocabulary};
use crate::runtime::retry_policy::{model_training_retry_delay_seconds, next_retry_count};

state_tokens! {
    pub(super) enum TrainingRun {
        Queued => "queued",
        Running => "running",
        RetryWait => "retry_wait",
        Completed => "completed",
        Failed => "failed",
        Lost => "lost",
    }
}

pub(super) fn model_training_run(current: Option<TrainingRun>, target: TrainingRun) -> Verdict {
    use TrainingRun::*;
    match (current, target) {
        (None, Queued) => Some(Apply),
        (Some(Queued), Queued)
        | (Some(RetryWait), RetryWait)
        | (Some(Failed), Failed)
        | (Some(Lost), Lost) => Some(Ignore),
        (Some(Queued | RetryWait), Running | Failed) => Some(Apply),
        (Some(Queued), RetryWait | Lost) => Some(Apply),
        (Some(RetryWait), Queued) => Some(Apply),
        (Some(Running), Completed | Failed | Lost) => Some(Apply),
        // Integrity loss of the dataset invalidates a completed run.
        (Some(Completed), Lost) => Some(Apply),
        (Some(Lost), RetryWait) => Some(Apply),
        _ => None,
    }
}

/// Return the next counter and delay, or None to fail a queued training run.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn decide_model_training_dispatch_retry(
    current: &str,
    retry_count: i64,
    max_retries: i64,
) -> PyResult<Option<(i64, i64)>> {
    let current_status = TrainingRun::parse(current)
        .ok_or_else(|| validation_error(format!("unknown training status: {current}")))?;
    let next_count = next_retry_count(retry_count, max_retries)?;
    let target = if next_count.is_some() {
        TrainingRun::RetryWait
    } else {
        TrainingRun::Failed
    };
    if current_status != TrainingRun::Queued
        || model_training_run(Some(current_status), target) != Some(Apply)
    {
        return Err(state_transition_error(format!(
            "invalid model training dispatch retry transition: {current} -> {}",
            target.token()
        )));
    }
    Ok(next_count.map(|count| (count, model_training_retry_delay_seconds(retry_count))))
}

pub(super) fn vocabularies() -> Vec<Vocabulary> {
    vec![("model_training_run_status", TrainingRun::tokens())]
}
