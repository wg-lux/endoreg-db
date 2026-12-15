use std::collections::{HashMap, HashSet};
use std::hash::Hash;

use pyo3::prelude::*;
use pyo3::pybacked::PyBackedBytes;
use pyo3_stub_gen::derive::gen_stub_pyfunction;

/// Return term positions in identifier order, with display-label and alias positions.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn study_vocabulary_term_order(
    py: Python<'_>,
    terms: Vec<(PyBackedBytes, (PyBackedBytes, PyBackedBytes))>,
    alias_names: Vec<PyBackedBytes>,
) -> Vec<(usize, Option<usize>, Option<usize>)> {
    py.allow_threads(move || {
        let alias_positions: HashMap<_, _> = alias_names
            .iter()
            .enumerate()
            .map(|(position, name)| (name.as_ref(), position))
            .collect();
        let mut ordered: Vec<_> = terms.iter().enumerate().collect();
        ordered.sort_by(|(_, (left, _)), (_, (right, _))| left.as_ref().cmp(right.as_ref()));
        ordered
            .into_iter()
            .map(|(position, (name, (german, english)))| {
                let label_position = [german, english]
                    .iter()
                    .position(|label| !matches!(label.as_ref(), b"" | b"unknown"));
                (
                    position,
                    label_position,
                    alias_positions.get(name.as_ref()).copied(),
                )
            })
            .collect()
    })
}

fn has_duplicates<T: Eq + Hash>(items: &[T]) -> bool {
    let mut seen = HashSet::with_capacity(items.len());
    items.iter().any(|item| !seen.insert(item))
}

/// Find the first preset identity collision class in preflight order.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn study_preset_identity_collision(
    py: Python<'_>,
    natural_names: Vec<Vec<PyBackedBytes>>,
    label_set_keys: Vec<(PyBackedBytes, PyBackedBytes)>,
) -> Option<&'static str> {
    py.allow_threads(move || {
        if natural_names.iter().any(|items| has_duplicates(items)) {
            Some("natural")
        } else if has_duplicates(&label_set_keys) {
            Some("label set")
        } else {
            None
        }
    })
}
