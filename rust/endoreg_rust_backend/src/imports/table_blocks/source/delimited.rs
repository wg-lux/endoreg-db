//! Strict CSV and TSV with the legacy CPython quoting and decoding rules.

use std::borrow::Cow;

use super::{GridSource, SourceError, SourceOptions, TextEncoding};
use crate::imports::table_blocks::{
    cell::CellValue,
    grid::{Grid, SheetInfo, TableLimits},
};

pub(crate) struct DelimitedSource {
    text: String,
    delimiter: char,
}

pub(super) fn decode(content: &[u8], encoding: TextEncoding) -> Result<Cow<'_, str>, SourceError> {
    match encoding {
        TextEncoding::Utf8 | TextEncoding::Utf8Sig => {
            let bytes = if matches!(encoding, TextEncoding::Utf8Sig) {
                content.strip_prefix(b"\xef\xbb\xbf").unwrap_or(content)
            } else {
                content
            };
            std::str::from_utf8(bytes)
                .map(Cow::Borrowed)
                .map_err(|_| SourceError::Malformed)
        }
        TextEncoding::Cp1252 => {
            // encoding_rs maps these bytes to C1 controls. CPython's codec
            // leaves them undefined, so importing them would change receipts.
            if content
                .iter()
                .any(|b| matches!(b, 0x81 | 0x8d | 0x8f | 0x90 | 0x9d))
            {
                return Err(SourceError::Malformed);
            }
            encoding_rs::WINDOWS_1252
                .decode_without_bom_handling_and_without_replacement(content)
                .ok_or(SourceError::Malformed)
        }
    }
}

impl DelimitedSource {
    pub(crate) fn new(content: &[u8], options: &SourceOptions) -> Result<Self, SourceError> {
        Ok(Self {
            text: decode(content, options.encoding)?.into_owned(),
            delimiter: options.delimiter,
        })
    }
}

impl GridSource for DelimitedSource {
    fn sheets(&self) -> Vec<SheetInfo> {
        Vec::new()
    }

    fn read_sheet(
        &mut self,
        sheet: Option<&str>,
        limits: &TableLimits,
    ) -> Result<Grid, SourceError> {
        if sheet.is_some() {
            return Err(SourceError::SheetMissing);
        }
        let rows = DelimitedRows::new(self.delimiter, limits).parse(&self.text)?;
        Ok(Grid::new(String::new(), rows, Vec::new()))
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum FieldState {
    Start,
    Unquoted,
    Quoted,
    AfterQuote,
}

/// Python permits a literal quote in an unquoted field, but strict mode
/// rejects text after a closing quote and an unterminated quoted field.
struct DelimitedRows<'a> {
    delimiter: char,
    limits: &'a TableLimits,
    state: FieldState,
    field: String,
    field_chars: usize,
    row: Vec<CellValue>,
    rows: Vec<Vec<CellValue>>,
}

impl<'a> DelimitedRows<'a> {
    fn new(delimiter: char, limits: &'a TableLimits) -> Self {
        Self {
            delimiter,
            limits,
            state: FieldState::Start,
            field: String::new(),
            field_chars: 0,
            row: Vec::new(),
            rows: Vec::new(),
        }
    }

    fn parse(mut self, text: &str) -> Result<Vec<Vec<CellValue>>, SourceError> {
        let mut chars = text.chars().peekable();
        while let Some(c) = chars.next() {
            self.consume(c)?;
            if self.state != FieldState::Quoted && c == '\r' {
                chars.next_if_eq(&'\n');
            }
        }
        if self.state == FieldState::Quoted {
            return Err(SourceError::Malformed);
        }
        if self.state != FieldState::Start || !self.row.is_empty() {
            self.end_row()?;
        }
        Ok(self.rows)
    }

    fn consume(&mut self, c: char) -> Result<(), SourceError> {
        use FieldState::{AfterQuote, Quoted, Start, Unquoted};

        match (self.state, c) {
            (Quoted, '"') => self.state = AfterQuote,
            (AfterQuote, '"') => {
                self.state = Quoted;
                self.append('"')?;
            }
            (Quoted, c) => self.append(c)?,
            (_, '\n' | '\r') => self.end_row()?,
            (Start, '"') => self.state = Quoted,
            (_, c) if c == self.delimiter => self.end_field()?,
            (AfterQuote, _) => return Err(SourceError::Malformed),
            (_, c) => {
                self.state = Unquoted;
                self.append(c)?;
            }
        }
        Ok(())
    }

    fn append(&mut self, c: char) -> Result<(), SourceError> {
        // The default CPython CSV reader uses this bound on raw code points,
        // before stripping whitespace and applying the configured cell limit.
        const LEGACY_RAW_FIELD_LIMIT: usize = 131_072;
        if self.field_chars == LEGACY_RAW_FIELD_LIMIT {
            return Err(SourceError::Malformed);
        }
        self.field.push(c);
        self.field_chars += 1;
        Ok(())
    }

    fn end_field(&mut self) -> Result<(), SourceError> {
        if self.row.len() >= self.limits.max_columns as usize {
            return Err(self.limit_error());
        }
        let value = if self.field.is_empty() {
            CellValue::Empty
        } else {
            CellValue::Text(std::mem::take(&mut self.field))
        };
        value
            .to_text(self.limits.max_cell_chars)
            .map_err(SourceError::Cell)?;
        self.field_chars = 0;
        self.state = FieldState::Start;
        self.row.push(value);
        Ok(())
    }

    fn limit_error(&self) -> SourceError {
        SourceError::DelimitedLimit((self.rows.len() as u32).saturating_add(1))
    }

    fn end_row(&mut self) -> Result<(), SourceError> {
        if self.rows.len() >= self.limits.max_rows as usize {
            return Err(self.limit_error());
        }
        if self.state != FieldState::Start || !self.row.is_empty() {
            self.end_field()?;
        }
        self.rows.push(std::mem::take(&mut self.row));
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const LIMITS: TableLimits = TableLimits {
        max_bytes: 4096,
        max_expanded_bytes: 4096,
        max_rows: 5,
        max_columns: 3,
        max_cell_chars: 64,
    };

    #[test]
    fn parses_ragged_rows_and_quoted_line_endings() {
        let rows = DelimitedRows::new(';', &LIMITS)
            .parse("id;note;\r\n\r\n1;\"a\r\nb \"\"c\"\"\"\n2;l\"m\r3;")
            .unwrap();
        assert_eq!(
            rows,
            vec![
                vec![
                    CellValue::Text("id".into()),
                    CellValue::Text("note".into()),
                    CellValue::Empty
                ],
                vec![],
                vec![
                    CellValue::Text("1".into()),
                    CellValue::Text("a\r\nb \"c\"".into())
                ],
                vec![CellValue::Text("2".into()), CellValue::Text("l\"m".into())],
                vec![CellValue::Text("3".into()), CellValue::Empty],
            ],
        );
    }

    #[test]
    fn rejects_malformed_quoting_and_work_outside_limits() {
        for (text, error) in [
            ("\"unfinished", SourceError::Malformed),
            ("\"closed\"garbage", SourceError::Malformed),
            ("a;b;c;d", SourceError::DelimitedLimit(1)),
            ("\n\r\n\n\n\n\n", SourceError::DelimitedLimit(6)),
            (
                "field\0",
                SourceError::Cell(super::super::super::cell::CellError::NulCharacter),
            ),
        ] {
            assert_eq!(DelimitedRows::new(';', &LIMITS).parse(text), Err(error));
        }
    }

    #[test]
    fn fuzz_quoted_delimited_input_cannot_bypass_limits() {
        let alphabet = ['a', 'ü', '🦀', '"', ';', '\r', '\n', '\0', '\u{001f}'];
        let mut state = 0xf0f0baba_u32;
        for length in (0..100).cycle().take(20_000) {
            let input: String = (0..length)
                .map(|_| {
                    state = state.wrapping_mul(1_664_525).wrapping_add(1_013_904_223);
                    alphabet[(state >> 16) as usize % alphabet.len()]
                })
                .collect();
            if let Ok(rows) = DelimitedRows::new(';', &LIMITS).parse(&input) {
                assert!(rows.len() <= LIMITS.max_rows as usize);
                assert!(rows
                    .iter()
                    .all(|row| row.len() <= LIMITS.max_columns as usize));
                assert!(rows
                    .iter()
                    .flatten()
                    .all(|cell| cell.to_text(LIMITS.max_cell_chars).is_ok()));
            }
        }
    }

    #[test]
    fn decoding_matches_cpython_codecs() {
        assert_eq!(
            decode(b"\xef\xbb\xbftest", TextEncoding::Utf8Sig).unwrap(),
            "test"
        );
        assert_eq!(
            decode(b"\xef\xbb\xbftest", TextEncoding::Utf8).unwrap(),
            "\u{feff}test"
        );
        assert_eq!(decode(b"\x80\xe4", TextEncoding::Cp1252).unwrap(), "€ä");
        for byte in [0x81, 0x8d, 0x8f, 0x90, 0x9d] {
            assert_eq!(
                decode(&[byte], TextEncoding::Cp1252),
                Err(SourceError::Malformed)
            );
        }
        assert_eq!(
            decode(b"\xe4", TextEncoding::Utf8),
            Err(SourceError::Malformed)
        );
    }
}
