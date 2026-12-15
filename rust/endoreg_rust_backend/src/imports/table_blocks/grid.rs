//! Absolute sheet geometry and limits shared by every table source.

use super::cell::CellValue;

#[derive(Clone, Copy, Debug)]
pub(crate) struct TableLimits {
    pub(crate) max_bytes: usize,
    pub(crate) max_expanded_bytes: u64,
    pub(crate) max_rows: u32,
    pub(crate) max_columns: u32,
    pub(crate) max_cell_chars: usize,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub(crate) struct Rect {
    pub(crate) top: u32,
    pub(crate) left: u32,
    pub(crate) height: u32,
    pub(crate) width: u32,
}

impl Rect {
    pub(crate) fn bottom(&self) -> u32 {
        self.top + (self.height - 1)
    }

    pub(crate) fn right(&self) -> u32 {
        self.left + (self.width - 1)
    }

    pub(crate) fn contains(&self, row: u32, column: u32) -> bool {
        (self.top..=self.bottom()).contains(&row) && (self.left..=self.right()).contains(&column)
    }

    pub(crate) fn to_a1(&self) -> String {
        let first = cell_a1(self.top, self.left);
        if self.height == 1 && self.width == 1 {
            first
        } else {
            format!("{first}:{}", cell_a1(self.bottom(), self.right()))
        }
    }

    pub(crate) fn from_a1(range: &str) -> Option<Rect> {
        let (first, last) = range.split_once(':').unwrap_or((range, range));
        Self::from_corners(parse_a1(first)?, parse_a1(last)?)
    }

    pub(crate) fn from_corners(
        (top, left): (u32, u32),
        (bottom, right): (u32, u32),
    ) -> Option<Self> {
        let height = bottom.checked_sub(top)?.checked_add(1)?;
        let width = right.checked_sub(left)?.checked_add(1)?;
        Some(Self {
            top,
            left,
            height,
            width,
        })
    }
}

pub(crate) fn column_letters(column: u32) -> String {
    let mut index = u64::from(column) + 1;
    let mut reversed = Vec::new();
    while index != 0 {
        index -= 1;
        reversed.push(char::from(b'A' + (index % 26) as u8));
        index /= 26;
    }
    reversed.into_iter().rev().collect()
}

fn cell_a1(row: u32, column: u32) -> String {
    format!("{}{}", column_letters(column), u64::from(row) + 1)
}

fn parse_a1(cell: &str) -> Option<(u32, u32)> {
    let boundary = cell.find(|c: char| !c.is_ascii_uppercase())?;
    let (column, row) = cell.split_at(boundary);
    if !row.as_bytes().iter().all(u8::is_ascii_digit) || row.starts_with('0') {
        return None;
    }
    let column = column.bytes().try_fold(0_u64, |number, letter| {
        number
            .checked_mul(26)?
            .checked_add(u64::from(letter - b'A' + 1))
    })?;
    Some((
        u32::try_from(row.parse::<u64>().ok()?.checked_sub(1)?).ok()?,
        u32::try_from(column.checked_sub(1)?).ok()?,
    ))
}

#[derive(Clone, Debug)]
pub(crate) struct SheetInfo {
    pub(crate) name: String,
    pub(crate) used: Option<Rect>,
}

pub(crate) struct Grid {
    pub(crate) sheet: SheetInfo,
    pub(crate) rows: Vec<Vec<CellValue>>,
    pub(crate) merged: Vec<Rect>,
}

impl Grid {
    pub(crate) fn new(name: String, rows: Vec<Vec<CellValue>>, merged: Vec<Rect>) -> Self {
        let mut start = (u32::MAX, u32::MAX);
        let mut end = (0, 0);
        let mut found = false;
        for (row, cells) in rows.iter().enumerate() {
            for (column, _) in cells
                .iter()
                .enumerate()
                .filter(|(_, cell)| !cell.is_empty())
            {
                let (row, column) = (row as u32, column as u32);
                found = true;
                start = (start.0.min(row), start.1.min(column));
                end = (end.0.max(row), end.1.max(column));
            }
        }
        for region in &merged {
            if rows
                .get(region.top as usize)
                .and_then(|row| row.get(region.left as usize))
                .is_some_and(|cell| !cell.is_empty())
            {
                found = true;
                start = (start.0.min(region.top), start.1.min(region.left));
                end = (end.0.max(region.bottom()), end.1.max(region.right()));
            }
        }
        let used = found.then(|| Rect::from_corners(start, end)).flatten();
        Self {
            sheet: SheetInfo { name, used },
            rows,
            merged,
        }
    }

    pub(crate) fn cell(&self, row: u32, column: u32) -> &CellValue {
        self.rows
            .get(row as usize)
            .and_then(|row| row.get(column as usize))
            .unwrap_or(&CellValue::Empty)
    }

    pub(crate) fn merged_region(&self, row: u32, column: u32) -> Option<&Rect> {
        self.merged
            .iter()
            .find(|region| region.contains(row, column))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn fuzz_a1_uses_checked_arithmetic() {
        let mut state = 0xabcdef10_u32;
        for _ in 0..20_000 {
            state = state.wrapping_mul(1_664_525).wrapping_add(1_013_904_223);
            let row = state;
            state = state.wrapping_mul(1_664_525).wrapping_add(1_013_904_223);
            let column = state;
            let single = Rect::from_corners((row, column), (row, column)).unwrap();
            let a1 = single.to_a1();
            assert_eq!(Rect::from_a1(&a1), Some(single));
            assert!(Rect::from_a1(&format!("{a1}0")).is_none() || row < u32::MAX / 10);
            assert!(Rect::from_a1(&format!("{a1}::A1")).is_none());
        }
    }

    #[test]
    fn a1_round_trips_absolute_coordinates() {
        for value in ["A1", "B4:K230", "AA200:ZZ321", "ZZZ42"] {
            assert_eq!(Rect::from_a1(value).unwrap().to_a1(), value);
        }
        for value in [
            "",
            "R0",
            "R01",
            "R+1",
            "A",
            "1",
            "a1",
            "B1:A1",
            "A2:A1",
            "A1:B2:C3",
            "ZZZZZZZZZZZZZZZZZZZ1",
            "A18446744073709551616",
        ] {
            assert!(Rect::from_a1(value).is_none());
        }
    }
}
