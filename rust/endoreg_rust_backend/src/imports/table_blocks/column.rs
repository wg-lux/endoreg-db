//! Shared mapping keys and privacy-bounded column profiles.

use std::collections::{BTreeSet, HashMap, HashSet};

use serde::Serialize;

use super::cell::{CellError, CellValue};
use super::detect::Orientation;
use super::grid::{column_letters, Grid, Rect};

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum ValueKind {
    Empty,
    Text,
    Integer,
    Number,
    Boolean,
    Date,
    Datetime,
    Mixed,
}

#[derive(Serialize)]
pub(crate) struct ColumnProfile {
    pub(crate) key: String,
    header_path: Vec<String>,
    source_column: String,
    value_kind: ValueKind,
    filled: u32,
    distinct: usize,
    pub(crate) distinct_truncated: bool,
}

impl Orientation {
    pub(crate) fn field_count(self, rect: Rect) -> u32 {
        match self {
            Self::Rows => rect.width,
            Self::Columns => rect.height,
        }
    }

    pub(crate) fn record_count(self, rect: Rect) -> u32 {
        match self {
            Self::Rows => rect.height,
            Self::Columns => rect.width,
        }
    }

    fn field_start(self, rect: Rect) -> u32 {
        match self {
            Self::Rows => rect.left,
            Self::Columns => rect.top,
        }
    }

    pub(crate) fn coordinates(self, rect: Rect, record: u32, field: u32) -> (u32, u32) {
        match self {
            Self::Rows => (rect.top + record, rect.left + field),
            Self::Columns => (rect.top + field, rect.left + record),
        }
    }
}

pub(crate) type Header = (String, Vec<String>);

/// Derive mapping keys once for both assignment and inspection. The data rows
/// always use the physical cell; merged-anchor substitution is for headers only.
pub(crate) fn column_keys(
    grid: &Grid,
    rect: Rect,
    header_rows: u8,
    orientation: Orientation,
) -> Result<Vec<Header>, CellError> {
    let headers: Result<Vec<_>, _> = (0..orientation.field_count(rect))
        .map(|field| {
            let mut path = Vec::new();
            let mut previous_anchor = None;
            for record in 0..u32::from(header_rows).min(orientation.record_count(rect)) {
                let (row, column) = orientation.coordinates(rect, record, field);
                let anchor = grid
                    .merged_region(row, column)
                    .map_or((row, column), |region| (region.top, region.left));
                if previous_anchor == Some(anchor) {
                    continue;
                }
                previous_anchor = Some(anchor);
                let value = grid.cell(anchor.0, anchor.1).to_text(usize::MAX)?;
                if !value.is_empty() {
                    path.push(value);
                }
            }
            let key = if path.is_empty() {
                format!(
                    "col:{}",
                    column_letters(orientation.field_start(rect) + field)
                )
            } else {
                path.join(" / ")
            };
            Ok((key, path))
        })
        .collect();
    let mut headers = headers?;
    let mut counts = HashMap::new();
    for (key, _) in &headers {
        *counts.entry(key.clone()).or_insert(0usize) += 1;
    }
    let mut taken: HashSet<_> = counts.keys().cloned().collect();
    let mut occurrences = HashMap::new();
    for (key, _) in &mut headers {
        if counts.get(key).copied().unwrap_or_default() <= 1 {
            continue;
        }
        let occurrence = occurrences.entry(key.clone()).or_insert(0usize);
        *occurrence += 1;
        let mut candidate = format!("{key} #{occurrence}");
        // Preserve literal source headers even when they resemble generated keys.
        while !taken.insert(candidate.clone()) {
            candidate.push_str(&format!(" #{occurrence}"));
        }
        *key = candidate;
    }
    Ok(headers)
}

pub(crate) fn cell_kind(value: &CellValue) -> ValueKind {
    match value {
        CellValue::Empty => ValueKind::Empty,
        CellValue::Integer(_) => ValueKind::Integer,
        CellValue::Number(n) if n.fract() == 0.0 => ValueKind::Integer,
        CellValue::Number(_) => ValueKind::Number,
        CellValue::Bool(_) => ValueKind::Boolean,
        CellValue::Date(_) => ValueKind::Date,
        CellValue::DateTime(value) if value.time() == chrono::NaiveTime::MIN => ValueKind::Date,
        CellValue::DateTime(_) => ValueKind::Datetime,
        CellValue::Text(raw) => {
            let text = super::cell::python_strip(raw);
            let digits = text.strip_prefix(['+', '-']).unwrap_or(text);
            if text.is_empty() {
                ValueKind::Empty
            } else if matches!(text, "true" | "false") {
                ValueKind::Boolean
            } else if !digits.is_empty() && digits.bytes().all(|byte| byte.is_ascii_digit()) {
                ValueKind::Integer
            } else if digits.contains(['.', 'e', 'E'])
                && digits.bytes().any(|byte| byte.is_ascii_digit())
                && text.parse::<f64>().is_ok_and(f64::is_finite)
            {
                ValueKind::Number
            } else if text.len() == 10
                && text.as_bytes().get(4) == Some(&b'-')
                && text.as_bytes().get(7) == Some(&b'-')
                && chrono::NaiveDate::parse_from_str(text, "%Y-%m-%d").is_ok()
            {
                ValueKind::Date
            } else if text.contains('T')
                && chrono::NaiveDateTime::parse_from_str(text, "%Y-%m-%dT%H:%M:%S%.f").is_ok()
            {
                ValueKind::Datetime
            } else {
                ValueKind::Text
            }
        }
    }
}

fn within_chars(value: &str, max_chars: usize) -> bool {
    value.len() <= max_chars || value.chars().nth(max_chars).is_none()
}

pub(crate) struct ColumnData {
    pub(crate) profile: ColumnProfile,
    pub(crate) values: Vec<String>,
    pub(crate) samples: Vec<String>,
}

pub(crate) struct ProfileOptions {
    pub(crate) value_limits: (usize, usize),
    pub(crate) sample_limits: Option<(usize, usize)>,
    pub(crate) disclose_values: bool,
}

pub(crate) fn profile(
    grid: &Grid,
    rect: Rect,
    orientation: Orientation,
    header_rows: u8,
    field: u32,
    (key, header_path): Header,
    options: ProfileOptions,
) -> Result<ColumnData, CellError> {
    let (max_values, max_value_chars) = options.value_limits;
    let mut kinds = [0u32; ValueKind::Mixed as usize];
    let mut filled = 0u32;
    let mut distinct = BTreeSet::new();
    let mut distinct_truncated = false;
    let mut samples = Vec::new();
    for record in u32::from(header_rows)..orientation.record_count(rect) {
        let (row, column) = orientation.coordinates(rect, record, field);
        let cell = grid.cell(row, column);
        let kind = cell_kind(cell);
        if kind == ValueKind::Empty {
            continue;
        }
        filled += 1;
        kinds[kind as usize] += 1;
        let value = cell.to_text(usize::MAX)?;
        if options
            .sample_limits
            .is_some_and(|(count, chars)| samples.len() < count && within_chars(&value, chars))
        {
            samples.push(value.clone());
        }
        if distinct.contains(&value) {
            continue;
        }
        if distinct.len() < max_values && within_chars(&value, max_value_chars) {
            distinct.insert(value);
        } else {
            distinct_truncated = true;
        }
    }
    let value_kind = if filled == 0 {
        ValueKind::Empty
    } else {
        [
            ValueKind::Text,
            ValueKind::Integer,
            ValueKind::Number,
            ValueKind::Boolean,
            ValueKind::Date,
            ValueKind::Datetime,
        ]
        .into_iter()
        .find(|kind| u64::from(kinds[*kind as usize]) * 10 >= u64::from(filled) * 9)
        .unwrap_or(ValueKind::Mixed)
    };
    Ok(ColumnData {
        profile: ColumnProfile {
            key,
            header_path,
            source_column: column_letters(orientation.field_start(rect) + field),
            value_kind,
            filled,
            distinct: distinct.len(),
            distinct_truncated,
        },
        values: if options.disclose_values {
            distinct.into_iter().collect()
        } else {
            Vec::new()
        },
        samples,
    })
}

#[cfg(test)]
mod tests {
    use super::super::grid::SheetInfo;
    use super::*;

    #[test]
    fn header_paths_use_merged_groups_and_unique_keys() {
        let rect = Rect {
            top: 0,
            left: 0,
            height: 3,
            width: 5,
        };
        let row = |values: &[&str]| {
            values
                .iter()
                .map(|value| CellValue::Text((*value).to_owned()))
                .collect()
        };
        let grid = Grid {
            sheet: SheetInfo {
                name: "Synthetic".to_owned(),
                used: Some(rect),
            },
            rows: vec![
                row(&["Exam", "", "", "", ""]),
                row(&["Date", "Date", "", "Visit", "Visit"]),
            ],
            merged: vec![Rect {
                top: 0,
                left: 0,
                height: 1,
                width: 2,
            }],
        };
        let keys = column_keys(&grid, rect, 2, Orientation::Rows).unwrap();
        assert_eq!(
            keys.into_iter().map(|(key, _)| key).collect::<Vec<_>>(),
            [
                "Exam / Date #1",
                "Exam / Date #2",
                "col:C",
                "Visit #1",
                "Visit #2"
            ]
        );
    }
}
