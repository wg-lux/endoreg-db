//! Bounded retry counters and backoff shared by the upload and job lifecycle reducers.

use crate::errors::validation_error;
use pyo3::prelude::*;
use pyo3_stub_gen::derive::gen_stub_pyfunction;

pub(crate) fn next_retry_count(retry_count: i64, max_retries: i64) -> PyResult<Option<i64>> {
    if retry_count < 0 {
        return Err(validation_error("retry_count must not be negative"));
    }
    if max_retries < 0 {
        return Err(validation_error("max_retries must not be negative"));
    }
    if retry_count < max_retries {
        return Ok(Some(retry_count + 1));
    }
    Ok(None)
}

fn capped_backoff(retry_count: i64, initial_seconds: i64, maximum_seconds: i64) -> i64 {
    let multiplier = 1_i64 << retry_count.clamp(0, 62);
    initial_seconds
        .saturating_mul(multiplier)
        .min(maximum_seconds)
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn upload_job_retry_delay_seconds(retry_count: i64) -> PyResult<i64> {
    if retry_count < 0 {
        return Err(validation_error("retry_count must not be negative"));
    }
    Ok(capped_backoff(retry_count, 30, 15 * 60))
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn database_retry_delay_seconds(retry_count: i64) -> i64 {
    capped_backoff(retry_count, 60, 15 * 60)
}

pub(crate) fn model_training_retry_delay_seconds(retry_count: i64) -> i64 {
    capped_backoff(retry_count, 60, 60 * 60)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn backoff_preserves_each_schedule_at_its_boundaries() {
        assert_eq!(upload_job_retry_delay_seconds(4).unwrap(), 480);
        assert_eq!(upload_job_retry_delay_seconds(5).unwrap(), 900);
        assert_eq!(upload_job_retry_delay_seconds(i64::MAX).unwrap(), 900);
        assert!(upload_job_retry_delay_seconds(-1).is_err());
        assert_eq!(database_retry_delay_seconds(-1), 60);
        assert_eq!(database_retry_delay_seconds(3), 480);
        assert_eq!(database_retry_delay_seconds(4), 900);
        assert_eq!(database_retry_delay_seconds(i64::MAX), 900);
        assert_eq!(model_training_retry_delay_seconds(5), 1920);
        assert_eq!(model_training_retry_delay_seconds(6), 3600);
        assert_eq!(model_training_retry_delay_seconds(i64::MAX), 3600);
    }
}
