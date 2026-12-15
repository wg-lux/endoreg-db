use std::collections::{HashMap, HashSet};

use pyo3::exceptions::{PyIndexError, PyKeyError};
use pyo3::prelude::*;
use pyo3_stub_gen::derive::{gen_stub_pyclass, gen_stub_pyfunction, gen_stub_pymethods};

/// Request-local ordered candidate pools. The caller owns random index draws.
#[gen_stub_pyclass]
#[pyclass]
pub(crate) struct FrameQueueCandidatePools {
    eligible_ids: Vec<i128>,
    pools: HashMap<usize, Vec<i128>>,
}

#[gen_stub_pymethods]
#[pymethods]
impl FrameQueueCandidatePools {
    #[new]
    fn new(py: Python<'_>, mut eligible_ids: Vec<i128>) -> Self {
        py.allow_threads(move || {
            eligible_ids.sort_unstable();
            eligible_ids.dedup();
            Self {
                eligible_ids,
                pools: HashMap::new(),
            }
        })
    }

    fn pool_size(&self, key: usize) -> Option<usize> {
        self.pools.get(&key).map(Vec::len)
    }

    fn prepare_pool(&mut self, py: Python<'_>, request: (Option<HashSet<i128>>, usize)) -> usize {
        let (candidate_ids, key) = request;
        py.allow_threads(move || {
            self.pools
                .entry(key)
                .or_insert_with(|| match candidate_ids {
                    Some(ids) if ids.len() < self.eligible_ids.len() => {
                        let mut matching: Vec<i128> = ids
                            .into_iter()
                            .filter(|frame_id| self.eligible_ids.binary_search(frame_id).is_ok())
                            .collect();
                        matching.sort_unstable();
                        matching
                    }
                    Some(ids) => self
                        .eligible_ids
                        .iter()
                        .copied()
                        .filter(|frame_id| ids.contains(frame_id))
                        .collect(),
                    None => self.eligible_ids.clone(),
                })
                .len()
        })
    }

    fn draw(&mut self, key: usize, index: isize) -> PyResult<(i128, usize)> {
        let pool = self
            .pools
            .get_mut(&key)
            .ok_or_else(|| PyKeyError::new_err(key))?;
        let position = if index < 0 {
            pool.len().checked_sub(index.unsigned_abs())
        } else {
            Some(index as usize)
        }
        .filter(|&position| position < pool.len())
        .ok_or_else(|| PyIndexError::new_err("list index out of range"))?;
        let frame_id = pool.swap_remove(position);
        Ok((frame_id, pool.len()))
    }
}

/// Return label IDs ranked by previously selected count, available count and ID.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn rank_annotation_queue_labels(
    py: Python<'_>,
    mut rows: Vec<(i128, i128, i128)>,
) -> Vec<i128> {
    py.allow_threads(move || {
        rows.sort_unstable_by_key(|&(label_id, selected, total)| (selected, total, label_id));
        rows.into_iter().map(|(label_id, _, _)| label_id).collect()
    })
}
