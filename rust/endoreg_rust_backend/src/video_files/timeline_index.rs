use crate::errors::{timeline_error, NativeError};
use crate::stubs::{annotation, parameter, FUNCTION_STUB};
use num_bigint::{BigInt, Sign};
use num_traits::FromPrimitive;
use pyo3::exceptions::{PyOverflowError, PyValueError};
use pyo3::types::{PyBool, PyFloat, PyInt};
use pyo3::{prelude::*, Borrowed, IntoPyObjectExt};
use pyo3_stub_gen::{
    derive::{gen_stub_pyclass, gen_stub_pyfunction, gen_stub_pymethods},
    inventory,
    type_info::PyFunctionInfo,
    TypeInfo,
};
use std::{cmp::Ordering, collections::BTreeMap};

/// Absolute tolerance for a persisted exclusive terminal boundary.
const TERMINAL_TOLERANCE_SECONDS: f64 = 1e-9;
const MISSING_RATE: &str = "FPS must be set and greater than zero.";
const UNPERSISTED_TIME: &str = "VFR timestamp conversion requires persisted frame PTS.";

fn validated_timestamp(value: f64, field_name: &str) -> Result<f64, NativeError> {
    if !value.is_finite() || value < 0.0 {
        return Err(NativeError::timeline(format!(
            "{field_name} must be finite and non-negative."
        )));
    }
    Ok(value)
}

fn is_terminal(timestamp: f64, end: f64) -> bool {
    (timestamp - end).abs() <= TERMINAL_TOLERANCE_SECONDS
}

fn compare_nearby_frames<N: Ord>(left: (&N, f64), right: (&N, f64), target: f64) -> Ordering {
    (left.1 - target)
        .abs()
        .total_cmp(&(right.1 - target).abs())
        .then(left.0.cmp(right.0))
}

fn rounded_constant_rate_frame(relative_seconds: f64, rate: f64) -> f64 {
    (relative_seconds * rate + 0.5).floor()
}

fn missing_frame_timestamp(frame_number: impl std::fmt::Display) -> NativeError {
    NativeError::timeline(format!(
        "Frame {frame_number} has no persisted PTS for a VFR timeline."
    ))
}

enum PersistedBoundsViolation {
    PrecedesOrigin,
    TerminalDisagrees,
    DisplayReachesEnd,
}

fn validate_persisted_bounds(
    timestamp: f64,
    origin: f64,
    end: Option<f64>,
    is_terminal_frame: bool,
) -> Result<(), PersistedBoundsViolation> {
    use PersistedBoundsViolation::*;
    if timestamp < origin {
        return Err(PrecedesOrigin);
    }
    if let Some(end) = end {
        if is_terminal_frame && !is_terminal(timestamp, end) {
            return Err(TerminalDisagrees);
        }
        if !is_terminal_frame && timestamp >= end {
            return Err(DisplayReachesEnd);
        }
    }
    Ok(())
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn validate_timeline_timestamp(timestamp: f64, field_name: &str) -> PyResult<f64> {
    Ok(validated_timestamp(timestamp, field_name)?)
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn validate_timeline_frame_bounds(
    timestamp: f64,
    origin: f64,
    terminal_boundary: (Option<f64>, bool),
) -> PyResult<f64> {
    use PersistedBoundsViolation::*;
    let (end, is_terminal_frame) = terminal_boundary;
    validated_timestamp(timestamp, "Timestamp")?;
    validate_persisted_bounds(timestamp, origin, end, is_terminal_frame).map_err(|violation| {
        NativeError::timeline(
            match violation {
                PrecedesOrigin => "Persisted frame timestamp precedes the timeline origin.",
                TerminalDisagrees => {
                    "Persisted terminal timestamp disagrees with the timeline end."
                }
                DisplayReachesEnd => "Persisted display timestamp must precede the timeline end.",
            }
            .to_owned(),
        )
    })?;
    Ok(timestamp)
}

/// Scalar metadata retains Python's numeric representations at the boundary.
/// In particular, INTEGER-valued origins, durations and frame counts need not
/// be exactly representable by a floating point number or fit in 64 bits.
pub(crate) struct ScalarTimeline<'py> {
    rate: Option<Bound<'py, PyAny>>,
    frame_count: Option<Bound<'py, PyAny>>,
    duration: Option<Bound<'py, PyAny>>,
    requires_persisted_pts: bool,
    origin: Bound<'py, PyAny>,
}

impl<'py> FromPyObject<'_, 'py> for ScalarTimeline<'py> {
    type Error = PyErr;

    fn extract(value: Borrowed<'_, 'py, PyAny>) -> PyResult<Self> {
        let (rate, frame_count, duration, requires_persisted_pts, origin) = value.extract()?;
        Ok(Self {
            rate,
            frame_count,
            duration,
            requires_persisted_pts,
            origin,
        })
    }
}

fn python_float(value: &Bound<'_, PyAny>) -> PyResult<f64> {
    value.py().get_type::<PyFloat>().call1((value,))?.extract()
}

fn scalar_timestamp(value: &Bound<'_, PyAny>, field: &str) -> PyResult<f64> {
    if value.is_instance_of::<PyBool>() {
        return Err(timeline_error(format!(
            "{field} must be finite and non-negative."
        )));
    }
    python_float(value)
}

fn comparison_bound(value: &Bound<'_, PyAny>) -> PyResult<f64> {
    if value.is_exact_instance_of::<PyFloat>() {
        return value.extract();
    }
    if value.gt(f64::MAX)? {
        return Ok(f64::INFINITY);
    }
    let bound = python_float(value)?;
    Ok(if value.gt(bound)? {
        bound.next_up()
    } else {
        bound
    })
}

fn numeric_label(value: &Bound<'_, PyAny>) -> PyResult<String> {
    value.call_method1("__format__", ("g",))?.extract()
}

fn validate_frame_number_value(
    frame_number: &Bound<'_, PyAny>,
    count: Option<&Bound<'_, PyAny>>,
) -> PyResult<()> {
    if !frame_number.is_exact_instance_of::<PyInt>() || frame_number.lt(0)? {
        return Err(timeline_error("Frame number must be non-negative."));
    }
    if let Some(count) = count {
        if frame_number.gt(count)? {
            return Err(timeline_error(format!(
                "Frame number {} exceeds frame count {}.",
                frame_number.str()?,
                count.str()?
            )));
        }
    }
    Ok(())
}

impl<'py> ScalarTimeline<'py> {
    fn end(&self) -> PyResult<Option<Bound<'py, PyAny>>> {
        self.duration
            .as_ref()
            .map(|duration| self.origin.add(duration))
            .transpose()
    }

    fn persists_terminal(&self, frame_number: &Bound<'_, PyAny>) -> PyResult<bool> {
        self.frame_count
            .as_ref()
            .map(|count| frame_number.eq(count))
            .transpose()
            .map(Option::unwrap_or_default)
    }

    fn validate_persisted(
        &self,
        frame_number: &Bound<'_, PyAny>,
        seconds: &Bound<'_, PyAny>,
    ) -> PyResult<f64> {
        validate_frame_number_value(frame_number, self.frame_count.as_ref())?;
        let timestamp = scalar_timestamp(seconds, "Timestamp")?;
        let terminal = match &self.duration {
            Some(duration) if duration.is_truthy()? => self.end()?,
            _ => None,
        };
        let is_terminal_frame = self.persists_terminal(frame_number)?;
        let mut conversion_overflow = None;
        let terminal = if let Some(terminal) = terminal {
            let result = if is_terminal_frame {
                python_float(&terminal)
            } else {
                comparison_bound(&terminal)
            };
            match result {
                Ok(bound) => Some(bound),
                Err(error) if error.is_instance_of::<PyOverflowError>(seconds.py()) => {
                    conversion_overflow = Some(error);
                    None
                }
                Err(error) => return Err(error),
            }
        } else {
            None
        };
        let origin = comparison_bound(&self.origin)?;
        let timestamp =
            validate_timeline_frame_bounds(timestamp, origin, (terminal, is_terminal_frame))?;
        match conversion_overflow {
            Some(error) => Err(error),
            None => Ok(timestamp),
        }
    }

    fn candidate_frames(&self, neighbors: &Bound<'_, PyAny>) -> PyResult<BTreeMap<BigInt, f64>> {
        let mut candidates = BTreeMap::new();
        for item in neighbors.call_method0("items")?.try_iter()? {
            let (frame, timestamp) = item?.extract::<(Bound<'_, PyAny>, Bound<'_, PyAny>)>()?;
            if frame.lt(0)? {
                return Err(timeline_error(
                    "Persisted PTS frame numbers must be non-negative.",
                ));
            }
            if let Some(count) = &self.frame_count {
                if frame.gt(count)? {
                    return Err(timeline_error(format!(
                        "Persisted PTS frame {} exceeds frame count {}.",
                        frame.str()?,
                        count.str()?
                    )));
                }
            }
            let timestamp = self.validate_persisted(&frame, &timestamp)?;
            candidates.insert(frame.extract()?, timestamp);
        }
        if candidates
            .values()
            .zip(candidates.values().skip(1))
            .any(|(left, right)| right <= left)
        {
            return Err(timeline_error(
                "Persisted frame timestamps must be strictly increasing.",
            ));
        }
        Ok(candidates)
    }
}

macro_rules! scalar_timeline_stub {
    ($name:literal, [$($parameter:literal: $annotation:literal),+], $output:literal) => {
        inventory::submit! {
                PyFunctionInfo {
            name: $name,
            parameters: &[$(parameter($parameter, || annotation($annotation))),+],
            r#return: || annotation($output),
            doc: "",
            ..FUNCTION_STUB
        }
            }
    };
}

scalar_timeline_stub!("validate_scalar_timestamp", ["seconds": "float"], "float");
#[pyfunction]
pub(crate) fn validate_scalar_timestamp(seconds: &Bound<'_, PyAny>) -> PyResult<f64> {
    Ok(validated_timestamp(
        scalar_timestamp(seconds, "Timestamp")?,
        "Timestamp",
    )?)
}

scalar_timeline_stub!(
    "validate_scalar_timeline_mapping",
    ["mapping": "tuple[float | None, int | None, float | None, bool, float]"],
    "None"
);
#[pyfunction]
pub(crate) fn validate_scalar_timeline_mapping(mapping: ScalarTimeline<'_>) -> PyResult<()> {
    let origin = "Timeline origin";
    validated_timestamp(scalar_timestamp(&mapping.origin, origin)?, origin)?;
    if let Some(rate) = &mapping.rate {
        if !rate.extract::<f64>()?.is_finite() || rate.le(0)? {
            return Err(timeline_error(
                "FPS must be set, finite, and greater than zero.",
            ));
        }
    }
    if let Some(count) = &mapping.frame_count {
        if count.lt(0)? {
            return Err(timeline_error("Frame count must be non-negative."));
        }
    }
    if let Some(duration) = &mapping.duration {
        if !duration.extract::<f64>()?.is_finite() || duration.lt(0)? {
            return Err(timeline_error("Duration must be finite and non-negative."));
        }
    }
    Ok(())
}

scalar_timeline_stub!(
    "scalar_timeline_end_timestamp",
    ["mapping": "tuple[float | None, int | None, float | None, bool, float]"],
    "float | None"
);
#[pyfunction]
pub(crate) fn scalar_timeline_end_timestamp(
    mapping: ScalarTimeline<'_>,
) -> PyResult<Option<Bound<'_, PyAny>>> {
    mapping.end()
}

scalar_timeline_stub!(
    "validate_scalar_timeline_frame_number",
    ["mapping": "tuple[float | None, int | None, float | None, bool, float]", "frame_number": "int"],
    "None"
);
#[pyfunction]
pub(crate) fn validate_scalar_timeline_frame_number(
    mapping: ScalarTimeline<'_>,
    frame_number: &Bound<'_, PyAny>,
) -> PyResult<()> {
    validate_frame_number_value(frame_number, mapping.frame_count.as_ref())
}

scalar_timeline_stub!(
    "validate_scalar_display_frame_number",
    ["frame_number": "int", "frame_count": "int"],
    "None"
);
#[pyfunction]
pub(crate) fn validate_scalar_display_frame_number(
    frame_number: &Bound<'_, PyAny>,
    frame_count: &Bound<'_, PyAny>,
) -> PyResult<()> {
    if !frame_count.is_exact_instance_of::<PyInt>() || frame_count.le(0)? {
        return Err(timeline_error(
            "Display frame count must be a positive integer.",
        ));
    }
    if !frame_number.is_exact_instance_of::<PyInt>()
        || frame_number.lt(0)?
        || frame_number.ge(frame_count)?
    {
        return Err(timeline_error(
            "Display frame number must be an integer within the frame count.",
        ));
    }
    Ok(())
}

scalar_timeline_stub!("validate_scalar_persisted_timestamp", ["mapping": "tuple[float | None, int | None, float | None, bool, float]", "frame_number": "int", "seconds": "float"], "float");
#[pyfunction]
pub(crate) fn validate_scalar_persisted_timestamp(
    mapping: ScalarTimeline<'_>,
    frame_number: &Bound<'_, PyAny>,
    seconds: &Bound<'_, PyAny>,
) -> PyResult<f64> {
    mapping.validate_persisted(frame_number, seconds)
}

scalar_timeline_stub!("scalar_frame_number_to_seconds", ["mapping": "tuple[float | None, int | None, float | None, bool, float]", "frame_number": "int", "persisted_timestamp": "float | None"], "float");
#[pyfunction]
#[pyo3(signature=(mapping, frame_number, persisted_timestamp))]
pub(crate) fn scalar_frame_number_to_seconds<'py>(
    mapping: ScalarTimeline<'py>,
    frame_number: &Bound<'py, PyAny>,
    persisted_timestamp: Option<&Bound<'py, PyAny>>,
) -> PyResult<Bound<'py, PyAny>> {
    if let Some(timestamp) = persisted_timestamp {
        let timestamp = mapping.validate_persisted(frame_number, timestamp)?;
        return Ok(PyFloat::new(frame_number.py(), timestamp).into_any());
    }
    validate_frame_number_value(frame_number, mapping.frame_count.as_ref())?;
    if mapping.persists_terminal(frame_number)? {
        if let Some(duration) = &mapping.duration {
            if duration.gt(0)? {
                return mapping.origin.add(duration);
            }
        }
    }
    if mapping.requires_persisted_pts {
        return Err(missing_frame_timestamp(frame_number.str()?).into());
    }
    let rate = mapping.rate.ok_or_else(|| timeline_error(MISSING_RATE))?;
    mapping.origin.add(frame_number.div(rate)?)
}

scalar_timeline_stub!("scalar_seconds_to_frame_number", ["mapping": "tuple[float | None, int | None, float | None, bool, float]", "seconds": "float", "neighbors": "typing.Mapping[int, float]"], "int");
#[pyfunction]
pub(crate) fn scalar_seconds_to_frame_number<'py>(
    mapping: ScalarTimeline<'py>,
    seconds: &Bound<'py, PyAny>,
    neighbors: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let timestamp = validate_scalar_timestamp(seconds)?;
    let end = mapping.end()?;
    if let Some(end) = &end {
        if end.lt(timestamp)? && !is_terminal(timestamp, python_float(end)?) {
            return Err(timeline_error(format!(
                "Timestamp {}s exceeds video duration {}s.",
                numeric_label(PyFloat::new(seconds.py(), timestamp).as_any())?,
                numeric_label(end)?
            )));
        }
    }

    let mut candidates = mapping.candidate_frames(neighbors)?;
    let count = mapping.frame_count.as_ref();
    if !candidates.is_empty() {
        if let (Some(count), Some(end)) = (count, &end) {
            candidates.insert(count.extract()?, python_float(end)?);
        }
        if let Some((frame, _)) = candidates.iter().min_by(|left, right| {
            compare_nearby_frames((left.0, *left.1), (right.0, *right.1), timestamp)
        }) {
            return frame.clone().into_bound_py_any(seconds.py());
        }
    }

    if let (Some(count), Some(end)) = (count, &end) {
        if is_terminal(timestamp, python_float(end)?) {
            return Ok(count.clone());
        }
    }
    if mapping.requires_persisted_pts {
        return Err(timeline_error(UNPERSISTED_TIME));
    }
    let rate = mapping.rate.ok_or_else(|| timeline_error(MISSING_RATE))?;
    let relative = PyFloat::new(seconds.py(), timestamp)
        .as_any()
        .sub(mapping.origin)?
        .extract()?;
    let rounded = rounded_constant_rate_frame(relative, rate.extract()?);
    let frame = BigInt::from_f64(rounded).ok_or_else(|| {
        if rounded.is_nan() {
            PyValueError::new_err("cannot convert float NaN to integer")
        } else {
            PyOverflowError::new_err("cannot convert float infinity to integer")
        }
    })?;
    let frame = if frame.sign() == Sign::Minus {
        BigInt::default()
    } else {
        frame
    };
    let frame = frame.into_bound_py_any(seconds.py())?;
    match count {
        Some(count) if count.lt(&frame)? => Ok(count.clone()),
        _ => Ok(frame),
    }
}

/// Timeline metadata; mirrors `VideoTimelineMapping` validation.
#[derive(Debug, Clone, PartialEq)]
struct TimelineRules {
    fps: Option<f64>,
    frame_count: Option<i64>,
    duration_seconds: Option<f64>,
    requires_persisted_pts: bool,
    first_timestamp_seconds: f64,
}

impl TimelineRules {
    fn new(
        fps: Option<f64>,
        frame_count: Option<i64>,
        duration_seconds: Option<f64>,
        requires_persisted_pts: bool,
        first_timestamp_seconds: f64,
    ) -> Result<Self, NativeError> {
        validated_timestamp(first_timestamp_seconds, "Timeline origin")?;
        if let Some(rate) = fps {
            if !rate.is_finite() || rate <= 0.0 {
                return Err(NativeError::timeline(
                    "FPS must be set, finite, and greater than zero.".to_owned(),
                ));
            }
        }
        if matches!(frame_count, Some(count) if count < 0) {
            return Err(NativeError::timeline(
                "Frame count must be non-negative.".to_owned(),
            ));
        }
        if let Some(duration) = duration_seconds {
            if !duration.is_finite() || duration < 0.0 {
                return Err(NativeError::timeline(
                    "Duration must be finite and non-negative.".to_owned(),
                ));
            }
        }
        Ok(Self {
            fps,
            frame_count,
            duration_seconds,
            requires_persisted_pts,
            first_timestamp_seconds,
        })
    }

    fn end_timestamp_seconds(&self) -> Option<f64> {
        self.duration_seconds
            .map(|duration| self.first_timestamp_seconds + duration)
    }

    fn validate_frame_number(&self, frame_number: i64) -> Result<(), NativeError> {
        if frame_number < 0 {
            return Err(NativeError::timeline(
                "Frame number must be non-negative.".to_owned(),
            ));
        }
        if let Some(count) = self.frame_count {
            if frame_number > count {
                return Err(NativeError::timeline(format!(
                    "Frame number {frame_number} exceeds frame count {count}."
                )));
            }
        }
        Ok(())
    }

    fn validate_persisted_timestamp(
        &self,
        frame_number: i64,
        timestamp: f64,
    ) -> Result<(), NativeError> {
        validated_timestamp(
            timestamp,
            &format!("Persisted PTS for frame {frame_number}"),
        )?;
        let end = self
            .duration_seconds
            .filter(|duration| *duration > 0.0)
            .map(|duration| self.first_timestamp_seconds + duration);
        validate_persisted_bounds(
            timestamp,
            self.first_timestamp_seconds,
            end,
            Some(frame_number) == self.frame_count,
        )
        .map_err(|violation| {
            use PersistedBoundsViolation::*;
            NativeError::timeline(match violation {
                PrecedesOrigin => format!(
                    "Persisted PTS for frame {frame_number} precedes timeline origin."
                ),
                TerminalDisagrees => "Persisted terminal PTS differs from the exclusive timeline end."
                    .to_owned(),
                DisplayReachesEnd => format!(
                    "Persisted PTS for display frame {frame_number} must precede the exclusive timeline end."
                ),
            })
        })
    }

    fn require_fps(&self) -> Result<f64, NativeError> {
        self.fps
            .ok_or_else(|| NativeError::timeline(MISSING_RATE.to_owned()))
    }
}

/// Persisted boundaries ordered by frame number with strictly increasing time.
#[derive(Debug, Clone, PartialEq)]
struct TimelineCore {
    rules: TimelineRules,
    frame_numbers: Vec<i64>,
    timestamps: Vec<f64>,
}

impl TimelineCore {
    fn new(
        rules: TimelineRules,
        frame_numbers: Vec<i64>,
        timestamps: Vec<f64>,
    ) -> Result<Self, NativeError> {
        if frame_numbers.len() != timestamps.len() {
            return Err(NativeError::timeline(
                "Persisted PTS frame numbers and timestamps must have equal length.".to_owned(),
            ));
        }
        for (position, (&frame_number, &timestamp)) in
            frame_numbers.iter().zip(timestamps.iter()).enumerate()
        {
            if frame_number < 0 {
                return Err(NativeError::timeline(
                    "Persisted PTS frame numbers must be non-negative.".to_owned(),
                ));
            }
            if let Some(count) = rules.frame_count {
                if frame_number > count {
                    return Err(NativeError::timeline(format!(
                        "Persisted PTS frame {frame_number} exceeds frame count {count}."
                    )));
                }
            }
            rules.validate_persisted_timestamp(frame_number, timestamp)?;
            if position > 0
                && (frame_number <= frame_numbers[position - 1]
                    || timestamp <= timestamps[position - 1])
            {
                return Err(NativeError::timeline(format!(
                    "Persisted PTS must strictly increase with frame number at frame {frame_number}."
                )));
            }
        }
        Ok(Self {
            rules,
            frame_numbers,
            timestamps,
        })
    }

    fn persisted_timestamp(&self, frame_number: i64) -> Option<f64> {
        self.frame_numbers
            .binary_search(&frame_number)
            .ok()
            .map(|position| self.timestamps[position])
    }

    fn frame_number_to_seconds(&self, frame_number: i64) -> Result<f64, NativeError> {
        let rules = &self.rules;
        rules.validate_frame_number(frame_number)?;
        if let Some(timestamp) = self.persisted_timestamp(frame_number) {
            return Ok(timestamp);
        }
        if let (Some(count), Some(duration)) = (rules.frame_count, rules.duration_seconds) {
            if frame_number == count && duration > 0.0 {
                return Ok(rules.first_timestamp_seconds + duration);
            }
        }
        if rules.requires_persisted_pts {
            return Err(missing_frame_timestamp(frame_number));
        }
        let fps = rules.require_fps()?;
        Ok(rules.first_timestamp_seconds + frame_number as f64 / fps)
    }

    /// Nearest persisted or terminal boundary; equidistant boundaries select
    /// the lower frame number, matching `seconds_to_frame_number`.
    fn seconds_to_frame_number(&self, timestamp_seconds: f64) -> Result<i64, NativeError> {
        let rules = &self.rules;
        let timestamp = validated_timestamp(timestamp_seconds, "Timestamp")?;
        let end = rules.end_timestamp_seconds();
        if let Some(end) = end {
            if timestamp > end && !is_terminal(timestamp, end) {
                return Err(NativeError::timeline(format!(
                    "Timestamp {timestamp}s exceeds video duration {end}s."
                )));
            }
        }

        if !self.timestamps.is_empty() {
            let at_or_before = self.timestamps.partition_point(|value| *value <= timestamp);
            let mut candidates: Vec<(i64, f64)> = Vec::with_capacity(3);
            if at_or_before > 0 {
                let position = at_or_before - 1;
                candidates.push((self.frame_numbers[position], self.timestamps[position]));
            }
            let exact_match = at_or_before > 0 && self.timestamps[at_or_before - 1] == timestamp;
            if !exact_match && at_or_before < self.timestamps.len() {
                candidates.push((
                    self.frame_numbers[at_or_before],
                    self.timestamps[at_or_before],
                ));
            }
            if let (Some(count), Some(end)) = (rules.frame_count, end) {
                candidates.retain(|(frame_number, _)| *frame_number != count);
                candidates.push((count, end));
            }
            let nearest = candidates
                .iter()
                .min_by(|left, right| {
                    compare_nearby_frames((&left.0, left.1), (&right.0, right.1), timestamp)
                })
                .map(|(frame_number, _)| *frame_number);
            if let Some(frame_number) = nearest {
                return Ok(frame_number);
            }
        }

        if let (Some(count), Some(end)) = (rules.frame_count, end) {
            if is_terminal(timestamp, end) {
                return Ok(count);
            }
        }
        if rules.requires_persisted_pts {
            return Err(NativeError::timeline(UNPERSISTED_TIME.to_owned()));
        }
        let fps = rules.require_fps()?;
        let rounded = rounded_constant_rate_frame(timestamp - rules.first_timestamp_seconds, fps);
        let frame_number = if rounded > 0.0 { rounded as i64 } else { 0 };
        Ok(match rules.frame_count {
            Some(count) => frame_number.min(count),
            None => frame_number,
        })
    }
}

/// Generation-bound frame/time resolver loaded once per video and request.
///
/// It never mutates coordinates; it only answers boundary lookups using the
/// same rules as `endoreg_db.utils.video.timeline`.
#[gen_stub_pyclass]
#[pyclass(frozen)]
pub(crate) struct TimelineIndex {
    core: TimelineCore,
    content_hash: Option<String>,
}

#[gen_stub_pymethods]
#[pymethods]
impl TimelineIndex {
    #[new]
    #[pyo3(signature = (
        frame_numbers,
        timestamps,
        *,
        fps,
        frame_count,
        duration_seconds,
        requires_persisted_pts,
        first_timestamp_seconds,
        content_hash,
    ))]
    #[allow(clippy::too_many_arguments)]
    pub(crate) fn new(
        frame_numbers: Vec<i64>,
        timestamps: Vec<f64>,
        fps: Option<f64>,
        frame_count: Option<i64>,
        duration_seconds: Option<f64>,
        requires_persisted_pts: bool,
        first_timestamp_seconds: f64,
        content_hash: Option<String>,
    ) -> PyResult<Self> {
        let rules = TimelineRules::new(
            fps,
            frame_count,
            duration_seconds,
            requires_persisted_pts,
            first_timestamp_seconds,
        )?;
        let core = TimelineCore::new(rules, frame_numbers, timestamps)?;
        Ok(Self { core, content_hash })
    }

    #[getter]
    pub(crate) fn content_hash(&self) -> Option<String> {
        self.content_hash.clone()
    }

    #[getter]
    pub(crate) fn persisted_count(&self) -> usize {
        self.core.frame_numbers.len()
    }

    pub(crate) fn frame_number_to_seconds(&self, frame_number: i64) -> PyResult<f64> {
        Ok(self.core.frame_number_to_seconds(frame_number)?)
    }

    pub(crate) fn seconds_to_frame_number(&self, timestamp_seconds: f64) -> PyResult<i64> {
        Ok(self.core.seconds_to_frame_number(timestamp_seconds)?)
    }

    pub(crate) fn frame_numbers_to_seconds(&self, frame_numbers: Vec<i64>) -> PyResult<Vec<f64>> {
        Ok(frame_numbers
            .into_iter()
            .map(|frame_number| self.core.frame_number_to_seconds(frame_number))
            .collect::<Result<Vec<_>, _>>()?)
    }

    pub(crate) fn seconds_to_frame_numbers(&self, timestamps: Vec<f64>) -> PyResult<Vec<i64>> {
        Ok(timestamps
            .into_iter()
            .map(|timestamp| self.core.seconds_to_frame_number(timestamp))
            .collect::<Result<Vec<_>, _>>()?)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn variable_rate_core() -> TimelineCore {
        let rules = TimelineRules::new(Some(25.0), Some(4), Some(0.5), true, 2.0).unwrap();
        TimelineCore::new(rules, vec![0, 1, 2, 3], vec![2.0, 2.04, 2.2, 2.25]).unwrap()
    }

    #[test]
    fn persisted_and_terminal_boundaries_resolve() {
        let core = variable_rate_core();
        assert_eq!(core.frame_number_to_seconds(2).unwrap(), 2.2);
        assert_eq!(core.frame_number_to_seconds(4).unwrap(), 2.5);
        assert_eq!(core.seconds_to_frame_number(2.5).unwrap(), 4);
        assert_eq!(core.seconds_to_frame_number(2.21).unwrap(), 2);
    }

    #[test]
    fn equidistant_boundaries_select_lower_frame() {
        let rules = TimelineRules::new(None, Some(2), Some(2.0), true, 0.0).unwrap();
        let core = TimelineCore::new(rules, vec![0, 1], vec![0.0, 1.0]).unwrap();
        assert_eq!(core.seconds_to_frame_number(0.5).unwrap(), 0);
        assert_eq!(core.seconds_to_frame_number(1.5).unwrap(), 1);
    }

    #[test]
    fn constant_rate_fallback_rounds_half_up() {
        let rules = TimelineRules::new(Some(10.0), Some(100), Some(10.0), false, 0.0).unwrap();
        let core = TimelineCore::new(rules, vec![], vec![]).unwrap();
        assert_eq!(core.seconds_to_frame_number(0.25).unwrap(), 3);
        assert_eq!(core.frame_number_to_seconds(5).unwrap(), 0.5);
        assert_eq!(core.seconds_to_frame_number(10.0).unwrap(), 100);
    }

    #[test]
    fn variable_rate_without_persisted_pts_fails() {
        let rules = TimelineRules::new(Some(25.0), Some(10), None, true, 0.0).unwrap();
        let core = TimelineCore::new(rules, vec![], vec![]).unwrap();
        assert!(core.frame_number_to_seconds(3).is_err());
        assert!(core.seconds_to_frame_number(0.1).is_err());
    }

    #[test]
    fn invalid_persisted_rows_fail_construction() {
        let rules = TimelineRules::new(Some(25.0), Some(3), None, false, 0.0).unwrap();
        assert!(TimelineCore::new(rules.clone(), vec![0, 1], vec![0.1, 0.1]).is_err());
        assert!(TimelineCore::new(rules.clone(), vec![0, 4], vec![0.0, 0.1]).is_err());
        assert!(TimelineCore::new(rules.clone(), vec![0], vec![f64::NAN]).is_err());
        assert!(TimelineCore::new(rules, vec![0], vec![]).is_err());
    }

    #[test]
    fn persisted_rows_stay_inside_the_generation_timeline() {
        let rules = TimelineRules::new(Some(25.0), Some(3), Some(0.4), true, 2.0).unwrap();
        for (frame_number, timestamp) in [(0, 1.9), (2, 2.4), (2, 2.5), (3, 2.3), (3, 2.5)] {
            assert!(TimelineCore::new(rules.clone(), vec![frame_number], vec![timestamp]).is_err());
        }
        let core = TimelineCore::new(rules, vec![0, 2, 3], vec![2.0, 2.3, 2.4]).unwrap();
        assert_eq!(core.frame_number_to_seconds(3).unwrap(), 2.4);
    }

    #[test]
    fn absent_duration_does_not_invent_a_terminal_boundary() {
        let rules = TimelineRules::new(Some(25.0), Some(3), None, true, 2.0).unwrap();
        let core = TimelineCore::new(rules, vec![0, 2], vec![2.0, 10.0]).unwrap();
        assert_eq!(core.frame_number_to_seconds(2).unwrap(), 10.0);
    }

    #[test]
    fn known_duration_bounds_frames_even_without_a_count() {
        let rules = TimelineRules::new(Some(25.0), None, Some(0.4), true, 2.0).unwrap();
        assert!(TimelineCore::new(rules, vec![0], vec![2.4]).is_err());
    }

    #[test]
    fn out_of_range_inputs_fail() {
        let core = variable_rate_core();
        assert!(core.frame_number_to_seconds(-1).is_err());
        assert!(core.frame_number_to_seconds(5).is_err());
        assert!(core.seconds_to_frame_number(-0.1).is_err());
        assert!(core.seconds_to_frame_number(3.0).is_err());
    }
}

/// Return positions in the adapter's borrowed evidence list. Never copy timestamp vectors.
#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn canonical_evidence_indices(
    purpose: &str,
    kind: &str,
    digest: &str,
    sources: Vec<(String, String, String, bool)>,
) -> PyResult<Vec<usize>> {
    let mut selected = Vec::new();
    for (index, (role, artifact, hash, recording_matches)) in sources.iter().enumerate() {
        if hash != digest {
            continue;
        }
        let history = matches!(role.as_str(), "before" | "after");
        let include = match purpose {
            "capture" => true,
            "persist" => history,
            "original" => matches!(role.as_str(), "before" | "first_source"),
            "read" if history => artifact == kind,
            "read" if kind == "processed" => match role.as_str() {
                "last_output" if !recording_matches => {
                    return Err(timeline_error(
                        "Verified timestamps belong to another recording.",
                    ))
                }
                "recovered" if !recording_matches => {
                    return Err(timeline_error(
                        "Recovered timestamps belong to another recording.",
                    ))
                }
                "last_output" | "recovered" => true,
                _ => false,
            },
            "read" => false,
            _ => return Err(timeline_error("Unknown canonical timeline operation")),
        };
        if include {
            selected.push(index);
        }
    }
    Ok(selected)
}

type RecoveryOperator = Option<String>;

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn validate_recovery_operator(
    remap: bool,
    preview: bool,
    operator: RecoveryOperator,
) -> PyResult<()> {
    match operator {
        None if remap => Err(timeline_error(
            "Annotation remapping requires explicit processed ordinal confirmation",
        )),
        None if preview => Err(timeline_error(
            "Recovery preview requires explicit processed ordinal confirmation",
        )),
        Some(name)
            if name
                .chars()
                .all(|c| c.is_whitespace() || matches!(c, '\u{1c}'..='\u{1f}'))
                || name.chars().count() > 128
                || name.contains(['\r', '\n']) =>
        {
            Err(timeline_error(
                "Processed ordinal recovery requires an identified operator",
            ))
        }
        _ => Ok(()),
    }
}

/// Stream locked frame facts without materializing another table of Python tuples.
pub(crate) struct RecoveryRows<'py>(pub(super) Bound<'py, pyo3::types::PyIterator>);

impl<'py> FromPyObject<'_, 'py> for RecoveryRows<'py> {
    type Error = PyErr;

    fn extract(value: Borrowed<'_, 'py, PyAny>) -> PyResult<Self> {
        Ok(Self(value.try_iter()?))
    }
}
impl pyo3_stub_gen::PyStubType for RecoveryRows<'_> {
    fn type_output() -> TypeInfo {
        annotation("typing.Iterable[tuple[int, int | None, float | None]]")
    }
}

/// Ordered unique frame numbers permit a linear merge without two sets of ordinals.
#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn timestamp_recovery_plan(
    rows: RecoveryRows<'_>,
    ticks: Vec<i64>,
    boundaries: Vec<f64>,
    remap: bool,
    confirmed: bool,
    receipt: bool,
) -> PyResult<(usize, bool)> {
    let count = ticks.len();
    if boundaries.len() != count + 1 {
        return Err(timeline_error("Incomplete decoded timeline."));
    }
    let mut retained = 0;
    let mut previous = None;
    let mut removed = false;
    for row in rows.0 {
        let (number, tick, seconds): (i64, Option<i64>, Option<f64>) = row?.extract()?;
        let Ok(index) = usize::try_from(number) else {
            return Err(timeline_error(
                "Existing frame lies outside decoded timeline.",
            ));
        };
        if previous.is_some_and(|last| last >= index) {
            return Err(timeline_error(
                "Frame ordinals must be unique and increasing.",
            ));
        }
        previous = Some(index);
        if index >= count {
            removed = true;
            if tick.is_some() || seconds.is_some() || confirmed {
                return Err(timeline_error(
                    "Existing frame lies outside decoded timeline.",
                ));
            }
            continue;
        }
        retained += 1;
        if remap {
            continue;
        }
        if tick.is_some_and(|t| t != ticks[index]) {
            return Err(timeline_error(
                "Existing presentation timestamp conflicts with decoded media.",
            ));
        }
        if let Some(t) = seconds {
            super::timeline_arithmetic::check_decoder_seconds(
                validated_timestamp(t, "Timestamp")?,
                boundaries[index],
            )?;
        }
    }
    Ok((
        retained,
        !confirmed && (removed || (retained != count && !receipt)),
    ))
}

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn validate_recovery_bounds(
    count: usize,
    first: f64,
    terminal: f64,
    segments: Vec<(i64, i64)>,
    annotations: Vec<(f64, f64)>,
) -> PyResult<()> {
    if segments
        .iter()
        .any(|&(a, b)| a < 0 || a >= b || b as usize > count)
    {
        return Err(timeline_error(
            "Saved segment exceeds the processed timeline",
        ));
    }
    if annotations
        .iter()
        .any(|&(a, b)| !(a.is_finite() && b.is_finite() && first <= a && a < b && b <= terminal))
    {
        return Err(timeline_error(
            "Saved time annotation exceeds the processed timeline",
        ));
    }
    Ok(())
}
