//! Exports every native state vocabulary so Python mirrors are verified, never trusted.
use super::{lifecycle_state, status_transition};
use crate::annotations::annotation_status;
use crate::clinical_lifecycle::workflow;
use crate::hub::{storage_rotation, transfer_state};
use crate::imports::{anonymization_status, processing_stack};
use crate::media::decisions;
use crate::recovery::{inventory, run_state};
use crate::state_token::Vocabulary;
use crate::streaming::hls_state;
use pyo3::prelude::*;
use pyo3_stub_gen::derive::gen_stub_pyfunction;

fn all_vocabularies() -> Vec<Vocabulary> {
    [
        workflow::vocabularies(),
        decisions::vocabularies(),
        crate::patient_identity::session::vocabularies(),
        inventory::vocabularies(),
        run_state::vocabularies(),
        processing_stack::vocabularies(),
        anonymization_status::vocabularies(),
        super::leases::vocabularies(),
        crate::media::evidence::vocabularies(),
        lifecycle_state::vocabularies(),
        hls_state::vocabularies(),
        annotation_status::vocabularies(),
        transfer_state::vocabularies(),
        storage_rotation::vocabularies(),
        status_transition::vocabularies(),
    ]
    .into_iter()
    .flatten()
    .collect()
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn native_state_vocabularies() -> Vec<Vocabulary> {
    all_vocabularies()
}

#[cfg(test)]
mod tests {
    use super::all_vocabularies;
    use std::collections::HashSet;

    #[test]
    fn vocabulary_names_and_tokens_are_unique_and_non_empty() {
        let vocabularies = all_vocabularies();
        let mut names = HashSet::new();
        for (name, tokens) in &vocabularies {
            assert!(names.insert(*name), "duplicate vocabulary name: {name}");
            assert!(!tokens.is_empty(), "empty vocabulary: {name}");
            let unique: HashSet<_> = tokens.iter().collect();
            assert_eq!(unique.len(), tokens.len(), "duplicate token in {name}");
            for token in tokens {
                assert!(
                    !token.is_empty()
                        && token
                            .bytes()
                            .all(|byte| byte.is_ascii_lowercase() || byte == b'_'),
                    "token {token:?} in {name} is not a snake_case wire token"
                );
            }
        }
    }
}
