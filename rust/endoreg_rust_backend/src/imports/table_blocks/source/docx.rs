//! Read WordprocessingML main-document tables without evaluating fields or
//! opening linked parts. Each top-level table becomes a selectable grid.

use super::document::{CellText, DocumentTables};
use super::workbook::bounded_zip;
use super::{GridSource, SourceError};
use crate::imports::table_blocks::grid::{Rect, TableLimits};
use quick_xml::{
    escape::resolve_xml_entity,
    events::{BytesStart, Event},
    name::{Namespace, ResolveResult},
    NsReader, XmlVersion,
};
use std::borrow::Cow;
use std::collections::BTreeMap;
use std::io::{Read, Seek};
use zip::ZipArchive;

const MAIN_PART: &str = "word/document.xml";
const MAIN_CONTENT_TYPE: &str =
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml";
const PACKAGE_CONTENT_TYPES_NS: &str =
    "http://schemas.openxmlformats.org/package/2006/content-types";
const WORD_NS: &str = "http://schemas.openxmlformats.org/wordprocessingml/2006/main";
const STRICT_WORD_NS: &str = "http://purl.oclc.org/ooxml/wordprocessingml/main";
const MAX_XML_DEPTH: usize = 256;

pub(super) fn open(
    content: &[u8],
    limits: &TableLimits,
) -> Result<Box<dyn GridSource>, SourceError> {
    let mut archive = bounded_zip(content, limits)?;
    check_content_type(xml_text(&read_part(&mut archive, "[Content_Types].xml")?)?)?;
    let document = read_part(&mut archive, MAIN_PART)?;
    parse_tables(xml_text(&document)?, limits)
}

fn read_part(
    archive: &mut ZipArchive<impl Read + Seek>,
    path: &str,
) -> Result<Vec<u8>, SourceError> {
    let reader = archive.by_name(path).map_err(|error| match error {
        zip::result::ZipError::FileNotFound => SourceError::FormatMismatch,
        _ => SourceError::Malformed,
    })?;
    let length = reader.size();
    let mut decoded = Vec::new();
    reader
        .take(length.saturating_add(1))
        .read_to_end(&mut decoded)
        .map_err(|_| SourceError::Malformed)?;
    if decoded.len() as u64 != length {
        return Err(SourceError::Malformed);
    }
    Ok(decoded)
}

fn xml_text(bytes: &[u8]) -> Result<&str, SourceError> {
    let text = std::str::from_utf8(bytes).map_err(|_| SourceError::Malformed)?;
    Ok(text.strip_prefix('\u{feff}').unwrap_or(text))
}

fn attribute<'a>(
    event: &'a BytesStart<'_>,
    reader: &NsReader<&[u8]>,
    name: &str,
    word: bool,
) -> Result<Option<Cow<'a, str>>, SourceError> {
    let mut result = None;
    for attribute in event.attributes() {
        let attribute = attribute.map_err(|_| SourceError::Malformed)?;
        let (namespace, local) = reader.resolver().resolve_attribute(attribute.key);
        if local.as_ref() == name
            && if word {
                is_word(namespace)
            } else {
                matches!(namespace, ResolveResult::Unbound)
            }
        {
            if result.is_some() {
                return Err(SourceError::Malformed);
            }
            result = Some(
                attribute
                    .normalized_value(XmlVersion::Implicit1_0)
                    .map_err(|_| SourceError::Malformed)?,
            );
        }
    }
    Ok(result)
}

fn is_word(namespace: ResolveResult<'_>) -> bool {
    matches!(
        namespace,
        ResolveResult::Bound(Namespace(WORD_NS | STRICT_WORD_NS))
    )
}

fn check_content_type(xml: &str) -> Result<(), SourceError> {
    let mut reader = NsReader::from_str(xml);
    reader.config_mut().expand_empty_elements = true;
    let mut depth = 0;
    let mut root = false;
    let mut main = false;
    loop {
        match reader.read_event().map_err(|_| SourceError::Malformed)? {
            Event::Start(event) => {
                let (namespace, name) = reader.resolver().resolve_element(event.name());
                let package = matches!(
                    namespace,
                    ResolveResult::Bound(Namespace(PACKAGE_CONTENT_TYPES_NS))
                );
                if depth == 0 {
                    if root || !package || name.as_ref() != "Types" {
                        return Err(SourceError::FormatMismatch);
                    }
                    root = true;
                } else if depth == 1
                    && package
                    && name.as_ref() == "Override"
                    && attribute(&event, &reader, "PartName", false)?.as_deref()
                        == Some("/word/document.xml")
                {
                    if main
                        || attribute(&event, &reader, "ContentType", false)?.as_deref()
                            != Some(MAIN_CONTENT_TYPE)
                    {
                        return Err(SourceError::FormatMismatch);
                    }
                    main = true;
                }
                depth = push_depth(depth)?;
            }
            Event::End(_) => depth = pop_depth(depth)?,
            Event::DocType(_) => return Err(SourceError::Malformed),
            Event::Eof if depth == 0 && main => return Ok(()),
            Event::Eof => return Err(SourceError::FormatMismatch),
            _ => {}
        }
    }
}

fn push_depth(depth: usize) -> Result<usize, SourceError> {
    if depth >= MAX_XML_DEPTH {
        return Err(SourceError::Malformed);
    }
    Ok(depth + 1)
}

fn pop_depth(depth: usize) -> Result<usize, SourceError> {
    depth.checked_sub(1).ok_or(SourceError::Malformed)
}

fn parse_tables(xml: &str, limits: &TableLimits) -> Result<Box<dyn GridSource>, SourceError> {
    let mut reader = NsReader::from_str(xml);
    reader.config_mut().expand_empty_elements = true;
    let mut parser = WordTables {
        tables: DocumentTables::new(limits),
        cell_limit: limits.max_cell_chars,
        seen_document: false,
        in_body: false,
        table_depth: None,
        row_depth: None,
        ignored_depth: None,
        cell: None,
        previous_merges: BTreeMap::new(),
        current_merges: BTreeMap::new(),
    };
    let mut depth = 0;
    loop {
        match reader.read_event().map_err(|_| SourceError::Malformed)? {
            Event::Start(event) => {
                depth = push_depth(depth)?;
                let (namespace, name) = reader.resolver().resolve_element(event.name());
                if is_word(namespace) {
                    parser.start(name.as_ref(), &event, &reader, depth)?;
                } else if depth == 1 {
                    return Err(SourceError::FormatMismatch);
                }
            }
            Event::End(event) => {
                let (namespace, name) = reader.resolver().resolve_element(event.name());
                if is_word(namespace) {
                    parser.end(name.as_ref(), depth)?;
                }
                depth = pop_depth(depth)?;
            }
            Event::Text(text) if parser.in_text() => parser.text(&text.xml10_content())?,
            Event::CData(text) if parser.in_text() => parser.text(&text.xml10_content())?,
            Event::GeneralRef(reference) if parser.in_text() => {
                if let Some(character) = reference
                    .resolve_char_ref()
                    .map_err(|_| SourceError::Malformed)?
                {
                    parser.text(character.encode_utf8(&mut [0; 4]))?;
                } else {
                    let name = reference.xml10_content();
                    parser.text(resolve_xml_entity(&name).ok_or(SourceError::Malformed)?)?;
                }
            }
            Event::DocType(_) => return Err(SourceError::Malformed),
            Event::Eof if depth == 0 => return parser.tables.into_source(),
            Event::Eof => return Err(SourceError::Malformed),
            _ => {}
        }
    }
}

struct WordTables {
    tables: DocumentTables,
    cell_limit: usize,
    seen_document: bool,
    in_body: bool,
    table_depth: Option<usize>,
    row_depth: Option<usize>,
    ignored_depth: Option<usize>,
    cell: Option<WordCell>,
    previous_merges: BTreeMap<u32, Rect>,
    current_merges: BTreeMap<u32, Rect>,
}

#[derive(Clone, Copy)]
enum VerticalMerge {
    Start,
    Continue,
}

struct WordCell {
    depth: usize,
    text_depth: Option<usize>,
    text: CellText,
    width: u32,
    merge: Option<VerticalMerge>,
}

impl WordTables {
    fn start(
        &mut self,
        name: &str,
        element: &BytesStart<'_>,
        reader: &NsReader<&[u8]>,
        depth: usize,
    ) -> Result<(), SourceError> {
        if depth == 1 {
            if name != "document" || self.seen_document {
                return Err(SourceError::FormatMismatch);
            }
            self.seen_document = true;
        } else if depth == 2 && name == "body" {
            self.in_body = true;
        }
        if !self.in_body || self.ignored_depth.is_some() {
            return Ok(());
        }
        match name {
            "del" | "moveFrom" | "txbxContent" => self.ignored_depth = Some(depth),
            "tbl" => {
                self.tables.start_table()?;
                self.table_depth = Some(depth);
                self.previous_merges.clear();
            }
            _ if self.table_depth.is_none() => {}
            "tr" => {
                if self.row_depth.is_some() {
                    return Err(SourceError::Malformed);
                }
                self.tables.start_row()?;
                self.row_depth = Some(depth);
            }
            "tc" => {
                if self.row_depth.is_none() || self.cell.is_some() {
                    return Err(SourceError::Malformed);
                }
                self.cell = Some(WordCell {
                    depth,
                    text_depth: None,
                    text: CellText::default(),
                    width: 1,
                    merge: None,
                });
            }
            "gridBefore" if self.row_depth.is_some_and(|row| depth == row + 2) => {
                self.tables
                    .skip_columns(number_attribute(element, reader)?)?;
            }
            "fldSimple" | "fldChar" | "instrText" => return Err(SourceError::FormulaOrErrorCell),
            _ => {
                if let Some(cell) = self.cell.as_mut() {
                    match name {
                        "gridSpan" if depth == cell.depth + 2 => {
                            cell.width = number_attribute(element, reader)?;
                        }
                        "vMerge" if depth == cell.depth + 2 => {
                            cell.merge =
                                Some(match attribute(element, reader, "val", true)?.as_deref() {
                                    Some("restart") => VerticalMerge::Start,
                                    Some("continue") | None => VerticalMerge::Continue,
                                    Some(_) => return Err(SourceError::Malformed),
                                });
                        }
                        "hMerge" if depth == cell.depth + 2 => return Err(SourceError::Malformed),
                        "t" => cell.text_depth = Some(depth),
                        "tab" => cell.text.push("\t", self.cell_limit)?,
                        "br" | "cr" => cell.text.push("\n", self.cell_limit)?,
                        "p" if !cell.text.is_empty() => cell.text.push("\n", self.cell_limit)?,
                        _ => {}
                    }
                }
            }
        }
        Ok(())
    }

    fn end(&mut self, name: &str, depth: usize) -> Result<(), SourceError> {
        if let Some(ignored) = self.ignored_depth {
            if depth == ignored {
                self.ignored_depth = None;
            }
            return Ok(());
        }
        match name {
            "body" if depth == 2 => self.in_body = false,
            "tbl" if self.table_depth == Some(depth) => {
                self.tables.finish_table()?;
                self.table_depth = None;
            }
            "tr" if self.row_depth == Some(depth) => {
                self.previous_merges = std::mem::take(&mut self.current_merges);
                self.row_depth = None;
            }
            "tc" if self.cell.as_ref().is_some_and(|cell| cell.depth == depth) => {
                self.finish_cell()?;
            }
            "t" => {
                if let Some(cell) = self
                    .cell
                    .as_mut()
                    .filter(|cell| cell.text_depth == Some(depth))
                {
                    cell.text_depth = None;
                }
            }
            _ => {}
        }
        Ok(())
    }

    fn finish_cell(&mut self) -> Result<(), SourceError> {
        let cell = self.cell.take().ok_or(SourceError::Malformed)?;
        let continuing = matches!(cell.merge, Some(VerticalMerge::Continue));
        let placed = self
            .tables
            .push_cell(cell.text, cell.width, 1, continuing)?;
        let rect = match cell.merge {
            Some(VerticalMerge::Continue) => {
                let anchor = self
                    .previous_merges
                    .get(&placed.left)
                    .copied()
                    .ok_or(SourceError::Malformed)?;
                self.tables.extend_merge(anchor, placed)?
            }
            Some(VerticalMerge::Start) => placed,
            None => return Ok(()),
        };
        self.current_merges.insert(rect.left, rect);
        Ok(())
    }

    fn in_text(&self) -> bool {
        self.ignored_depth.is_none()
            && self
                .cell
                .as_ref()
                .is_some_and(|cell| cell.text_depth.is_some())
    }

    fn text(&mut self, text: &str) -> Result<(), SourceError> {
        self.cell
            .as_mut()
            .ok_or(SourceError::Malformed)?
            .text
            .push(text, self.cell_limit)
    }
}

fn number_attribute(event: &BytesStart<'_>, reader: &NsReader<&[u8]>) -> Result<u32, SourceError> {
    attribute(event, reader, "val", true)?
        .ok_or(SourceError::Malformed)?
        .parse()
        .map_err(|_| SourceError::Malformed)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::imports::table_blocks::source::document::fixture_limits;
    use std::io::{Cursor, Write};
    use zip::write::SimpleFileOptions;

    fn pack(body: &str, content_type: &str) -> Vec<u8> {
        let mut archive = zip::ZipWriter::new(Cursor::new(Vec::new()));
        archive
            .start_file("[Content_Types].xml", SimpleFileOptions::default())
            .unwrap();
        write!(
            archive,
            "<Types xmlns=\"{PACKAGE_CONTENT_TYPES_NS}\"><Override PartName=\"/{MAIN_PART}\" ContentType=\"{content_type}\"/></Types>",
        ).unwrap();
        archive
            .start_file(MAIN_PART, SimpleFileOptions::default())
            .unwrap();
        write!(
            archive,
            "<w:document xmlns:w=\"{WORD_NS}\"><w:body>{body}</w:body></w:document>"
        )
        .unwrap();
        archive.finish().unwrap().into_inner()
    }

    #[test]
    fn reads_main_document_tables_and_preserves_merges() {
        let limits = fixture_limits();
        let content = pack(
            "<w:p><w:r><w:t>Surrounding text</w:t></w:r></w:p>\
             <w:tbl><w:tr><w:tc><w:tcPr><w:gridSpan w:val=\"2\"/><w:vMerge w:val=\"restart\"/></w:tcPr>\
             <w:p><w:r><w:t>A &amp; B</w:t></w:r></w:p></w:tc>\
             <w:tc><w:p><w:r><w:t>Result</w:t></w:r></w:p></w:tc></w:tr>\
             <w:tr><w:tc><w:tcPr><w:gridSpan w:val=\"2\"/><w:vMerge/></w:tcPr><w:p/></w:tc>\
             <w:tc><w:p><w:r><w:t>7</w:t></w:r></w:p></w:tc></w:tr></w:tbl>",
            MAIN_CONTENT_TYPE,
        );
        let mut source = open(&content, &limits).unwrap();
        assert_eq!(source.sheets()[0].name, "Table 1");
        let grid = source.read_sheet(None, &limits).unwrap();
        assert_eq!(grid.cell(0, 0).to_text(20).unwrap(), "A & B");
        assert_eq!(grid.cell(1, 0).to_text(20).unwrap(), "");
        assert_eq!(grid.cell(1, 2).to_text(20).unwrap(), "7");
        assert_eq!(
            grid.merged,
            [Rect {
                top: 0,
                left: 0,
                height: 2,
                width: 2
            }]
        );
    }

    #[test]
    fn rejects_other_package_types_fields_and_oversized_xml() {
        let limits = fixture_limits();
        let body = "<w:tbl><w:tr><w:tc><w:p><w:fldSimple w:instr=\"=SUM(ABOVE)\"/></w:p></w:tc></w:tr></w:tbl>";
        assert!(matches!(
            open(&pack(body, "text/xml"), &limits),
            Err(SourceError::FormatMismatch)
        ));
        assert!(matches!(
            open(&pack(body, MAIN_CONTENT_TYPE), &limits),
            Err(SourceError::FormulaOrErrorCell)
        ));
        assert!(matches!(
            open(
                &pack(body, MAIN_CONTENT_TYPE),
                &TableLimits {
                    max_expanded_bytes: 10,
                    ..limits
                }
            ),
            Err(SourceError::ExpandedTooLarge)
        ));
    }

    #[test]
    fn refuses_doctype_and_invalid_merge_continuations() {
        let limits = fixture_limits();
        let document = format!(
            "<!DOCTYPE document SYSTEM \"https://example.invalid/word.dtd\"><w:document xmlns:w=\"{WORD_NS}\"/>"
        );
        assert!(matches!(
            parse_tables(&document, &limits),
            Err(SourceError::Malformed)
        ));
        let body = "<w:tbl><w:tr><w:tc><w:tcPr><w:vMerge/></w:tcPr><w:p/></w:tc></w:tr></w:tbl>";
        assert!(matches!(
            open(&pack(body, MAIN_CONTENT_TYPE), &limits),
            Err(SourceError::Malformed)
        ));
    }
}
