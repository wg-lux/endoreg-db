//! Collect rendered cell text and table geometry with the HTML5 tokenizer.

use super::delimited;
use super::document::{CellText, DocumentTables};
use super::{GridSource, SourceError, SourceOptions};
use crate::imports::table_blocks::{cell::CellError, grid::TableLimits};
use html5ever::tendril::StrTendril;
use html5ever::tokenizer::{
    states::RawKind, BufferQueue, Tag, TagKind, Token, TokenSink, TokenSinkResult, Tokenizer,
    TokenizerOpts,
};
use std::cell::RefCell;

pub(super) fn open(
    content: &[u8],
    options: &SourceOptions,
    limits: &TableLimits,
) -> Result<Box<dyn GridSource>, SourceError> {
    let text = delimited::decode(content, options.encoding)?;
    if text.contains('\0') {
        return Err(SourceError::Cell(CellError::NulCharacter));
    }
    let tokenizer = Tokenizer::new(
        HtmlSink(RefCell::new(Ok(HtmlTables {
            tables: DocumentTables::new(limits),
            max_cell_chars: limits.max_cell_chars,
            cell: None,
            in_row: false,
            in_raw: false,
            template_depth: 0,
        }))),
        TokenizerOpts::default(),
    );
    let input = BufferQueue::default();
    let mut remainder = text.as_ref();
    while !remainder.is_empty() {
        let boundary = remainder.floor_char_boundary(remainder.len().min(8192));
        let (chunk, rest) = remainder.split_at(boundary);
        input.push_back(StrTendril::from_slice(chunk));
        let _ = tokenizer.feed(&input);
        if tokenizer.sink.0.borrow().is_err() {
            break;
        }
        remainder = rest;
    }
    tokenizer.end();
    let parsed = tokenizer.sink.0.into_inner()?;
    parsed.tables.into_source()
}

struct HtmlSink(RefCell<Result<HtmlTables, SourceError>>);

impl TokenSink for HtmlSink {
    type Handle = ();

    fn process_token(&self, token: Token, _line: u64) -> TokenSinkResult<()> {
        let mut state = self.0.borrow_mut();
        let Ok(parsed) = state.as_mut() else {
            return TokenSinkResult::Continue;
        };
        match parsed.process(token) {
            Ok(result) => result,
            Err(error) => {
                *state = Err(error);
                TokenSinkResult::Continue
            }
        }
    }
}

struct HtmlTables {
    tables: DocumentTables,
    max_cell_chars: usize,
    cell: Option<HtmlCell>,
    in_row: bool,
    in_raw: bool,
    template_depth: usize,
}

struct HtmlCell {
    text: CellText,
    pending_space: bool,
    width: u32,
    height: u32,
}

fn html_space(character: char) -> bool {
    matches!(character, ' ' | '\t' | '\r' | '\n' | '\x0c')
}

impl HtmlCell {
    fn text(&mut self, text: &str, limit: usize) -> Result<(), SourceError> {
        for part in text.split_inclusive(html_space) {
            let word = part.trim_end_matches(html_space);
            if !word.is_empty() {
                if self.pending_space && !self.text.is_empty() {
                    self.text.push(" ", limit)?;
                }
                self.text.push(word, limit)?;
                self.pending_space = false;
            }
            if word.len() != part.len() {
                self.pending_space = true;
            }
        }
        Ok(())
    }
}

impl HtmlTables {
    fn process(&mut self, token: Token) -> Result<TokenSinkResult<()>, SourceError> {
        match token {
            Token::TagToken(tag) => return self.tag(tag),
            Token::CharacterTokens(text) if !self.in_raw && self.template_depth == 0 => {
                if let Some(cell) = self.cell.as_mut() {
                    cell.text(&text, self.max_cell_chars)?;
                }
            }
            _ => {}
        }
        Ok(TokenSinkResult::Continue)
    }

    fn tag(&mut self, tag: Tag) -> Result<TokenSinkResult<()>, SourceError> {
        let name = tag.name.as_ref();
        if self.in_raw {
            // The tokenizer emits only the matching end tag in a raw text state.
            if tag.kind == TagKind::EndTag {
                self.in_raw = false;
            }
            return Ok(TokenSinkResult::Continue);
        }
        if tag.kind == TagKind::StartTag {
            let raw = match name {
                "script" => Some(RawKind::ScriptData),
                "textarea" | "title" => Some(RawKind::Rcdata),
                "iframe" | "noembed" | "noframes" | "noscript" | "style" | "xmp" => {
                    Some(RawKind::Rawtext)
                }
                _ => None,
            };
            if let Some(raw) = raw {
                self.in_raw = true;
                return Ok(TokenSinkResult::RawData(raw));
            }
            if name == "plaintext" {
                self.in_raw = true;
                return Ok(TokenSinkResult::Plaintext);
            }
        }
        match (tag.kind, name) {
            (TagKind::StartTag, "template") => self.template_depth += 1,
            (TagKind::EndTag, "template") => {
                self.template_depth = self.template_depth.saturating_sub(1);
            }
            _ if self.template_depth > 0 => {}
            (TagKind::StartTag, "table") => self.tables.start_table()?,
            _ if !self.tables.in_table() => {}
            (TagKind::EndTag, "table") => {
                self.finish_row()?;
                self.tables.finish_table()?;
            }
            (TagKind::StartTag, "tr") => {
                self.finish_row()?;
                self.tables.start_row()?;
                self.in_row = true;
            }
            (TagKind::EndTag, "tr") | (_, "thead" | "tbody" | "tfoot" | "caption" | "colgroup") => {
                self.finish_row()?
            }
            (TagKind::StartTag, "td" | "th") => {
                self.finish_cell()?;
                if !self.in_row {
                    self.tables.start_row()?;
                    self.in_row = true;
                }
                self.cell = Some(HtmlCell {
                    text: CellText::default(),
                    pending_space: false,
                    width: span(&tag, "colspan")?,
                    height: span(&tag, "rowspan")?,
                });
            }
            (TagKind::EndTag, "td" | "th") => self.finish_cell()?,
            (TagKind::StartTag, "br" | "p" | "div" | "li") => {
                if let Some(cell) = self.cell.as_mut() {
                    cell.pending_space = true;
                }
            }
            _ => {}
        }
        Ok(TokenSinkResult::Continue)
    }

    fn finish_row(&mut self) -> Result<(), SourceError> {
        self.finish_cell()?;
        self.in_row = false;
        Ok(())
    }

    fn finish_cell(&mut self) -> Result<(), SourceError> {
        if let Some(cell) = self.cell.take() {
            self.tables
                .push_cell(cell.text, cell.width, cell.height, false)?;
        }
        Ok(())
    }
}

fn span(tag: &Tag, name: &str) -> Result<u32, SourceError> {
    let Some(attribute) = tag
        .attrs
        .iter()
        .find(|attribute| &*attribute.name.local == name)
    else {
        return Ok(1);
    };
    attribute
        .value
        .trim()
        .parse()
        .map_err(|_| SourceError::Malformed)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::imports::table_blocks::{
        grid::Rect,
        source::{document::fixture_limits, TextEncoding},
    };

    fn parse(html: &str, limits: &TableLimits) -> Result<Box<dyn GridSource>, SourceError> {
        open(
            html.as_bytes(),
            &SourceOptions {
                delimiter: ',',
                encoding: TextEncoding::Utf8,
            },
            limits,
        )
    }

    #[test]
    fn reads_entities_implicit_closes_and_absolute_merged_regions() {
        let limits = fixture_limits();
        let mut source = parse(
            "<script>let text = '<table><tr><td>fake</td></tr></table>';</script>\
             <table><caption>Private</caption><tr><th rowspan=2>Field<th colspan=2>Measurements\
             <tr><th>A &amp; B<th>Result<br>type<tr><td>Sample<td>1<td>2</table>\
             <table><tr><th>Next</table>",
            &limits,
        )
        .unwrap();
        let sheets: Vec<_> = source
            .sheets()
            .into_iter()
            .map(|sheet| sheet.name)
            .collect();
        assert_eq!(sheets, ["Table 1", "Table 2"]);
        assert!(matches!(
            source.read_sheet(None, &limits),
            Err(SourceError::SheetRequired)
        ));
        let grid = source.read_sheet(Some("Table 1"), &limits).unwrap();
        assert_eq!(grid.sheet.used.unwrap().width, 3);
        assert_eq!(grid.rows[0].len(), 2);
        assert_eq!(grid.cell(1, 0).to_text(20).unwrap(), "");
        assert_eq!(grid.cell(1, 1).to_text(20).unwrap(), "A & B");
        assert_eq!(grid.cell(1, 2).to_text(20).unwrap(), "Result type");
        assert_eq!(
            grid.merged,
            [
                Rect {
                    top: 0,
                    left: 0,
                    height: 2,
                    width: 1
                },
                Rect {
                    top: 0,
                    left: 1,
                    height: 1,
                    width: 2
                },
            ]
        );
    }

    #[test]
    fn bounds_spans_and_rejects_non_table_and_nested_inputs() {
        let limits = fixture_limits();
        assert!(matches!(
            parse("<table><tr><td colspan=999>Value</table>", &limits),
            Err(SourceError::TooManyColumns)
        ));
        assert!(matches!(
            parse("<table><tr><td rowspan=999>Value</table>", &limits),
            Err(SourceError::TooManyRows)
        ));
        assert!(matches!(
            parse("<template><table><tr><td>Value</table></template>", &limits),
            Err(SourceError::FormatMismatch)
        ));
        assert!(matches!(
            parse(
                "<table><tr><td><table><tr><td>Value</table></table>",
                &limits
            ),
            Err(SourceError::Malformed)
        ));
    }
}
