//! Status transition tables for persisted lifecycle fields.
//!
//! Each machine is one table from (current, target) to Apply, Ignore or an
//! error. `None` as current is an unsaved row. Python writers in
//! `endoreg_db.services.runtime.status_writers` lock the row, read the
//! persisted status and ask `decide_status_transition` before assigning.

use crate::errors::{state_transition_error, validation_error};
use crate::state_token::{state_tokens, StateToken, Vocabulary};
use pyo3::prelude::*;
use pyo3_stub_gen::derive::gen_stub_pyfunction;

mod exports;
mod hub;
mod imports;
mod reports;
mod training;

use exports::{dataset_export, dicom_export, frame_export};
use hub::{case_resolution, inbound_transfer, outbound_local_cleanup, source_cleanup};
pub(crate) use imports::decide_upload_job_retry;
use imports::{
    report_import_attempt, report_import_lease_recovery, upload_job, upload_job_lease_recovery,
};
use reports::{examination_report, report_llm};
pub(crate) use training::decide_model_training_dispatch_retry;
use training::model_training_run;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Decision {
    /// Persist the target status.
    Apply,
    /// The row already reached or passed the target; write nothing.
    Ignore,
}

/// `None` marks an illegal transition.
type Verdict = Option<Decision>;

use Decision::{Apply, Ignore};

state_tokens! {
    enum Machine {
        ReportLlmInferenceJob => "report_llm_inference_job",
        VideoProcessingHistory => "video_processing_history",
        QuarantineItem => "quarantine_item",
        FrameAnnotationExportJob => "frame_annotation_export_job",
        AiDatasetExportArtifact => "ai_dataset_export_artifact",
        DicomExportJob => "dicom_export_job",
        PatientExaminationReport => "patient_examination_report",
        HubInboundTransfer => "hub_inbound_transfer",
        HubInboundCaseResolution => "hub_inbound_case_resolution",
        UploadJobSourceCleanup => "upload_job_source_cleanup",
        HubOutboundLocalCleanup => "hub_outbound_local_cleanup",
        UploadJob => "upload_job",
        UploadJobLeaseRecovery => "upload_job_lease_recovery",
        ModelTrainingRun => "model_training_run",
        ReportImportAttempt => "report_import_attempt",
        ReportImportLeaseRecovery => "report_import_lease_recovery",
    }
}

state_tokens! {
    pub(crate) enum ProcessingHistory {
        Pending => "pending",
        Running => "running",
        Success => "success",
        Failure => "failure",
        Cancelled => "cancelled",
    }
}

fn processing_history(current: Option<ProcessingHistory>, target: ProcessingHistory) -> Verdict {
    use ProcessingHistory::*;
    match (current, target) {
        (None, Pending | Running) => Some(Apply),
        (Some(Pending), Running) => Some(Apply),
        (Some(Pending), Pending) | (Some(Running), Running) => Some(Ignore),
        (Some(Pending | Running), Success | Failure | Cancelled) => Some(Apply),
        // Finished operations keep their outcome; late reports are stale.
        (Some(Success | Failure | Cancelled), Success | Failure | Cancelled) => Some(Ignore),
        _ => None,
    }
}

state_tokens! {
    enum Quarantine {
        PendingReview => "pending_review",
        Retained => "retained",
        ApprovedForDeletion => "approved_for_deletion",
        Deleted => "deleted",
        Missing => "missing",
        Failed => "failed",
    }
}

fn quarantine(current: Option<Quarantine>, target: Quarantine) -> Verdict {
    use Quarantine::*;
    match (current, target) {
        (None, PendingReview) => Some(Apply),
        // A file reappearing on disk needs a new review.
        (Some(Deleted | Missing), PendingReview) => Some(Apply),
        (Some(PendingReview), PendingReview) => Some(Ignore),
        // A review decision may be repeated or revised until deletion.
        (Some(PendingReview | Retained | ApprovedForDeletion | Failed), ApprovedForDeletion) => {
            Some(Apply)
        }
        (Some(PendingReview | Retained | ApprovedForDeletion | Failed | Missing), Retained) => {
            Some(Apply)
        }
        (Some(PendingReview | Retained | ApprovedForDeletion | Failed), Missing) => Some(Apply),
        (Some(Missing), Missing) => Some(Ignore),
        (Some(ApprovedForDeletion), Deleted | Failed) => Some(Apply),
        (Some(Deleted), Deleted) | (Some(Failed), Failed) => Some(Ignore),
        _ => None,
    }
}

pub(crate) fn vocabularies() -> Vec<Vocabulary> {
    vec![
        ("status_machine", Machine::tokens()),
        (
            "video_processing_history_status",
            ProcessingHistory::tokens(),
        ),
        ("quarantine_item_status", Quarantine::tokens()),
    ]
    .into_iter()
    .chain(
        [
            imports::vocabularies(),
            reports::vocabularies(),
            exports::vocabularies(),
            hub::vocabularies(),
            training::vocabularies(),
        ]
        .into_iter()
        .flatten(),
    )
    .collect()
}

fn run<S: StateToken>(
    current: &str,
    target: &str,
    table: fn(Option<S>, S) -> Verdict,
) -> Result<Decision, String> {
    let parse =
        |value: &str| S::parse_token(value).ok_or_else(|| format!("unknown status: {value}"));
    let current_status = if current.is_empty() {
        None
    } else {
        Some(parse(current)?)
    };
    let target_status = parse(target)?;
    table(current_status, target_status).ok_or_else(|| {
        let shown = if current.is_empty() { "<new>" } else { current };
        format!("illegal transition: {shown} -> {target}")
    })
}

fn decide(machine: Machine, current: &str, target: &str) -> Result<Decision, String> {
    match machine {
        Machine::ReportLlmInferenceJob => run(current, target, report_llm),
        Machine::VideoProcessingHistory => run(current, target, processing_history),
        Machine::QuarantineItem => run(current, target, quarantine),
        Machine::FrameAnnotationExportJob => run(current, target, frame_export),
        Machine::AiDatasetExportArtifact => run(current, target, dataset_export),
        Machine::DicomExportJob => run(current, target, dicom_export),
        Machine::PatientExaminationReport => run(current, target, examination_report),
        Machine::HubInboundTransfer => run(current, target, inbound_transfer),
        Machine::HubInboundCaseResolution => run(current, target, case_resolution),
        Machine::UploadJobSourceCleanup => run(current, target, source_cleanup),
        Machine::HubOutboundLocalCleanup => run(current, target, outbound_local_cleanup),
        Machine::UploadJob => run(current, target, upload_job),
        Machine::UploadJobLeaseRecovery => run(current, target, upload_job_lease_recovery),
        Machine::ModelTrainingRun => run(current, target, model_training_run),
        Machine::ReportImportAttempt => run(current, target, report_import_attempt),
        Machine::ReportImportLeaseRecovery => run(current, target, report_import_lease_recovery),
    }
}

/// True applies the target, False ignores it; unknown tokens and illegal
/// transitions raise ValueError. An empty current status is an unsaved row.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn decide_status_transition(
    machine: &str,
    current: &str,
    target: &str,
) -> PyResult<bool> {
    let parsed = Machine::parse(machine)
        .ok_or_else(|| validation_error(format!("unknown status machine: {machine}")))?;
    decide(parsed, current, target)
        .map(|decision| decision == Apply)
        .map_err(|message| state_transition_error(format!("{machine}: {message}")))
}

#[cfg(test)]
mod tests {
    use super::*;
    use exports::{DatasetExport, DicomExport, FrameExport};
    use hub::{CaseResolution, InboundTransfer, OutboundLocalCleanup, SourceCleanup};
    use imports::{ReportImport, UploadJobStatus};
    use reports::ReportLlm;
    use training::TrainingRun;

    #[test]
    fn upload_retry_spends_only_the_remaining_budget() {
        assert_eq!(
            decide_upload_job_retry("processing", 2, 3).unwrap(),
            Some(3)
        );
        assert_eq!(decide_upload_job_retry("retrying", 3, 3).unwrap(), None);
        assert_eq!(decide_upload_job_retry("error", 4, 3).unwrap(), None);
        for status in ["lost", "cancelled", "unknown"] {
            assert!(decide_upload_job_retry(status, 0, 3).is_err());
            assert!(decide_upload_job_retry(status, 3, 3).is_err());
        }
        assert!(decide_upload_job_retry("processing", -1, 3).is_err());
        assert!(decide_upload_job_retry("processing", 0, 0).is_err());
    }

    #[test]
    fn queued_training_dispatch_retries_within_budget() {
        assert_eq!(
            decide_model_training_dispatch_retry("queued", 0, 1).unwrap(),
            Some((1, 60))
        );
        assert_eq!(
            decide_model_training_dispatch_retry("queued", 1, 1).unwrap(),
            None
        );
        assert_eq!(
            decide_model_training_dispatch_retry("queued", 0, 0).unwrap(),
            None
        );
        assert!(decide_model_training_dispatch_retry("running", 0, 1).is_err());
        assert!(decide_model_training_dispatch_retry("running", 1, 1).is_err());
        assert!(decide_model_training_dispatch_retry("queued", 0, -1).is_err());
    }

    fn currents<S: StateToken>() -> Vec<Option<S>> {
        std::iter::once(None)
            .chain(S::all().iter().copied().map(Some))
            .collect()
    }

    /// Shared invariants every table must satisfy.
    ///
    /// `legacy` lists statuses that persisted rows may hold but no writer sets.
    fn check_table<S: StateToken>(table: fn(Option<S>, S) -> Verdict, finals: &[S], legacy: &[S]) {
        for current in currents::<S>() {
            for &target in S::all() {
                if table(current, target) == Some(Apply) {
                    // Re-applying a reached status is defined (ignored or refreshed).
                    assert!(table(Some(target), target).is_some(), "{target:?} again");
                }
            }
        }
        check_validator_table(table, finals, legacy);
    }

    /// Finality and reachability for tables that only validate claims, where
    /// re-applying an active status must stay illegal.
    fn check_validator_table<S: StateToken>(
        table: fn(Option<S>, S) -> Verdict,
        finals: &[S],
        legacy: &[S],
    ) {
        for current in currents::<S>() {
            for &target in S::all() {
                let verdict = table(current, target);
                if let Some(state) = current {
                    if finals.contains(&state) && state != target {
                        assert_ne!(verdict, Some(Apply), "final {state:?} -> {target:?}");
                    }
                }
            }
        }
        let mut reached: Vec<S> = S::all()
            .iter()
            .copied()
            .filter(|&target| table(None, target) == Some(Apply))
            .collect();
        assert!(!reached.is_empty(), "no initial status");
        loop {
            let before = reached.len();
            for from in reached.clone() {
                for &to in S::all() {
                    if table(Some(from), to) == Some(Apply) && !reached.contains(&to) {
                        reached.push(to);
                    }
                }
            }
            if reached.len() == before {
                break;
            }
        }
        for &status in S::all() {
            assert_eq!(
                reached.contains(&status),
                !legacy.contains(&status),
                "{status:?} reachability"
            );
        }
    }

    #[test]
    fn every_table_keeps_finals_final_and_reaches_every_status() {
        use ReportLlm as R;
        check_table(report_llm, &[R::Success, R::Cancelled], &[]);
        use ProcessingHistory as P;
        check_table(
            processing_history,
            &[P::Success, P::Failure, P::Cancelled],
            &[],
        );
        check_table(quarantine, &[], &[]);
        use FrameExport as F;
        check_table(frame_export, &[F::Completed, F::Failed, F::Lost], &[]);
        use DatasetExport as D;
        check_table(dataset_export, &[D::Failed], &[]);
        use DicomExport as X;
        check_table(dicom_export, &[X::Imported, X::Failed], &[]);
        check_table(examination_report, &[], &[]);
        use InboundTransfer as I;
        check_table(
            inbound_transfer,
            &[I::Inconsistent],
            &[I::Claimed, I::RetryWait],
        );
        check_table(case_resolution, &[], &[]);
        use SourceCleanup as S;
        check_table(source_cleanup, &[S::Completed], &[]);
        use OutboundLocalCleanup as O;
        check_table(outbound_local_cleanup, &[O::Cleaned], &[]);
        use UploadJobStatus as U;
        check_table(upload_job, &[U::Lost, U::Cancelled], &[]);
        use TrainingRun as T;
        check_validator_table(model_training_run, &[T::Failed], &[]);
        check_validator_table(report_import_attempt, &[], &[]);
    }

    #[test]
    fn claim_rules_hold() {
        use ReportImport as A;
        use TrainingRun as T;
        use UploadJobStatus as U;
        // A live attempt or running training is never claimed again.
        assert_eq!(report_import_attempt(Some(A::Active), A::Active), None);
        assert_eq!(
            report_import_lease_recovery(Some(A::Active), A::Active),
            Some(Apply)
        );
        assert_eq!(report_import_lease_recovery(None, A::Active), None);
        assert_eq!(model_training_run(Some(T::Running), T::Running), None);
        // Completion requires a running claim.
        assert_eq!(report_import_attempt(Some(A::Idle), A::Succeeded), None);
        assert_eq!(model_training_run(Some(T::Queued), T::Completed), None);
        assert_eq!(upload_job(Some(U::Pending), U::Anonymized), None);
        // Cancellation intent and outcome are irreversible.
        assert_eq!(upload_job(Some(U::CancelRequested), U::Processing), None);
        assert_eq!(upload_job(Some(U::Cancelled), U::Error), None);
        assert_eq!(upload_job(Some(U::Error), U::Cancelled), None);
        // Lease recovery: only executing jobs are interrupted, finished outcomes stay.
        for status in [
            U::Pending,
            U::Retrying,
            U::Anonymized,
            U::Error,
            U::Lost,
            U::Cancelled,
        ] {
            assert_eq!(
                upload_job_lease_recovery(Some(status), U::Error),
                None,
                "{status:?}"
            );
        }
        for status in [
            U::Anonymized,
            U::Error,
            U::Lost,
            U::CancelRequested,
            U::Cancelled,
        ] {
            assert_eq!(
                upload_job_lease_recovery(Some(status), U::Processing),
                None,
                "{status:?}"
            );
        }
        assert_eq!(upload_job_lease_recovery(None, U::Processing), None);
    }

    #[test]
    fn domain_rules_hold() {
        // Report LLM: redelivery restarts failures, but success and cancellation stay final.
        assert_eq!(
            report_llm(Some(ReportLlm::Failure), ReportLlm::Running),
            Some(Apply)
        );
        assert_eq!(
            report_llm(Some(ReportLlm::Success), ReportLlm::Failure),
            Some(Ignore)
        );
        assert_eq!(
            report_llm(Some(ReportLlm::Cancelled), ReportLlm::Running),
            None
        );
        // Quarantine: only approved items are deleted.
        assert_eq!(
            quarantine(Some(Quarantine::Retained), Quarantine::Deleted),
            None
        );
        assert_eq!(
            quarantine(Some(Quarantine::Deleted), Quarantine::Retained),
            None
        );
        // Frame export: completion requires a running claim.
        assert_eq!(
            frame_export(Some(FrameExport::Queued), FrameExport::Completed),
            None
        );
        // Inbound transfer: only applied transfers become lost; inconsistent is terminal.
        assert_eq!(
            inbound_transfer(Some(InboundTransfer::Running), InboundTransfer::Lost),
            None
        );
        assert_eq!(
            inbound_transfer(
                Some(InboundTransfer::Inconsistent),
                InboundTransfer::Running
            ),
            None
        );
        // Source cleanup: deletion needs eligibility or a pending source, never a skip.
        assert_eq!(
            source_cleanup(Some(SourceCleanup::Skipped), SourceCleanup::Deleting),
            None
        );
        assert_eq!(
            source_cleanup(Some(SourceCleanup::Deleting), SourceCleanup::Skipped),
            None
        );
        // Outbound cleanup: cleaning starts only from eligible.
        assert_eq!(
            outbound_local_cleanup(
                Some(OutboundLocalCleanup::Retained),
                OutboundLocalCleanup::Cleaning
            ),
            None
        );
        // Case resolution never returns to pending.
        assert_eq!(
            case_resolution(Some(CaseResolution::Linked), CaseResolution::Pending),
            None
        );
    }

    #[test]
    fn entry_point_fails_closed() {
        assert!(decide_status_transition("dicom_export_job", "", "received").unwrap());
        assert!(!decide_status_transition("dicom_export_job", "imported", "imported").unwrap());
        assert!(decide_status_transition("dicom_export_job", "imported", "received").is_err());
        assert!(decide_status_transition("dicom_export_job", "unknown", "imported").is_err());
        assert!(decide_status_transition("unknown_machine", "", "received").is_err());
        for &machine in Machine::ALL {
            assert!(decide_status_transition(machine.as_str(), "", "").is_err());
        }
    }
}

/// Bind the authenticated artifact before accepting approval for this generation.
#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn preanonymized_report_events(approved: bool) -> Vec<&'static str> {
    let mut events = vec!["reset", "start", "anonymize", "metadata", "bind"];
    if approved {
        events.push("approve");
    }
    events
}
