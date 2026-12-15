//! Admission for the persisted single-use matching session.
use crate::errors::{state_transition_error, validation_error};
use crate::state_token::{state_tokens, Vocabulary};
use pyo3::prelude::*;

state_tokens! {
    enum Event {
        Claim => "claim",
        SourceSuccess => "source_success",
        Countersign => "countersign",
        ReceiverComplete => "receiver_complete",
        Complete => "complete",
        Consume => "consume",
    }
}

pub(crate) fn vocabularies() -> Vec<Vocabulary> {
    vec![("matching_session_event", Event::tokens())]
}

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn validate_matching_session(
    event: &str,
    started: bool,
    succeeded: bool,
    completed: bool,
    consumed: bool,
) -> PyResult<()> {
    use Event::*;
    let event = Event::parse(event).ok_or_else(|| validation_error("Unknown matching event"))?;
    let error = match event {
        _ if consumed => "Matching session already consumed",
        Claim if started || succeeded || completed => {
            "Matching execution already claimed or consumed"
        }
        SourceSuccess if !started || succeeded || completed => {
            "Matching source claim no longer current"
        }
        Countersign if !started || !succeeded => "No successful local source worker completion",
        ReceiverComplete if !started || succeeded => "Matching receiver claim no longer current",
        Countersign | ReceiverComplete | Complete if completed => {
            "Matching completion already recorded"
        }
        Consume if !completed => "Result does not match the local worker completion",
        _ if succeeded && !started => "Invalid matching worker state",
        // Trusted completion may also be recorded by an external worker.
        _ => return Ok(()),
    };
    Err(state_transition_error(error))
}
