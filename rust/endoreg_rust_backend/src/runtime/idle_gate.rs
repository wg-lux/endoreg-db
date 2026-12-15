//! Pure idle gate for background active-learning retraining.
//!
//! Python only gathers raw observations (Celery routing keys, GPU readings,
//! cached timestamps, dataset counts) and persists what this module returns.
//! Every decision, threshold comparison and derived quantity lives here. Any
//! unknown signal blocks the run so an unobservable system is never idle.

use std::collections::HashSet;

use pyo3::prelude::*;
use pyo3_stub_gen::derive::gen_stub_pyfunction;

use crate::errors::validation_error;

/// Decision tokens mirrored by `IdleRetrainingDecision` in Python.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Decision {
    Run,
    TickBudgetExhausted,
    TrainingInProgress,
    QueueStateUnknown,
    QueuesBusy,
    NotQuietLongEnough,
    GpuStateUnknown,
    GpuBusy,
    GpuMemoryLow,
    InsufficientNewLabels,
    Cooldown,
}

impl Decision {
    fn token(self) -> &'static str {
        match self {
            Self::Run => "run",
            Self::TickBudgetExhausted => "tick_budget_exhausted",
            Self::TrainingInProgress => "training_in_progress",
            Self::QueueStateUnknown => "queue_state_unknown",
            Self::QueuesBusy => "queues_busy",
            Self::NotQuietLongEnough => "not_quiet_long_enough",
            Self::GpuStateUnknown => "gpu_state_unknown",
            Self::GpuBusy => "gpu_busy",
            Self::GpuMemoryLow => "gpu_memory_low",
            Self::InsufficientNewLabels => "insufficient_new_labels",
            Self::Cooldown => "cooldown",
        }
    }
}

#[derive(Clone, Copy)]
struct Policy {
    min_quiet_seconds: i64,
    max_gpu_utilization_percent: f64,
    min_gpu_free_memory_fraction: f64,
    min_new_reviewed_segments: i64,
    cooldown_seconds: i64,
    max_runs_per_tick: i64,
    require_gpu: bool,
}

/// One tick's system observation, shared by all datasets.
#[derive(Clone, Copy)]
struct System {
    busy_queue_jobs: Option<i64>,
    quiet_seconds: i64,
    gpu_utilization_percent: Option<f64>,
    gpu_free_memory_fraction: Option<f64>,
}

#[derive(Clone, Copy)]
struct Dataset {
    open_training_runs: i64,
    reviewed_segment_count: i64,
    previous_reviewed_segment_count: Option<i64>,
    seconds_since_last_run: Option<i64>,
    runs_queued_this_tick: i64,
}

fn gpu_above_threshold(utilization: Option<f64>, policy: &Policy) -> bool {
    utilization.is_some_and(|value| value > policy.max_gpu_utilization_percent)
}

/// Quiet time since the last busy observation, and whether "now" is busy.
///
/// Unknown queue state and a missing history both count as busy so the quiet
/// window restarts instead of being assumed.
fn observe_quiet(
    busy_queue_jobs: Option<i64>,
    gpu_utilization_percent: Option<f64>,
    last_busy_epoch: Option<f64>,
    now_epoch: f64,
    policy: &Policy,
) -> (i64, bool) {
    let busy = busy_queue_jobs.is_none_or(|jobs| jobs > 0)
        || gpu_above_threshold(gpu_utilization_percent, policy);
    match last_busy_epoch {
        Some(last) if !busy => (((now_epoch - last).max(0.0)) as i64, false),
        _ => (0, true),
    }
}

fn decide(system: &System, dataset: &Dataset, policy: &Policy) -> Decision {
    if dataset.runs_queued_this_tick >= policy.max_runs_per_tick {
        return Decision::TickBudgetExhausted;
    }
    // Never stack runs on one dataset.
    if dataset.open_training_runs > 0 {
        return Decision::TrainingInProgress;
    }
    match system.busy_queue_jobs {
        None => return Decision::QueueStateUnknown,
        Some(busy) if busy > 0 => return Decision::QueuesBusy,
        Some(_) => {}
    }
    if system.quiet_seconds < policy.min_quiet_seconds {
        return Decision::NotQuietLongEnough;
    }
    if policy.require_gpu {
        let (Some(_), Some(free)) = (
            system.gpu_utilization_percent,
            system.gpu_free_memory_fraction,
        ) else {
            return Decision::GpuStateUnknown;
        };
        if gpu_above_threshold(system.gpu_utilization_percent, policy) {
            return Decision::GpuBusy;
        }
        if free < policy.min_gpu_free_memory_fraction {
            return Decision::GpuMemoryLow;
        }
    }
    let new_segments = (dataset.reviewed_segment_count
        - dataset.previous_reviewed_segment_count.unwrap_or(0))
    .max(0);
    if new_segments < policy.min_new_reviewed_segments {
        return Decision::InsufficientNewLabels;
    }
    if dataset
        .seconds_since_last_run
        .is_some_and(|elapsed| elapsed < policy.cooldown_seconds)
    {
        return Decision::Cooldown;
    }
    Decision::Run
}

fn in_unit(value: Option<f64>) -> bool {
    value.is_none_or(|v| (0.0..=1.0).contains(&v))
}

fn in_percent(value: Option<f64>) -> bool {
    value.is_none_or(|v| (0.0..=100.0).contains(&v))
}

#[allow(clippy::too_many_arguments)]
fn validated_policy(
    min_quiet_seconds: i64,
    max_gpu_utilization_percent: f64,
    min_gpu_free_memory_fraction: f64,
    min_new_reviewed_segments: i64,
    cooldown_seconds: i64,
    max_runs_per_tick: i64,
    require_gpu: bool,
) -> PyResult<Policy> {
    if min_quiet_seconds < 0
        || min_new_reviewed_segments < 0
        || cooldown_seconds < 0
        || max_runs_per_tick < 1
        || !in_percent(Some(max_gpu_utilization_percent))
        || !in_unit(Some(min_gpu_free_memory_fraction))
    {
        return Err(validation_error("idle retraining policy is out of range"));
    }
    Ok(Policy {
        min_quiet_seconds,
        max_gpu_utilization_percent,
        min_gpu_free_memory_fraction,
        min_new_reviewed_segments,
        cooldown_seconds,
        max_runs_per_tick,
        require_gpu,
    })
}

/// Count tasks whose routing key is one of the watched heavy queues.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn count_watched_queue_tasks(
    routing_keys: Vec<Option<String>>,
    watched_queues: Vec<String>,
) -> i64 {
    let watched: HashSet<&str> = watched_queues.iter().map(String::as_str).collect();
    routing_keys
        .iter()
        .filter(|key| key.as_deref().is_some_and(|value| watched.contains(value)))
        .count() as i64
}

/// Return (quiet_seconds, busy_now); the caller stores `now` as last busy when busy.
#[pyfunction]
#[pyo3(signature = (
    *, busy_queue_jobs, gpu_utilization_percent, last_busy_epoch, now_epoch,
    max_gpu_utilization_percent
))]
pub(crate) fn observe_idle_quiet(
    busy_queue_jobs: Option<i64>,
    gpu_utilization_percent: Option<f64>,
    last_busy_epoch: Option<f64>,
    now_epoch: f64,
    max_gpu_utilization_percent: f64,
) -> PyResult<(i64, bool)> {
    if busy_queue_jobs.is_some_and(|jobs| jobs < 0)
        || !in_percent(gpu_utilization_percent)
        || !in_percent(Some(max_gpu_utilization_percent))
        || !now_epoch.is_finite()
        || last_busy_epoch.is_some_and(|value| !value.is_finite())
    {
        return Err(validation_error("idle quiet observation is out of range"));
    }
    let policy = Policy {
        min_quiet_seconds: 0,
        max_gpu_utilization_percent,
        min_gpu_free_memory_fraction: 0.0,
        min_new_reviewed_segments: 0,
        cooldown_seconds: 0,
        max_runs_per_tick: 1,
        require_gpu: false,
    };
    Ok(observe_quiet(
        busy_queue_jobs,
        gpu_utilization_percent,
        last_busy_epoch,
        now_epoch,
        &policy,
    ))
}

/// Decide whether idle active-learning retraining may start for one dataset.
#[pyfunction]
#[pyo3(signature = (
    *, runs_queued_this_tick, open_training_runs, busy_queue_jobs, quiet_seconds,
    gpu_utilization_percent, gpu_free_memory_fraction, reviewed_segment_count,
    previous_reviewed_segment_count, last_run_epoch, now_epoch, min_quiet_seconds,
    max_gpu_utilization_percent, min_gpu_free_memory_fraction, min_new_reviewed_segments,
    cooldown_seconds, max_runs_per_tick, require_gpu
))]
#[allow(clippy::too_many_arguments)]
pub(crate) fn decide_idle_retraining(
    runs_queued_this_tick: i64,
    open_training_runs: i64,
    busy_queue_jobs: Option<i64>,
    quiet_seconds: i64,
    gpu_utilization_percent: Option<f64>,
    gpu_free_memory_fraction: Option<f64>,
    reviewed_segment_count: i64,
    previous_reviewed_segment_count: Option<i64>,
    last_run_epoch: Option<f64>,
    now_epoch: f64,
    min_quiet_seconds: i64,
    max_gpu_utilization_percent: f64,
    min_gpu_free_memory_fraction: f64,
    min_new_reviewed_segments: i64,
    cooldown_seconds: i64,
    max_runs_per_tick: i64,
    require_gpu: bool,
) -> PyResult<&'static str> {
    let policy = validated_policy(
        min_quiet_seconds,
        max_gpu_utilization_percent,
        min_gpu_free_memory_fraction,
        min_new_reviewed_segments,
        cooldown_seconds,
        max_runs_per_tick,
        require_gpu,
    )?;
    if [
        runs_queued_this_tick,
        open_training_runs,
        quiet_seconds,
        reviewed_segment_count,
    ]
    .iter()
    .chain(busy_queue_jobs.iter())
    .chain(previous_reviewed_segment_count.iter())
    .any(|value| *value < 0)
        || !in_percent(gpu_utilization_percent)
        || !in_unit(gpu_free_memory_fraction)
        || !now_epoch.is_finite()
        || last_run_epoch.is_some_and(|value| !value.is_finite())
    {
        return Err(validation_error("idle retraining signals are out of range"));
    }
    let system = System {
        busy_queue_jobs,
        quiet_seconds,
        gpu_utilization_percent,
        gpu_free_memory_fraction,
    };
    let dataset = Dataset {
        open_training_runs,
        reviewed_segment_count,
        previous_reviewed_segment_count,
        seconds_since_last_run: last_run_epoch.map(|last| (now_epoch - last).max(0.0) as i64),
        runs_queued_this_tick,
    };
    Ok(decide(&system, &dataset, &policy).token())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn system() -> System {
        System {
            busy_queue_jobs: Some(0),
            quiet_seconds: 900,
            gpu_utilization_percent: Some(3.0),
            gpu_free_memory_fraction: Some(0.9),
        }
    }

    fn dataset() -> Dataset {
        Dataset {
            open_training_runs: 0,
            reviewed_segment_count: 30,
            previous_reviewed_segment_count: Some(10),
            seconds_since_last_run: None,
            runs_queued_this_tick: 0,
        }
    }

    fn policy() -> Policy {
        Policy {
            min_quiet_seconds: 600,
            max_gpu_utilization_percent: 15.0,
            min_gpu_free_memory_fraction: 0.5,
            min_new_reviewed_segments: 10,
            cooldown_seconds: 86_400,
            max_runs_per_tick: 1,
            require_gpu: true,
        }
    }

    #[test]
    fn idle_system_runs() {
        assert_eq!(decide(&system(), &dataset(), &policy()), Decision::Run);
    }

    #[test]
    fn unknown_signals_fail_closed() {
        let mut s = system();
        s.busy_queue_jobs = None;
        assert_eq!(
            decide(&s, &dataset(), &policy()),
            Decision::QueueStateUnknown
        );
        let mut s = system();
        s.gpu_utilization_percent = None;
        assert_eq!(decide(&s, &dataset(), &policy()), Decision::GpuStateUnknown);
    }

    #[test]
    fn blockers_follow_priority() {
        let p = policy();
        let mut d = dataset();
        d.runs_queued_this_tick = 1;
        assert_eq!(decide(&system(), &d, &p), Decision::TickBudgetExhausted);
        let mut d = dataset();
        d.open_training_runs = 1;
        let mut s = system();
        s.busy_queue_jobs = Some(3);
        assert_eq!(decide(&s, &d, &p), Decision::TrainingInProgress);
        assert_eq!(decide(&s, &dataset(), &p), Decision::QueuesBusy);
        let mut s = system();
        s.quiet_seconds = 10;
        assert_eq!(decide(&s, &dataset(), &p), Decision::NotQuietLongEnough);
        let mut s = system();
        s.gpu_utilization_percent = Some(80.0);
        assert_eq!(decide(&s, &dataset(), &p), Decision::GpuBusy);
        let mut s = system();
        s.gpu_free_memory_fraction = Some(0.1);
        assert_eq!(decide(&s, &dataset(), &p), Decision::GpuMemoryLow);
        let mut d = dataset();
        d.previous_reviewed_segment_count = Some(25);
        assert_eq!(decide(&system(), &d, &p), Decision::InsufficientNewLabels);
        let mut d = dataset();
        d.seconds_since_last_run = Some(60);
        assert_eq!(decide(&system(), &d, &p), Decision::Cooldown);
    }

    #[test]
    fn cpu_only_policy_ignores_gpu() {
        let mut s = system();
        s.gpu_utilization_percent = None;
        s.gpu_free_memory_fraction = None;
        let mut p = policy();
        p.require_gpu = false;
        assert_eq!(decide(&s, &dataset(), &p), Decision::Run);
    }

    #[test]
    fn quiet_window_restarts_on_busy_unknown_or_missing_history() {
        let p = policy();
        assert_eq!(
            observe_quiet(Some(0), Some(1.0), Some(100.0), 700.0, &p),
            (600, false)
        );
        assert_eq!(
            observe_quiet(Some(2), Some(1.0), Some(100.0), 700.0, &p),
            (0, true)
        );
        assert_eq!(
            observe_quiet(None, Some(1.0), Some(100.0), 700.0, &p),
            (0, true)
        );
        assert_eq!(
            observe_quiet(Some(0), Some(90.0), Some(100.0), 700.0, &p),
            (0, true)
        );
        assert_eq!(observe_quiet(Some(0), None, None, 700.0, &p), (0, true));
    }

    #[test]
    fn counts_only_watched_routing_keys() {
        let keys = vec![
            Some("inference".to_owned()),
            Some("maintenance".to_owned()),
            None,
        ];
        assert_eq!(
            count_watched_queue_tasks(keys, vec!["inference".to_owned()]),
            1
        );
    }
}
