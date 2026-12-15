//! Python binding over the authoritative outbound transfer reducer.
use crate::errors::validation_error;
use endoreg_state::transfer::{self, TransferError};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3_stub_gen::derive::gen_stub_pyfunction;

pub(crate) use transfer::vocabularies;

fn python_error(error: TransferError) -> PyErr {
    match error {
        TransferError::Validation(message) => validation_error(message),
        TransferError::Transition(message) => PyValueError::new_err(message),
    }
}

/// Returns `(status, failure_class, apply)`; on `apply == False` callers must not write.
#[pyfunction]
#[pyo3(signature = (current_state, current_failure_class, event, remote_status=None, failure_class=None))]
pub(crate) fn reduce_hub_transfer_event(
    current_state: &str,
    current_failure_class: Option<&str>,
    event: &str,
    remote_status: Option<&str>,
    failure_class: Option<&str>,
) -> PyResult<(String, Option<String>, bool)> {
    transfer::reduce_hub_transfer_event(
        current_state,
        current_failure_class,
        event,
        remote_status,
        failure_class,
    )
    .map_err(python_error)
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn hub_failure_is_retryable(failure_class: &str) -> PyResult<bool> {
    transfer::hub_failure_is_retryable(failure_class).map_err(python_error)
}

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn outbound_resource_error(
    kind: &str,
    video: bool,
    report: bool,
) -> Option<(&'static str, &'static str)> {
    transfer::outbound_resource_error(kind, video, report)
}

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn outbound_destination_error(
    kind: &str,
    role: &str,
    mode: &str,
) -> Option<(&'static str, &'static str)> {
    if role != "central_hub" {
        return Some(("target_node", "target_node must have role='central_hub'."));
    }
    transfer::processed_resource(kind, mode).err().map(|field| {
        (
            field,
            "Only metadata_and_processed_media is permitted for outbound hub transfer.",
        )
    })
}

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn inbound_processed_video(
    kind: &str,
    mode: &str,
    role: &str,
    inconsistent: bool,
    rejected: bool,
) -> PyResult<bool> {
    if inconsistent || rejected {
        return Err(validation_error(
            "Media cannot be attached to an inconsistent or rejected transfer.",
        ));
    }
    if role != "processed" {
        return Err(validation_error(
            "Only anonymized processed media may be attached to a transfer.",
        ));
    }
    transfer::processed_resource(kind, mode)
        .map(|resource| resource == transfer::ProcessedResource::Video)
        .map_err(|field| match field {
            "transfer_mode" => validation_error(
                "Processed media upload requires metadata_and_processed_media transfer mode.",
            ),
            _ => validation_error(format!("Unsupported resource_kind: {kind}")),
        })
}

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn envelope_mismatches(fields: Vec<(String, String, String)>) -> Vec<String> {
    let mut mismatches: Vec<_> = fields
        .into_iter()
        .filter_map(|(name, expected, actual)| {
            (expected.is_empty() || expected != actual).then_some(name)
        })
        .collect();
    mismatches.sort_unstable();
    mismatches.dedup();
    mismatches
}

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn exact_envelope_replay(
    metadata_matches: bool,
    receipt: (String, u64),
    received: (String, u64),
) -> bool {
    metadata_matches && receipt == received
}
