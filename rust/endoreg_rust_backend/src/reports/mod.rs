//! Report finding extraction; mirrors endoreg_db/services/reports.

use pyo3::prelude::*;

pub(crate) mod completion_policy;
pub(crate) mod document_policy;
pub(crate) mod finding_extraction;
pub(crate) mod history_projection;
pub(crate) mod ledger_validation;
pub(crate) mod materialization;
pub(crate) mod runtime_validation;
pub(crate) mod text_import;

/// Add this domain's functions and classes to the extension module.
pub(crate) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(
        completion_policy::project_report_completion_attempt,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        completion_policy::project_report_completion_extraction,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        completion_policy::report_completion_is_verified,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        document_policy::assemble_report_pdf_payload,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        document_policy::select_report_linked_finding,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        finding_extraction::select_report_finding_mentions,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        finding_extraction::select_report_classification_mentions,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        history_projection::group_report_history_findings,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        history_projection::project_report_history,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        history_projection::validate_report_history_limit,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        ledger_validation::prepare_report_ledger_payload,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        ledger_validation::validate_report_ledger_examination,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        ledger_validation::validate_report_ledger_members,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        materialization::select_report_materialization_text,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        runtime_validation::normalize_report_runtime_terminology,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        runtime_validation::report_runtime_terminology_matches,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        runtime_validation::report_runtime_validation_result_is_admitted,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        runtime_validation::report_runtime_validation_issue,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        text_import::is_report_source_suffix,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        text_import::prepare_report_render_html,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(text_import::decode_report_txt, module)?)?;
    module.add_function(wrap_pyfunction!(
        text_import::report_text_matches_extracted,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        finding_extraction::matched_finding_labels,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        finding_extraction::finding_presence,
        module
    )?)?;
    Ok(())
}
