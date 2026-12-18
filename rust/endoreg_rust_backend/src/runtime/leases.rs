//! Database time and locked identities enter here. No clocks or writes in Rust.
use crate::errors::validation_error;
pub(crate) use endoreg_state::lease::vocabularies;
use endoreg_state::lease::Identity;
use pyo3::prelude::*;
use pyo3_stub_gen::derive::gen_stub_pyfunction;

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn lease_owner_present(owner: &str, execution_only: bool) -> bool {
    !owner.is_empty() && (!execution_only || !owner.starts_with("queued-task:"))
}

/// Return the checked epoch with the decision for a row locked by the caller.
#[gen_stub_pyfunction]
#[pyfunction]
#[pyo3(signature = (remaining_us, owner, token, reservation))]
pub(crate) fn propose_lease_claim(
    remaining_us: Option<i64>,
    owner: String,
    token: i64,
    reservation: Option<&str>,
) -> PyResult<(&'static str, Option<i64>)> {
    let current = (owner, Some(token), String::new());
    endoreg_state::lease::decide(remaining_us, Some(&current), None, reservation, false)
        .map(|proposal| (proposal.token(), proposal.next_fence))
        .map_err(validation_error)
}

/// Claim when a persisted identity is supplied alone, fence when both are supplied.
/// A snapshot comparison deliberately omits time for cancellation and cleanup.
#[gen_stub_pyfunction]
#[pyfunction]
#[pyo3(signature = (remaining_us, current, expected, reservation, snapshot))]
pub(crate) fn decide_lease(
    remaining_us: Option<i64>,
    current: Option<Identity>,
    expected: Option<Identity>,
    reservation: Option<&str>,
    snapshot: bool,
) -> PyResult<&'static str> {
    endoreg_state::lease::decide(
        remaining_us,
        current.as_ref(),
        expected.as_ref(),
        reservation,
        snapshot,
    )
    .map(|proposal| proposal.token())
    .map_err(validation_error)
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn heartbeat_interval(seconds: f64, from_lifetime: bool) -> PyResult<f64> {
    if !seconds.is_finite() || seconds <= 0.0 {
        return Err(validation_error(
            "Heartbeat interval must be finite and positive",
        ));
    }
    Ok(if from_lifetime {
        (seconds / 3.0).min(60.0)
    } else {
        seconds
    })
}

/// None continues, true propagates a database outage, false signals ownership loss.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn heartbeat_failure(failed: bool, database_error: bool) -> Option<bool> {
    failed.then_some(database_error)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn exact_boundary_and_foreign_attempts_are_fenced() {
        let row = || Some(("worker".into(), Some(3), "attempt".into()));
        for (us, expected) in [
            (None, "stale"),
            (Some(-1), "stale"),
            (Some(0), "stale"),
            (Some(1), "owned"),
        ] {
            assert_eq!(
                decide_lease(us, row(), row(), None, false).unwrap(),
                expected
            );
        }
        for other in [
            ("foreign", 3, "attempt"),
            ("worker", 2, "attempt"),
            ("worker", 3, "old"),
        ] {
            assert_eq!(
                decide_lease(
                    Some(1),
                    row(),
                    Some((other.0.into(), Some(other.1), other.2.into())),
                    None,
                    false
                )
                .unwrap(),
                "stale"
            );
        }
        assert_eq!(
            decide_lease(Some(0), row(), None, None, false).unwrap(),
            "takeover"
        );
        assert_eq!(
            decide_lease(Some(1), row(), None, None, false).unwrap(),
            "busy"
        );
        assert_eq!(
            decide_lease(Some(1), row(), None, Some("worker"), false).unwrap(),
            "handoff"
        );
    }
}
