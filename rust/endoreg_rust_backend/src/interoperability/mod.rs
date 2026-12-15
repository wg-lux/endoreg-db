//! FHIR, DICOM, medical-ledger and SAP IS-H projections; mirrors endoreg_db/services/interoperability.

use pyo3::prelude::*;

pub(crate) mod dicom_manifest;
pub(crate) mod fhir_projection;
pub(crate) mod fhir_query;
pub(crate) mod medical_ledger_request;
pub(crate) mod sap_ish_projection;

/// Add this domain's functions and classes to the extension module.
pub(crate) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(
        dicom_manifest::dicom_replay_conflict,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        dicom_manifest::dicom_manifest_needs_backfill,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        fhir_projection::normalize_fhir_code,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        fhir_projection::fhir_id_digest_suffix,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        fhir_projection::fhir_page_navigation,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        fhir_query::fhir_single_query_value,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(fhir_query::fhir_query_page, module)?)?;
    module.add_function(wrap_pyfunction!(
        fhir_query::fhir_reject_unknown_query_parameters,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(fhir_query::fhir_patient_filter, module)?)?;

    module.add_function(wrap_pyfunction!(
        medical_ledger_request::canonical_medical_ledger_request_json,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        medical_ledger_request::normalize_medical_ledger_idempotency_key,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        medical_ledger_request::medical_ledger_lock_error_is_retryable,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        sap_ish_projection::plan_sap_ish_drop_rows,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        sap_ish_projection::sap_case_start_indices,
        module
    )?)?;
    Ok(())
}
