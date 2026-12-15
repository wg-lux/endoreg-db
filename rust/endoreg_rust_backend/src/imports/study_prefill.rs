use std::collections::{HashMap, HashSet};

use pyo3::prelude::*;
use pyo3::pybacked::PyBackedBytes;
use pyo3_stub_gen::derive::gen_stub_pyfunction;

/// Select one header position per field in field, synonym and header order.
/// Each header supplies its exact name, normalized name and normalized suffix.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn rank_study_prefill_headers(
    py: Python<'_>,
    headers: Vec<(PyBackedBytes, PyBackedBytes, PyBackedBytes)>,
    field_synonyms: Vec<Vec<PyBackedBytes>>,
) -> Vec<Option<usize>> {
    py.allow_threads(move || {
        let mut by_synonym = HashMap::<&[u8], Vec<usize>>::new();
        for (position, (_, whole, suffix)) in headers.iter().enumerate() {
            by_synonym.entry(whole.as_ref()).or_default().push(position);
            if whole != suffix {
                by_synonym
                    .entry(suffix.as_ref())
                    .or_default()
                    .push(position);
            }
        }

        let mut used_names = HashSet::<&[u8]>::new();
        field_synonyms
            .iter()
            .map(|synonyms| {
                let position = synonyms.iter().find_map(|synonym| {
                    by_synonym
                        .get(synonym.as_ref())?
                        .iter()
                        .copied()
                        .find(|&position| !used_names.contains(headers[position].0.as_ref()))
                });
                if let Some(position) = position {
                    used_names.insert(headers[position].0.as_ref());
                }
                position
            })
            .collect()
    })
}
