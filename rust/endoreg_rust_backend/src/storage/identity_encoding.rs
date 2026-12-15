//! Persisted compact JSON string tuples for local identity and hub pseudonyms.

use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyString};
use pyo3_stub_gen::derive::gen_stub_pyfunction;

use crate::errors::validation_error;
use crate::storage::binary_digest::hash_bytes_sha256;

const HEX: &[u8; 16] = b"0123456789abcdef";

fn append_json_string(payload: &mut Vec<u8>, utf8: &[u8]) {
    payload.push(b'"');
    for &byte in utf8 {
        match byte {
            b'"' | b'\\' => payload.extend_from_slice(&[b'\\', byte]),
            8 => payload.extend_from_slice(b"\\b"),
            9 => payload.extend_from_slice(b"\\t"),
            10 => payload.extend_from_slice(b"\\n"),
            12 => payload.extend_from_slice(b"\\f"),
            13 => payload.extend_from_slice(b"\\r"),
            0..=31 => {
                payload.extend_from_slice(b"\\u00");
                payload.push(HEX[usize::from(byte >> 4)]);
                payload.push(HEX[usize::from(byte & 15)]);
            }
            _ => payload.push(byte),
        }
    }
    payload.push(b'"');
}

fn encode_tuple<'py>(
    py: Python<'py>,
    domain: &[u8],
    fields: &[&Bound<'py, PyString>],
) -> PyResult<Bound<'py, PyBytes>> {
    let mut payload = vec![b'['];
    append_json_string(&mut payload, domain);
    let str_type = py.get_type_bound::<PyString>();
    for &field in fields {
        // Encode surrogates losslessly until the complete tuple is assembled,
        // so UTF-8 validation can report the original position within the tuple.
        let utf8 = str_type
            .call_method1("encode", (field, "utf-8", "surrogatepass"))?
            .downcast_into::<PyBytes>()?;
        payload.push(b',');
        append_json_string(&mut payload, utf8.as_bytes());
    }
    payload.push(b']');
    let value = PyBytes::new_bound(py, &payload);
    if std::str::from_utf8(&payload).is_ok() {
        return Ok(value);
    }
    Ok(value
        .call_method1("decode", ("utf-8", "surrogatepass"))?
        .call_method1("encode", ("utf-8",))?
        .downcast_into::<PyBytes>()?)
}

fn trim<'py>(text: &Bound<'py, PyString>) -> PyResult<Bound<'py, PyString>> {
    Ok(text.call_method0("strip")?.downcast_into::<PyString>()?)
}

/// Encode the existing patient tuple with clinical calendar date and exact Unicode.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn encode_patient_identity<'py>(
    first_name: &Bound<'py, PyString>,
    last_name: &Bound<'py, PyString>,
    birthday: &Bound<'py, PyString>,
    center_key: &Bound<'py, PyString>,
) -> PyResult<Bound<'py, PyBytes>> {
    encode_tuple(
        first_name.py(),
        b"patient-identity-v1",
        &[
            &trim(first_name)?,
            &trim(last_name)?,
            birthday,
            &trim(center_key)?,
        ],
    )
}

/// Encode the existing examination tuple after date and center resolution.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn encode_examination_identity<'py>(
    patient_fingerprint: &Bound<'py, PyString>,
    examination_date: &Bound<'py, PyString>,
    center_key: &Bound<'py, PyString>,
) -> PyResult<Bound<'py, PyBytes>> {
    encode_tuple(
        patient_fingerprint.py(),
        b"patient-examination-v1",
        &[patient_fingerprint, examination_date, center_key],
    )
}

/// Encode normalized or historical examiner fields exactly as supplied.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn encode_examiner_identity<'py>(
    first_name: &Bound<'py, PyString>,
    last_name: &Bound<'py, PyString>,
    center_identifier: &Bound<'py, PyString>,
) -> PyResult<Bound<'py, PyBytes>> {
    encode_tuple(
        first_name.py(),
        b"examiner-identity-v1",
        &[first_name, last_name, center_identifier],
    )
}

/// Validate and encode the center-scoped patient UUID input.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn encode_patient_uuid_identity<'py>(
    patient_hash: &Bound<'py, PyString>,
    center_key: &Bound<'py, PyString>,
) -> PyResult<Bound<'py, PyBytes>> {
    if !trim(patient_hash)?.is_truthy()? {
        return Err(validation_error(
            "Patient hash is required for UUID generation",
        ));
    }
    let center = trim(center_key)?;
    if !center.is_truthy()? {
        return Err(validation_error(
            "Patient UUID generation requires a center key",
        ));
    }
    encode_tuple(
        patient_hash.py(),
        b"center-patient-uuid-v1",
        &[&center, patient_hash],
    )
}

/// Validate and encode the hub-scoped pseudonym input.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn encode_hub_record_identity<'py>(
    kind: &Bound<'py, PyString>,
    record_uuid: &Bound<'py, PyString>,
    hub_node_key: &Bound<'py, PyString>,
) -> PyResult<Bound<'py, PyBytes>> {
    let hub = trim(hub_node_key)?;
    if !hub.is_truthy()? {
        return Err(validation_error(
            "Hub record pseudonyms require the target hub node key",
        ));
    }
    encode_tuple(
        kind.py(),
        b"hub-record-pseudonym-v1",
        &[kind, record_uuid, &hub],
    )
}

/// Calculate the historical concatenated digest for enrolled identity recovery.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn hash_legacy_identity<'py>(
    first_name: &Bound<'py, PyString>,
    last_name: &Bound<'py, PyString>,
    birthday: &Bound<'py, PyString>,
    center: &Bound<'py, PyString>,
    examination_date: &Bound<'py, PyString>,
    salt: &Bound<'py, PyBytes>,
    double_hash: bool,
) -> PyResult<String> {
    let py = first_name.py();
    let identity = PyString::new_bound(py, "")
        .call_method1(
            "join",
            ((
                first_name,
                last_name,
                birthday,
                center,
                birthday,
                examination_date,
            ),),
        )?
        .call_method1("encode", ("utf-8",))?
        .downcast_into::<PyBytes>()?;
    let payload = [identity.as_bytes(), salt.as_bytes()].concat();
    let digest = hash_bytes_sha256(PyBytes::new_bound(py, &payload).as_any())?;
    if double_hash {
        hash_bytes_sha256(PyBytes::new_bound(py, digest.as_bytes()).as_any())
    } else {
        Ok(digest)
    }
}

/// Only the offline legacy inventory admits a SHA-256 digest of a modern hash.
#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn identity_reader_candidates(
    readers: Vec<(String, String)>,
    legacy_inventory: bool,
) -> Vec<(String, usize, bool)> {
    let mut candidates = Vec::with_capacity(readers.len() * if legacy_inventory { 3 } else { 2 });
    for (index, (legacy, modern)) in readers.into_iter().enumerate() {
        candidates.push((legacy, index, false));
        if legacy_inventory {
            candidates.push((endoreg_crypto::sha256_hex(modern.as_bytes()), index, false));
        }
        candidates.push((modern, index, true));
    }
    candidates
}

type StoredIdentityHash = Option<String>;

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn unique_identity_reader(
    candidates: Vec<(String, usize, bool)>,
    examiner: bool,
    stored: StoredIdentityHash,
) -> PyResult<usize> {
    let mut matching = candidates
        .iter()
        .filter(|(hash, _, _)| Some(hash.as_str()) == stored.as_deref())
        .map(|row| row.1);
    if let Some(index) = matching.next() {
        if matching.all(|other| other == index) {
            return Ok(index);
        }
    }
    Err(validation_error(if examiner {
        "Examiner requires reviewed original names matching its stored hash"
    } else {
        "Source does not uniquely authenticate the stored patient hash"
    }))
}

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn validate_identity_rotation(
    apply: bool,
    partial: bool,
    compromised: bool,
    configured: bool,
    expected: (bool, bool),
) -> PyResult<()> {
    let error = match () {
        _ if partial && (!apply || compromised) => {
            "Partial migration requires apply and is forbidden in compromised mode"
        }
        _ if !configured => "An identity salt manifest must be explicitly configured",
        _ if compromised && !expected.0 => {
            "Compromised recovery requires an expected active fingerprint"
        }
        _ if expected.0 && !expected.1 => {
            "Active identity salt does not match the expected generation"
        }
        _ => return Ok(()),
    };
    Err(validation_error(error))
}

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn identity_rotation_rollback(
    apply: bool,
    partial: bool,
    blocked: usize,
    failures: usize,
    pending: usize,
) -> bool {
    apply && !partial && (blocked != 0 || failures != 0 || pending != 0)
}

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn require_external_identity(
    patient: (bool, bool, bool, bool),
    exam: (bool, bool, bool),
) -> PyResult<()> {
    if patient != (true, true, true, true) || (exam.0 && !(exam.1 && exam.2)) {
        return Err(validation_error(
            "External patient identity links are inconsistent",
        ));
    }
    Ok(())
}
