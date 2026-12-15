//! LXENC format, authenticated range decryption and encryption probe; mirrors endoreg_db/utils/encryption.

use pyo3::prelude::*;

pub(crate) mod format;
pub(crate) mod keyring_file;
pub(crate) mod range;
pub(crate) mod status;
pub(crate) mod stream_records;

/// Add this domain's functions and classes to the extension module.
pub(crate) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(
        format::resolve_encrypted_file_master_key,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        format::serialize_encrypted_header,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        format::encrypted_header_byte_length,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(format::encrypted_master_key_id, module)?)?;
    module.add_function(wrap_pyfunction!(
        format::wrap_encrypted_file_data_key,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        format::unwrap_encrypted_file_data_key,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(format::decrypt_encrypted_chunk, module)?)?;
    module.add_function(wrap_pyfunction!(format::encrypt_encrypted_chunk, module)?)?;
    module.add_function(wrap_pyfunction!(format::parse_encrypted_header, module)?)?;
    module.add_function(wrap_pyfunction!(
        format::parse_encrypted_header_metadata,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(format::encrypted_chunk_context, module)?)?;

    module.add_function(wrap_pyfunction!(
        keyring_file::read_private_keyring_file,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        keyring_file::read_hub_envelope_recipient_key,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        keyring_file::validate_keyring_secret_line,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        keyring_file::decode_keyring_secret_line,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        keyring_file::validate_keyring_salt_material,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        keyring_file::validate_keyring_signing_key,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        keyring_file::decode_keyring_master_key,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        keyring_file::validate_keyring_manifest_policy,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        keyring_file::keyring_material_is_unique,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        keyring_file::validate_identity_keyring_delivery,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        keyring_file::validate_identity_keyring_binding,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(range::encrypted_payload_geometry, module)?)?;
    module.add_function(wrap_pyfunction!(
        range::validate_encrypted_partial_record,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(range::encrypted_record_geometry, module)?)?;
    module.add_function(wrap_pyfunction!(
        range::decrypt_encrypted_file_range,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(status::encryption_status, module)?)?;
    module.add_function(wrap_pyfunction!(status::is_lx_encrypted_file, module)?)?;

    module.add_class::<stream_records::EncryptedChunkWriteCursor>()?;
    module.add_class::<stream_records::EncryptedChunkReadCursor>()?;
    Ok(())
}
