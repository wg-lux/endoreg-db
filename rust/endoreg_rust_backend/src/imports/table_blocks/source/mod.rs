//! Format adapters: bytes → `Grid`. Phase 0.
//!
//! Every adapter enforces `TableLimits` while decoding and rejects formula and
//! error cells, so later stages only see bounded, value-only grids. New formats
//! (HTML, DOCX or PDF table regions; feature criterion `document_table_sources`)
//! add an adapter here and change nothing downstream.

pub(crate) mod delimited;
mod document;
mod docx;
mod html;
pub(crate) mod workbook;

use super::grid::{Grid, SheetInfo, TableLimits};

/// Declared by the upload's suffix; the adapter verifies the container magic
/// bytes and rejects a mismatch instead of guessing.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum TableFormat {
    Csv,
    Tsv,
    Xlsx,
    Xlsm,
    Xlsb,
    Xls,
    Ods,
    Html,
    Docx,
}

impl TableFormat {
    /// ".csv", ".tsv", ".xlsx", ".xlsm", ".xlsb", ".xls", ".ods".
    pub(crate) fn from_suffix(suffix: &str) -> Option<TableFormat> {
        match suffix {
            ".csv" => Some(Self::Csv),
            ".tsv" => Some(Self::Tsv),
            ".xlsx" => Some(Self::Xlsx),
            ".xlsm" => Some(Self::Xlsm),
            ".xlsb" => Some(Self::Xlsb),
            ".xls" => Some(Self::Xls),
            ".ods" => Some(Self::Ods),
            ".html" | ".htm" => Some(Self::Html),
            ".docx" => Some(Self::Docx),
            _ => None,
        }
    }
}

/// Mirrors lx_dtypes `TableSource`: delimiter and encoding apply to delimited
/// text only. Sheet selection is per call, not per document.
#[derive(Clone, Debug)]
pub(crate) struct SourceOptions {
    pub(crate) delimiter: char,
    pub(crate) encoding: TextEncoding,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum TextEncoding {
    Utf8Sig,
    Utf8,
    Cp1252,
}

impl TextEncoding {
    pub(crate) fn from_name(name: &str) -> Option<Self> {
        match name {
            "utf-8-sig" => Some(Self::Utf8Sig),
            "utf-8" => Some(Self::Utf8),
            "cp1252" => Some(Self::Cp1252),
            _ => None,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum SourceError {
    /// Surfaces as "Malformed table document" (current Python message).
    Malformed,
    TooLarge,
    ExpandedTooLarge,
    TooManyRows,
    TooManyColumns,
    DelimitedLimit(u32),
    UnsupportedCellType,
    FormulaOrErrorCell,
    SheetRequired,
    SheetMissing,
    FormatMismatch,
    Cell(super::cell::CellError),
}

pub(crate) trait GridSource: Send + Sync {
    /// Workbook order; delimited sources have none (matches table_sheet_names).
    fn sheets(&self) -> Vec<SheetInfo>;

    /// `None` selects the only sheet and fails with `SheetRequired` when there
    /// are several, exactly as `_read_table_rows` does today.
    fn read_sheet(
        &mut self,
        sheet: Option<&str>,
        limits: &TableLimits,
    ) -> Result<Grid, SourceError>;
}

pub(crate) fn open_source(
    content: &[u8],
    format: TableFormat,
    options: &SourceOptions,
    limits: &TableLimits,
) -> Result<Box<dyn GridSource>, SourceError> {
    if content.len() > limits.max_bytes {
        return Err(SourceError::TooLarge);
    }
    let zip_magic = content.starts_with(b"PK\x03\x04") || content.starts_with(b"PK\x05\x06");
    let compound_magic = content.starts_with(&[0xD0, 0xCF, 0x11, 0xE0, 0xA1, 0xB1, 0x1A, 0xE1]);
    match format {
        TableFormat::Csv | TableFormat::Tsv if !zip_magic && !compound_magic => {
            Ok(Box::new(delimited::DelimitedSource::new(content, options)?))
        }
        TableFormat::Html if !zip_magic && !compound_magic => html::open(content, options, limits),
        TableFormat::Docx if zip_magic => docx::open(content, limits),
        TableFormat::Xls if compound_magic => Ok(Box::new(workbook::WorkbookSource::new(
            content, format, limits,
        )?)),
        TableFormat::Xlsx | TableFormat::Xlsm | TableFormat::Xlsb | TableFormat::Ods
            if zip_magic =>
        {
            Ok(Box::new(workbook::WorkbookSource::new(
                content, format, limits,
            )?))
        }
        _ => Err(SourceError::FormatMismatch),
    }
}
