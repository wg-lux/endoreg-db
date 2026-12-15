use std::collections::HashSet;

use pyo3::prelude::*;
use pyo3_stub_gen::derive::gen_stub_pyfunction;

use crate::errors::NativeError;

/// Return indices ordered by character span, finding and assertion.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn select_report_finding_mentions(
    py: Python<'_>,
    candidates: Vec<(usize, usize, String, String)>,
) -> Vec<usize> {
    py.allow_threads(move || select_findings(&candidates))
}

fn select_findings(candidates: &[(usize, usize, String, String)]) -> Vec<usize> {
    let mut ordered: Vec<_> = candidates.iter().enumerate().collect();
    ordered.sort_by(|(_, left), (_, right)| {
        left.2
            .cmp(&right.2)
            .then(left.0.cmp(&right.0))
            .then(right.1.cmp(&left.1))
            .then(left.3.cmp(&right.3))
    });
    ordered.dedup_by(|(_, left), (_, right)| left == right);

    let mut furthest: Option<(&str, usize, usize)> = None;
    let mut selected = Vec::new();
    for (index, (start, end, finding, _)) in ordered {
        // Among earlier matches for this finding, only the one that reaches
        // furthest can cover this span. Equal spans keep differing assertions.
        if furthest.is_some_and(|(name, earlier_start, earlier_end)| {
            name == finding && earlier_end >= *end && (earlier_start, earlier_end) != (*start, *end)
        }) {
            continue;
        }
        furthest = Some((finding, *start, *end));
        selected.push(index);
    }
    selected.sort_unstable_by_key(|&index| &candidates[index]);
    selected
}

fn sentence_of(sentences: &[(usize, usize)], offset: usize) -> Result<usize, NativeError> {
    sentences
        .partition_point(|&(start, _)| start <= offset)
        .checked_sub(1)
        .filter(|&index| offset < sentences[index].1)
        .ok_or_else(|| {
            NativeError::validation("Mention lies outside the parsed report text".into())
        })
}

fn select_classifications(
    sentences: &[(usize, usize)],
    present_mentions: &[(usize, String)],
    candidates: &[(usize, usize, String, String, String)],
) -> Result<Vec<usize>, NativeError> {
    let mut present_sentences = HashSet::new();
    for (start, finding) in present_mentions {
        present_sentences.insert((sentence_of(sentences, *start)?, finding.as_str()));
    }

    let mut selected = Vec::new();
    for (index, (start, _, finding, _, _)) in candidates.iter().enumerate() {
        if present_sentences.contains(&(sentence_of(sentences, *start)?, finding.as_str())) {
            selected.push(index);
        }
    }
    selected.sort_by_key(|&index| &candidates[index]);
    selected.dedup_by(|left, right| candidates[*left] == candidates[*right]);
    Ok(selected)
}

/// Keep classifications associated with a present finding in the same sentence.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn select_report_classification_mentions(
    py: Python<'_>,
    sentences: Vec<(usize, usize)>,
    present_mentions: Vec<(usize, String)>,
    candidates: Vec<(usize, usize, String, String, String)>,
) -> PyResult<Vec<usize>> {
    py.allow_threads(move || select_classifications(&sentences, &present_mentions, &candidates))
        .map_err(Into::into)
}

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn matched_finding_labels(
    segments: HashSet<String>,
    frames: HashSet<String>,
    rules: Vec<(String, Vec<String>, String)>,
) -> Vec<(String, String)> {
    rules
        .into_iter()
        .filter_map(|(label, modes, finding)| {
            modes
                .iter()
                .any(|mode| match mode.as_str() {
                    "segment" => segments.contains(&label),
                    "frame" => frames.contains(&label),
                    _ => false,
                })
                .then_some((finding, label))
        })
        .collect()
}

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn finding_presence(statuses: HashSet<String>) -> &'static str {
    if statuses.len() == 1 && statuses.contains("present") {
        "present"
    } else if statuses.len() == 1 && statuses.contains("absent") {
        "absent"
    } else {
        "uncertain"
    }
}
