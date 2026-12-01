use pyo3::prelude::*;
use pyo3_stub_gen::derive::gen_stub_pyfunction;

const MICROSECONDS_PER_SECOND: i128 = 1_000_000;

/// Return the log and retry durations while the inclusive cooldown is active.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn polling_cooldown_remaining(
    elapsed_days: i32,
    elapsed_seconds: i32,
    elapsed_microseconds: i32,
    cooldown_seconds: i64,
) -> Option<(f64, i128)> {
    let remaining = (i128::from(cooldown_seconds)
        - i128::from(elapsed_days) * 86_400
        - i128::from(elapsed_seconds))
        * MICROSECONDS_PER_SECOND
        - i128::from(elapsed_microseconds);
    (remaining >= 0).then(|| {
        (
            remaining as f64 / MICROSECONDS_PER_SECOND as f64,
            remaining / MICROSECONDS_PER_SECOND + 1,
        )
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cooldown_is_inclusive_and_handles_clocks_behind_the_cached_timestamp() {
        assert_eq!(polling_cooldown_remaining(0, 9, 0, 10), Some((1.0, 2)));
        assert_eq!(polling_cooldown_remaining(0, 10, 0, 10), Some((0.0, 1)));
        assert_eq!(polling_cooldown_remaining(0, 10, 1, 10), None);
        assert_eq!(
            polling_cooldown_remaining(-1, 86_399, 500_000, 10),
            Some((10.5, 11))
        );
    }
}
