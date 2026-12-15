//! Validate the dataset service's active-learning results against the request.

use std::collections::{BTreeSet, HashMap, HashSet};
use std::ops::Bound::{Included, Unbounded};

use num_bigint::BigInt;
use pyo3::prelude::*;
use pyo3::types::PyList;
use pyo3_stub_gen::{
    derive::gen_stub_pyfunction,
    inventory,
    type_info::{ArgInfo, PyFunctionInfo},
    PyStubType, TypeInfo,
};

use crate::errors::validation_error;

const CONTRACT_MODULE: &str = "lx_dtypes.models.contracts.ai_dataset";

#[derive(FromPyObject, PartialEq, Eq)]
pub(crate) struct FrameCoordinates {
    sample_index: BigInt,
    video_id: BigInt,
    frame_number: BigInt,
}

impl PyStubType for FrameCoordinates {
    fn type_output() -> TypeInfo {
        TypeInfo::with_module(
            "lx_dtypes.models.contracts.ai_dataset.AIDataSetActiveLearningCandidateContract",
            CONTRACT_MODULE.into(),
        )
    }
}

pub(crate) struct CandidateFacts {
    coordinates: FrameCoordinates,
    frame_id: BigInt,
    timestamp: f64,
    probabilities: Py<PyList>,
    quality_score: f64,
}

impl<'py> FromPyObject<'py> for CandidateFacts {
    fn extract_bound(value: &Bound<'py, PyAny>) -> PyResult<Self> {
        Ok(Self {
            coordinates: value.extract()?,
            frame_id: value.getattr("frame_id")?.extract()?,
            timestamp: value.getattr("timestamp")?.extract()?,
            probabilities: value.getattr("probs")?.extract()?,
            quality_score: value.getattr("quality_score")?.extract()?,
        })
    }
}

impl PyStubType for CandidateFacts {
    fn type_output() -> TypeInfo {
        FrameCoordinates::type_output()
    }
}

impl CandidateFacts {
    fn matches(&self, py: Python<'_>, source: &Self) -> PyResult<bool> {
        Ok(self.coordinates == source.coordinates
            && self.frame_id == source.frame_id
            && self.timestamp == source.timestamp
            // Compare only selected vectors without duplicating the input matrix.
            && self.probabilities.bind(py).eq(source.probabilities.bind(py))?
            && self.quality_score == source.quality_score)
    }
}

struct SelectedFacts {
    candidate: CandidateFacts,
    segment_id: BigInt,
    quality_gate: f64,
    scores: [f64; 4],
}

impl<'py> FromPyObject<'py> for SelectedFacts {
    fn extract_bound(value: &Bound<'py, PyAny>) -> PyResult<Self> {
        Ok(Self {
            candidate: value.extract()?,
            segment_id: value.getattr("segment_id")?.extract()?,
            quality_gate: value.getattr("quality_gate")?.extract()?,
            scores: [
                value.getattr("uncertainty")?.extract()?,
                value.getattr("diversity")?.extract()?,
                value.getattr("rarity")?.extract()?,
                value.getattr("frame_score")?.extract()?,
            ],
        })
    }
}

#[derive(FromPyObject)]
pub(crate) struct SelectionFacts {
    candidate_count: BigInt,
    segment_count: BigInt,
    selected_sample_indices: Vec<BigInt>,
    selected_frame_ids: Vec<BigInt>,
    selected_candidates: Vec<SelectedFacts>,
}

impl PyStubType for SelectionFacts {
    fn type_output() -> TypeInfo {
        TypeInfo::with_module(
            "lx_dtypes.models.contracts.ai_dataset.AIDataSetActiveLearningSelectionContract",
            CONTRACT_MODULE.into(),
        )
    }
}

#[derive(FromPyObject)]
pub(crate) struct SelectionLimits {
    budget: BigInt,
    segment_gap_frames: BigInt,
    temporal_spacing_frames: BigInt,
    min_quality_score: f64,
    max_samples_per_segment: BigInt,
}

impl PyStubType for SelectionLimits {
    fn type_output() -> TypeInfo {
        TypeInfo::with_module(
            "lx_dtypes.models.contracts.ai_dataset.AIDataSetActiveLearningConfigContract",
            CONTRACT_MODULE.into(),
        )
    }
}

fn group_frames<'a>(
    frames: impl ExactSizeIterator<Item = &'a FrameCoordinates>,
    segment_gap_frames: &BigInt,
) -> (Vec<usize>, usize) {
    let mut segments = vec![0; frames.len()];
    let mut ordered: Vec<_> = frames.enumerate().collect();
    ordered.sort_unstable_by(|(left_index, left), (right_index, right)| {
        (
            &left.video_id,
            &left.frame_number,
            &left.sample_index,
            left_index,
        )
            .cmp(&(
                &right.video_id,
                &right.frame_number,
                &right.sample_index,
                right_index,
            ))
    });

    let mut segment_count = 0;
    let mut previous: Option<&FrameCoordinates> = None;
    for (position, frame) in ordered {
        if previous.is_none_or(|prior| {
            prior.video_id != frame.video_id
                || &frame.frame_number - &prior.frame_number > *segment_gap_frames
        }) {
            segment_count += 1;
        }
        segments[position] = segment_count - 1;
        previous = Some(frame);
    }
    (segments, segment_count)
}

inventory::submit! {
    PyFunctionInfo {
        name: "group_active_learning_frames",
        args: &[
            ArgInfo { name: "candidates", r#type: <Vec<FrameCoordinates> as PyStubType>::type_input },
            ArgInfo { name: "segment_gap_frames", r#type: || TypeInfo::builtin("int") },
        ],
        r#return: <Vec<usize> as PyStubType>::type_output,
        doc: "Group candidates by video and frame gaps, returning segment identifiers in input order.",
        signature: None,
        module: None,
    }
}

#[pyfunction]
pub(crate) fn group_active_learning_frames(
    py: Python<'_>,
    candidates: Vec<FrameCoordinates>,
    segment_gap_frames: BigInt,
) -> Vec<usize> {
    py.allow_threads(|| group_frames(candidates.iter(), &segment_gap_frames).0)
}

enum Rejection {
    Scope,
    SelectionIdentities,
    UnknownCandidate,
    CandidateMismatch,
    Scores,
    Quality,
    SamplingLimits,
}

impl Rejection {
    fn message(self) -> &'static str {
        match self {
            Self::Scope => "active learning result does not match the request scope.",
            Self::SelectionIdentities => {
                "active learning result identities are inconsistent or duplicated."
            }
            Self::UnknownCandidate => "active learning result contains an unknown candidate.",
            Self::CandidateMismatch => {
                "active learning result changed candidate identity or measurements."
            }
            Self::Scores => "active learning result scores must be finite and nonnegative.",
            Self::Quality => "active learning result violated the quality gate.",
            Self::SamplingLimits => "active learning result violated sampling limits.",
        }
    }
}

impl From<Rejection> for PyErr {
    fn from(error: Rejection) -> Self {
        validation_error(error.message())
    }
}

fn spacing_is_valid(frames: &BTreeSet<&BigInt>, frame: &BigInt, spacing: &BigInt) -> bool {
    // Either nearest neighbor can violate the strict minimum separation.
    frames
        .range::<BigInt, _>((Unbounded, Included(frame)))
        .next_back()
        .is_none_or(|previous| frame - *previous >= *spacing)
        && frames
            .range::<BigInt, _>((Included(frame), Unbounded))
            .next()
            .is_none_or(|next| *next - frame >= *spacing)
}

/// Validate request scope, selected identities and review sampling limits.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn validate_active_learning_selection(
    py: Python<'_>,
    candidates: Vec<CandidateFacts>,
    selection: SelectionFacts,
    config: SelectionLimits,
    matches_config: bool,
) -> PyResult<()> {
    let (segment_ids, segment_count) = py.allow_threads(|| {
        group_frames(
            candidates.iter().map(|candidate| &candidate.coordinates),
            &config.segment_gap_frames,
        )
    });
    let selected = &selection.selected_candidates;
    if !matches_config
        || selection.candidate_count != BigInt::from(candidates.len())
        || selection.segment_count != BigInt::from(segment_count)
        || BigInt::from(selected.len()) > config.budget
    {
        return Err(Rejection::Scope.into());
    }

    let mut observed_sample_indices = HashSet::with_capacity(selected.len());
    if selection.selected_sample_indices.len() != selected.len()
        || selection.selected_frame_ids.len() != selected.len()
        || selected.iter().enumerate().any(|(index, item)| {
            let sample_index = &item.candidate.coordinates.sample_index;
            !observed_sample_indices.insert(sample_index)
                || selection.selected_sample_indices.get(index) != Some(sample_index)
                || selection.selected_frame_ids.get(index) != Some(&item.candidate.frame_id)
        })
    {
        return Err(Rejection::SelectionIdentities.into());
    }

    let sources: HashMap<_, _> = candidates
        .iter()
        .zip(segment_ids)
        .map(|(candidate, segment_id)| {
            (&candidate.coordinates.sample_index, (candidate, segment_id))
        })
        .collect();
    let mut per_segment = HashMap::<usize, usize>::new();
    let mut frames_by_video = HashMap::<&BigInt, BTreeSet<&BigInt>>::new();
    for item in selected {
        let (candidate, segment_id) = sources
            .get(&item.candidate.coordinates.sample_index)
            .copied()
            .ok_or(Rejection::UnknownCandidate)?;
        if !item.candidate.matches(py, candidate)? || item.segment_id != BigInt::from(segment_id) {
            return Err(Rejection::CandidateMismatch.into());
        }
        if item
            .scores
            .into_iter()
            .chain([item.quality_gate])
            .any(|score| !score.is_finite() || score < 0.0)
        {
            return Err(Rejection::Scores.into());
        }
        if candidate.quality_score < config.min_quality_score
            || item.quality_gate <= 0.0
            || item.quality_gate != candidate.quality_score
        {
            return Err(Rejection::Quality.into());
        }

        let count = per_segment.entry(segment_id).or_default();
        *count += 1;
        let frames = frames_by_video
            .entry(&candidate.coordinates.video_id)
            .or_default();
        let frame = &candidate.coordinates.frame_number;
        if BigInt::from(*count) > config.max_samples_per_segment
            || !spacing_is_valid(frames, frame, &config.temporal_spacing_frames)
        {
            return Err(Rejection::SamplingLimits.into());
        }
        frames.insert(frame);
    }
    Ok(())
}

type PersistedReviewFrame = (i64, i64, Option<f64>, Option<i64>, bool, bool);

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn review_candidate_weight(
    py: Python<'_>,
    candidate: CandidateFacts,
    spacing: usize,
    labels: usize,
    persisted: PersistedReviewFrame,
) -> PyResult<f64> {
    let (video, frame, seconds, span, attached, direct) = persisted;
    if candidate.coordinates.video_id != BigInt::from(video)
        || candidate.coordinates.frame_number != BigInt::from(frame)
        || seconds != Some(candidate.timestamp)
    {
        return Err(validation_error(
            "Candidate is outside the dataset scope or differs from its persisted frame.",
        ));
    };
    if span.is_none() && !attached {
        return Err(validation_error(
            "Candidate frame is outside the selected dataset annotation scope.",
        ));
    }
    if candidate.probabilities.bind(py).len() != labels {
        return Err(validation_error(
            "Candidate probabilities must match the ordered model labelset.",
        ));
    }
    let spacing = spacing.max(1) as f64;
    Ok(match span {
        Some(length) if !direct => (spacing / spacing.max(length as f64)).sqrt(),
        _ => 1.0,
    })
}
