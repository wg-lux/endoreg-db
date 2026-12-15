use crate::errors::NativeError;
use num_bigint::{BigInt, BigUint};
use pyo3::prelude::*;
use pyo3::types::PyInt;
use pyo3_stub_gen::derive::gen_stub_pyfunction;
use std::cmp::Ordering;

pub(super) fn byte_accounting(reserved: u64, in_flight: u64, committed: u64) -> (u128, u128) {
    let pending = u128::from(reserved) + u128::from(in_flight);
    (pending, pending + u128::from(committed))
}

/// Compare nonnegative ratios without an overflowing cross product.
fn compare_ratios(mut left: (u128, u128), mut right: (u128, u128)) -> Ordering {
    let mut reversed = false;
    loop {
        let whole = (left.0 / left.1).cmp(&(right.0 / right.1));
        let left_remainder = left.0 % left.1;
        let right_remainder = right.0 % right.1;
        let order = if whole != Ordering::Equal {
            whole
        } else if left_remainder == 0 || right_remainder == 0 {
            left_remainder.cmp(&right_remainder)
        } else {
            // Equal integer parts reduce to comparing the reciprocals.
            left = (left.1, left_remainder);
            right = (right.1, right_remainder);
            reversed = !reversed;
            continue;
        };
        return if reversed { order.reverse() } else { order };
    }
}

/// Rank authorized, fresh nodes by exact weighted utilization and then node key.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn select_storage_placement_index(
    py: Python<'_>,
    candidates: Vec<(String, u64, u64, u64, u64, u64, u64)>,
    expected_bytes: u64,
    required_bytes: u64,
) -> PyResult<Option<usize>> {
    py.allow_threads(move || {
        if expected_bytes == 0 || required_bytes < expected_bytes {
            return Err(NativeError::validation(
                "Invalid storage placement byte requirement.".into(),
            ));
        }
        let mut best: Option<((u128, u128), String, usize)> = None;
        for (index, (key, usable, free, reserved, in_flight, committed, weight)) in
            candidates.into_iter().enumerate()
        {
            let (pending, accounted) = byte_accounting(reserved, in_flight, committed);
            let required = u128::from(required_bytes);
            if accounted + required > u128::from(usable) || pending + required > u128::from(free) {
                continue;
            }
            if weight == 0 {
                return Err(NativeError::validation(
                    "Storage placement weight must be positive.".into(),
                ));
            }
            let score = (
                accounted + u128::from(expected_bytes),
                u128::from(usable) * u128::from(weight),
            );
            if best.as_ref().is_none_or(|(best_score, best_key, _)| {
                compare_ratios(score, *best_score).then_with(|| key.cmp(best_key)) == Ordering::Less
            }) {
                best = Some((score, key, index));
            }
        }
        Ok(best.map(|(_, _, index)| index))
    })
    .map_err(Into::into)
}

/// Compute the inclusive utilization gate and exact signed filesystem relief.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn storage_balance_capacity<'py>(
    py: Python<'py>,
    capacity: (u64, u64, u64, u64, u64),
    policy: (u64, u64, Bound<'py, PyInt>),
) -> PyResult<(bool, Bound<'py, PyInt>)> {
    let (usable, free, reserved, in_flight, committed) = capacity;
    let (pressure_basis_points, target_basis_points, minimum_headroom) = policy;
    let minimum_headroom = minimum_headroom.extract::<BigInt>()?;
    let (pending, accounted) = byte_accounting(reserved, in_flight, committed);
    let usable = u128::from(usable);
    let available = BigInt::from(free) - BigInt::from(pending);
    let pressure = accounted * 10_000 >= usable * u128::from(pressure_basis_points)
        || available < minimum_headroom;
    let target = usable * u128::from(target_basis_points) / 10_000;
    let relief = BigInt::from(accounted.saturating_sub(target)).max(minimum_headroom - available);
    Ok((pressure, python_integer(py, relief)?))
}

/// Select the shortest nonempty sorted prefix reaching the required relief.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn storage_balance_prefix_count(
    py: Python<'_>,
    sorted_sizes: Vec<u64>,
    required_relief: &Bound<'_, PyInt>,
) -> PyResult<usize> {
    let required_relief = required_relief.extract::<BigUint>()?;
    Ok(py.allow_threads(move || {
        let mut planned = BigUint::default();
        for (index, size) in sorted_sizes.iter().enumerate() {
            planned += *size;
            if planned >= required_relief {
                return index + 1;
            }
        }
        sorted_sizes.len()
    }))
}

/// Cap reported policy space by total capacity and preserve persisted accounting.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn storage_telemetry_policy_usable<'py>(
    py: Python<'py>,
    total: &Bound<'py, PyInt>,
    policy_available: &Bound<'py, PyInt>,
    counters: (u64, u64, u64),
) -> PyResult<Option<Bound<'py, PyInt>>> {
    let total = total.extract::<BigInt>()?;
    let policy_available = policy_available.extract::<BigInt>()?;
    let (reserved, in_flight, committed) = counters;
    let (_, accounted) = byte_accounting(reserved, in_flight, committed);
    let accounted = BigInt::from(accounted);
    let usable = total.min(&accounted + policy_available);
    if usable < accounted {
        return Ok(None);
    }
    Ok(Some(python_integer(py, usable)?))
}

fn python_integer(py: Python<'_>, value: BigInt) -> PyResult<Bound<'_, PyInt>> {
    Ok(value.into_py(py).into_bound(py).downcast_into()?)
}

/// Order only row indices. The loaded placement objects stay in the transaction.
#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn balance_node_order(
    py: Python<'_>,
    rows: Vec<(u64, String, String, u64, String)>,
    draining: bool,
    required_relief: &Bound<'_, PyInt>,
) -> PyResult<Vec<usize>> {
    let mut order: Vec<_> = (0..rows.len()).collect();
    order.sort_unstable_by(|&i, &j| {
        let (a, kind, key, generation, id) = &rows[i];
        let (b, other_kind, other_key, other_generation, other_id) = &rows[j];
        let size = if draining { Ordering::Equal } else { b.cmp(a) };
        size.then_with(|| {
            (kind, key, generation, id).cmp(&(other_kind, other_key, other_generation, other_id))
        })
    });
    if !draining {
        let n = storage_balance_prefix_count(
            py,
            order.iter().map(|&i| rows[i].0).collect(),
            required_relief,
        )?;
        order.truncate(n);
    }
    Ok(order)
}

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn balance_work_order(
    candidates: Vec<(
        bool,
        String,
        u64,
        String,
        String,
        u64,
        String,
        Option<String>,
    )>,
    consumed: std::collections::HashSet<String>,
    budget: usize,
) -> Vec<usize> {
    let mut order: Vec<_> = candidates
        .iter()
        .enumerate()
        .filter_map(|(i, row)| {
            if row.7.as_ref().is_some_and(|id| consumed.contains(id)) {
                return None;
            }
            Some(i)
        })
        .collect();
    order.sort_unstable_by_key(|&i| {
        let (drain, node, size, kind, key, generation, id, _) = &candidates[i];
        (
            !*drain,
            node,
            std::cmp::Reverse(if *drain { 0 } else { *size }),
            kind,
            key,
            generation,
            id,
        )
    });
    order.truncate(budget);
    order
}
