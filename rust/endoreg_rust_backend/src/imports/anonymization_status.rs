use crate::errors::validation_error;
use crate::state_token::{state_tokens, Vocabulary};
use pyo3::prelude::*;
use pyo3_stub_gen::derive::gen_stub_pyfunction;

state_tokens! {
    enum AnonymizationStatus {
        NotStarted => "not_started",
        ExtractingFrames => "extracting_frames",
        ProcessingAnonymization => "processing_anonymization",
        DoneProcessingAnonymization => "done_processing_anonymization",
        Validated => "validated",
        Failed => "failed",
        Started => "started",
        Anonymized => "anonymized",
    }
}

state_tokens! {
    enum AnonymizationPhase {
        NotStarted => "not_started",
        InProgress => "in_progress",
        AwaitingValidation => "awaiting_validation",
        Validated => "validated",
        Failed => "failed",
    }
}

pub(crate) fn vocabularies() -> Vec<Vocabulary> {
    vec![
        ("anonymization_status", AnonymizationStatus::tokens()),
        ("anonymization_phase", AnonymizationPhase::tokens()),
    ]
}

impl AnonymizationStatus {
    /// Exhaustive lifecycle phase; consumers must not keep their own status lists.
    const fn phase(self) -> AnonymizationPhase {
        match self {
            Self::NotStarted => AnonymizationPhase::NotStarted,
            Self::ExtractingFrames
            | Self::ProcessingAnonymization
            | Self::Started
            | Self::Anonymized => AnonymizationPhase::InProgress,
            Self::DoneProcessingAnonymization => AnonymizationPhase::AwaitingValidation,
            Self::Validated => AnonymizationPhase::Validated,
            Self::Failed => AnonymizationPhase::Failed,
        }
    }
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn import_checkpoint_pending(status: &str) -> PyResult<bool> {
    Ok(match parse_status_phase(status)? {
        AnonymizationPhase::NotStarted
        | AnonymizationPhase::InProgress
        | AnonymizationPhase::Failed => true,
        AnonymizationPhase::AwaitingValidation | AnonymizationPhase::Validated => false,
    })
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
struct AnonymizationStateFlags {
    processing_error: bool,
    anonymization_validated: bool,
    sensitive_meta_processed: bool,
    frames_extracted: bool,
    anonymized: bool,
    was_created: bool,
    processing_started: bool,
}

#[derive(Clone, Copy)]
enum Flag {
    ProcessingError,
    AnonymizationValidated,
    SensitiveMetaProcessed,
    FramesExtracted,
    Anonymized,
    WasCreated,
    ProcessingStarted,
}

use Flag::*;
type StatusRule = (AnonymizationStatus, &'static [(Flag, bool)]);
const FLAG_NAMES: [&str; 7] = [
    "processing_error",
    "anonymization_validated",
    "sensitive_meta_processed",
    "frames_extracted",
    "anonymized",
    "was_created",
    "processing_started",
];
const COMMON_RULES: &[StatusRule] = &[
    (AnonymizationStatus::Failed, &[(ProcessingError, true)]),
    (
        AnonymizationStatus::Validated,
        &[(AnonymizationValidated, true)],
    ),
    (
        AnonymizationStatus::DoneProcessingAnonymization,
        &[(SensitiveMetaProcessed, true)],
    ),
];
const VIDEO_RULES: &[StatusRule] = &[
    (
        AnonymizationStatus::ProcessingAnonymization,
        &[(FramesExtracted, true), (Anonymized, false)],
    ),
    (
        AnonymizationStatus::ExtractingFrames,
        &[(WasCreated, true), (FramesExtracted, false)],
    ),
];
const REPORT_RULES: &[StatusRule] = &[(
    AnonymizationStatus::ProcessingAnonymization,
    &[(ProcessingStarted, true), (Anonymized, false)],
)];
const FINAL_RULES: &[StatusRule] = &[
    (AnonymizationStatus::Started, &[(ProcessingStarted, true)]),
    (AnonymizationStatus::Anonymized, &[(Anonymized, true)]),
];

fn rules(report: bool) -> impl Iterator<Item = &'static StatusRule> {
    COMMON_RULES
        .iter()
        .chain(if report { REPORT_RULES } else { VIDEO_RULES })
        .chain(FINAL_RULES)
}

fn resolve_status(state: AnonymizationStateFlags, report: bool) -> AnonymizationStatus {
    rules(report)
        .find(|(_, conditions)| {
            conditions.iter().all(|&(flag, value)| {
                let actual = match flag {
                    ProcessingError => state.processing_error,
                    AnonymizationValidated => state.anonymization_validated,
                    SensitiveMetaProcessed => state.sensitive_meta_processed,
                    FramesExtracted => state.frames_extracted,
                    Anonymized => state.anonymized,
                    WasCreated => state.was_created,
                    ProcessingStarted => state.processing_started,
                };
                actual == value
            })
        })
        .map_or(AnonymizationStatus::NotStarted, |&(status, _)| status)
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn anonymization_status_rules(
    report: bool,
) -> Vec<(&'static str, Vec<(&'static str, bool)>)> {
    rules(report)
        .map(|(status, conditions)| {
            (
                status.as_str(),
                conditions
                    .iter()
                    .map(|&(flag, value)| (FLAG_NAMES[flag as usize], value))
                    .collect(),
            )
        })
        .collect()
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn derive_anonymization_status(
    processing_error: bool,
    anonymization_validated: bool,
    sensitive_meta_processed: bool,
    frames_extracted: bool,
    anonymized: bool,
    was_created: bool,
    processing_started: bool,
) -> &'static str {
    let state = AnonymizationStateFlags {
        processing_error,
        anonymization_validated,
        sensitive_meta_processed,
        frames_extracted,
        anonymized,
        was_created,
        processing_started,
    };
    resolve_status(state, false).as_str()
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn derive_report_anonymization_status(
    processing_error: bool,
    anonymization_validated: bool,
    sensitive_meta_processed: bool,
    anonymized: bool,
    processing_started: bool,
) -> &'static str {
    let state = AnonymizationStateFlags {
        frames_extracted: false,
        was_created: false,
        processing_error,
        anonymization_validated,
        sensitive_meta_processed,
        anonymized,
        processing_started,
    };
    resolve_status(state, true).as_str()
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn anonymization_status_phase(status: &str) -> PyResult<&'static str> {
    Ok(parse_status_phase(status)?.as_str())
}

fn parse_status_phase(status: &str) -> PyResult<AnonymizationPhase> {
    AnonymizationStatus::parse(status)
        .map(AnonymizationStatus::phase)
        .ok_or_else(|| validation_error(format!("unsupported anonymization status: {status}")))
}

#[cfg(test)]
mod tests {
    use super::{resolve_status, AnonymizationPhase, AnonymizationStateFlags, AnonymizationStatus};

    #[test]
    fn every_status_round_trips_and_has_one_phase() {
        for status in AnonymizationStatus::ALL {
            assert_eq!(AnonymizationStatus::parse(status.as_str()), Some(*status));
        }
        let in_progress = [
            AnonymizationStatus::ExtractingFrames,
            AnonymizationStatus::ProcessingAnonymization,
            AnonymizationStatus::Started,
            AnonymizationStatus::Anonymized,
        ];
        for status in in_progress {
            assert_eq!(status.phase(), AnonymizationPhase::InProgress);
        }
        assert_eq!(
            AnonymizationStatus::DoneProcessingAnonymization.phase(),
            AnonymizationPhase::AwaitingValidation
        );
    }

    #[test]
    fn rejects_unknown_status_tokens() {
        for token in ["", "predicting_segments", "Validated", "done"] {
            assert_eq!(AnonymizationStatus::parse(token), None);
        }
    }

    const EMPTY_STATE: AnonymizationStateFlags = AnonymizationStateFlags {
        processing_error: false,
        anonymization_validated: false,
        sensitive_meta_processed: false,
        frames_extracted: false,
        anonymized: false,
        was_created: false,
        processing_started: false,
    };

    #[test]
    fn resolves_anonymization_status_from_immutable_state_flags() {
        let cases = [
            (
                AnonymizationStateFlags {
                    processing_error: true,
                    anonymization_validated: true,
                    ..EMPTY_STATE
                },
                AnonymizationStatus::Failed,
            ),
            (
                AnonymizationStateFlags {
                    anonymization_validated: true,
                    sensitive_meta_processed: true,
                    ..EMPTY_STATE
                },
                AnonymizationStatus::Validated,
            ),
            (
                AnonymizationStateFlags {
                    sensitive_meta_processed: true,
                    frames_extracted: true,
                    ..EMPTY_STATE
                },
                AnonymizationStatus::DoneProcessingAnonymization,
            ),
            (
                AnonymizationStateFlags {
                    frames_extracted: true,
                    anonymized: false,
                    ..EMPTY_STATE
                },
                AnonymizationStatus::ProcessingAnonymization,
            ),
            (
                AnonymizationStateFlags {
                    was_created: true,
                    frames_extracted: false,
                    ..EMPTY_STATE
                },
                AnonymizationStatus::ExtractingFrames,
            ),
            (
                AnonymizationStateFlags {
                    processing_started: true,
                    ..EMPTY_STATE
                },
                AnonymizationStatus::Started,
            ),
            (
                AnonymizationStateFlags {
                    anonymized: true,
                    ..EMPTY_STATE
                },
                AnonymizationStatus::Anonymized,
            ),
            (EMPTY_STATE, AnonymizationStatus::NotStarted),
        ];

        for (state, expected_status) in cases {
            assert_eq!(resolve_status(state, false), expected_status);
        }
    }

    #[test]
    fn resolves_report_anonymization_status_from_immutable_state_flags() {
        let cases = [
            (
                AnonymizationStateFlags {
                    anonymization_validated: true,
                    processing_error: true,
                    ..EMPTY_STATE
                },
                AnonymizationStatus::Failed,
            ),
            (
                AnonymizationStateFlags {
                    sensitive_meta_processed: true,
                    processing_error: true,
                    ..EMPTY_STATE
                },
                AnonymizationStatus::Failed,
            ),
            (
                AnonymizationStateFlags {
                    processing_started: true,
                    anonymized: false,
                    ..EMPTY_STATE
                },
                AnonymizationStatus::ProcessingAnonymization,
            ),
            (
                AnonymizationStateFlags {
                    processing_started: true,
                    processing_error: true,
                    anonymized: false,
                    ..EMPTY_STATE
                },
                AnonymizationStatus::Failed,
            ),
            (
                AnonymizationStateFlags {
                    processing_started: true,
                    anonymized: true,
                    ..EMPTY_STATE
                },
                AnonymizationStatus::Started,
            ),
            (
                AnonymizationStateFlags {
                    anonymized: true,
                    ..EMPTY_STATE
                },
                AnonymizationStatus::Anonymized,
            ),
            (EMPTY_STATE, AnonymizationStatus::NotStarted),
        ];

        for (state, expected_status) in cases {
            assert_eq!(resolve_status(state, true), expected_status);
        }
    }
}

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn admit_video_anonymization(identity: &str, raw: bool, verified: bool) -> PyResult<()> {
    if !raw {
        return Err(pyo3::exceptions::PyFileNotFoundError::new_err(format!(
            "Raw file is missing for video {identity}, cannot anonymize."
        )));
    }
    if !verified {
        return Err(crate::errors::validation_error(format!(
            "Sensitive metadata for video {identity} is not validated. Cannot anonymize."
        )));
    }
    Ok(())
}
