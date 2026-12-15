use std::collections::{BTreeMap, HashMap, HashSet};

use crate::errors::NativeError;
use crate::media::frame_intervals::append_sorted_frame_interval;
use pyo3::prelude::*;
use pyo3_stub_gen::derive::{gen_stub_pyclass, gen_stub_pyfunction, gen_stub_pymethods};

fn distinct_frames(buckets: &HashMap<i128, HashSet<i128>>) -> HashSet<i128> {
    buckets.values().flatten().copied().collect()
}

/// Return annotation, segment and merged distinct frame counts, plus the
/// merged frame count per nonempty label bucket.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn summarize_dataset_frame_buckets(
    py: Python<'_>,
    mut annotation_buckets: HashMap<i128, HashSet<i128>>,
    segment_buckets: HashMap<i128, HashSet<i128>>,
) -> (usize, usize, usize, HashMap<i128, usize>) {
    py.allow_threads(move || {
        let annotated_frames = distinct_frames(&annotation_buckets);
        let segment_frames = distinct_frames(&segment_buckets);
        let merged_frame_count = annotated_frames.union(&segment_frames).count();

        for (label_id, frames) in segment_buckets {
            annotation_buckets
                .entry(label_id)
                .or_default()
                .extend(frames);
        }
        let merged_label_counts = annotation_buckets
            .into_iter()
            .filter(|(_, frames)| !frames.is_empty())
            .map(|(label_id, frames)| (label_id, frames.len()))
            .collect();
        (
            annotated_frames.len(),
            segment_frames.len(),
            merged_frame_count,
            merged_label_counts,
        )
    })
}

struct VideoFrameRanges {
    low: i128,
    high: i128,
    by_bucket: HashMap<usize, Vec<(i128, i128)>>,
}

/// Request-local segment coverage for SQL-ordered segment and frame batches.
#[gen_stub_pyclass]
#[pyclass]
#[derive(Default)]
pub(crate) struct SegmentFrameBucketPlan {
    videos: BTreeMap<i128, VideoFrameRanges>,
    label_positions: HashMap<i128, usize>,
    buckets: Vec<(i128, HashSet<i128>)>,
}

#[gen_stub_pymethods]
#[pymethods]
impl SegmentFrameBucketPlan {
    #[new]
    fn new() -> Self {
        Self::default()
    }

    /// Add rows ordered by video and segment start, as returned by the database.
    fn add_segments(&mut self, py: Python<'_>, segments: Vec<(i128, i128, i128, i128)>) {
        py.allow_threads(move || {
            for (video_id, label_id, start, end) in segments {
                if start >= end {
                    continue;
                }
                let bucket = *self.label_positions.entry(label_id).or_insert_with(|| {
                    let position = self.buckets.len();
                    self.buckets.push((label_id, HashSet::new()));
                    position
                });
                let video = self
                    .videos
                    .entry(video_id)
                    .or_insert_with(|| VideoFrameRanges {
                        low: start,
                        high: end,
                        by_bucket: HashMap::new(),
                    });
                video.low = video.low.min(start);
                video.high = video.high.max(end);
                append_sorted_frame_interval(
                    video.by_bucket.entry(bucket).or_default(),
                    start,
                    end,
                );
            }
        });
    }

    /// One inclusive lower and exclusive upper frame-query bound for each video.
    fn query_bounds(&self) -> Vec<(i128, i128, i128)> {
        self.videos
            .iter()
            .map(|(&video_id, ranges)| (video_id, ranges.low, ranges.high))
            .collect()
    }

    /// Accept an ordered batch of (frame number, frame identity) rows for the video.
    fn add_video_frames(
        &mut self,
        py: Python<'_>,
        video_id: i128,
        frames: Vec<(i128, i128)>,
    ) -> PyResult<()> {
        let video = self.videos.get(&video_id).ok_or_else(|| {
            NativeError::validation("Video does not have a segment frame bucket query.".into())
        })?;
        let (Some(&(first, _)), Some(&(last, _))) = (frames.first(), frames.last()) else {
            return Ok(());
        };
        py.allow_threads(|| {
            for (&bucket, ranges) in &video.by_bucket {
                let first_range = ranges.partition_point(|&(_, end)| end <= first);
                for &(start, end) in &ranges[first_range..] {
                    if start > last {
                        break;
                    }
                    let left = frames.partition_point(|&(number, _)| number < start);
                    let right = frames.partition_point(|&(number, _)| number < end);
                    self.buckets[bucket]
                        .1
                        .extend(frames[left..right].iter().map(|&(_, frame_id)| frame_id));
                }
            }
        });
        Ok(())
    }

    /// Return frame identities in order of each label's first admitted segment.
    fn take_nonempty_buckets(&mut self) -> Vec<(i128, HashSet<i128>)> {
        self.videos.clear();
        self.label_positions.clear();
        self.buckets
            .drain(..)
            .filter(|(_, ids)| !ids.is_empty())
            .collect()
    }
}
