use crate::errors::NativeError;
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedBytes;
use pyo3_stub_gen::derive::gen_stub_pyfunction;
use std::collections::{BTreeMap, HashMap, HashSet};

type SapIshRowFacts<Bytes> = (
    Option<Bytes>,
    Option<Bytes>,
    Option<Bytes>,
    String,
    bool,
    String,
    Bytes,
    usize,
);
type SapIshDropGroup = (Vec<usize>, Vec<usize>, usize);
type SapIshDropPlan = Vec<SapIshDropGroup>;

fn plan_group<Bytes: AsRef<[u8]>>(
    rows: &[SapIshRowFacts<Bytes>],
    related: Vec<usize>,
    anchor_ranks: &HashMap<&str, usize>,
    text_document_types: &[String],
) -> Result<SapIshDropGroup, NativeError> {
    let anchor = related
        .iter()
        .copied()
        .min_by_key(|&index| {
            let (_, _, _, kind, _, timestamp, source, line) = &rows[index];
            let rank = anchor_ranks
                .get(kind.as_str())
                .copied()
                .unwrap_or(anchor_ranks.len());
            (rank, timestamp.as_str(), source.as_ref(), *line)
        })
        .ok_or_else(|| NativeError::invariant("SAP IS-H row group is empty".into()))?;
    let mut primary: Vec<_> = related
        .iter()
        .copied()
        .filter(|&index| {
            let (_, _, _, kind, has_text, ..) = &rows[index];
            *has_text && text_document_types.contains(kind)
        })
        .collect();
    if primary.is_empty() {
        primary.push(anchor);
    }
    Ok((related, primary, anchor))
}

fn plan_rows<Bytes: AsRef<[u8]>>(
    rows: &[SapIshRowFacts<Bytes>],
    anchor_document_types: &[String],
    text_document_types: &[String],
) -> Result<SapIshDropPlan, NativeError> {
    let anchor_ranks = anchor_document_types
        .iter()
        .enumerate()
        .map(|(rank, kind)| (kind.as_str(), rank))
        .collect();
    let mut cases = BTreeMap::<(&[u8], &[u8]), Vec<usize>>::new();
    let mut patients = BTreeMap::<&[u8], Vec<usize>>::new();
    let mut patients_with_cases = HashSet::new();
    for (index, (patient, case, source_patient, ..)) in rows.iter().enumerate() {
        if let (Some(patient), Some(case)) = (patient, case) {
            cases
                .entry((patient.as_ref(), case.as_ref()))
                .or_default()
                .push(index);
            patients_with_cases.insert(patient.as_ref());
        } else if let Some(patient) = patient.as_ref().or(source_patient.as_ref()) {
            patients.entry(patient.as_ref()).or_default().push(index);
        }
    }

    let mut groups = Vec::new();
    for ((patient, _), mut related) in cases {
        if let Some(patient_rows) = patients.get(patient) {
            related.extend(patient_rows);
        }
        groups.push(plan_group(
            rows,
            related,
            &anchor_ranks,
            text_document_types,
        )?);
    }
    for (patient, related) in patients {
        if !patients_with_cases.contains(patient) {
            groups.push(plan_group(rows, related, &anchor_ranks, &[])?);
        }
    }
    Ok(groups)
}

/// Group ordered SAP IS-H rows and select carrier and summary anchor indices.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn plan_sap_ish_drop_rows(
    py: Python<'_>,
    rows: Vec<SapIshRowFacts<PyBackedBytes>>,
    anchor_document_types: Vec<String>,
    text_document_types: Vec<String>,
) -> PyResult<SapIshDropPlan> {
    py.allow_threads(move || plan_rows(&rows, &anchor_document_types, &text_document_types))
        .map_err(Into::into)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn case_order_and_text_carrier_order_are_independent_of_anchor_order() {
        let missing = "9999-12-31T23:59:59.999999";
        let row = |patient, case, kind: &str, has_text, time: &str, source, line| {
            (
                patient,
                case,
                None,
                kind.into(),
                has_text,
                time.into(),
                source,
                line,
            )
        };
        let rows = vec![
            row(Some(b"2"), Some(b"1"), "labor", false, missing, b"z", 2),
            row(Some(b"1"), None, "patienten", false, missing, b"z", 3),
            row(Some(b"1"), Some(b"2"), "briefe", true, missing, b"b", 4),
            row(Some(b"1"), Some(b"2"), "briefe", true, missing, b"a", 5),
            row(Some(b"1"), Some(b"2"), "briefe", true, missing, b"a", 4),
            row(Some(b"1"), Some(b"2"), "briefe", true, missing, b"a", 4),
            row(Some(b"1"), Some(b"1"), "labor", false, missing, b"a", 4),
            row(Some(b"0"), None, "briefe", true, missing, b"a", 4),
            row(Some(b"0"), None, "labor", false, "2000", b"a", 4),
            row(None, None, "labor", false, missing, b"a", 4),
        ];
        let cases = plan_rows(
            &rows,
            &["briefe".into(), "labor".into(), "patienten".into()],
            &["briefe".into()],
        )
        .unwrap();

        assert_eq!(
            cases,
            vec![
                (vec![6, 1], vec![6], 6),
                (vec![2, 3, 4, 5, 1], vec![2, 3, 4, 5], 4),
                (vec![0], vec![0], 0),
                (vec![7, 8], vec![7], 7),
            ]
        );
    }
}

/// Choose the earliest clinical row per resolved patient and case, retaining input order on ties.
#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn sap_case_start_indices(rows: Vec<(i64, String, i64)>) -> Vec<usize> {
    let mut starts: HashMap<(i64, &str), usize> = HashMap::new();
    for (index, (patient, case, time)) in rows.iter().enumerate() {
        let first = starts.entry((*patient, case.as_str())).or_insert(index);
        if *time < rows[*first].2 {
            *first = index;
        }
    }
    rows.iter()
        .enumerate()
        .map(|(index, (patient, case, _))| {
            starts
                .get(&(*patient, case.as_str()))
                .copied()
                .unwrap_or(index)
        })
        .collect()
}
