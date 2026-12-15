//! Streaming playlist artifact state machine; mirrors endoreg_db/services/streaming.

use pyo3::prelude::*;

pub(crate) mod byte_range;
pub(crate) mod derivative_policy;
pub(crate) mod hls_playlist;
pub(crate) mod hls_progress;
pub(crate) mod hls_state;
pub(crate) mod read_cursor;
pub(crate) mod url_policy;

/// Add this domain's functions and classes to the extension module.
pub(crate) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(byte_range::parse_http_byte_range, module)?)?;
    module.add_function(wrap_pyfunction!(
        byte_range::plan_http_byte_response,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        derivative_policy::plan_streamable_artifact_disposition,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        derivative_policy::is_hls_segment_name,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        derivative_policy::hls_ffmpeg_command,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        hls_playlist::hls_playlist_segment_references,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        hls_playlist::hls_validation_playlist_plan,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        hls_progress::scan_hls_output_progress,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        hls_state::decide_hls_artifact_transition,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        hls_state::derive_hls_reservation_action,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        hls_state::derive_hls_publication_action,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        hls_state::derive_hls_reconciliation_action,
        module
    )?)?;

    module.add_class::<read_cursor::ByteStreamReadCursor>()?;

    module.add_function(wrap_pyfunction!(
        url_policy::select_response_origin,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        url_policy::normalize_api_url_prefix,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        url_policy::build_prefixed_api_url,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        url_policy::build_public_media_url,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        url_policy::nginx_accel_header_values,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(hls_state::admit_hls_claim, module)?)?;
    module.add_function(wrap_pyfunction!(hls_state::existing_hls_attempt, module)?)?;
    Ok(())
}
