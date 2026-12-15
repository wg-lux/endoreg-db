//! Shared grid construction for documents containing separate tables.

use super::{GridSource, SourceError};
use crate::imports::table_blocks::{
    cell::{CellError, CellValue},
    grid::{Grid, Rect, SheetInfo, TableLimits},
};
use std::collections::BTreeMap;

pub(super) struct DocumentTables {
    limits: TableLimits,
    grids: Vec<Grid>,
    table: Option<Table>,
    row_count: u32,
}

#[derive(Default)]
struct Table {
    rows: Vec<Vec<CellValue>>,
    merged: BTreeMap<(u32, u32), Rect>,
    occupied_until: Vec<u32>,
    width: u32,
    next_column: u32,
}

impl DocumentTables {
    pub(super) fn new(limits: &TableLimits) -> Self {
        Self {
            limits: *limits,
            grids: Vec::new(),
            table: None,
            row_count: 0,
        }
    }

    pub(super) fn in_table(&self) -> bool {
        self.table.is_some()
    }

    pub(super) fn start_table(&mut self) -> Result<(), SourceError> {
        if self.in_table() {
            return Err(SourceError::Malformed);
        }
        self.table = Some(Table::default());
        Ok(())
    }

    pub(super) fn start_row(&mut self) -> Result<(), SourceError> {
        let table = self.table.as_mut().ok_or(SourceError::Malformed)?;
        if self.row_count >= self.limits.max_rows {
            return Err(SourceError::TooManyRows);
        }
        self.row_count += 1;
        table.rows.push(Vec::new());
        table.next_column = 0;
        Ok(())
    }

    /// Add leading empty columns declared by a document row.
    pub(super) fn skip_columns(&mut self, columns: u32) -> Result<(), SourceError> {
        if columns > self.limits.max_columns {
            return Err(SourceError::TooManyColumns);
        }
        let table = self.table.as_mut().ok_or(SourceError::Malformed)?;
        let row = table.rows.last().ok_or(SourceError::Malformed)?;
        if !row.is_empty() {
            return Err(SourceError::Malformed);
        }
        table.next_column = columns;
        table.width = table.width.max(columns);
        Ok(())
    }

    /// Store the text at the anchor, and reserve the rest of the merged region.
    pub(super) fn push_cell(
        &mut self,
        text: CellText,
        width: u32,
        height: u32,
        continuing_merge: bool,
    ) -> Result<Rect, SourceError> {
        let table = self.table.as_mut().ok_or(SourceError::Malformed)?;
        let top = u32::try_from(table.rows.len())
            .map_err(|_| SourceError::TooManyRows)?
            .checked_sub(1)
            .ok_or(SourceError::Malformed)?;
        let bottom = top.checked_add(height).ok_or(SourceError::TooManyRows)?;
        if bottom > self.limits.max_rows {
            return Err(SourceError::TooManyRows);
        }
        let mut left = table.next_column;
        while table
            .occupied_until
            .get(left as usize)
            .is_some_and(|&until| until > top)
        {
            left += 1;
        }
        let right = left.checked_add(width).ok_or(SourceError::TooManyColumns)?;
        if right > self.limits.max_columns {
            return Err(SourceError::TooManyColumns);
        }
        if width == 0 || height == 0 {
            return Err(SourceError::Malformed);
        }
        if table
            .occupied_until
            .iter()
            .take(right as usize)
            .skip(left as usize)
            .any(|&until| until > top)
        {
            return Err(SourceError::Malformed);
        }
        if continuing_merge {
            if !text.value.trim().is_empty() {
                return Err(SourceError::Malformed);
            }
        } else {
            let row = table.rows.last_mut().ok_or(SourceError::Malformed)?;
            // Merged boundaries are tracked in used and merged. The trailing
            // empty cells would allocate up to an entire row for one anchor.
            row.resize(left as usize + 1, CellValue::Empty);
            row[left as usize] = CellValue::Text(text.value);
        }
        table.next_column = right;
        table.width = table.width.max(right);
        if height > 1 {
            if table.occupied_until.len() < right as usize {
                table.occupied_until.resize(right as usize, 0);
            }
            table.occupied_until[left as usize..right as usize].fill(bottom);
        }
        let rect = Rect {
            top,
            left,
            height,
            width,
        };
        if !continuing_merge && (width > 1 || height > 1) {
            table.merged.insert((top, left), rect);
        }
        Ok(rect)
    }

    /// Word represents continuation cells explicitly in every participating row.
    pub(super) fn extend_merge(
        &mut self,
        anchor: Rect,
        continuation: Rect,
    ) -> Result<Rect, SourceError> {
        if anchor.left != continuation.left
            || anchor.width != continuation.width
            || anchor.top + anchor.height != continuation.top
        {
            return Err(SourceError::Malformed);
        }
        let table = self.table.as_mut().ok_or(SourceError::Malformed)?;
        let rect = Rect {
            height: anchor.height + 1,
            ..anchor
        };
        table.merged.insert((rect.top, rect.left), rect);
        Ok(rect)
    }

    pub(super) fn finish_table(&mut self) -> Result<(), SourceError> {
        let table = self.table.take().ok_or(SourceError::Malformed)?;
        let height = table.rows.len() as u32;
        if table.occupied_until.iter().any(|&until| until > height) {
            return Err(SourceError::Malformed);
        }
        let width = table.width;
        if width > 0 {
            self.grids.push(Grid {
                sheet: SheetInfo {
                    name: format!("Table {}", self.grids.len() + 1),
                    used: Some(Rect {
                        top: 0,
                        left: 0,
                        height,
                        width,
                    }),
                },
                rows: table.rows,
                merged: table.merged.into_values().collect(),
            });
        }
        Ok(())
    }

    pub(super) fn into_source(self) -> Result<Box<dyn GridSource>, SourceError> {
        if self.in_table() {
            return Err(SourceError::Malformed);
        }
        if self.grids.is_empty() {
            return Err(SourceError::FormatMismatch);
        }
        Ok(Box::new(DocumentSource(self.grids)))
    }
}

struct DocumentSource(Vec<Grid>);

impl GridSource for DocumentSource {
    fn sheets(&self) -> Vec<SheetInfo> {
        self.0.iter().map(|grid| grid.sheet.clone()).collect()
    }

    fn read_sheet(
        &mut self,
        sheet: Option<&str>,
        _limits: &TableLimits,
    ) -> Result<Grid, SourceError> {
        let grid = match sheet {
            Some(name) => self.0.iter().find(|grid| grid.sheet.name == name),
            None if self.0.len() > 1 => return Err(SourceError::SheetRequired),
            None => self.0.first(),
        }
        .ok_or(SourceError::SheetMissing)?;
        Ok(Grid {
            sheet: grid.sheet.clone(),
            rows: grid.rows.clone(),
            merged: grid.merged.clone(),
        })
    }
}

#[derive(Default)]
pub(super) struct CellText {
    value: String,
    chars: usize,
}

impl CellText {
    pub(super) fn push(&mut self, text: &str, limit: usize) -> Result<(), SourceError> {
        let chars = text.chars().count();
        if chars > limit.saturating_sub(self.chars) {
            return Err(SourceError::Cell(CellError::TooLong));
        }
        if text.contains('\0') {
            return Err(SourceError::Cell(CellError::NulCharacter));
        }
        self.value.push_str(text);
        self.chars += chars;
        Ok(())
    }

    pub(super) fn is_empty(&self) -> bool {
        self.value.is_empty()
    }
}

#[cfg(test)]
pub(super) fn fixture_limits() -> TableLimits {
    TableLimits {
        max_bytes: 4096,
        max_expanded_bytes: 16_384,
        max_rows: 8,
        max_columns: 6,
        max_cell_chars: 20,
    }
}
