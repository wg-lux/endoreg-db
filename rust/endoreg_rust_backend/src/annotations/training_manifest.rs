use std::collections::HashMap;

use pyo3::exceptions::PyIndexError;
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedBytes;
use pyo3::types::PyBytes;
use pyo3_stub_gen::derive::gen_stub_pyfunction;

/// Compute per-label frequencies in sample order, excluding unknown labels.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn training_label_frequencies(
    py: Python<'_>,
    label_count: usize,
    samples: Vec<(Vec<f64>, Vec<i8>)>,
) -> PyResult<Vec<f64>> {
    py.detach(move || {
        let mut totals = vec![(0.0, 0.0); label_count];
        for (values, masks) in samples {
            for (index, (value, mask)) in values.into_iter().zip(masks).enumerate() {
                if mask != 0 {
                    let (positive, known) = totals.get_mut(index).ok_or(())?;
                    *positive += value;
                    *known += 1.0;
                }
            }
        }
        Ok(totals
            .into_iter()
            .map(|(positive, known)| if known > 0.0 { positive / known } else { 0.0 })
            .collect())
    })
    .map_err(|()| PyIndexError::new_err("list index out of range"))
}

struct VideoFrameProjection {
    uuid: PyBackedBytes,
    frame_numbers: Vec<i128>,
    processed: bool,
}

type FrameProvenanceProjection = (
    Vec<i128>,
    Vec<i128>,
    Vec<(Py<PyBytes>, Vec<i128>, &'static str)>,
    &'static str,
);

/// Project frame identities and source kinds without reordering manifest rows.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn project_training_frame_provenance(
    py: Python<'_>,
    frames: Vec<(Option<i128>, i128, PyBackedBytes, bool)>,
) -> FrameProvenanceProjection {
    let (frame_ids, frame_numbers, videos) = py.detach(move || {
        let mut frame_ids = Vec::with_capacity(frames.len());
        let mut frame_numbers = Vec::with_capacity(frames.len());
        let mut videos = Vec::<VideoFrameProjection>::new();
        let mut positions = HashMap::<Vec<u8>, usize>::new();
        for (frame_id, frame_number, uuid, processed) in frames {
            frame_ids.extend(frame_id);
            frame_numbers.push(frame_number);
            if let Some(&position) = positions.get(uuid.as_ref()) {
                let video = &mut videos[position];
                video.frame_numbers.push(frame_number);
                video.processed = processed;
            } else {
                positions.insert(uuid.to_vec(), videos.len());
                videos.push(VideoFrameProjection {
                    uuid,
                    frame_numbers: vec![frame_number],
                    processed,
                });
            }
        }
        (frame_ids, frame_numbers, videos)
    });

    let source_kind = if !videos.is_empty() && videos.iter().all(|video| video.processed) {
        "processed"
    } else {
        "mixed_or_frame_cache"
    };
    let videos = videos
        .into_iter()
        .map(|video| {
            let source = if video.processed {
                "processed"
            } else {
                "extracted_frame_cache"
            };
            (
                PyBytes::new(py, &video.uuid).unbind(),
                video.frame_numbers,
                source,
            )
        })
        .collect();
    (frame_ids, frame_numbers, videos, source_kind)
}
