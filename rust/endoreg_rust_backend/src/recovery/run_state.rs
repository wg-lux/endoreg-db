use pyo3::prelude::*;
use pyo3_stub_gen::derive::gen_stub_pyfunction;

use crate::errors::state_transition_error;
use crate::state_token::{state_tokens, Vocabulary};

state_tokens! {
    enum RunState {
        PlanningQueued => "planning_queued",
        Planning => "planning",
        AwaitingDecision => "awaiting_decision",
        ApplyQueued => "apply_queued",
        Applying => "applying",
        Completed => "completed",
        CompletedWithBlocks => "completed_with_blocks",
        Failed => "failed",
        Cancelled => "cancelled",
    }
}

state_tokens! {
    enum RunEvent {
        StartPlanning => "start_planning",
        FinishPlanning => "finish_planning",
        QueueApply => "queue_apply",
        StartApply => "start_apply",
        Complete => "complete",
        CompleteWithBlocks => "complete_with_blocks",
        Fail => "fail",
        Cancel => "cancel",
        RecoverPlanning => "recover_planning",
        RecoverApply => "recover_apply",
    }
}

state_tokens! {
    enum ItemState {
        Planned => "planned",
        Decided => "decided",
        Applying => "applying",
        Applied => "applied",
        Deferred => "deferred",
        Blocked => "blocked",
        Drifted => "drifted",
        Failed => "failed",
    }
}

state_tokens! {
    enum ItemEvent {
        Decide => "decide",
        StartApply => "start_apply",
        Applied => "applied",
        Deferred => "deferred",
        Blocked => "blocked",
        Drifted => "drifted",
        Fail => "fail",
        RecoverApply => "recover_apply",
    }
}

pub(crate) fn vocabularies() -> Vec<Vocabulary> {
    vec![
        ("media_recovery_run_state", RunState::tokens()),
        ("media_recovery_run_event", RunEvent::tokens()),
        ("media_recovery_item_state", ItemState::tokens()),
        ("media_recovery_item_event", ItemEvent::tokens()),
    ]
}

fn transition_run(state: RunState, event: RunEvent) -> Option<RunState> {
    use RunEvent as Event;
    use RunState as State;
    match (state, event) {
        (State::PlanningQueued, Event::StartPlanning) => Some(State::Planning),
        (State::Planning, Event::FinishPlanning) => Some(State::AwaitingDecision),
        (State::AwaitingDecision, Event::QueueApply) => Some(State::ApplyQueued),
        (State::ApplyQueued, Event::StartApply) => Some(State::Applying),
        (State::Applying, Event::Complete) => Some(State::Completed),
        (State::Applying, Event::CompleteWithBlocks) => Some(State::CompletedWithBlocks),
        (State::Planning, Event::RecoverPlanning) => Some(State::PlanningQueued),
        (State::Applying, Event::RecoverApply) => Some(State::ApplyQueued),
        (
            State::PlanningQueued | State::Planning | State::AwaitingDecision | State::ApplyQueued,
            Event::Cancel,
        ) => Some(State::Cancelled),
        (
            State::PlanningQueued | State::Planning | State::ApplyQueued | State::Applying,
            Event::Fail,
        ) => Some(State::Failed),
        _ => None,
    }
}

fn transition_item(state: ItemState, event: ItemEvent) -> Option<ItemState> {
    use ItemEvent as Event;
    use ItemState as State;
    match (state, event) {
        (State::Planned | State::Decided, Event::Decide) => Some(State::Decided),
        (State::Decided, Event::StartApply) => Some(State::Applying),
        (State::Applying, Event::Applied) => Some(State::Applied),
        (State::Applying, Event::Deferred) => Some(State::Deferred),
        (State::Applying, Event::Blocked) => Some(State::Blocked),
        (State::Applying, Event::Drifted) => Some(State::Drifted),
        (State::Applying, Event::Fail) => Some(State::Failed),
        (State::Applying, Event::RecoverApply) => Some(State::Decided),
        _ => None,
    }
}

#[gen_stub_pyfunction]
#[pyfunction]
/// Return the only initial state for a media recovery run.
pub(crate) fn media_recovery_run_initial_state() -> &'static str {
    RunState::PlanningQueued.as_str()
}

#[gen_stub_pyfunction]
#[pyfunction]
/// Return the only initial state for a media recovery item.
pub(crate) fn media_recovery_item_initial_state() -> &'static str {
    ItemState::Planned.as_str()
}

#[gen_stub_pyfunction]
#[pyfunction]
/// Perform a checked run transition. Persistence and compare-and-set stay in Django.
pub(crate) fn transition_media_recovery_run(state: &str, event: &str) -> PyResult<&'static str> {
    RunState::parse(state)
        .zip(RunEvent::parse(event))
        .and_then(|(state, event)| transition_run(state, event))
        .map(RunState::as_str)
        .ok_or_else(|| state_transition_error("Invalid media recovery run transition"))
}

#[gen_stub_pyfunction]
#[pyfunction]
/// Perform a checked item transition. Terminal items cannot be replayed.
pub(crate) fn transition_media_recovery_item(state: &str, event: &str) -> PyResult<&'static str> {
    ItemState::parse(state)
        .zip(ItemEvent::parse(event))
        .and_then(|(state, event)| transition_item(state, event))
        .map(ItemState::as_str)
        .ok_or_else(|| state_transition_error("Invalid media recovery item transition"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn run_cannot_cancel_after_apply_begins_or_replay_a_finished_apply() {
        let cases = [
            (
                RunState::PlanningQueued,
                RunEvent::StartPlanning,
                Some(RunState::Planning),
            ),
            (
                RunState::Planning,
                RunEvent::FinishPlanning,
                Some(RunState::AwaitingDecision),
            ),
            (
                RunState::AwaitingDecision,
                RunEvent::QueueApply,
                Some(RunState::ApplyQueued),
            ),
            (
                RunState::ApplyQueued,
                RunEvent::StartApply,
                Some(RunState::Applying),
            ),
            (RunState::Applying, RunEvent::Cancel, None),
            (RunState::Completed, RunEvent::RecoverApply, None),
        ];
        for (state, event, next) in cases {
            assert_eq!(transition_run(state, event), next);
        }
    }

    #[test]
    fn a_stale_item_can_recover_but_an_applied_item_cannot() {
        assert_eq!(
            transition_item(ItemState::Applying, ItemEvent::RecoverApply),
            Some(ItemState::Decided)
        );
        assert_eq!(
            transition_item(ItemState::Applied, ItemEvent::RecoverApply),
            None
        );
        assert_eq!(
            transition_item(ItemState::Deferred, ItemEvent::StartApply),
            None
        );
    }
}
