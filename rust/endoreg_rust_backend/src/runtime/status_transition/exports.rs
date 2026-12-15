use super::{state_tokens, Apply, Ignore, Verdict, Vocabulary};

state_tokens! {
    pub(super) enum FrameExport {
        Queued => "queued",
        Running => "running",
        Completed => "completed",
        Failed => "failed",
        Lost => "lost",
    }
}

pub(super) fn frame_export(current: Option<FrameExport>, target: FrameExport) -> Verdict {
    use FrameExport::*;
    match (current, target) {
        (None, Queued) => Some(Apply),
        (Some(Queued), Running | Failed | Lost) => Some(Apply),
        (Some(Queued), Queued) | (Some(Running), Running) => Some(Ignore),
        (Some(Running), Completed | Failed | Lost) => Some(Apply),
        (Some(Completed | Failed | Lost), Completed | Failed | Lost) => Some(Ignore),
        _ => None,
    }
}

state_tokens! {
    pub(super) enum DatasetExport {
        Running => "running",
        Completed => "completed",
        Failed => "failed",
    }
}

pub(super) fn dataset_export(current: Option<DatasetExport>, target: DatasetExport) -> Verdict {
    use DatasetExport::*;
    match (current, target) {
        (None, Running) => Some(Apply),
        (Some(Running), Completed | Failed) => Some(Apply),
        (Some(Running), Running) => Some(Ignore),
        // A completed artifact whose file vanished or left the export root fails.
        (Some(Completed), Failed) => Some(Apply),
        (Some(Completed), Completed) | (Some(Failed), Failed) => Some(Ignore),
        _ => None,
    }
}

state_tokens! {
    pub(super) enum DicomExport {
        Received => "received",
        Imported => "imported",
        Failed => "failed",
    }
}

pub(super) fn dicom_export(current: Option<DicomExport>, target: DicomExport) -> Verdict {
    use DicomExport::*;
    match (current, target) {
        (None, Received) => Some(Apply),
        (Some(Received), Imported | Failed) => Some(Apply),
        (Some(Received), Received) => Some(Ignore),
        (Some(Imported | Failed), Imported | Failed) => Some(Ignore),
        _ => None,
    }
}

pub(super) fn vocabularies() -> Vec<Vocabulary> {
    vec![
        ("frame_annotation_export_job_status", FrameExport::tokens()),
        ("ai_dataset_export_artifact_status", DatasetExport::tokens()),
        ("dicom_export_job_status", DicomExport::tokens()),
    ]
}
