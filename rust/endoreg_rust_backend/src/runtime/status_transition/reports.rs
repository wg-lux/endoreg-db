use super::{state_tokens, Apply, Ignore, Verdict, Vocabulary};

state_tokens! {
    pub(super) enum ReportLlm {
        Queued => "queued",
        Running => "running",
        Success => "success",
        Failure => "failure",
        Lost => "lost",
        Cancelled => "cancelled",
    }
}

pub(super) fn report_llm(current: Option<ReportLlm>, target: ReportLlm) -> Verdict {
    use ReportLlm::*;
    match (current, target) {
        (None, Queued) => Some(Apply),
        // Broker redelivery restarts a failed or lost attempt of the same job.
        (Some(Queued | Failure | Lost), Running) => Some(Apply),
        (Some(Queued), Queued) | (Some(Running), Running) => Some(Ignore),
        (Some(Queued | Running), Success | Failure | Lost | Cancelled) => Some(Apply),
        (Some(Success | Cancelled), Failure | Lost) => Some(Ignore),
        (Some(Success), Success) | (Some(Failure), Failure) | (Some(Lost), Lost) => Some(Ignore),
        (Some(Cancelled), Cancelled) => Some(Ignore),
        _ => None,
    }
}

state_tokens! {
    pub(super) enum ExaminationReport {
        Draft => "draft",
        Final => "final",
    }
}

pub(super) fn examination_report(
    current: Option<ExaminationReport>,
    target: ExaminationReport,
) -> Verdict {
    use ExaminationReport::*;
    match (current, target) {
        (None, Draft | Final) => Some(Apply),
        (Some(Draft), Final) => Some(Apply),
        // Reopening a final report for correction is an explicit product decision.
        (Some(Final), Draft) => Some(Apply),
        (Some(Draft), Draft) | (Some(Final), Final) => Some(Ignore),
    }
}

pub(super) fn vocabularies() -> Vec<Vocabulary> {
    vec![
        ("report_llm_inference_job_status", ReportLlm::tokens()),
        (
            "patient_examination_report_status",
            ExaminationReport::tokens(),
        ),
    ]
}
