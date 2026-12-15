use num_bigint::BigUint;
use num_traits::Zero;
use pyo3::prelude::*;
use pyo3::types::PyInt;
use pyo3_stub_gen::derive::gen_stub_pyfunction;

/// Construct the four outside-mask strips for a validated region of interest.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn build_region_mask_filters(
    x: &Bound<'_, PyInt>,
    y: &Bound<'_, PyInt>,
    width: &Bound<'_, PyInt>,
    height: &Bound<'_, PyInt>,
) -> PyResult<Vec<String>> {
    let x = x.extract::<BigUint>()?;
    let y = y.extract::<BigUint>()?;
    let right = &x + width.extract::<BigUint>()?;
    let height = height.extract::<BigUint>()?;
    let bottom = &y + &height;
    let mut filters = Vec::with_capacity(4);
    if !y.is_zero() {
        filters.push(format!("drawbox=x=0:y=0:w=iw:h={y}:color=black:t=fill"));
    }
    if !x.is_zero() {
        filters.push(format!(
            "drawbox=x=0:y={y}:w={x}:h={height}:color=black:t=fill"
        ));
    }
    filters.push(format!(
        r"drawbox=x={right}:y={y}:w=max(0\,iw-{right}):h={height}:color=black:t=fill"
    ));
    filters.push(format!(
        r"drawbox=x=0:y={bottom}:w=iw:h=max(0\,ih-{bottom}):color=black:t=fill"
    ));
    Ok(filters)
}
