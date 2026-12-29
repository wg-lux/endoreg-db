//! Pure rotation decisions. The caller retains row locks and receipt queries.

use crate::stubs::{annotation, parameter, FUNCTION_STUB};
use num_bigint::{BigInt, Sign};
use pyo3::exceptions::PyUnicodeEncodeError;
use pyo3::prelude::*;
use pyo3::types::PyString;
use pyo3_stub_gen::{derive::gen_stub_pyfunction, inventory, type_info::PyFunctionInfo};

use crate::errors::validation_error;
use crate::state_token::{state_tokens, Vocabulary};

state_tokens! {
    enum State {
        Requested => "requested",
        Copying => "copying",
        Copied => "copied",
        Verified => "verified",
        Committed => "committed",
        CleanupDeferred => "cleanup_deferred",
        Cleaned => "cleaned",
        Failed => "failed",
    }
}

state_tokens! {
    enum WorkStatus {
        RotationRequested => "rotation_requested",
        Blocked => "blocked",
    }
}

state_tokens! {
    enum PlacementRole {
        Primary => "primary",
        Replica => "replica",
    }
}

state_tokens! {
    enum PlacementState {
        Reserved => "reserved",
        Copying => "copying",
        Verified => "verified",
        Committed => "committed",
        Superseded => "superseded",
        Lost => "lost",
        Failed => "failed",
    }
}

state_tokens! {
    enum ReservationStatus {
        Active => "active",
        Consumed => "consumed",
        Released => "released",
        Expired => "expired",
    }
}

pub(crate) fn vocabularies() -> Vec<Vocabulary> {
    vec![
        ("storage_rotation_state", State::tokens()),
        ("storage_balance_work_status", WorkStatus::tokens()),
        ("storage_artifact_placement_role", PlacementRole::tokens()),
        ("storage_artifact_placement_state", PlacementState::tokens()),
        ("storage_reservation_status", ReservationStatus::tokens()),
    ]
}

/// Admit reading the related rotation records for a persisted work status.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn storage_balance_work_allows_retry(work_status: &str) -> bool {
    WorkStatus::parse(work_status) == Some(WorkStatus::RotationRequested)
}

/// Admit a retry from the state and identity facts of the locked records.
#[gen_stub_pyfunction]
#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub(crate) fn storage_rotation_allows_retry(
    rotation_state: &str,
    was_committed: bool,
    matches_source: bool,
    matches_target: bool,
    source_role: &str,
    source_state: &str,
    target_state: &str,
    reservation_status: &str,
    matches_reservation: bool,
) -> bool {
    State::parse(rotation_state) == Some(State::Failed)
        && !was_committed
        && matches_source
        && matches_target
        && PlacementRole::parse(source_role) == Some(PlacementRole::Primary)
        && PlacementState::parse(source_state) == Some(PlacementState::Committed)
        && PlacementState::parse(target_state) == Some(PlacementState::Failed)
        && matches!(
            ReservationStatus::parse(reservation_status),
            Some(ReservationStatus::Released | ReservationStatus::Expired)
        )
        && matches_reservation
}

type TransitionPlan = (&'static str, Option<(&'static str, String)>);

impl State {
    fn allows_transition(self, target: Self) -> bool {
        match self {
            Self::Requested => matches!(target, Self::Copying | Self::Failed),
            Self::Copying => matches!(target, Self::Copied | Self::Failed),
            Self::Copied => matches!(target, Self::Verified | Self::Failed),
            Self::Verified => matches!(target, Self::Committed | Self::Failed),
            Self::Committed => {
                matches!(target, Self::CleanupDeferred | Self::Cleaned | Self::Failed)
            }
            Self::CleanupDeferred => matches!(target, Self::Cleaned | Self::Failed),
            Self::Cleaned | Self::Failed => false,
        }
    }

    fn receipt_plan(self) -> TransitionPlan {
        match self {
            Self::Verified | Self::Committed => (
                "verification",
                Some((
                    "target_not_verified",
                    "Transition requires persisted matching verification evidence.".to_owned(),
                )),
            ),
            Self::Cleaned => (
                "cleanup",
                Some((
                    "cleanup_blocked",
                    "Cleanup requires a persisted reconciler-produced readiness receipt."
                        .to_owned(),
                )),
            ),
            Self::Requested
            | Self::Copying
            | Self::Copied
            | Self::CleanupDeferred
            | Self::Failed => ("none", None),
        }
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "plan_storage_rotation_transition",
        parameters: &[
            parameter("current_state", || annotation("str")),
            parameter("expected_state", || annotation("str")),
            parameter("target_state", || annotation("str")),
            parameter("has_failure_reason", || annotation("bool")),
        ],
        r#return: || annotation("tuple[typing.Literal['none', 'verification', 'cleanup', 'reject'], tuple[str, str] | None]"),
        doc: "Plan the receipt query for a proposed rotation transition under the caller's row locks.",
        ..FUNCTION_STUB
    }
}

/// Plan the receipt query for a proposed rotation transition under the caller's row locks.
#[pyfunction]
pub(crate) fn plan_storage_rotation_transition(
    current_state: &str,
    expected_state: &str,
    target_state: &str,
    has_failure_reason: bool,
) -> TransitionPlan {
    if current_state != expected_state {
        return (
            "reject",
            Some((
                "compare_and_set_conflict",
                "Rotation state changed before the requested transition.".to_owned(),
            )),
        );
    }

    let target = State::parse(target_state);
    if let Some((current, target)) = State::parse(current_state).zip(target) {
        if current.allows_transition(target) {
            if target == State::Failed && !has_failure_reason {
                return (
                    "reject",
                    Some((
                        "invalid_transition",
                        "A terminal failure requires a stable failure reason.".to_owned(),
                    )),
                );
            }
            return target.receipt_plan();
        }
    }
    (
        "reject",
        Some((
            "invalid_transition",
            format!("Transition from {current_state} to {target_state} is not allowed."),
        )),
    )
}

/// Admit recording a verification or cleanup receipt against a persisted rotation state.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn storage_rotation_allows_receipt(state: &str, is_cleanup: bool) -> bool {
    matches!(
        (State::parse(state), is_cleanup),
        (Some(State::Copied), false) | (Some(State::Committed | State::CleanupDeferred), true)
    )
}

inventory::submit! {
    PyFunctionInfo {
        name: "validate_storage_rotation_receipt_request",
        parameters: &[
            parameter("expected_size_bytes", || annotation("int")),
            parameter("sha256", || annotation("str")),
            parameter("placement_generation", || annotation("int")),
            parameter("required_values", || annotation("typing.Sequence[tuple[str, str]]")),
        ],
        r#return: || annotation("None"),
        doc: "Validate a rotation receipt's size, digest, generation and required text in input order.",
        ..FUNCTION_STUB
    }
}

/// Validate a rotation receipt's size, digest, generation and required text in input order.
#[pyfunction]
pub(crate) fn validate_storage_rotation_receipt_request(
    expected_size_bytes: BigInt,
    sha256: &Bound<'_, PyString>,
    placement_generation: BigInt,
    required_values: Vec<(String, Bound<'_, PyString>)>,
) -> PyResult<()> {
    if expected_size_bytes.sign() != Sign::Plus {
        return Err(validation_error("expected_size_bytes must be positive"));
    }
    let digest_valid = match sha256.to_str() {
        Ok(digest) => digest.len() == 64 && digest.bytes().all(|byte| byte.is_ascii_hexdigit()),
        Err(error) if error.is_instance_of::<PyUnicodeEncodeError>(sha256.py()) => false,
        Err(error) => return Err(error),
    };
    if !digest_valid {
        return Err(validation_error(
            "sha256 must be a 64-character hexadecimal digest",
        ));
    }
    if placement_generation.sign() != Sign::Plus {
        return Err(validation_error("placement_generation must be positive"));
    }
    for (name, value) in required_values {
        if !value.call_method0("strip")?.is_truthy()? {
            return Err(validation_error(format!("{name} must not be blank")));
        }
    }
    Ok(())
}

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn rotation_lease_subject_required(kind: &str) -> bool {
    matches!(kind, "anonymized_video" | "video_hls" | "streamable_video")
}

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn rotation_evidence_matches(
    submitted: (u64, String, String, String, u64),
    committed: (u64, String, String, String, u64),
    in_window: Vec<bool>,
) -> bool {
    submitted == committed && in_window.len() == 3 && in_window.into_iter().all(|v| v)
}
