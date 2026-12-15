use crate::errors::validation_error;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyInt, PyString};
use pyo3_stub_gen::derive::gen_stub_pyfunction;
use std::collections::{BTreeSet, HashMap};

fn optional_boolean(value: &Bound<'_, PyString>, key: &str) -> PyResult<Option<bool>> {
    if !value.is_truthy()? {
        return Ok(None);
    }
    let token = value.call_method0("lower")?;
    if token.eq("1")? || token.eq("true")? || token.eq("yes")? {
        return Ok(Some(true));
    }
    if token.eq("0")? || token.eq("false")? || token.eq("no")? {
        return Ok(Some(false));
    }
    Err(validation_error(format!("{key} must be true or false.")))
}

/// Validate typed dates and normalized filter texts in HTTP diagnostic order.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn validate_study_cohort_filters(
    dates: (Option<i32>, Option<i32>),
    has_report: &Bound<'_, PyString>,
    has_video: &Bound<'_, PyString>,
    limit: &Bound<'_, PyString>,
    default_limit: usize,
    maximum_limit: usize,
) -> PyResult<(Option<bool>, Option<bool>, usize)> {
    if matches!(dates, (Some(from), Some(to)) if to < from) {
        return Err(validation_error(
            "date_to must be greater than or equal to date_from.",
        ));
    }
    let has_report = optional_boolean(has_report, "has_report")?;
    let has_video = optional_boolean(has_video, "has_video")?;
    if !limit.is_truthy()? {
        return Ok((has_report, has_video, default_limit));
    }

    let py = limit.py();
    // Python's integer syntax, digit limit, and arbitrary precision are part of this API.
    let count = py
        .get_type_bound::<PyInt>()
        .call1((limit,))
        .map_err(|error| {
            if error.is_instance_of::<PyValueError>(py) {
                validation_error("limit must be an integer.")
            } else {
                error
            }
        })?;
    if count.lt(1)? || count.gt(maximum_limit)? {
        return Err(validation_error(format!(
            "limit must be between 1 and {maximum_limit}."
        )));
    }
    Ok((has_report, has_video, count.extract()?))
}

type StudyExaminationFacts = (String, Vec<i64>, Vec<i64>, Vec<String>, Vec<String>);
type MediaPosition = (usize, usize);
type StudyCaseProjection = (
    Vec<usize>,
    Vec<MediaPosition>,
    Vec<MediaPosition>,
    Vec<String>,
    Vec<String>,
    Vec<String>,
);

#[derive(Default)]
struct StudyCase<'a> {
    examinations: Vec<usize>,
    reports: Vec<(i64, MediaPosition)>,
    videos: Vec<(i64, MediaPosition)>,
    centers: BTreeSet<&'a str>,
    findings: BTreeSet<&'a str>,
    labels: BTreeSet<&'a str>,
}

impl StudyCase<'_> {
    fn project(mut self) -> StudyCaseProjection {
        self.reports.sort_by_key(|&(id, _)| id);
        self.videos.sort_by_key(|&(id, _)| id);
        (
            self.examinations,
            self.reports
                .into_iter()
                .map(|(_, position)| position)
                .collect(),
            self.videos
                .into_iter()
                .map(|(_, position)| position)
                .collect(),
            self.centers.into_iter().map(str::to_owned).collect(),
            self.findings.into_iter().map(str::to_owned).collect(),
            self.labels.into_iter().map(str::to_owned).collect(),
        )
    }
}

fn project_cases(
    rows: &[StudyExaminationFacts],
    annotations_by_video: &HashMap<i64, Vec<String>>,
    include_without_media: bool,
) -> Vec<StudyCaseProjection> {
    let mut patient_positions = HashMap::new();
    let mut cases = Vec::<StudyCase<'_>>::new();
    for (index, (patient, reports, videos, centers, findings)) in rows.iter().enumerate() {
        let group = *patient_positions
            .entry(patient.as_str())
            .or_insert_with(|| {
                cases.push(StudyCase::default());
                cases.len() - 1
            });
        let case = &mut cases[group];
        case.examinations.push(index);
        case.reports.extend(
            reports
                .iter()
                .enumerate()
                .map(|(position, &id)| (id, (index, position))),
        );
        for (position, &id) in videos.iter().enumerate() {
            case.videos.push((id, (index, position)));
            if let Some(labels) = annotations_by_video.get(&id) {
                case.labels.extend(labels.iter().map(String::as_str));
            }
        }
        case.centers.extend(centers.iter().map(String::as_str));
        case.findings.extend(findings.iter().map(String::as_str));
    }
    cases
        .into_iter()
        .filter(|case| include_without_media || !case.reports.is_empty() || !case.videos.is_empty())
        .map(StudyCase::project)
        .collect()
}

/// Group ordered examination facts and return stable media positions and case facets.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn project_study_cohort_cases(
    py: Python<'_>,
    rows: Vec<StudyExaminationFacts>,
    annotations_by_video: HashMap<i64, Vec<String>>,
    include_without_media: bool,
) -> PyResult<Vec<StudyCaseProjection>> {
    if rows.iter().any(|(patient, ..)| patient.is_empty()) {
        return Err(validation_error(
            "Study cohort examination must have a patient hash.",
        ));
    }
    Ok(
        py.allow_threads(move || {
            project_cases(&rows, &annotations_by_video, include_without_media)
        }),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cohort_projection_groups_by_first_encounter_and_sorts_case_facets() {
        let rows = vec![
            (
                "z".into(),
                vec![3, 2],
                vec![4],
                vec!["b".into()],
                vec!["a".into()],
            ),
            ("a".into(), vec![], vec![], vec![], vec![]),
            (
                "z".into(),
                vec![2],
                vec![1],
                vec!["a".into()],
                vec!["b".into(), "a".into()],
            ),
        ];
        let annotations = HashMap::from([(4, vec!["b".into(), "a".into()]), (1, vec!["a".into()])]);
        let projected = project_cases(&rows, &annotations, false);
        assert_eq!(
            projected,
            vec![(
                vec![0, 2],
                vec![(0, 1), (2, 0), (0, 0)],
                vec![(2, 0), (0, 0)],
                vec![String::from("a"), String::from("b")],
                vec![String::from("a"), String::from("b")],
                vec![String::from("a"), String::from("b")],
            )],
        );
        let projected = project_cases(&rows, &annotations, true);
        assert_eq!(projected[0].0, vec![0, 2]);
        assert_eq!(projected[1].0, vec![1]);
    }
}
