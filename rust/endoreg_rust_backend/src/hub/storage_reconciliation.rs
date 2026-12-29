use super::storage_placement::byte_accounting;
use crate::errors::validation_error;
use crate::stubs::{annotation, parameter, FUNCTION_STUB};
use num_bigint::BigInt;
use pyo3::types::PyString;
use pyo3::{prelude::*, IntoPyObjectExt};
use pyo3_stub_gen::{derive::gen_stub_pyfunction, inventory, type_info::PyFunctionInfo};

const UNREACHABLE_NODE: &str = "storage_node_unreachable";

type PlacementFacts<'py> = (bool, bool, bool, bool, BigInt, BigInt, Bound<'py, PyString>);
type RemoteFacts<'py> = (Option<BigInt>, Option<BigInt>, Bound<'py, PyString>, BigInt);
type ObservationOutcome = (&'static str, &'static str, &'static str, bool);

enum Outcome {
    Healthy,
    AuthorizedAbsence,
    DatabaseOnly,
    OnlyVerifiedCopyLost,
    StorageOnly,
    Duplicate,
    StaleGeneration,
    Corrupt,
    Unreachable,
}

impl Outcome {
    fn wire(self) -> ObservationOutcome {
        match self {
            Self::Healthy => ("healthy", "info", "none", false),
            Self::AuthorizedAbsence => ("authorized_absence", "info", "none", false),
            Self::DatabaseOnly => ("database_only", "critical", "storage_database_only", true),
            Self::OnlyVerifiedCopyLost => (
                "database_only",
                "critical",
                "storage_only_verified_copy_lost",
                true,
            ),
            Self::StorageOnly => (
                "storage_only",
                "critical",
                "storage_untracked_artifact",
                true,
            ),
            Self::Duplicate => ("duplicate", "warning", "storage_duplicate_copy", true),
            Self::StaleGeneration => (
                "stale_generation",
                "critical",
                "storage_stale_generation",
                true,
            ),
            Self::Corrupt => ("corrupt", "critical", "storage_integrity_mismatch", true),
            Self::Unreachable => ("unreachable", "critical", UNREACHABLE_NODE, true),
        }
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "classify_storage_observation",
        parameters: &[
            parameter("placement_requested", || annotation("bool")),
            parameter("reachable", || annotation("bool")),
            parameter("remote", || annotation("tuple[int | None, int | None, str, int] | None")),
            parameter("placement", || annotation("tuple[bool, bool, bool, bool, int, int, str] | None")),
        ],
        r#return: || annotation("tuple[str, str, str, bool] | typing.Literal['cleanup_receipt', 'verified_peer']"),
        doc: "Classify a storage observation or request the necessary missing-copy lookup.",
        ..FUNCTION_STUB
    }
}

/// Classify a storage observation or request the necessary missing-copy lookup.
#[pyfunction(signature = (placement_requested, reachable, remote, placement))]
pub(crate) fn classify_storage_observation<'py>(
    py: Python<'py>,
    placement_requested: bool,
    reachable: bool,
    remote: Option<RemoteFacts<'py>>,
    placement: Option<PlacementFacts<'py>>,
) -> PyResult<Py<PyAny>> {
    if placement_requested && placement.is_none() {
        return Err(validation_error(
            "Referenced storage placement does not exist.",
        ));
    }
    if matches!(placement, Some((false, ..))) {
        return Err(validation_error(
            "Observation identity does not match the persisted placement.",
        ));
    }
    if !reachable {
        return Outcome::Unreachable.wire().into_py_any(py);
    }
    let Some((_, superseded, committed, primary, generation, size, hash)) = placement else {
        return Outcome::StorageOnly.wire().into_py_any(py);
    };
    let Some((remote_generation, remote_size, remote_hash, copies)) = remote else {
        return Ok(if superseded {
            "cleanup_receipt".into_py_any(py)?
        } else if committed && primary {
            "verified_peer".into_py_any(py)?
        } else {
            Outcome::DatabaseOnly.wire().into_py_any(py)?
        });
    };
    let outcome = if copies > BigInt::from(1) {
        Outcome::Duplicate
    } else if remote_generation.as_ref() != Some(&generation) {
        Outcome::StaleGeneration
    } else if remote_size.as_ref() != Some(&size) || remote_hash.as_any().ne(hash.as_any())? {
        Outcome::Corrupt
    } else {
        Outcome::Healthy
    };
    outcome.wire().into_py_any(py)
}

inventory::submit! {
    PyFunctionInfo {
        name: "finish_storage_absence",
        parameters: &[
            parameter("has_cleanup_receipt", || annotation("bool")),
            parameter("has_verified_peer", || annotation("bool | None")),
        ],
        r#return: || annotation("tuple[str, str, str, bool]"),
        doc: "Resolve missing-copy classification from the requested database evidence.",
        ..FUNCTION_STUB
    }
}

/// Resolve missing-copy classification from the requested database evidence.
#[pyfunction(signature = (has_cleanup_receipt, has_verified_peer))]
pub(crate) fn finish_storage_absence(
    has_cleanup_receipt: bool,
    has_verified_peer: Option<bool>,
) -> ObservationOutcome {
    if has_cleanup_receipt {
        Outcome::AuthorizedAbsence
    } else if has_verified_peer == Some(false) {
        Outcome::OnlyVerifiedCopyLost
    } else {
        Outcome::DatabaseOnly
    }
    .wire()
}

type NodeHealthFacts = (bool, bool, u64, u64, u64, u64);
type NodeHealthEvent = (Option<usize>, &'static str, &'static str, &'static str);
type NodeHealthCounts = (usize, usize, usize, usize);

enum NodeAlert {
    Unreachable,
    StaleHealth,
    StopCapacity,
    LowCapacity,
    Imbalance,
}

impl NodeAlert {
    fn event(self, node_index: Option<usize>) -> NodeHealthEvent {
        let (alert, severity, correlation_prefix) = match self {
            Self::Unreachable => (UNREACHABLE_NODE, "critical", "node-unreachable"),
            Self::StaleHealth => ("storage_health_stale", "warning", "node-stale"),
            Self::StopCapacity => ("storage_capacity_stop", "critical", "node-stop-capacity"),
            Self::LowCapacity => ("storage_capacity_low", "warning", "node-low-capacity"),
            Self::Imbalance => (
                "storage_capacity_imbalance",
                "warning",
                "capacity-imbalance",
            ),
        };
        (node_index, alert, severity, correlation_prefix)
    }
}

/// Return ordered node-health alerts and unreachable, stale, low, and stop counts.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn classify_storage_node_health(
    py: Python<'_>,
    nodes: Vec<NodeHealthFacts>,
    stop_threshold: u64,
    low_threshold: u64,
    skew_threshold: u64,
) -> (Vec<NodeHealthEvent>, NodeHealthCounts) {
    py.detach(move || {
        let mut events = Vec::new();
        let mut unreachable_count = 0;
        let mut stale_count = 0;
        let mut low_count = 0;
        let mut stop_count = 0;
        let mut min_utilization = u128::MAX;
        let mut max_utilization = 0;

        for (index, &(reachable, stale, usable, reserved, in_flight, committed)) in
            nodes.iter().enumerate()
        {
            if !reachable {
                unreachable_count += 1;
                events.push(NodeAlert::Unreachable.event(Some(index)));
            }
            if stale {
                stale_count += 1;
                events.push(NodeAlert::StaleHealth.event(Some(index)));
            }
            let (_, accounted) = byte_accounting(reserved, in_flight, committed);
            let (remaining, utilization) = if usable == 0 {
                (0, 10_000)
            } else {
                let usable = u128::from(usable);
                (
                    usable.saturating_sub(accounted) * 10_000 / usable,
                    accounted * 10_000 / usable,
                )
            };
            if remaining <= u128::from(stop_threshold) {
                stop_count += 1;
                events.push(NodeAlert::StopCapacity.event(Some(index)));
            } else if remaining <= u128::from(low_threshold) {
                low_count += 1;
                events.push(NodeAlert::LowCapacity.event(Some(index)));
            }
            min_utilization = min_utilization.min(utilization);
            max_utilization = max_utilization.max(utilization);
        }

        if nodes.len() >= 2 && max_utilization - min_utilization >= u128::from(skew_threshold) {
            events.push(NodeAlert::Imbalance.event(None));
        }
        (
            events,
            (unreachable_count, stale_count, low_count, stop_count),
        )
    })
}
