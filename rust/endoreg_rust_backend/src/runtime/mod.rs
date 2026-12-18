//! Native vocabulary export, lifecycle reducers, status transitions and retry policy; mirrors endoreg_db/services/runtime and services/jobs.

use pyo3::prelude::*;

pub(crate) mod config;
pub(crate) mod deployment_plan;
pub(crate) mod idle_gate;
pub(crate) mod leases;
pub(crate) mod lifecycle_state;
pub(crate) mod log_redaction;
pub(crate) mod offline_batch_policy;
pub(crate) mod polling_policy;
pub(crate) mod python_text;
pub(crate) mod readiness_policy;
pub(crate) mod retry_policy;
pub(crate) mod staging_inventory;
pub(crate) mod startup_reconciliation;
pub(crate) mod state_vocabulary;
pub(crate) mod status_transition;
pub(crate) mod transient_staging_name;
pub(crate) mod workflow_validation;
pub(crate) mod workload_metrics;

/// Add this domain's functions and classes to the extension module.
pub(crate) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(leases::lease_owner_present, module)?)?;

    module.add_function(wrap_pyfunction!(leases::propose_lease_claim, module)?)?;
    module.add_function(wrap_pyfunction!(leases::decide_lease, module)?)?;
    module.add_function(wrap_pyfunction!(leases::heartbeat_interval, module)?)?;
    module.add_function(wrap_pyfunction!(leases::heartbeat_failure, module)?)?;

    module.add_function(wrap_pyfunction!(config::celery_strict_default, module)?)?;
    module.add_function(wrap_pyfunction!(
        config::celery_broker_has_secure_scheme,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        config::assess_celery_broker_transport,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(config::is_production_runtime, module)?)?;
    module.add_function(wrap_pyfunction!(config::parse_environment_list, module)?)?;
    module.add_function(wrap_pyfunction!(
        config::parse_secure_proxy_ssl_header,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(config::parse_environment_bool, module)?)?;
    module.add_function(wrap_pyfunction!(config::find_environment_choice, module)?)?;
    module.add_function(wrap_pyfunction!(config::parse_environment_int, module)?)?;
    module.add_function(wrap_pyfunction!(config::parse_environment_float, module)?)?;

    module.add_function(wrap_pyfunction!(
        deployment_plan::finish_deployment_plan,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        deployment_plan::deployment_package_conflicts,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(idle_gate::decide_idle_retraining, module)?)?;
    module.add_function(wrap_pyfunction!(idle_gate::observe_idle_quiet, module)?)?;
    module.add_function(wrap_pyfunction!(
        idle_gate::count_watched_queue_tasks,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        lifecycle_state::transition_service_lifecycle,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        lifecycle_state::transition_operation_lifecycle,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        log_redaction::structured_log_sensitive_key,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        log_redaction::redact_structured_log_string,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        log_redaction::redact_structured_log_leaf,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        log_redaction::structured_log_collection_items,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        log_redaction::structured_log_default_message,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        log_redaction::transfer_log_sensitive_key,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        log_redaction::transfer_log_hashes_key,
        module
    )?)?;

    module.add_class::<offline_batch_policy::OfflineBatchPollSchedule>()?;
    module.add_function(wrap_pyfunction!(
        offline_batch_policy::offline_batch_resource_arguments,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        offline_batch_policy::plan_offline_batch_command,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        offline_batch_policy::offline_batch_runner_exceeds_core_budget,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        offline_batch_policy::offline_batch_workflow_policy_error,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        polling_policy::polling_cooldown_remaining,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        readiness_policy::runtime_directory_access_issues,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        readiness_policy::protected_media_readiness_issues,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        retry_policy::upload_job_retry_delay_seconds,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        retry_policy::database_retry_delay_seconds,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        staging_inventory::plan_runtime_wheel_staging_inventory,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        staging_inventory::snapshot_runtime_staging_tree,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        staging_inventory::ordered_staging_names,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        staging_inventory::plan_transient_staging_units,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        staging_inventory::plan_upload_staging_units,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        staging_inventory::runtime_staging_is_too_recent,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        staging_inventory::runtime_staging_entries,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        staging_inventory::runtime_staging_file_identity,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        startup_reconciliation::startup_reconciliation_allowed,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        state_vocabulary::native_state_vocabularies,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        status_transition::decide_status_transition,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        status_transition::decide_upload_job_retry,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        status_transition::decide_model_training_dispatch_retry,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        transient_staging_name::inspect_transient_staging_name,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        workflow_validation::workflow_video_reference_input_error,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        workflow_validation::plan_workflow_upstream_receipt,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        workflow_validation::plan_workflow_receipt_targets,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        workflow_validation::plan_workflow_upstream_receipt_target,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        workflow_validation::workflow_upstream_receipt_error,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        workflow_validation::workflow_current_generation_error,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        workflow_validation::validate_workflow_report_suffix,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        workflow_validation::validate_workflow_utc_timestamp,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        workflow_validation::validate_workflow_thread_budgets,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        workflow_validation::plan_workflow_stage_threads,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        workflow_validation::validate_workflow_batch_id,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        workflow_validation::validate_workflow_job_references,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        workflow_validation::validate_workflow_video_reference,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        workflow_validation::validate_workflow_timestamp_order,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        workflow_validation::validate_workflow_transcode_transition,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        workload_metrics::workload_task_family,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        workload_metrics::workload_retry_bucket,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        workload_metrics::validate_workload_clock,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        workload_metrics::workload_duration_seconds,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        staging_inventory::rotation_path_action,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        staging_inventory::rotation_ciphertext_action,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        status_transition::preanonymized_report_events,
        module
    )?)?;
    Ok(())
}
