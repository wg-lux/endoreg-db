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
