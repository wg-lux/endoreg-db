//! Binary and plaintext file identity hashing and descriptor copies.

use endoreg_platform::duplicate_descriptor;

use pyo3::prelude::*;

pub(crate) mod binary_digest;
pub(crate) mod file_copy;
pub(crate) mod file_identity;
pub(crate) mod identity_encoding;
pub(crate) mod path_policy;
pub(crate) mod salt_validation;

/// Add this domain's functions and classes to the extension module.
pub(crate) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_class::<binary_digest::StreamingSha256>()?;
    module.add_function(wrap_pyfunction!(binary_digest::hmac_sha256_bytes, module)?)?;
    module.add_function(wrap_pyfunction!(binary_digest::hash_bytes_sha256, module)?)?;
    module.add_function(wrap_pyfunction!(
        binary_digest::uuid8_int_from_digest,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(file_copy::required_disk_capacity, module)?)?;
    module.add_function(wrap_pyfunction!(
        file_copy::copy_file_descriptor_to_path,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        file_identity::copy_snapshot_and_hash,
        module
    )?)?;
    module.add_class::<file_identity::BatchProcessor>()?;
    module.add_function(wrap_pyfunction!(
        file_identity::stable_file_identity,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        identity_encoding::encode_patient_identity,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        identity_encoding::encode_examination_identity,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        identity_encoding::encode_examiner_identity,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        identity_encoding::encode_patient_uuid_identity,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        identity_encoding::encode_hub_record_identity,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        identity_encoding::hash_legacy_identity,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        path_policy::sanitize_runtime_manifest_token,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        path_policy::normalize_relative_posix_path,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        salt_validation::validate_identity_salt_strength,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        identity_encoding::identity_reader_candidates,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        identity_encoding::unique_identity_reader,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        identity_encoding::validate_identity_rotation,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        identity_encoding::identity_rotation_rollback,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        identity_encoding::require_external_identity,
        module
    )?)?;
    Ok(())
}
