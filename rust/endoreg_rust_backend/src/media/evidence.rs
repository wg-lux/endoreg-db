//! Validate media evidence from the locked row before it can advance.
use crate::errors::state_transition_error;
use pyo3::prelude::*;

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn validate_media_advance(processing_error: bool) -> PyResult<()> {
    if processing_error {
        return Err(state_transition_error(
            "Media state is marked failed/lost; cannot advance processing.",
        ));
    }
    Ok(())
}

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn validate_frame_batch(
    processing_error: bool,
    extracted: bool,
    requested: usize,
    matched: usize,
) -> PyResult<()> {
    if extracted {
        validate_media_advance(processing_error)?;
    }
    if requested != matched {
        return Err(state_transition_error("Incomplete frame extraction batch"));
    }
    Ok(())
}

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn validate_video_export_evidence(
    failed: bool,
    validated: bool,
    cleaned: bool,
    segments_validated: bool,
    digest: &str,
    actor: &str,
) -> PyResult<()> {
    let mut errors = Vec::new();
    if failed {
        errors.push("video is marked failed/lost");
    }
    if !validated {
        errors.push("anonymization has not been validated");
    }
    if !cleaned {
        errors.push("outside segments have not been removed");
    }
    if !segments_validated {
        errors.push("segment annotations have not been validated");
    }
    if digest.len() != 64 || !digest.bytes().all(|b| b.is_ascii_hexdigit()) {
        errors.push("processed_file_sha256 must be a SHA-256 hex digest");
    }
    if actor.trim().is_empty() {
        errors.push("ready_for_export_by is required");
    }
    if !errors.is_empty() {
        return Err(state_transition_error(format!(
            "Cannot mark ready for export: {}.",
            errors.join("; ")
        )));
    }
    Ok(())
}

use crate::errors::validation_error;
use crate::state_token::{state_tokens, Vocabulary};

state_tokens! {
    enum Operation {
        Stream => "stream", SegmentUpdate => "segment_update",
        Transcode => "transcode", ArtifactWrite => "artifact_write",
    }
}

impl Operation {
    fn exclusive(self) -> bool {
        matches!(self, Self::Transcode | Self::ArtifactWrite)
    }
}

/// Return conflicting kinds, persistent barriers and matching-renewal permission.
#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn media_lease_policy(
    kind: &str,
) -> PyResult<(Vec<&'static str>, Vec<&'static str>, bool)> {
    let request =
        Operation::parse(kind).ok_or_else(|| validation_error("Unknown media operation"))?;
    let conflicts = Operation::ALL
        .iter()
        .filter(|active| request.exclusive() || active.exclusive())
        .map(|active| active.as_str())
        .collect();
    Ok((
        conflicts,
        vec![Operation::ArtifactWrite.as_str()],
        !request.exclusive(),
    ))
}

state_tokens! {
    enum Flag {
        TextMeta => "text_meta_extracted", Prediction => "initial_prediction_completed",
        SensitiveMeta => "sensitive_meta_processed", Anonymized => "anonymized",
        Validated => "anonymization_validated", Started => "processing_started",
        Failed => "processing_error", Created => "was_created",
        PdfMeta => "pdf_meta_extracted", VideoMeta => "video_meta_extracted",
        Extracted => "frames_extracted", Initialized => "frames_initialized",
        Segments => "lvs_created", FrameAnnotations => "frame_annotations_generated",
        Cleaned => "outside_segments_removed", Export => "ready_for_export",
        SegmentAnnotations => "segment_annotations_created",
        SegmentValidation => "segment_annotations_validated",
    }
}

impl Flag {
    fn supports(self, video: bool) -> bool {
        use Flag::*;
        match self {
            TextMeta | Prediction | SensitiveMeta | Anonymized | Validated | Started | Failed
            | Created => true,
            PdfMeta => !video,
            VideoMeta | Extracted | Initialized | Segments | FrameAnnotations | Cleaned
            | Export | SegmentAnnotations | SegmentValidation => video,
        }
    }

    fn fields(video: bool) -> Vec<&'static str> {
        Self::tokens()
            .into_iter()
            .filter(|name| Self::parse(name).is_some_and(|flag| flag.supports(video)))
            .collect()
    }
}

pub(crate) fn vocabularies() -> Vec<Vocabulary> {
    vec![
        ("media_operation_kind", Operation::tokens()),
        ("video_progress_flag", Flag::fields(true)),
        ("report_progress_flag", Flag::fields(false)),
    ]
}

/// A reset may clear evidence on a failed generation. A fresh import may clear
/// failure explicitly before starting. Never use that reset to approve evidence.
#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn validate_media_flags(
    video: bool,
    failed: bool,
    changes: Vec<(String, bool)>,
) -> PyResult<()> {
    let reset = changes
        .iter()
        .any(|(name, value)| name == Flag::Failed.as_str() && !*value);
    for (name, value) in changes {
        let flag = Flag::parse(&name)
            .filter(|flag| flag.supports(video))
            .ok_or_else(|| validation_error(format!("Unknown media progress flag: {name}")))?;
        if failed
            && value
            && !matches!(flag, Flag::Failed)
            && !(reset && matches!(flag, Flag::Started | Flag::Created | Flag::Anonymized))
        {
            return Err(state_transition_error(
                "Media state is marked failed/lost; cannot advance processing.",
            ));
        }
    }
    Ok(())
}
