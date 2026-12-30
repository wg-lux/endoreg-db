use crate::errors::NativeError;
use num_bigint::{BigInt, Sign};
use pyo3::types::PyInt;
use pyo3::{prelude::*, IntoPyObjectExt};
use pyo3_stub_gen::derive::{gen_stub_pyclass, gen_stub_pymethods};

/// Incremental inclusive byte-range accounting without owning the storage reader.
#[gen_stub_pyclass]
#[pyclass]
pub(crate) struct ByteStreamReadCursor {
    bytes_before_start: BigInt,
    remaining: BigInt,
}

#[gen_stub_pymethods]
#[pymethods]
impl ByteStreamReadCursor {
    #[new]
    fn new(start: &Bound<'_, PyInt>, end: &Bound<'_, PyInt>) -> PyResult<Self> {
        let start: BigInt = start.extract()?;
        let end: BigInt = end.extract()?;
        let remaining = end - &start + 1;
        Ok(Self {
            bytes_before_start: start,
            remaining,
        })
    }

    /// Return the next requested read length, or stop at the inclusive boundary.
    fn next_read_size<'py>(
        &self,
        chunk_size: Bound<'py, PyInt>,
    ) -> PyResult<Option<Bound<'py, PyInt>>> {
        if self.remaining.sign() != Sign::Plus {
            return Ok(None);
        }
        let requested: BigInt = chunk_size.extract()?;
        if requested <= self.remaining {
            return Ok(Some(chunk_size));
        }
        let py = chunk_size.py();
        let size = (&self.remaining).into_bound_py_any(py)?;
        Ok(Some(size.cast_into()?))
    }

    /// Count the bytes actually read after a seekable reader returns data.
    fn record_read(&mut self, length: usize) {
        self.remaining -= length;
    }

    /// Select a local slice and report completion, or skip a preceding chunk.
    fn select_chunk(&mut self, length: usize) -> PyResult<Option<(usize, usize, bool)>> {
        let length = BigInt::from(length);
        if self.bytes_before_start >= length {
            self.bytes_before_start -= length;
            return Ok(None);
        }
        let local_start = self.bytes_before_start.clone().max(BigInt::ZERO);
        self.bytes_before_start -= &length;
        let raw_end = (&local_start + &self.remaining).min(length.clone());
        let local_end = if raw_end.sign() == Sign::Minus {
            (raw_end + length).max(BigInt::ZERO)
        } else {
            raw_end
        };
        let outside = |bound: &str| {
            NativeError::invariant(format!("Read cursor slice {bound} lies outside the chunk"))
        };
        let start = usize::try_from(local_start).map_err(|_| outside("start"))?;
        let end = usize::try_from(local_end).map_err(|_| outside("end"))?;
        self.record_read(end.saturating_sub(start));
        Ok(Some((start, end, self.remaining.sign() != Sign::Plus)))
    }
}

#[cfg(test)]
mod tests {
    use super::ByteStreamReadCursor;
    use num_bigint::BigInt;

    #[test]
    fn skips_prefix_and_selects_only_the_inclusive_range() {
        let mut cursor = ByteStreamReadCursor {
            bytes_before_start: BigInt::from(5),
            remaining: BigInt::from(4),
        };
        assert_eq!(cursor.select_chunk(4).unwrap(), None);
        assert_eq!(cursor.select_chunk(4).unwrap(), Some((1, 4, false)));
        assert_eq!(cursor.select_chunk(4).unwrap(), Some((0, 1, true)));
    }

    #[test]
    fn accepts_positions_larger_than_machine_integers_without_narrowing() {
        let endpoint = BigInt::from(1) << 256usize;
        let mut cursor = ByteStreamReadCursor {
            bytes_before_start: endpoint.clone(),
            remaining: BigInt::from(2),
        };
        assert_eq!(cursor.select_chunk(16).unwrap(), None);
        assert_eq!(cursor.bytes_before_start, endpoint - 16);
        assert_eq!(cursor.remaining, BigInt::from(2));
    }
}
