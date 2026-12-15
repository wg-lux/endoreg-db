//! Deterministic proposals for occupied regions in a bounded table grid.

use std::collections::{HashMap, HashSet};

use serde::{Deserialize, Serialize};

use super::cell::{python_strip, CellValue};
use super::column::{cell_kind, ValueKind};
use super::grid::{Grid, Rect};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum BlockKind {
    Table { header_rows: u8 },
    KeyValue,
    Title,
    Notes,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Orientation {
    Rows,
    Columns,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum DetectionCode {
    SingleCellText,
    MergedTitle,
    KeyValuePairs,
    KeyColonSuffix,
    HeaderDistinctText,
    HeaderMergedGroups,
    HeaderTypeContrast,
    NoHeaderDetected,
    ContinuationMerged,
    SparseTrailingRows,
    TransposedLayout,
}

pub(crate) struct Block {
    pub(crate) rect: Rect,
    pub(crate) kind: BlockKind,
    pub(crate) orientation_hint: Orientation,
    pub(crate) keys: Vec<String>,
    pub(crate) reasons: Vec<DetectionCode>,
}

impl Block {
    pub(crate) fn matches_table_anchor(&self, anchor: Rect, orientation: Orientation) -> bool {
        if (self.rect.top, self.rect.left) != (anchor.top, anchor.left) {
            return false;
        }
        // A two-column block with unlabeled key-value syntax also represents a
        // single transposed record when the researcher explicitly selects it.
        matches!(self.kind, BlockKind::Table { .. })
            || (orientation == Orientation::Columns
                && self.rect.width == 2
                && self.kind == BlockKind::KeyValue
                && self.reasons.contains(&DetectionCode::KeyValuePairs))
    }

    fn new(rect: Rect, kind: BlockKind, code: DetectionCode) -> Self {
        Self {
            rect,
            kind,
            orientation_hint: Orientation::Rows,
            keys: Vec::new(),
            reasons: vec![code],
        }
    }
}

/// A summed-area occupancy index makes each empty-strip check constant time.
/// Merged cells participate only in occupancy and header detection.
struct Occupancy {
    used: Rect,
    sums: Vec<u32>,
    stride: usize,
}

impl Occupancy {
    fn new(grid: &Grid, used: Rect) -> Self {
        let stride = used.width as usize + 1;
        let mut sums = vec![0; stride * (used.height as usize + 1)];
        let mut events: HashMap<u32, Vec<(usize, i32)>> = HashMap::new();
        for merged in &grid.merged {
            if grid.cell(merged.top, merged.left).is_empty() {
                continue;
            }
            let top = merged.top.max(used.top);
            let bottom = merged.bottom().min(used.bottom());
            let left = merged.left.max(used.left);
            let right = merged.right().min(used.right());
            if left > right || top > bottom {
                continue;
            }
            let start = (left - used.left) as usize;
            let end = (right - used.left) as usize + 1;
            events
                .entry(top)
                .or_default()
                .extend([(start, 1), (end, -1)]);
            events
                .entry(bottom + 1)
                .or_default()
                .extend([(start, -1), (end, 1)]);
        }
        let mut active = vec![0; stride];
        for row_offset in 0..used.height as usize {
            let row = used.top + row_offset as u32;
            for &(column, change) in events.get(&row).into_iter().flatten() {
                active[column] += change;
            }
            let mut depth = 0;
            let mut row_filled = 0;
            for (column_offset, change) in active.iter().take(used.width as usize).enumerate() {
                depth += change;
                let column = used.left + column_offset as u32;
                row_filled += u32::from(depth > 0 || !grid.cell(row, column).is_empty());
                let index = row_offset * stride + column_offset + 1;
                sums[index + stride] = sums[index] + row_filled;
            }
        }
        Self { used, sums, stride }
    }

    fn count(&self, rect: Rect) -> u32 {
        let top = (rect.top - self.used.top) as usize;
        let left = (rect.left - self.used.left) as usize;
        let bottom = top + rect.height as usize;
        let right = left + rect.width as usize;
        let before_bottom =
            self.sums[bottom * self.stride + right] - self.sums[bottom * self.stride + left];
        let before_top = self.sums[top * self.stride + right] - self.sums[top * self.stride + left];
        before_bottom - before_top
    }
}

fn occupied_runs(end: u32, mut occupied: impl FnMut(u32) -> bool) -> Vec<(u32, u32)> {
    let mut runs = Vec::new();
    let mut start = None;
    for offset in 0..end {
        if occupied(offset) {
            start.get_or_insert(offset);
        } else if let Some(first) = start.take() {
            runs.push((first, offset - first));
        }
    }
    if let Some(first) = start {
        runs.push((first, end - first));
    }
    runs
}

fn cut_regions(index: &Occupancy, used: Rect) -> Vec<Rect> {
    let mut pending = vec![used];
    let mut regions = Vec::new();
    while let Some(rect) = pending.pop() {
        let rows = occupied_runs(rect.height, |offset| {
            index.count(Rect {
                top: rect.top + offset,
                height: 1,
                ..rect
            }) > 0
        });
        if rows.as_slice() != [(0, rect.height)] {
            pending.extend(rows.into_iter().map(|(start, height)| Rect {
                top: rect.top + start,
                height,
                ..rect
            }));
            continue;
        }
        let columns = occupied_runs(rect.width, |offset| {
            index.count(Rect {
                left: rect.left + offset,
                width: 1,
                ..rect
            }) > 0
        });
        if columns.as_slice() != [(0, rect.width)] {
            pending.extend(columns.into_iter().map(|(start, width)| Rect {
                left: rect.left + start,
                width,
                ..rect
            }));
            continue;
        }
        regions.push(rect);
    }
    regions
}

fn header_text(cell: &CellValue) -> Option<&str> {
    match cell {
        CellValue::Text(raw) if cell_kind(cell) == ValueKind::Text => Some(python_strip(raw)),
        _ => None,
    }
}

fn normalized_key(key: &str) -> Option<&str> {
    let key = python_strip(key);
    (key.chars().count() <= 64
        && key.chars().next().is_some_and(char::is_alphabetic)
        && key
            .chars()
            .all(|ch| ch.is_alphanumeric() || matches!(ch, ' ' | '_' | '-' | '.' | '/')))
    .then_some(key)
}

pub(crate) type KeyValuePairs = Vec<(String, String)>;

/// Key-value data is read here for assignment. Inspection only serializes keys.
pub(crate) fn key_value_pairs(grid: &Grid, rect: Rect) -> Option<(KeyValuePairs, bool)> {
    if rect.width == 1 {
        let mut keys = HashSet::new();
        let pairs = (rect.top..=rect.bottom())
            .map(|row| {
                let (key, value) = header_text(grid.cell(row, rect.left))?.split_once(':')?;
                let key = normalized_key(key)?;
                let value = python_strip(value);
                if value.is_empty() || !keys.insert(key) {
                    return None;
                }
                Some((key.to_owned(), value.to_owned()))
            })
            .collect::<Option<Vec<_>>>()?;
        return Some((pairs, true));
    }
    if !rect.width.is_multiple_of(2) {
        return None;
    }
    let mut keys = HashSet::new();
    let mut pairs = Vec::new();
    let mut explicit = false;
    let mut filled = 0usize;
    let mut value_kinds = [false; ValueKind::Mixed as usize];
    for row in rect.top..=rect.bottom() {
        for column in (rect.left..=rect.right()).step_by(2) {
            let key_cell = grid.cell(row, column);
            let value_cell = grid.cell(row, column + 1);
            if key_cell.is_empty() && value_cell.is_empty() {
                continue;
            }
            let raw = header_text(key_cell)?;
            let key = normalized_key(raw.strip_suffix(':').unwrap_or(raw))?;
            if !keys.insert(key) {
                return None;
            }
            explicit |= raw.ends_with(':');
            let value = value_cell.to_text(usize::MAX).ok()?;
            filled += usize::from(!value.is_empty());
            value_kinds[cell_kind(value_cell) as usize] = true;
            pairs.push((key.to_owned(), value));
        }
    }
    let varied_values = value_kinds[1..].iter().filter(|&&kind| kind).count() > 1;
    if pairs.is_empty()
        || (!explicit && (!(2..=20).contains(&rect.height) || !varied_values))
        || filled * 2 < pairs.len()
    {
        return None;
    }
    Some((pairs, explicit))
}

fn header_candidate(
    grid: &Grid,
    rect: Rect,
    orientation: Orientation,
    record: u32,
) -> Option<bool> {
    let mut distinct = HashSet::new();
    let fields = orientation.field_count(rect);
    let mut filled = 0;
    for field in 0..fields {
        let (row, column) = orientation.coordinates(rect, record, field);
        let cell = grid.cell(row, column);
        if cell.is_empty() {
            continue;
        }
        let text = header_text(cell)?;
        distinct.insert(text);
        filled += 1;
    }
    (filled > 0 && filled * 2 >= fields as usize).then_some(distinct.len() == filled)
}

fn grouped_header_rows(grid: &Grid, rect: Rect) -> u8 {
    // At most two grouping rows followed by the actual column-header row.
    (0..2u32)
        .take_while(|&offset| {
            offset + 2 < rect.height
                && grid.merged.iter().any(|merged| {
                    merged.top == rect.top + offset
                        && merged.width > 1
                        && merged.width < rect.width
                        && merged.left >= rect.left
                        && merged.right() <= rect.right()
                        && header_text(grid.cell(merged.top, merged.left)).is_some()
                })
        })
        .count() as u8
}

fn contrast_below(grid: &Grid, rect: Rect, header_rows: u8) -> bool {
    // Repeated text headings may still be a header if a typed value follows
    // them immediately. Looking at the first occupied value keeps the hint
    // independent of longer future exports.
    (rect.left..=rect.right()).any(|column| {
        if header_text(grid.cell(rect.top + u32::from(header_rows - 1), column)).is_none() {
            return false;
        }
        let first = (rect.top + u32::from(header_rows)..=rect.bottom())
            .map(|row| cell_kind(grid.cell(row, column)))
            .find(|&kind| kind != ValueKind::Empty);
        first.is_some_and(|kind| kind != ValueKind::Text)
    })
}

fn transposed_hint(grid: &Grid, rect: Rect) -> bool {
    if rect.width < 3
        || rect.height < 3
        || header_candidate(grid, rect, Orientation::Columns, 0) != Some(true)
    {
        return false;
    }
    if (rect.top..=rect.bottom()).any(|row| header_text(grid.cell(row, rect.left)).is_none()) {
        return false;
    }
    let mut first_data_kind = None;
    let mut row_kinds_differ = false;
    for row in rect.top..=rect.bottom() {
        let mut row_kinds = (rect.left + 1..=rect.right())
            .map(|column| cell_kind(grid.cell(row, column)))
            .filter(|&kind| kind != ValueKind::Empty)
            .map(|kind| {
                if kind == ValueKind::Integer {
                    ValueKind::Number
                } else {
                    kind
                }
            });
        let Some(first) = row_kinds.next() else {
            return false;
        };
        let Some(second) = row_kinds.next() else {
            return false;
        };
        if second != first || row_kinds.any(|kind| kind != first) {
            return false;
        }
        // A normal textual header followed by uniform numeric data also
        // changes kinds between the first and second rows. Require contrast
        // beyond that boundary before treating the first column as a header.
        if row > rect.top {
            row_kinds_differ |= *first_data_kind.get_or_insert(first) != first;
        }
    }
    row_kinds_differ
}

fn merged_title(grid: &Grid, rect: Rect) -> bool {
    grid.merged_region(rect.top, rect.left)
        .is_some_and(|merged| *merged == rect)
        && header_text(grid.cell(rect.top, rect.left)).is_some()
}

fn explicit_context_row(grid: &Grid, rect: Rect) -> bool {
    let Some(text) = header_text(grid.cell(rect.top, rect.left)) else {
        return false;
    };
    let Some((key, _)) = text.split_once(':') else {
        return false;
    };
    if normalized_key(key).is_none() {
        return false;
    }
    let last = (rect.left..=rect.right())
        .rev()
        .find(|&col| !grid.cell(rect.top, col).is_empty());
    last.is_some_and(|last| {
        key_value_pairs(
            grid,
            Rect {
                width: last - rect.left + 1,
                ..rect
            },
        )
        .is_some_and(|(_, explicit)| explicit)
    })
}

fn separate_margin_rows(grid: &Grid, index: &Occupancy, rect: Rect) -> Vec<Rect> {
    if rect.width < 2 || rect.height < 2 {
        return vec![rect];
    }
    let row_rect = |top| Rect {
        top,
        height: 1,
        ..rect
    };
    let sparse = |row| {
        index.count(row_rect(row)) == 1
            && (rect.left..=rect.right()).any(|col| header_text(grid.cell(row, col)).is_some())
    };
    let mut top = rect.top;
    let mut bottom = rect.bottom();
    while top < bottom
        && (sparse(top)
            || merged_title(grid, row_rect(top))
            || explicit_context_row(grid, row_rect(top)))
    {
        top += 1;
    }
    while bottom > top && sparse(bottom) {
        bottom -= 1;
    }
    if bottom <= top || (top == rect.top && bottom == rect.bottom()) {
        return vec![rect];
    }
    [
        (rect.top, top - rect.top),
        (top, bottom - top + 1),
        (bottom + 1, rect.bottom() - bottom),
    ]
    .into_iter()
    .filter(|&(_, height)| height > 0)
    .flat_map(|(top, height)| {
        cut_regions(
            index,
            Rect {
                top,
                height,
                ..rect
            },
        )
    })
    .collect()
}

fn classify(grid: &Grid, rect: Rect, follows_table: bool, filled: u32) -> Block {
    let first = grid.cell(rect.top, rect.left);
    let is_merged_title = rect.height == 1 && merged_title(grid, rect);
    let header_rows = grouped_header_rows(grid, rect) + 1;
    let has_data = u32::from(header_rows) < rect.height;
    let candidate = header_candidate(grid, rect, Orientation::Rows, u32::from(header_rows - 1));
    let has_contrast = has_data && candidate.is_some() && contrast_below(grid, rect, header_rows);
    if follows_table
        && rect.height <= 3
        && ((rect.width == 1 && header_text(first).is_some())
            || is_merged_title
            || u64::from(filled) * 2 < u64::from(rect.width) * u64::from(rect.height))
    {
        return Block::new(rect, BlockKind::Notes, DetectionCode::SparseTrailingRows);
    }
    if !is_merged_title {
        if let Some((pairs, explicit)) = key_value_pairs(grid, rect) {
            if explicit || !has_contrast {
                let code = if explicit {
                    DetectionCode::KeyColonSuffix
                } else {
                    DetectionCode::KeyValuePairs
                };
                let mut block = Block::new(rect, BlockKind::KeyValue, code);
                block.keys = pairs.into_iter().map(|(key, _)| key).collect();
                return block;
            }
        }
    }
    if rect.height == 1 && (rect.width == 1 || is_merged_title) && header_text(first).is_some() {
        let code = if is_merged_title {
            DetectionCode::MergedTitle
        } else {
            DetectionCode::SingleCellText
        };
        return Block::new(rect, BlockKind::Title, code);
    }
    if !(has_contrast && candidate == Some(false)) && transposed_hint(grid, rect) {
        let mut block = Block::new(
            rect,
            BlockKind::Table { header_rows: 1 },
            DetectionCode::TransposedLayout,
        );
        block.orientation_hint = Orientation::Columns;
        return block;
    }
    let (header_rows, reason) = if has_data && header_rows > 1 && candidate.is_some() {
        (header_rows, DetectionCode::HeaderMergedGroups)
    } else if has_contrast && candidate != Some(true) {
        (header_rows, DetectionCode::HeaderTypeContrast)
    } else if has_contrast {
        (header_rows, DetectionCode::HeaderDistinctText)
    } else {
        (0, DetectionCode::NoHeaderDetected)
    };
    Block::new(rect, BlockKind::Table { header_rows }, reason)
}

pub(crate) fn detect_blocks(grid: &Grid) -> Vec<Block> {
    let Some(used) = grid.sheet.used else {
        return Vec::new();
    };
    let occupied = Occupancy::new(grid, used);
    let mut regions: Vec<_> = cut_regions(&occupied, used)
        .into_iter()
        .flat_map(|rect| separate_margin_rows(grid, &occupied, rect))
        .collect();
    regions.sort_by_key(|region| (region.top, region.left));

    let mut blocks: Vec<Block> = Vec::new();
    let mut table_extents = HashMap::new();
    let mut last_table_row = HashMap::new();
    for rect in regions {
        let follows_table = (rect.left..=rect.right()).any(|col| {
            last_table_row
                .get(&col)
                .is_some_and(|&row| rect.top > row && rect.top - row <= 3)
        });
        let block = classify(grid, rect, follows_table, occupied.count(rect));
        let extent = (rect.left, rect.width);
        if block.kind == (BlockKind::Table { header_rows: 0 })
            && header_candidate(grid, rect, Orientation::Rows, 0).is_none()
        {
            if let Some(previous) = table_extents
                .get(&extent)
                .and_then(|&offset| blocks.get_mut(offset))
            {
                let previous: &mut Block = previous;
                let end = previous.rect.bottom();
                if previous.orientation_hint == Orientation::Rows
                    && rect.top > end
                    && rect.top - end <= 2
                {
                    previous.rect.height = rect.bottom() - previous.rect.top + 1;
                    if !previous
                        .reasons
                        .contains(&DetectionCode::ContinuationMerged)
                    {
                        previous.reasons.push(DetectionCode::ContinuationMerged);
                    }
                    for column in rect.left..=rect.right() {
                        last_table_row.insert(column, rect.bottom());
                    }
                    continue;
                }
            }
        }
        if matches!(block.kind, BlockKind::Table { .. }) {
            table_extents.insert(extent, blocks.len());
            for column in rect.left..=rect.right() {
                last_table_row
                    .entry(column)
                    .and_modify(|row| *row = (*row).max(rect.bottom()))
                    .or_insert(rect.bottom());
            }
        }
        blocks.push(block);
    }
    blocks
}

#[cfg(test)]
mod tests {
    use super::super::grid::SheetInfo;
    use super::*;

    fn grid(rows: &[&[&str]], merged: &[&str]) -> Grid {
        Grid {
            sheet: SheetInfo {
                name: "Synthetic".to_owned(),
                used: Some(Rect {
                    top: 0,
                    left: 0,
                    height: rows.len() as u32,
                    width: rows.iter().map(|row| row.len()).max().unwrap() as u32,
                }),
            },
            rows: rows
                .iter()
                .map(|row| {
                    row.iter()
                        .map(|value| CellValue::Text((*value).to_owned()))
                        .collect()
                })
                .collect(),
            merged: merged
                .iter()
                .map(|range| Rect::from_a1(range).unwrap())
                .collect(),
        }
    }

    #[test]
    fn title_table_and_trailing_note_have_separate_geometry() {
        let grid = grid(
            &[
                &["Synthetic heading", "", ""],
                &["Label", "Date", "Count"],
                &["row1", "2026-04-04", "12"],
                &["Private note"],
            ],
            &["A1:C1"],
        );
        let blocks = detect_blocks(&grid);
        assert_eq!(
            blocks.iter().map(|b| b.rect.to_a1()).collect::<Vec<_>>(),
            ["A1:C1", "A2:C3", "A4"]
        );
        assert_eq!(blocks[0].reasons, [DetectionCode::MergedTitle]);
        assert_eq!(blocks[1].kind, BlockKind::Table { header_rows: 1 });
        assert_eq!(blocks[1].reasons, [DetectionCode::HeaderDistinctText]);
        assert_eq!(blocks[2].reasons, [DetectionCode::SparseTrailingRows]);
    }

    #[test]
    fn two_tables_and_a_single_blank_row_continuation() {
        let grid = grid(
            &[
                &["Code", "Count", "", "Visit", "Value"],
                &["r1", "8", "", "a", "1.5"],
                &[],
                &["r2", "9", "", "b", "3.5"],
            ],
            &[],
        );
        let blocks = detect_blocks(&grid);
        assert_eq!(
            blocks.iter().map(|b| b.rect.to_a1()).collect::<Vec<_>>(),
            ["A1:B4", "D1:E4"]
        );
        assert!(blocks
            .iter()
            .all(|b| b.reasons.contains(&DetectionCode::ContinuationMerged)));
    }

    #[test]
    fn group_headers_context_and_transposed_hints() {
        let merged = grid(
            &[
                &["Subject: Synthetic"],
                &["Visit: 1"],
                &[],
                &["Group", "", "Other"],
                &["Left", "Right", "Only"],
                &["2", "3", "4"],
            ],
            &["A4:B4"],
        );
        let blocks = detect_blocks(&merged);
        assert_eq!(blocks[0].keys, ["Subject", "Visit"]);
        assert_eq!(blocks[0].reasons, [DetectionCode::KeyColonSuffix]);
        assert_eq!(blocks[1].kind, BlockKind::Table { header_rows: 2 });
        assert_eq!(blocks[1].reasons, [DetectionCode::HeaderMergedGroups]);

        let transposed = grid(
            &[
                &["Label", "a", "b"],
                &["Value", "1", "2"],
                &["Verified", "false", "true"],
            ],
            &[],
        );
        let blocks = detect_blocks(&transposed);
        assert_eq!(blocks[0].orientation_hint, Orientation::Columns);
        assert_eq!(blocks[0].reasons, [DetectionCode::TransposedLayout]);
    }

    #[test]
    fn adjacent_paired_context_has_an_independent_anchor() {
        let grid = grid(
            &[
                &["Subject:", "synthetic"],
                &["Visit:", "12"],
                &["Label", "Date", "Count"],
                &["row1", "2026-04-04", "12"],
            ],
            &[],
        );
        let blocks = detect_blocks(&grid);
        assert_eq!(blocks.len(), 2);
        assert_eq!(blocks[0].rect.to_a1(), "A1:B2");
        assert_eq!(blocks[0].keys, ["Subject", "Visit"]);
        assert_eq!(blocks[1].rect.to_a1(), "A3:C4");
    }
}
