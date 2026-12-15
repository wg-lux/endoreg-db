use pyo3::prelude::*;
use pyo3::types::PyInt;
use pyo3_stub_gen::{
    inventory,
    type_info::{ArgInfo, PyFunctionInfo},
    TypeInfo,
};

const MICROSECONDS_PER_SECOND: i64 = 1_000_000;
const SECONDS_PER_DAY: i64 = 86_400;
// Excel serials at 1970-01-01. The 1900 calendar includes Excel's fictitious leap day.
const UNIX_DAY_IN_1900_CALENDAR: i64 = 25_569;
const UNIX_DAY_IN_1904_CALENDAR: i64 = 24_107;

inventory::submit! {
    PyFunctionInfo {
        name: "resolve_activation_excel_timestamp",
        args: &[
            ArgInfo { name: "days", r#type: || TypeInfo::with_module("decimal.Decimal", "decimal".into()) },
            ArgInfo { name: "date_1904", r#type: || TypeInfo::builtin("bool") },
        ],
        r#return: || TypeInfo::with_module("tuple[int, decimal.Decimal] | None", "decimal".into()),
        doc: "Convert Decimal serial days to Unix microseconds and retain exact rounding error in seconds.",
        signature: None,
        module: None,
    }
}

/// Convert a bounded Excel date with the caller's Decimal context and half-even rounding.
#[pyfunction]
pub(crate) fn resolve_activation_excel_timestamp<'py>(
    days: &Bound<'py, PyAny>,
    date_1904: bool,
) -> PyResult<Option<(i64, Bound<'py, PyAny>)>> {
    if !days.call_method0("is_finite")?.is_truthy()? || days.lt(61)? || days.gt(2_958_465)? {
        return Ok(None);
    }
    // Keep the two primitive multiplications separate: Decimal applies its context
    // after each one, and that intermediate rounding is part of workbook compatibility.
    let exact = days.mul(SECONDS_PER_DAY)?.mul(MICROSECONDS_PER_SECOND)?;
    let rounded = exact.call_method1("to_integral_value", ("ROUND_HALF_EVEN",))?;
    let ticks = days
        .py()
        .get_type_bound::<PyInt>()
        .call1((&rounded,))?
        .extract::<i64>()?;
    let rounding_error = exact.sub(&rounded)?.abs()?.div(MICROSECONDS_PER_SECOND)?;
    let unix_day = if date_1904 {
        UNIX_DAY_IN_1904_CALENDAR
    } else {
        UNIX_DAY_IN_1900_CALENDAR
    };
    Ok(Some((
        ticks - unix_day * SECONDS_PER_DAY * MICROSECONDS_PER_SECOND,
        rounding_error,
    )))
}
