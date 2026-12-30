//! Validate exact decoder and encoder clocks against decoded frame ancestry.

use crate::errors::timeline_error;
use crate::stubs::{annotation, keyword_only, parameter, with_default, FUNCTION_STUB};
use num_bigint::BigInt;
use num_rational::BigRational;
use num_traits::{Signed, ToPrimitive, Zero};
use pyo3::types::{PyInt, PyIterator, PyList, PySequence, PyString};
use pyo3::{prelude::*, Borrowed, IntoPyObjectExt};
use pyo3_stub_gen::{inventory, type_info::PyFunctionInfo};

pub(crate) struct FrameTimeline<'py> {
    ticks: Bound<'py, PySequence>,
    time_base: (BigInt, BigInt),
}

impl<'py> FromPyObject<'_, 'py> for FrameTimeline<'py> {
    type Error = PyErr;

    fn extract(value: Borrowed<'_, 'py, PyAny>) -> PyResult<Self> {
        let (ticks, time_base) = value.extract()?;
        Ok(Self { ticks, time_base })
    }
}

impl FrameTimeline<'_> {
    fn clock(&self) -> PyResult<BigRational> {
        let (numerator, denominator) = &self.time_base;
        if denominator.is_zero() {
            return Err(timeline_error(
                "Stream time base requires a nonzero denominator",
            ));
        }
        Ok(BigRational::new(numerator.clone(), denominator.clone()))
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "classify_presentation_timestamp_identity",
        parameters: &[
            parameter("source", || annotation("tuple[typing.Sequence[int], tuple[int, int]]")),
            parameter("output", || annotation("tuple[typing.Sequence[int], tuple[int, int]]")),
            parameter("source_frame_indices", || annotation("typing.Sequence[int]")),
        ],
        r#return: || annotation("typing.Literal['identical_ticks', 'identical_instants', 'changed']"),
        doc: "Compare output timestamps with the exact ticks of their original frames.",
        ..FUNCTION_STUB
    }
}

#[pyfunction]
pub(crate) fn classify_presentation_timestamp_identity(
    py: Python<'_>,
    source: FrameTimeline<'_>,
    output: FrameTimeline<'_>,
    source_frame_indices: &Bound<'_, PyAny>,
) -> PyResult<&'static str> {
    let frame_count = output.ticks.len()?;
    if source_frame_indices.len()? != frame_count {
        return Err(timeline_error(
            "Frame ancestry does not cover every output frame",
        ));
    }

    let same_clock = source.time_base == output.time_base;
    let (output_scale, source_scale) = (
        &output.time_base.0 * &source.time_base.1,
        &source.time_base.0 * &output.time_base.1,
    );
    let mut same_instants = true;
    for (index, origin) in source_frame_indices.try_iter()?.enumerate() {
        let output_tick = output.ticks.get_item(index)?;
        let source_tick = source.ticks.as_any().get_item(origin?)?;
        // Check every index even after finding a mismatch, without allocating
        // a second full set of timeline coordinates.
        if same_instants {
            same_instants = if output_scale == source_scale {
                output_tick.eq(&source_tick)?
            } else {
                let output_tick: BigInt = output_tick.extract()?;
                let source_tick: BigInt = source_tick.extract()?;
                py.detach(|| output_tick * &output_scale == source_tick * &source_scale)
            };
        }
    }
    Ok(match (same_instants, same_clock) {
        (true, true) => "identical_ticks",
        (true, false) => "identical_instants",
        (false, _) => "changed",
    })
}

const MISSING_INPUT_TICK: i64 = i64::MAX;
type OffsetParts = (Py<PyInt>, Py<PyInt>);
type EncoderProvenance = (Vec<usize>, OffsetParts, OffsetParts);
type TimeBaseCache = (Option<String>, BigRational);

fn read_time_base<'a>(
    fraction: &Bound<'_, PyAny>,
    field: &Bound<'_, PyAny>,
    cache: &'a mut TimeBaseCache,
) -> PyResult<&'a BigRational> {
    let token = field
        .cast_exact::<PyString>()
        .ok()
        .and_then(|value| value.to_str().ok());
    let (cached_token, value) = cache;
    if token.is_none() || cached_token.as_deref() != token {
        let parsed = fraction.call1((field,))?;
        *value = BigRational::new_raw(
            parsed.getattr("numerator")?.extract()?,
            parsed.getattr("denominator")?.extract()?,
        );
        *cached_token = token.map(str::to_owned);
    }
    Ok(value)
}

fn offset_parts(py: Python<'_>, offset: BigRational) -> PyResult<OffsetParts> {
    let (numerator, denominator) = offset.into_raw();
    Ok((
        numerator
            .into_bound_py_any(py)?
            .cast_into::<PyInt>()?
            .unbind(),
        denominator
            .into_bound_py_any(py)?
            .cast_into::<PyInt>()?
            .unbind(),
    ))
}

inventory::submit! {
    PyFunctionInfo {
        name: "read_encoder_frame_provenance",
        parameters: &[
            parameter("lines", || annotation("typing.Iterator[str]")),
            parameter("source", || annotation("tuple[typing.Sequence[int], tuple[int, int]]")),
            parameter("output", || annotation("tuple[typing.Sequence[int], tuple[int, int]]")),
            with_default(keyword_only(parameter("allow_container_offset", || annotation("bool"))), || "False".into()),
            with_default(keyword_only(parameter("allow_decoder_offset", || annotation("bool"))), || "False".into()),
        ],
        r#return: || annotation("tuple[list[int], tuple[int, int], tuple[int, int]]"),
        doc: "Validate streamed encoder statistics and return decoder indices and exact clock offsets.",
        ..FUNCTION_STUB
    }
}

#[pyfunction]
#[pyo3(signature = (lines, source, output, *, allow_container_offset=false, allow_decoder_offset=false))]
pub(crate) fn read_encoder_frame_provenance(
    py: Python<'_>,
    lines: &Bound<'_, PyIterator>,
    source: FrameTimeline<'_>,
    output: FrameTimeline<'_>,
    allow_container_offset: bool,
    allow_decoder_offset: bool,
) -> PyResult<EncoderProvenance> {
    let source_base = source.clock()?;
    let output_base = output.clock()?;
    let maximum_output_difference = &output_base / BigInt::from(2u8);
    let source_count = source.ticks.len()?;
    let output_count = output.ticks.len()?;
    let mut indices = Vec::new();
    let mut decoder_offset = BigRational::zero();
    let mut encoder_offset = BigRational::zero();
    // Only lexical conversion uses CPython, retaining its Unicode integer and
    // fraction syntax and exact malformed-token exceptions.
    let integer = py.get_type::<PyInt>();
    let fraction = py.import("fractions")?.getattr("Fraction")?;
    // FFmpeg normally repeats the same clock tokens for every frame.
    let mut encoded_time_base = (None, BigRational::zero());
    let mut input_time_base = (None, BigRational::zero());

    for (index, line) in lines.clone().enumerate() {
        let fields = line?.call_method0("split")?.cast_into::<PyList>()?;
        if fields.len() != 6 || index >= output_count {
            return Err(timeline_error("Invalid encoder frame provenance length"));
        }
        let read_integer =
            |column| -> PyResult<BigInt> { integer.call1((fields.get_item(column)?,))?.extract() };
        let number = read_integer(0)?;
        let source_index = read_integer(1)?;
        let encoded_tick = read_integer(2)?;
        let encoded_base = read_time_base(&fraction, &fields.get_item(3)?, &mut encoded_time_base)?;
        let input_tick = read_integer(4)?;
        let input_base = read_time_base(&fraction, &fields.get_item(5)?, &mut input_time_base)?;
        let source_index = source_index
            .to_usize()
            .filter(|&position| number == BigInt::from(index) && position < source_count)
            .ok_or_else(|| timeline_error("Missing or invalid encoder source frame identity"))?;
        if !encoded_base.is_positive()
            || !input_base.is_positive()
            || input_tick == BigInt::from(MISSING_INPUT_TICK)
        {
            return Err(timeline_error("Missing encoder timestamp provenance"));
        }

        let source_tick = source.ticks.get_item(source_index)?.extract::<BigInt>()?;
        let output_tick = output.ticks.get_item(index)?.extract::<BigInt>()?;
        py.detach(|| {
            let source_time = &source_base * source_tick;
            let input_time = input_base * input_tick;
            if index == 0 && allow_decoder_offset {
                decoder_offset = &source_time - &input_time;
            }
            if input_time + &decoder_offset != source_time {
                return Err(timeline_error(
                    "Encoder source timestamp disagrees with ffprobe",
                ));
            }

            let output_time = &output_base * output_tick;
            let encoded_time = encoded_base * encoded_tick;
            if index == 0 && allow_container_offset {
                encoder_offset = &output_time - &encoded_time;
            }
            if (output_time - encoded_time - &encoder_offset).abs() > maximum_output_difference {
                return Err(timeline_error(
                    "Encoded frame does not match decoded output presentation timestamp",
                ));
            }
            Ok(())
        })?;
        indices.push(source_index);
    }

    Ok((
        indices,
        offset_parts(py, decoder_offset)?,
        offset_parts(py, encoder_offset)?,
    ))
}
