use crate::errors::NativeError;
use pyo3::prelude::*;
use pyo3_stub_gen::derive::gen_stub_pyfunction;

pub(crate) fn append_sorted_frame_interval(
    intervals: &mut Vec<(i128, i128)>,
    start: i128,
    end: i128,
) {
    match intervals.last_mut() {
        Some((_, previous_end)) if start <= *previous_end => {
            *previous_end = (*previous_end).max(end);
        }
        _ => intervals.push((start, end)),
    }
}

fn merge_sorted_intervals(intervals: &[(i128, i128)]) -> Vec<(i128, i128)> {
    let mut merged = Vec::new();
    for &(start, end) in intervals {
        append_sorted_frame_interval(&mut merged, start, end);
    }
    merged
}

type SortedAndMerged = (Vec<(i128, i128)>, Vec<(i128, i128)>);

/// Return the sorted input and the union of overlapping or adjacent frame ranges.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn merge_frame_intervals(
    py: Python<'_>,
    mut intervals: Vec<(i128, i128)>,
) -> SortedAndMerged {
    py.detach(move || {
        intervals.sort_unstable();
        let merged = merge_sorted_intervals(&intervals);
        (intervals, merged)
    })
}

/// Build the FFmpeg filter for normalized, half-open frame ranges.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn build_blackening_filter_expression(
    py: Python<'_>,
    intervals: Vec<(i128, i128)>,
) -> String {
    py.detach(move || {
        let mut filter = String::from("drawbox=x=0:y=0:w=iw:h=ih:color=black:t=fill:enable='");
        for (index, (start, end)) in intervals.into_iter().enumerate() {
            if index > 0 {
                filter.push('+');
            }
            filter.push_str(&format!(r"(gte(n\,{start})*lt(n\,{end}))"));
        }
        filter.push('\'');
        filter
    })
}

fn group_frame_runs(frame_numbers: &[i128]) -> Result<Vec<(i128, i128)>, NativeError> {
    let Some((&first, rest)) = frame_numbers.split_first() else {
        return Err(NativeError::timeline(
            "At least one frame number is required".into(),
        ));
    };
    if first < 0 {
        return Err(NativeError::timeline(
            "Frame numbers must be zero-based and non-negative".into(),
        ));
    }

    let mut runs = Vec::new();
    let (mut start, mut end) = (first, first);
    for &number in rest {
        if number <= end {
            return Err(NativeError::timeline(
                "Frame numbers must be strictly ascending and unique".into(),
            ));
        }
        if end.checked_add(1) != Some(number) {
            runs.push((start, end));
            start = number;
        }
        end = number;
    }
    runs.push((start, end));
    Ok(runs)
}

/// Collapse strictly ascending decode indices into inclusive runs.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn selected_frame_runs(
    py: Python<'_>,
    frame_numbers: Vec<i128>,
) -> PyResult<Vec<(i128, i128)>> {
    py.detach(move || group_frame_runs(&frame_numbers))
        .map_err(Into::into)
}

/// Build the FFmpeg filter for inclusive decode-index runs.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn selected_frame_select_expression(
    py: Python<'_>,
    runs: Vec<(i128, i128)>,
) -> PyResult<String> {
    if runs.is_empty() {
        return Err(NativeError::timeline("At least one frame run is required".into()).into());
    }
    Ok(py.detach(move || {
        runs.into_iter()
            .map(|(start, end)| {
                if start == end {
                    format!("eq(n,{start})")
                } else {
                    format!("between(n,{start},{end})")
                }
            })
            .collect::<Vec<_>>()
            .join("+")
    }))
}
