//! Typed layout JSON sent through the shared TableLayout validator. No title
//! or notes text, key-value values, or private samples are serialized here.

use std::collections::{HashMap, HashSet};

use serde::Serialize;
use sha2::{Digest, Sha256};

use crate::errors::NativeError;

use super::column::{column_keys, profile, ColumnProfile, ProfileOptions};
use super::detect::{detect_blocks, Block, BlockKind, DetectionCode, Orientation};
use super::grid::{Grid, Rect, SheetInfo};

#[derive(Serialize)]
struct LayoutSheet<'a> {
    name: &'a str,
    used_range: Option<String>,
}

#[derive(Serialize)]
#[serde(rename_all = "snake_case")]
enum Kind {
    Table,
    KeyValue,
    Title,
    Notes,
}

#[derive(Serialize)]
struct LayoutBlock<'a> {
    id: String,
    sheet: Option<&'a str>,
    range: String,
    kind: Kind,
    header_rows: u8,
    orientation_hint: Orientation,
    columns: Vec<ColumnProfile>,
    keys: Vec<String>,
    reasons: Vec<DetectionCode>,
}

#[derive(Serialize)]
struct LayoutValues {
    block_id: String,
    key: String,
    values: Vec<String>,
    truncated: bool,
}

#[derive(Serialize)]
struct Layout<'a> {
    schema_version: &'static str,
    sheets: Vec<LayoutSheet<'a>>,
    sheet: Option<&'a str>,
    sheet_required: bool,
    blocks: Vec<LayoutBlock<'a>>,
    values: Vec<LayoutValues>,
}

pub(crate) type BlockSamples = Vec<(String, Vec<(String, Vec<String>)>)>;

pub(crate) fn inspect(
    sheets: &[SheetInfo],
    sheet: Option<&str>,
    grid: Option<&Grid>,
    value_columns: &[(String, String)],
    value_limits: (usize, usize),
    sample_limits: Option<(usize, usize)>,
    header_override: Option<(&str, u8, &str)>,
) -> Result<(String, BlockSamples), NativeError> {
    let mut layout = Layout {
        schema_version: "1.0",
        sheets: sheets
            .iter()
            .map(|item| LayoutSheet {
                name: &item.name,
                used_range: if Some(item.name.as_str()) == sheet {
                    grid.and_then(|grid| grid.sheet.used)
                        .map(|range| range.to_a1())
                } else {
                    item.used.map(|range| range.to_a1())
                },
            })
            .collect(),
        sheet,
        sheet_required: grid.is_none(),
        blocks: Vec::new(),
        values: Vec::new(),
    };
    let mut samples = Vec::new();
    if let Some(grid) = grid {
        let requested: HashSet<_> = value_columns
            .iter()
            .map(|(block, key)| (block.as_str(), key.as_str()))
            .collect();
        if requested.len() != value_columns.len() {
            return Err(NativeError::validation("too_many_value_columns".to_owned()));
        }
        let mut available = HashMap::new();
        let mut blocks = detect_blocks(grid);
        if let Some((anchor, header_rows, orientation)) = header_override {
            apply_header_override(&mut blocks, anchor, header_rows, orientation)?;
        }
        for block in blocks {
            let (kind, header_rows) = match block.kind {
                BlockKind::Table { header_rows } => (Kind::Table, header_rows),
                BlockKind::KeyValue => (Kind::KeyValue, 0),
                BlockKind::Title => (Kind::Title, 0),
                BlockKind::Notes => (Kind::Notes, 0),
            };
            let headers = if matches!(kind, Kind::Table) {
                column_keys(grid, block.rect, header_rows, block.orientation_hint).map_err(
                    |_| NativeError::invariant("Invalid cell reached table layout".to_owned()),
                )?
            } else {
                Vec::new()
            };
            let id = block_id(sheet, &block, headers.iter().map(|(key, _)| key.as_str()));
            let mut columns = Vec::new();
            let mut block_samples = Vec::new();
            for (field, header) in headers.into_iter().enumerate() {
                let disclose_values = requested.contains(&(id.as_str(), header.0.as_str()));
                let column = profile(
                    grid,
                    block.rect,
                    block.orientation_hint,
                    header_rows,
                    field as u32,
                    header,
                    ProfileOptions {
                        value_limits,
                        sample_limits,
                        disclose_values,
                    },
                )
                .map_err(|_| {
                    NativeError::invariant("Invalid cell reached table layout".to_owned())
                })?;
                if disclose_values {
                    available.insert(
                        (id.clone(), column.profile.key.clone()),
                        LayoutValues {
                            block_id: id.clone(),
                            key: column.profile.key.clone(),
                            values: column.values,
                            truncated: column.profile.distinct_truncated,
                        },
                    );
                }
                if sample_limits.is_some() {
                    block_samples.push((column.profile.key.clone(), column.samples));
                }
                columns.push(column.profile);
            }
            if !block_samples.is_empty() {
                samples.push((id.clone(), block_samples));
            }
            layout.blocks.push(LayoutBlock {
                id,
                sheet,
                range: block.rect.to_a1(),
                kind,
                header_rows,
                orientation_hint: block.orientation_hint,
                columns,
                keys: block.keys,
                reasons: block.reasons,
            });
        }
        for request in value_columns {
            let values = available
                .remove(request)
                .ok_or_else(|| NativeError::validation("block_source_column_missing".to_owned()))?;
            layout.values.push(values);
        }
    }
    let body = serde_json::to_string(&layout)
        .map_err(|_| NativeError::invariant("Could not encode table layout".to_owned()))?;
    Ok((body, samples))
}

fn apply_header_override(
    blocks: &mut [Block],
    anchor: &str,
    header_rows: u8,
    orientation: &str,
) -> Result<(), NativeError> {
    let invalid_selection =
        || NativeError::validation("table_header_selection_mismatch".to_owned());
    let orientation = match orientation {
        "rows" => Orientation::Rows,
        "columns" => Orientation::Columns,
        _ => return Err(invalid_selection()),
    };
    let anchor = Rect::from_a1(anchor)
        .filter(|cell| cell.height == 1 && cell.width == 1 && !anchor.contains(':'))
        .ok_or_else(invalid_selection)?;
    let block = blocks
        .iter_mut()
        .find(|block| block.matches_table_anchor(anchor, orientation))
        .ok_or_else(invalid_selection)?;
    if header_rows > 3 || u32::from(header_rows) >= orientation.record_count(block.rect) {
        return Err(invalid_selection());
    }
    block.kind = BlockKind::Table { header_rows };
    block.keys.clear();
    block.orientation_hint = orientation;
    Ok(())
}

fn block_id<'a>(
    sheet: Option<&str>,
    block: &Block,
    columns: impl Iterator<Item = &'a str>,
) -> String {
    let mut digest = Sha256::new();
    let mut update = |field: &str| {
        digest.update((field.len() as u64).to_be_bytes());
        digest.update(field.as_bytes());
    };
    update(sheet.unwrap_or_default());
    update(&block.rect.to_a1());
    columns.for_each(update);
    let hash = digest.finalize();
    let mut id = String::from("tb_");
    for byte in hash.iter().take(8) {
        id.push_str(&format!("{byte:02x}"));
    }
    id
}

#[cfg(test)]
mod tests {
    use serde_json::Value;

    use super::super::cell::CellValue;
    use super::*;

    #[test]
    fn layout_only_returns_explicitly_requested_table_values() {
        let rows: &[&[&str]] = &[
            &["private title"],
            &[],
            &["Subject: private context value"],
            &[],
            &["Category", "Count", "Count"],
            &["private row value", "12", "21"],
            &["other row value", "13", "22"],
            &["Note: private note"],
        ];
        let grid = Grid {
            sheet: SheetInfo {
                name: "Synthetic".to_owned(),
                used: Rect::from_a1("A1:C8"),
            },
            rows: rows
                .iter()
                .map(|row| {
                    row.iter()
                        .map(|value| CellValue::Text((*value).to_owned()))
                        .collect()
                })
                .collect(),
            merged: Vec::new(),
        };
        let (body, samples) =
            inspect(&[], None, Some(&grid), &[], (1, 25), Some((1, 25)), None).unwrap();
        for secret in [
            "private title",
            "private context value",
            "private row value",
            "other row value",
            "private note",
        ] {
            assert!(!body.contains(secret), "{secret} should stay private");
        }
        assert!(body.contains("Subject"));
        let layout: Value = serde_json::from_str(&body).unwrap();
        let table = &layout["blocks"][2];
        assert_eq!(table["columns"][1]["key"], "Count #1");
        assert_eq!(table["columns"][1]["source_column"], "B");
        assert_eq!(table["columns"][2]["key"], "Count #2");
        assert_eq!(table["columns"][2]["source_column"], "C");
        let id = table["id"].as_str().unwrap();
        assert_eq!(samples[0].0, id);
        assert_eq!(samples[0].1[0].1, ["private row value"]);
        let (body, samples) = inspect(
            &[],
            None,
            Some(&grid),
            &[(id.to_owned(), "Category".to_owned())],
            (1, 25),
            None,
            None,
        )
        .unwrap();
        let layout: Value = serde_json::from_str(&body).unwrap();
        assert_eq!(layout["values"][0]["values"][0], "private row value");
        assert_eq!(layout["values"][0]["truncated"], true);
        assert!(!body.contains("other row value"));
        assert!(samples.is_empty());
    }

    #[test]
    fn one_record_transposition_requires_explicit_selection_and_keeps_values_private() {
        let grid = Grid::new(
            "Synthetic".to_owned(),
            [
                ["Case", "private identifier"],
                ["Person", "private name"],
                ["Date", "2026-01-10"],
            ]
            .into_iter()
            .map(|row| row.map(|value| CellValue::Text(value.to_owned())).to_vec())
            .collect(),
            Vec::new(),
        );
        let (body, _) = inspect(&[], None, Some(&grid), &[], (200, 255), None, None).unwrap();
        let layout: Value = serde_json::from_str(&body).unwrap();
        assert_eq!(layout["blocks"][0]["kind"], "key_value");
        assert!(!body.contains("private"));
        let (body, _) = inspect(
            &[],
            None,
            Some(&grid),
            &[],
            (200, 255),
            None,
            Some(("A1", 1, "columns")),
        )
        .unwrap();
        let layout: Value = serde_json::from_str(&body).unwrap();
        let table = &layout["blocks"][0];
        assert_eq!(table["kind"], "table");
        assert_eq!(table["keys"], serde_json::json!([]));
        assert_eq!(table["columns"][0]["key"], "Case");
        assert!(!body.contains("private"));
        assert!(!body.contains("2026-01-10"));
    }

    #[test]
    fn ambiguous_headerless_text_stays_private_until_explicit_header_confirmation() {
        let grid = Grid::new(
            "Synthetic".to_owned(),
            vec![
                vec![
                    CellValue::Text("duplicate label".to_owned()),
                    CellValue::Text("duplicate label".to_owned()),
                ],
                vec![
                    CellValue::Text("private identifier".to_owned()),
                    CellValue::Text("private name".to_owned()),
                ],
            ],
            Vec::new(),
        );
        let (body, _) = inspect(&[], None, Some(&grid), &[], (200, 255), None, None).unwrap();
        let layout: Value = serde_json::from_str(&body).unwrap();
        let table = &layout["blocks"][0];
        assert_eq!(table["header_rows"], 0);
        assert_eq!(table["columns"][0]["key"], "col:A");
        assert_eq!(table["columns"][1]["key"], "col:B");
        assert!(!body.contains("duplicate label"));
        assert!(!body.contains("private"));

        let (body, _) = inspect(
            &[],
            None,
            Some(&grid),
            &[],
            (200, 255),
            None,
            Some(("A1", 1, "rows")),
        )
        .unwrap();
        let layout: Value = serde_json::from_str(&body).unwrap();
        let table = &layout["blocks"][0];
        assert_eq!(table["header_rows"], 1);
        assert_eq!(table["columns"][0]["key"], "duplicate label #1");
        assert_eq!(table["columns"][1]["key"], "duplicate label #2");
        assert!(!body.contains("private"));
    }

    #[test]
    fn explicitly_transposes_an_implicit_pair_block_but_preserves_colon_context() {
        let grid = |first_key: &str| {
            Grid::new(
                "Synthetic".to_owned(),
                [
                    [first_key, "24"],
                    ["Observation", "private observation"],
                    ["Verified", "true"],
                ]
                .into_iter()
                .map(|pair| {
                    pair.into_iter()
                        .map(|cell| CellValue::Text(cell.to_owned()))
                        .collect()
                })
                .collect(),
                Vec::new(),
            )
        };
        let implicit = grid("Case");
        let (body, _) = inspect(&[], None, Some(&implicit), &[], (200, 255), None, None).unwrap();
        let layout: Value = serde_json::from_str(&body).unwrap();
        assert_eq!(layout["blocks"][0]["kind"], "key_value");
        assert!(!body.contains("private observation"));

        let choose = |grid: &Grid, anchor, orientation| {
            inspect(
                &[],
                None,
                Some(grid),
                &[],
                (200, 255),
                None,
                Some((anchor, 1, orientation)),
            )
        };
        let (body, _) = choose(&implicit, "A1", "columns").unwrap();
        let layout: Value = serde_json::from_str(&body).unwrap();
        let table = &layout["blocks"][0];
        assert_eq!(table["kind"], "table");
        assert_eq!(table["orientation_hint"], "columns");
        assert_eq!(table["keys"], serde_json::json!([]));
        assert_eq!(table["columns"][1]["key"], "Observation");
        assert!(!body.contains("private observation"));
        assert!(choose(&implicit, "B1", "columns").is_err());
        assert!(choose(&implicit, "A1", "rows").is_err());
        assert!(choose(&grid("Case:"), "A1", "columns").is_err());
    }
}
