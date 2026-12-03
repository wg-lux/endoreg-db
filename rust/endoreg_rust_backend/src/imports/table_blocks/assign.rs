//! Bind a confirmed table and its context to the existing study row projection.

use std::collections::{HashMap, HashSet};

use serde::Deserialize;

use super::cell::{CellError, CellValue};
use super::column::column_keys;
use super::detect::{detect_blocks, key_value_pairs, BlockKind, Orientation};
use super::grid::{column_letters, Grid, Rect};

#[derive(Deserialize)]
struct TableSelector {
    anchor: String,
    header_rows: Option<u8>,
    last_row: Option<u32>,
    orientation: Option<Orientation>,
}

#[derive(Deserialize)]
struct ContextSelector {
    anchor: String,
}

#[derive(Default, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
enum RecordShape {
    #[default]
    Row,
    Grouped {
        key: Vec<String>,
    },
}

#[derive(Deserialize)]
struct Selection {
    header_row: Option<u32>,
    block: Option<TableSelector>,
    #[serde(default)]
    context: Vec<ContextSelector>,
    record_shape: Option<RecordShape>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum SourcePosition {
    Row(u32),
    Column(u32),
}

impl SourcePosition {
    pub(crate) fn column(self) -> Option<String> {
        match self {
            Self::Row(_) => None,
            Self::Column(number) => Some(column_letters(number - 1)),
        }
    }

    pub(crate) fn number(self) -> u32 {
        match self {
            Self::Row(number) | Self::Column(number) => number,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum SelectionError {
    InvalidSelection,
    NoHeader,
    EmptyHeader(u32),
    RowWidthMismatch(u32),
    SourceColumnMissing(u32),
    GroupNotContiguous(SourcePosition),
    Cell(SourcePosition, CellError),
}

impl SelectionError {
    pub(crate) fn code(self) -> &'static str {
        match self {
            Self::InvalidSelection => "invalid_selection",
            Self::NoHeader => "no_header",
            Self::EmptyHeader(_) => "empty_or_duplicate_header",
            Self::RowWidthMismatch(_) => "row_width_mismatch",
            Self::SourceColumnMissing(_) => "source_column_missing",
            Self::GroupNotContiguous(_) => "group_not_contiguous",
            Self::Cell(_, CellError::TooLong) => "cell_too_long",
            Self::Cell(_, CellError::NulCharacter) => "nul_character",
            Self::Cell(_, CellError::NonFinite) => "non_finite_number",
        }
    }

    pub(crate) fn position(self) -> Option<SourcePosition> {
        match self {
            Self::InvalidSelection | Self::NoHeader => None,
            Self::EmptyHeader(row)
            | Self::RowWidthMismatch(row)
            | Self::SourceColumnMissing(row) => Some(SourcePosition::Row(row)),
            Self::GroupNotContiguous(position) | Self::Cell(position, _) => Some(position),
        }
    }
}

struct GroupCursor {
    key_columns: Vec<usize>,
    current_key: Option<Vec<String>>,
    completed_keys: HashSet<Vec<String>>,
}

impl GroupCursor {
    fn new(key_columns: Vec<usize>) -> Self {
        Self {
            key_columns,
            current_key: None,
            completed_keys: HashSet::new(),
        }
    }

    fn advance(
        &mut self,
        values: &[String],
        position: SourcePosition,
    ) -> Result<bool, SelectionError> {
        let key = self
            .key_columns
            .iter()
            .map(|&index| values[index].clone())
            .collect::<Vec<_>>();
        if self.current_key.as_ref() == Some(&key) {
            return Ok(false);
        }
        if self.completed_keys.contains(&key) {
            return Err(SelectionError::GroupNotContiguous(position));
        }
        if let Some(previous) = self.current_key.replace(key) {
            self.completed_keys.insert(previous);
        }
        Ok(true)
    }
}

#[derive(Clone, Copy)]
enum Span {
    Legacy,
    Selected {
        rect: Rect,
        orientation: Orientation,
    },
}

impl Span {
    fn position(self, index: u32) -> SourcePosition {
        match self {
            Self::Legacy => SourcePosition::Row(index + 1),
            Self::Selected { rect, orientation } => {
                let (row, column) = orientation.coordinates(rect, index, 0);
                match orientation {
                    Orientation::Rows => SourcePosition::Row(row + 1),
                    Orientation::Columns => SourcePosition::Column(column + 1),
                }
            }
        }
    }
}

pub(crate) struct ResolvedSelection {
    pub(crate) header: Vec<String>,
    pub(crate) header_row: u32,
    span: Span,
    context_values: Vec<String>,
    next_record: u32,
    end_record: u32,
    max_cell_chars: usize,
    groups: Option<GroupCursor>,
}

pub(crate) type RecordMember = (bool, SourcePosition, Vec<String>);

impl ResolvedSelection {
    pub(crate) fn is_transposed(&self) -> bool {
        matches!(
            self.span,
            Span::Selected {
                orientation: Orientation::Columns,
                ..
            }
        )
    }

    pub(crate) fn next_member(
        &mut self,
        grid: &Grid,
    ) -> Result<Option<RecordMember>, SelectionError> {
        while self.next_record < self.end_record {
            let index = self.next_record;
            let position = self.span.position(index);
            let mut values = self.record_values(grid, index, position)?;
            if values.iter().all(String::is_empty) {
                self.next_record += 1;
                continue;
            }
            if matches!(self.span, Span::Legacy) && values.len() != self.header.len() {
                return Err(SelectionError::RowWidthMismatch(index + 1));
            }
            let group_start = match &mut self.groups {
                Some(groups) => groups.advance(&values, position)?,
                None => true,
            };
            self.next_record += 1;
            values.extend(self.context_values.iter().cloned());
            return Ok(Some((group_start, position, values)));
        }
        Ok(None)
    }

    fn record_values(
        &self,
        grid: &Grid,
        index: u32,
        position: SourcePosition,
    ) -> Result<Vec<String>, SelectionError> {
        let text = |cell: &CellValue| {
            cell.to_text(self.max_cell_chars)
                .map_err(|error| SelectionError::Cell(position, error))
        };
        match self.span {
            Span::Legacy => grid.rows[index as usize].iter().map(text).collect(),
            Span::Selected { rect, orientation } => (0..orientation.field_count(rect))
                .map(|field| {
                    let (row, column) = orientation.coordinates(rect, index, field);
                    text(grid.cell(row, column))
                })
                .collect(),
        }
    }
}

pub(crate) fn resolve(
    grid: &Grid,
    source_json: &str,
    required_keys: &[String],
    max_cell_chars: usize,
) -> Result<ResolvedSelection, SelectionError> {
    let source: Selection =
        serde_json::from_str(source_json).map_err(|_| SelectionError::InvalidSelection)?;
    if let Some(selector) = source.block {
        return resolve_block(
            grid,
            selector,
            source.context,
            source.record_shape,
            required_keys,
            max_cell_chars,
        );
    }
    if !source.context.is_empty()
        || matches!(source.record_shape, Some(RecordShape::Grouped { .. }))
    {
        return Err(SelectionError::InvalidSelection);
    }
    resolve_legacy(grid, source.header_row.unwrap_or(1), max_cell_chars)
}

fn resolve_legacy(
    grid: &Grid,
    header_row: u32,
    max_cell_chars: usize,
) -> Result<ResolvedSelection, SelectionError> {
    let index = header_row
        .checked_sub(1)
        .ok_or(SelectionError::InvalidSelection)?;
    let header = grid
        .rows
        .get(index as usize)
        .ok_or(SelectionError::NoHeader)?;
    let header = header
        .iter()
        .map(|value| {
            value
                .to_text(max_cell_chars)
                .map_err(|error| SelectionError::Cell(SourcePosition::Row(header_row), error))
        })
        .collect::<Result<Vec<_>, _>>()?;
    if header.is_empty() || header.iter().any(String::is_empty) {
        return Err(SelectionError::EmptyHeader(header_row));
    }
    let end_record =
        u32::try_from(grid.rows.len()).map_err(|_| SelectionError::InvalidSelection)?;
    Ok(ResolvedSelection {
        header,
        header_row,
        span: Span::Legacy,
        context_values: Vec::new(),
        next_record: header_row,
        end_record,
        max_cell_chars,
        groups: None,
    })
}

fn anchor(cell: &str) -> Result<Rect, SelectionError> {
    Rect::from_a1(cell)
        .filter(|rect| rect.height == 1 && rect.width == 1 && !cell.contains(':'))
        .ok_or(SelectionError::InvalidSelection)
}

fn resolve_block(
    grid: &Grid,
    selector: TableSelector,
    contexts: Vec<ContextSelector>,
    shape: Option<RecordShape>,
    required_keys: &[String],
    max_cell_chars: usize,
) -> Result<ResolvedSelection, SelectionError> {
    let cell = anchor(&selector.anchor)?;
    let header_row = cell.top + 1;
    let missing = SelectionError::SourceColumnMissing(header_row);
    let orientation = selector.orientation.unwrap_or(Orientation::Rows);
    let blocks = detect_blocks(grid);
    let mut rect = blocks
        .iter()
        .find(|block| block.matches_table_anchor(cell, orientation))
        .map(|block| block.rect)
        .ok_or(missing)?;
    if let Some(last_row) = selector.last_row {
        let last = last_row.checked_sub(1).ok_or(missing)?;
        if last < rect.top || last as usize >= grid.rows.len() {
            return Err(missing);
        }
        rect.height = last - rect.top + 1;
    }
    let header_rows = selector.header_rows.unwrap_or(1);
    let first_record = u32::from(header_rows);
    let end_record = orientation.record_count(rect);
    if header_rows > 3 || first_record >= end_record {
        return Err(missing);
    }
    let mut header: Vec<_> = column_keys(grid, rect, header_rows, orientation)
        .map_err(|error| SelectionError::Cell(SourcePosition::Row(header_row), error))?
        .into_iter()
        .map(|(key, _)| key)
        .collect();
    let data_width = header.len();
    let mut context_values = Vec::new();
    for context in contexts {
        let cell = anchor(&context.anchor)?;
        let block = blocks
            .iter()
            .find(|block| {
                block.kind == BlockKind::KeyValue
                    && block.rect.top == cell.top
                    && block.rect.left == cell.left
            })
            .ok_or(missing)?;
        let (pairs, _) = key_value_pairs(grid, block.rect).ok_or(missing)?;
        for (key, value) in pairs {
            header.push(format!("kv:{key}"));
            context_values.push(value);
        }
    }
    let positions: HashMap<_, _> = header
        .iter()
        .enumerate()
        .map(|(index, key)| (key.as_str(), index))
        .collect();
    if positions.len() != header.len()
        || required_keys
            .iter()
            .any(|key| !positions.contains_key(key.as_str()))
    {
        return Err(missing);
    }
    let groups = match shape.unwrap_or_default() {
        RecordShape::Row => None,
        RecordShape::Grouped { key } => {
            if key.is_empty()
                || key.len() > 10
                || key.iter().collect::<HashSet<_>>().len() != key.len()
            {
                return Err(SelectionError::InvalidSelection);
            }
            let mut columns = Vec::with_capacity(key.len());
            for name in key {
                let index = *positions.get(name.as_str()).ok_or(missing)?;
                // Context is identical for all records and cannot distinguish groups.
                if index < data_width {
                    columns.push(index);
                }
            }
            Some(GroupCursor::new(columns))
        }
    };
    Ok(ResolvedSelection {
        header,
        header_row,
        span: Span::Selected { rect, orientation },
        context_values,
        next_record: first_record,
        end_record,
        max_cell_chars,
        groups,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn grid(rows: &[&[&str]]) -> Grid {
        Grid::new(
            "Cases".to_owned(),
            rows.iter()
                .map(|row| {
                    row.iter()
                        .map(|value| CellValue::Text((*value).to_owned()))
                        .collect()
                })
                .collect(),
            Vec::new(),
        )
    }

    #[test]
    fn legacy_respects_absolute_positions_and_existing_width_errors() {
        let source = grid(&[&["ignored"], &["Key", "Value"], &[], &["a", "b"], &["c"]]);
        let mut selection = resolve(&source, r#"{"header_row":2}"#, &[], 100).unwrap();
        assert_eq!(selection.header, ["Key", "Value"]);
        assert_eq!(
            selection.next_member(&source).unwrap(),
            Some((true, SourcePosition::Row(4), vec!["a".into(), "b".into()]))
        );
        assert_eq!(
            selection.next_member(&source),
            Err(SelectionError::RowWidthMismatch(5))
        );
        assert!(matches!(
            resolve(&source, r#"{"header_row":6}"#, &[], 100),
            Err(SelectionError::NoHeader)
        ));
        let duplicate = grid(&[&["Key", "Key"]]);
        let mut selection = resolve(&duplicate, "{}", &[], 100).unwrap();
        assert_eq!(selection.header, ["Key", "Key"]);
        assert_eq!(selection.next_member(&duplicate).unwrap(), None);
        let empty = grid(&[&["Key", ""]]);
        assert!(matches!(
            resolve(&empty, "{}", &[], 100),
            Err(SelectionError::EmptyHeader(1))
        ));
    }

    #[test]
    fn anchored_context_and_groups_expand_members_without_merging_disjoint_group_keys() {
        let source = grid(&[
            &["Site:", "Centre A"],
            &["Batch:", "Import 1"],
            &[],
            &["Case", "Observation", "Quantity"],
            &["100", "Height", "8.5"],
            &["100", "Width", "5.2"],
            &["101", "Width", "7.2"],
            &["100", "Depth", "6.5"],
        ]);
        let json = r#"{
            "block": {"anchor":"A4", "header_rows":1},
            "context": [{"anchor":"A1"}],
            "record_shape": {"kind":"grouped","key":["Case", "kv:Site"]}
        }"#;
        let mut selection = resolve(&source, json, &["kv:Site".into()], 100).unwrap();
        assert_eq!(
            selection.header,
            ["Case", "Observation", "Quantity", "kv:Site", "kv:Batch"]
        );
        assert_eq!(selection.header_row, 4);
        let first = selection.next_member(&source).unwrap().unwrap();
        assert!(first.0);
        assert_eq!(first.1, SourcePosition::Row(5));
        assert_eq!(first.2, ["100", "Height", "8.5", "Centre A", "Import 1"]);
        assert!(!selection.next_member(&source).unwrap().unwrap().0);
        assert!(selection.next_member(&source).unwrap().unwrap().0);
        assert_eq!(
            selection.next_member(&source),
            Err(SelectionError::GroupNotContiguous(SourcePosition::Row(8)))
        );
        assert!(matches!(
            resolve(&source, json, &["Missing".into()], 100),
            Err(SelectionError::SourceColumnMissing(4))
        ));
    }

    #[test]
    fn selected_anchor_survives_additional_rows_and_duplicate_keys_are_explicit() {
        let short = grid(&[&[], &["", "Case", "Code", "Code"], &["", "110", "A", "B"]]);
        let extended = grid(&[
            &[],
            &["", "Case", "Code", "Code"],
            &["", "110", "A", "B"],
            &["", "111", "C", "D"],
        ]);
        let json = r#"{"block":{"anchor":"B2","header_rows":1}}"#;
        let required = ["Code #2".into()];
        let original = resolve(&short, json, &required, 100).unwrap();
        let mut selected = resolve(&extended, json, &required, 100).unwrap();
        assert_eq!(original.header, ["Case", "Code #1", "Code #2"]);
        assert_eq!(selected.header, original.header);
        let first = selected.next_member(&extended).unwrap().unwrap();
        assert_eq!(first.2[2], "B");
        let second = selected.next_member(&extended).unwrap().unwrap();
        assert_eq!(second.1, SourcePosition::Row(4));
        assert_eq!(second.2[2], "D");

        let changed = grid(&[&[], &["", "Case", "Code", "Result"], &["", "110", "A", "B"]]);
        assert!(matches!(
            resolve(&changed, json, &required, 100),
            Err(SelectionError::SourceColumnMissing(2))
        ));
    }

    #[test]
    fn explicit_transposition_accepts_one_record_with_mixed_types() {
        let source = grid(&[
            &["Case", "one"],
            &["Name", "Example"],
            &["Date", "2026-01-10"],
        ]);
        let json =
            r#"{"block":{"anchor":"A1","header_rows":1,"last_row":3,"orientation":"columns"}}"#;
        let mut selected = resolve(&source, json, &["Case".into()], 100).unwrap();
        assert_eq!(selected.header, ["Case", "Name", "Date"]);
        assert_eq!(
            selected.next_member(&source).unwrap(),
            Some((
                true,
                SourcePosition::Column(2),
                vec!["one".into(), "Example".into(), "2026-01-10".into()]
            ))
        );
        assert_eq!(selected.next_member(&source).unwrap(), None);

        let explicit_context = grid(&[
            &["Case:", "one"],
            &["Name:", "Example"],
            &["Date:", "2026-01-10"],
        ]);
        assert!(matches!(
            resolve(&explicit_context, json, &[], 100),
            Err(SelectionError::SourceColumnMissing(1))
        ));
    }

    #[test]
    fn transposed_rows_have_source_column_positions_and_a_physical_last_row() {
        let source = grid(&[
            &["Case", "101", "102"],
            &["Observation", "Height", "Width"],
            &["Quantity", "8.5", "5.2"],
        ]);
        let json =
            r#"{"block":{"anchor":"A1","header_rows":1,"last_row":2,"orientation":"columns"}}"#;
        let mut selection = resolve(&source, json, &["Case".into()], 100).unwrap();
        assert!(selection.is_transposed());
        assert_eq!(selection.header, ["Case", "Observation"]);
        let first = selection.next_member(&source).unwrap().unwrap();
        assert!(first.0);
        assert_eq!(first.1.number(), 2);
        assert_eq!(first.1.column().as_deref(), Some("B"));
        assert_eq!(first.2, ["101", "Height"]);
    }
}
