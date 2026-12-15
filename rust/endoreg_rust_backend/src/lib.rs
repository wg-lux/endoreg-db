//! Native primitives for endoreg-db. Domain folders mirror the Python packages
//! under endoreg_db/services and endoreg_db/utils that consume them.

// Production code reports failures through crate::errors; a panic would reach
// Python as PanicException, a BaseException that `except Exception` misses.
#![cfg_attr(
    not(test),
    deny(
        clippy::unwrap_used,
        clippy::expect_used,
        clippy::panic,
        clippy::unreachable,
        clippy::todo,
        clippy::unimplemented
    )
)]

// Crate infrastructure.
mod capabilities;
mod errors;
mod state_token;
mod stubs;

// Domains.
mod annotations;
mod authz;
mod clinical_lifecycle;
mod electrical;
mod encryption;
mod hub;
mod imports;
mod interoperability;
mod laboratory;
mod media;
mod patient_identity;
mod recovery;
mod reports;
mod runtime;
mod storage;
mod streaming;
mod video_files;
mod video_storage;

use pyo3::prelude::*;

pub use stubs::stub_info;

/// Python module entry point; each domain registers its own bindings.
#[pymodule]
fn endoreg_rust_backend(module: &Bound<'_, PyModule>) -> PyResult<()> {
    errors::register(module)?;
    module.add_function(wrap_pyfunction!(capabilities::native_capabilities, module)?)?;

    annotations::register(module)?;
    authz::register(module)?;
    clinical_lifecycle::register(module)?;
    electrical::register(module)?;
    encryption::register(module)?;
    hub::register(module)?;
    imports::register(module)?;
    interoperability::register(module)?;
    laboratory::register(module)?;
    media::register(module)?;
    patient_identity::register(module)?;
    recovery::register(module)?;
    reports::register(module)?;
    runtime::register(module)?;
    storage::register(module)?;
    streaming::register(module)?;
    video_files::register(module)?;
    video_storage::register(module)?;
    Ok(())
}
