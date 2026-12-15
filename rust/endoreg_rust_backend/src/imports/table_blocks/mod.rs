//! Bounded table snapshot bindings. Rust decodes and selects source cells;
//! Python owns mapping validation, clinical projection and persistence.

pub(crate) mod assign;
pub(crate) mod cell;
pub(crate) mod column;
pub(crate) mod detect;
pub(crate) mod grid;
pub(crate) mod layout;
pub(crate) mod source;

use self::assign::{ResolvedSelection, SelectionError};
use self::cell::{CellError, CellValue};
use self::grid::{Grid, TableLimits};
use self::source::{GridSource, SourceError, SourceOptions, TableFormat, TextEncoding};
use crate::errors::{validation_error, NativeError};
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedBytes;
use pyo3_stub_gen::derive::{gen_stub_pyclass, gen_stub_pymethods};
use std::sync::Arc;

fn source_error(error: SourceError) -> PyErr {
    let code = match error {
        SourceError::DelimitedLimit(row) => {
            return validation_error(("table_limit_exceeded", row, None::<String>));
        }
        SourceError::Malformed => "malformed_table_document",
        SourceError::TooLarge => "table_too_large",
        SourceError::ExpandedTooLarge => "workbook_expanded_too_large",
        SourceError::FormulaOrErrorCell => "formula_or_error_cell",
        SourceError::SheetRequired => "sheet_required",
        SourceError::SheetMissing => "sheet_missing",
        SourceError::FormatMismatch => "format_mismatch",
        SourceError::TooManyRows | SourceError::TooManyColumns => "table_limit_exceeded",
        SourceError::UnsupportedCellType => "unsupported_cell_type",
        SourceError::Cell(CellError::TooLong) => "cell_too_long",
        SourceError::Cell(CellError::NulCharacter) => "nul_character",
        SourceError::Cell(CellError::NonFinite) => "non_finite_number",
    };
    validation_error((code,))
}

fn selection_error(error: SelectionError) -> PyErr {
    let (row, column) = error.position().map_or((None, None), |position| {
        let column = position.column();
        (column.is_none().then(|| position.number()), column)
    });
    validation_error((error.code(), row, column))
}

/// Private row source and inspection view of one bounded uploaded document.
#[gen_stub_pyclass]
#[pyclass]
pub(crate) struct TableDocument {
    source: Box<dyn GridSource>,
    limits: TableLimits,
    cached: Option<(Option<String>, Arc<Grid>)>,
}

impl TableDocument {
    fn grid(&mut self, sheet: Option<&str>) -> Result<Arc<Grid>, SourceError> {
        if let Some((cached_sheet, grid)) = &self.cached {
            if cached_sheet.as_deref() == sheet {
                return Ok(Arc::clone(grid));
            }
        }
        let grid = Arc::new(self.source.read_sheet(sheet, &self.limits)?);
        self.cached = Some((sheet.map(str::to_owned), Arc::clone(&grid)));
        Ok(grid)
    }
}

type PrefillSamples = Vec<(String, Vec<(String, Vec<String>)>)>;
type RowMember = (bool, u32, Vec<String>);

#[gen_stub_pymethods]
#[pymethods]
impl TableDocument {
    #[new]
    #[allow(clippy::too_many_arguments)]
    fn new(
        py: Python<'_>,
        content: PyBackedBytes,
        format: &str,
        delimiter: char,
        encoding: &str,
        max_bytes: usize,
        max_expanded_bytes: u64,
        max_rows: u32,
        max_columns: u32,
        max_cell_chars: usize,
    ) -> PyResult<Self> {
        let format = TableFormat::from_suffix(format)
            .ok_or_else(|| validation_error(("unsupported_table_format",)))?;
        let encoding = TextEncoding::from_name(encoding)
            .ok_or_else(|| validation_error(("unsupported_table_encoding",)))?;
        let options = SourceOptions {
            delimiter,
            encoding,
        };
        let limits = TableLimits {
            max_bytes,
            max_expanded_bytes,
            max_rows,
            max_columns,
            max_cell_chars,
        };
        let source = py
            .allow_threads(|| source::open_source(&content, format, &options, &limits))
            .map_err(source_error)?;
        Ok(Self {
            source,
            limits,
            cached: None,
        })
    }

    fn sheet_names(&self) -> Vec<String> {
        self.source
            .sheets()
            .into_iter()
            .map(|sheet| sheet.name)
            .collect()
    }

    /// Return the public layout JSON and private samples for server-side prefill.
    #[pyo3(signature = (value_columns, value_limits, sheet=None, sample_limits=None, header_override=None))]
    fn layout(
        &mut self,
        py: Python<'_>,
        value_columns: Vec<(String, String)>,
        value_limits: (usize, usize, usize),
        sheet: Option<&str>,
        sample_limits: Option<(usize, usize)>,
        header_override: Option<(String, u8, String)>,
    ) -> PyResult<(String, PrefillSamples)> {
        let (max_columns, max_values, max_chars) = value_limits;
        if value_columns.len() > max_columns {
            return Err(validation_error(("too_many_value_columns",)));
        }
        let sheets = self.source.sheets();
        let grid = if sheets.len() > 1 && sheet.is_none() {
            None
        } else {
            Some(
                py.allow_threads(|| self.grid(sheet))
                    .map_err(source_error)?,
            )
        };
        let inspected_sheet = grid
            .as_ref()
            .filter(|_| !sheets.is_empty())
            .map(|grid| grid.sheet.name.as_str());
        py.allow_threads(|| {
            layout::inspect(
                &sheets,
                inspected_sheet,
                grid.as_deref(),
                &value_columns,
                (max_values, max_chars),
                sample_limits,
                header_override
                    .as_ref()
                    .map(|(anchor, count, orientation)| {
                        (anchor.as_str(), *count, orientation.as_str())
                    }),
            )
        })
        .map_err(Into::into)
    }

    #[pyo3(signature = (selection_json, required_keys, sheet=None))]
    fn rows(
        &mut self,
        py: Python<'_>,
        selection_json: &str,
        required_keys: Vec<String>,
        sheet: Option<&str>,
    ) -> PyResult<RowStream> {
        let grid = py
            .allow_threads(|| self.grid(sheet))
            .map_err(source_error)?;
        let selection = py
            .allow_threads(|| {
                assign::resolve(
                    &grid,
                    selection_json,
                    &required_keys,
                    self.limits.max_cell_chars,
                )
            })
            .map_err(selection_error)?;
        Ok(RowStream { grid, selection })
    }

    /// Return raw delimited fields for typed import adapters owning normalization.
    fn delimited_rows(&mut self, py: Python<'_>) -> PyResult<Vec<Vec<String>>> {
        let grid = py
            .allow_threads(|| self.source.read_sheet(None, &self.limits))
            .map_err(source_error)?;
        py.allow_threads(move || {
            grid.rows
                .into_iter()
                .map(|row| {
                    row.into_iter()
                        .map(|cell| match cell {
                            CellValue::Text(value) => Ok(value),
                            CellValue::Empty => Ok(String::new()),
                            _ => Err(NativeError::validation(
                                "Expected delimited text cells".into(),
                            )),
                        })
                        .collect()
                })
                .collect::<Result<_, _>>()
        })
        .map_err(Into::into)
    }
}

/// Stream selected rows or long-format record members in source order.
#[gen_stub_pyclass]
#[pyclass]
pub(crate) struct RowStream {
    grid: Arc<Grid>,
    selection: ResolvedSelection,
}

#[gen_stub_pymethods]
#[pymethods]
impl RowStream {
    #[getter]
    fn header(&self) -> Vec<String> {
        self.selection.header.clone()
    }

    #[getter]
    fn header_row(&self) -> u32 {
        self.selection.header_row
    }

    #[getter]
    fn is_transposed(&self) -> bool {
        self.selection.is_transposed()
    }

    fn next_member(&mut self, py: Python<'_>) -> PyResult<Option<RowMember>> {
        py.allow_threads(|| self.selection.next_member(&self.grid))
            .map(|member| {
                member.map(|(start, position, values)| (start, position.number(), values))
            })
            .map_err(selection_error)
    }
}
