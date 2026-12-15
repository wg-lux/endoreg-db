use std::collections::HashMap;

use pyo3::prelude::*;
use pyo3_stub_gen::derive::gen_stub_pyfunction;

/// Return half-open frame rows per segment in input order.
/// Frame rows must be ordered by video and ordinal, as returned by the query.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn segment_annotation_frame_rows(
    py: Python<'_>,
    segments: Vec<(i128, i128, i128, i128)>,
    ordered_frames: Vec<(i128, i128, i128)>,
) -> Vec<(i128, Vec<(i128, i128)>)> {
    py.allow_threads(move || {
        let by_video: HashMap<_, _> = ordered_frames
            .chunk_by(|left, right| left.0 == right.0)
            .map(|frames| (frames[0].0, frames))
            .collect();
        segments
            .into_iter()
            .map(|(segment_id, video_id, start, end)| {
                let rows = by_video.get(&video_id).copied().unwrap_or_default();
                let start_index = rows.partition_point(|&(_, ordinal, _)| ordinal < start);
                let end_index = rows.partition_point(|&(_, ordinal, _)| ordinal < end);
                let frames = rows
                    .get(start_index..end_index)
                    .unwrap_or_default()
                    .iter()
                    .map(|&(_, ordinal, frame_id)| (frame_id, ordinal))
                    .collect();
                (segment_id, frames)
            })
            .collect()
    })
}
