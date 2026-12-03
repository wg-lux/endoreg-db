//! Workbook adapters using calamine for typed cell decoding.

use std::{
    collections::HashMap,
    io::{self, BufReader, Cursor, Read},
    path::Path,
    sync::Arc,
};

use calamine::{Data, DataRef, Dimensions, Ods, Range, Reader, Sheets, Xls, Xlsb, Xlsx};
use chrono::{NaiveDate, NaiveDateTime, NaiveTime, TimeDelta};
use quick_xml::{
    escape::unescape,
    events::{BytesStart, Event},
    Reader as XmlReader,
};
use zip::ZipArchive;

use super::{GridSource, SourceError, TableFormat};
use crate::imports::table_blocks::{
    cell::{CellError, CellValue},
    grid::{Grid, Rect, SheetInfo, TableLimits},
};

const XLSX_MAIN: &str =
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml";
const XLSM_MAIN: &str = "application/vnd.ms-excel.sheet.macroEnabled.main+xml";
const ODS_MIME: &[u8] = b"application/vnd.oasis.opendocument.spreadsheet";

pub(crate) struct WorkbookSource {
    workbook: Sheets<Cursor<Arc<[u8]>>>,
    xlsx_package: Option<(Arc<[u8]>, String)>,
    legacy_epoch_1904: bool,
}

impl WorkbookSource {
    pub(crate) fn new(
        content: &[u8],
        format: TableFormat,
        limits: &TableLimits,
    ) -> Result<Self, SourceError> {
        let (legacy_epoch_1904, workbook_part) = if format == TableFormat::Xls {
            (preflight_biff(content, limits)?, None)
        } else {
            let mut archive = bounded_zip(content, limits)?;
            let workbook_part = check_zip_format(&mut archive, format)?;
            match format {
                TableFormat::Ods => preflight_ods(&mut archive, limits)?,
                TableFormat::Xlsb => preflight_xlsb(&mut archive)?,
                _ => {}
            }
            (false, workbook_part)
        };
        let content: Arc<[u8]> = Arc::from(content);
        let xlsx_package = workbook_part.map(|part| (Arc::clone(&content), part));
        let cursor = Cursor::new(content);
        let workbook = match format {
            TableFormat::Xlsx | TableFormat::Xlsm => {
                Sheets::Xlsx(Xlsx::new(cursor).map_err(|_| SourceError::Malformed)?)
            }
            TableFormat::Xlsb => {
                Sheets::Xlsb(Xlsb::new(cursor).map_err(|_| SourceError::Malformed)?)
            }
            TableFormat::Xls => Sheets::Xls(Xls::new(cursor).map_err(|_| SourceError::Malformed)?),
            TableFormat::Ods => Sheets::Ods(Ods::new(cursor).map_err(|_| SourceError::Malformed)?),
            _ => return Err(SourceError::FormatMismatch),
        };
        Ok(Self {
            workbook,
            xlsx_package,
            legacy_epoch_1904,
        })
    }
}

/// Check declared and actual expanded sizes before any workbook parser is
/// allowed to open the archive. `take` prevents a dishonest directory from
/// turning admission itself into an unbounded inflate.
pub(super) fn bounded_zip<'a>(
    content: &'a [u8],
    limits: &TableLimits,
) -> Result<ZipArchive<Cursor<&'a [u8]>>, SourceError> {
    let mut archive = ZipArchive::new(Cursor::new(content)).map_err(|_| SourceError::Malformed)?;
    let mut remaining = limits.max_expanded_bytes;
    for index in 0..archive.len() {
        let file = archive
            .by_index(index)
            .map_err(|_| SourceError::Malformed)?;
        let size = file.size();
        if size > remaining {
            return Err(SourceError::ExpandedTooLarge);
        }
        let count = io::copy(&mut file.take(remaining.saturating_add(1)), &mut io::sink())
            .map_err(|_| SourceError::Malformed)?;
        if count > remaining {
            return Err(SourceError::ExpandedTooLarge);
        }
        if count != size {
            return Err(SourceError::Malformed);
        }
        remaining -= count;
    }
    Ok(archive)
}

/// XLSB cell streams are framed binary records. Check declared record lengths
/// against verified member sizes before the decoder allocates its record buffer.
fn preflight_xlsb(archive: &mut ZipArchive<Cursor<&[u8]>>) -> Result<(), SourceError> {
    for index in 0..archive.len() {
        let file = archive
            .by_index(index)
            .map_err(|_| SourceError::Malformed)?;
        let name = file
            .name()
            .map_err(|_| SourceError::Malformed)?
            .to_ascii_lowercase();
        let kind = name.strip_prefix("xl/").unwrap_or_default();
        let is_sheet = [
            "worksheets/",
            "chartsheets/",
            "dialogsheets/",
            "macrosheets/",
        ]
        .iter()
        .any(|prefix| kind.starts_with(prefix));
        if !matches!(kind, "workbook.bin" | "sharedstrings.bin" | "styles.bin")
            && !(is_sheet && kind.ends_with(".bin"))
        {
            continue;
        }
        let mut available = file.size();
        let mut stream = BufReader::new(file);
        while available > 0 {
            let tag = xlsb_variable(&mut stream, &mut available, 2)? as u16;
            let size = xlsb_variable(&mut stream, &mut available, 4)?;
            available = available.checked_sub(size).ok_or(SourceError::Malformed)?;
            let minimum = match (kind, tag) {
                ("sharedstrings.bin", 0x009f) => 8,
                ("sharedstrings.bin", 0x0013) => 5,
                ("styles.bin", 0x0267 | 0x0269 | 0x002f) => 4,
                ("styles.bin", 0x002c) => 6,
                ("workbook.bin", 0x016a) => 4,
                _ => 0,
            };
            if size < minimum {
                return Err(SourceError::Malformed);
            }
            let rest = if kind == "workbook.bin" && tag == 0x016a {
                let mut encoded = [0; 4];
                stream
                    .read_exact(&mut encoded)
                    .map_err(|_| SourceError::Malformed)?;
                let rest = size - 4;
                if u64::from(u32::from_le_bytes(encoded)) > rest / 12 {
                    return Err(SourceError::Malformed);
                }
                rest
            } else {
                size
            };
            let copied = io::copy(&mut stream.by_ref().take(rest), &mut io::sink())
                .map_err(|_| SourceError::Malformed)?;
            if copied != rest {
                return Err(SourceError::Malformed);
            }
        }
    }
    Ok(())
}

fn xlsb_variable(
    stream: &mut impl Read,
    available: &mut u64,
    max_bytes: usize,
) -> Result<u64, SourceError> {
    let mut value = 0;
    for offset in 0..max_bytes {
        *available = available.checked_sub(1).ok_or(SourceError::Malformed)?;
        let mut next = [0];
        stream
            .read_exact(&mut next)
            .map_err(|_| SourceError::Malformed)?;
        value |= u64::from(next[0] & 0x7f) << (7 * offset);
        if next[0] & 0x80 == 0 {
            return Ok(value);
        }
    }
    Err(SourceError::Malformed)
}

fn check_zip_format(
    archive: &mut ZipArchive<Cursor<&[u8]>>,
    format: TableFormat,
) -> Result<Option<String>, SourceError> {
    if format == TableFormat::Ods {
        let mut mime = Vec::new();
        archive
            .by_name("mimetype")
            .map_err(|_| SourceError::FormatMismatch)?
            .take(ODS_MIME.len() as u64 + 1)
            .read_to_end(&mut mime)
            .map_err(|_| SourceError::Malformed)?;
        return (mime == ODS_MIME)
            .then_some(None)
            .ok_or(SourceError::FormatMismatch);
    }
    const XLSB_MAIN: &str = "application/vnd.ms-excel.sheet.binary.macroEnabled.main";
    let expected = match format {
        TableFormat::Xlsx => XLSX_MAIN,
        TableFormat::Xlsm => XLSM_MAIN,
        TableFormat::Xlsb => XLSB_MAIN,
        _ => return Err(SourceError::FormatMismatch),
    };
    let mut found = None;
    {
        let member = archive
            .by_name("[Content_Types].xml")
            .map_err(|_| SourceError::Malformed)?;
        xml_elements(member, "Override", |element| {
            let Some(kind) = xml_attr(element, "ContentType")? else {
                return Ok(false);
            };
            if matches!(kind.as_str(), XLSX_MAIN | XLSM_MAIN | XLSB_MAIN) {
                if kind != expected {
                    return Err(SourceError::FormatMismatch);
                }
                let part = xml_attr(element, "PartName")?.ok_or(SourceError::Malformed)?;
                found = part.strip_prefix('/').map(str::to_owned);
                return Ok(true);
            }
            Ok(false)
        })?;
    }
    let part = found.ok_or(SourceError::Malformed)?;
    if archive.index_for_name(&part).is_none() {
        return Err(SourceError::Malformed);
    }
    Ok((format != TableFormat::Xlsb).then_some(part))
}

fn xml_elements(
    input: impl Read,
    local_name: &str,
    mut visit: impl FnMut(&BytesStart<'_>) -> Result<bool, SourceError>,
) -> Result<(), SourceError> {
    let mut xml = XmlReader::from_reader(BufReader::new(input));
    let mut buffer = Vec::new();
    loop {
        match xml
            .read_event_into(&mut buffer)
            .map_err(|_| SourceError::Malformed)?
        {
            Event::Start(ref event) | Event::Empty(ref event)
                if event.local_name().as_ref() == local_name =>
            {
                if visit(event)? {
                    return Ok(());
                }
            }
            Event::Eof => return Ok(()),
            _ => {}
        }
        buffer.clear();
    }
}

fn xml_attr(element: &BytesStart<'_>, name: &str) -> Result<Option<String>, SourceError> {
    for entry in element.attributes() {
        let entry = entry.map_err(|_| SourceError::Malformed)?;
        if entry.key.local_name().as_ref() == name {
            return unescape(entry.value.as_ref())
                .map(|value| Some(value.into_owned()))
                .map_err(|_| SourceError::Malformed);
        }
    }
    Ok(None)
}

impl GridSource for WorkbookSource {
    fn sheets(&self) -> Vec<SheetInfo> {
        self.workbook
            .sheet_names()
            .into_iter()
            .map(|name| SheetInfo { name, used: None })
            .collect()
    }

    fn read_sheet(
        &mut self,
        sheet: Option<&str>,
        limits: &TableLimits,
    ) -> Result<Grid, SourceError> {
        let names = self.workbook.sheet_names();
        let name = match (sheet, names.as_slice()) {
            (Some(name), _) if names.iter().any(|entry| entry == name) => name,
            (Some(_), _) => return Err(SourceError::SheetMissing),
            (None, [first]) => first,
            (None, _) => return Err(SourceError::SheetRequired),
        };
        let mut builder = SheetBuilder::new(limits);
        let merged = match &mut self.workbook {
            Sheets::Xlsx(workbook) => {
                let (content, part) = self.xlsx_package.as_ref().ok_or(SourceError::Malformed)?;
                let precision = xlsx_integral_values(content, part, name, limits)?;
                read_xlsx(workbook, name, &mut builder, precision)?
            }
            Sheets::Xlsb(workbook) => read_xlsb(workbook, name, &mut builder)?,
            Sheets::Xls(workbook) => {
                let epoch = ExcelEpoch::Legacy {
                    mac: self.legacy_epoch_1904,
                };
                read_range(workbook, name, epoch, &mut builder)?;
                workbook
                    .merge_cells_by_sheet_name(name)
                    .map_err(|_| SourceError::Malformed)?
            }
            Sheets::Ods(workbook) => {
                read_range(workbook, name, ExcelEpoch::Calamine, &mut builder)?;
                Vec::new()
            }
        };
        let merged = merged
            .into_iter()
            .map(|dimensions| {
                check_position(dimensions.end, limits)?;
                Rect::from_corners(dimensions.start, dimensions.end).ok_or(SourceError::Malformed)
            })
            .collect::<Result<Vec<_>, _>>()?;
        Ok(builder.finish(name, merged))
    }
}

struct SheetBuilder<'a> {
    limits: &'a TableLimits,
    rows: Vec<Vec<CellValue>>,
    width: usize,
    stored_chars: u64,
}

impl<'a> SheetBuilder<'a> {
    fn new(limits: &'a TableLimits) -> Self {
        Self {
            limits,
            rows: Vec::new(),
            width: 0,
            stored_chars: 0,
        }
    }

    fn check_dimensions(&mut self, (row, column): (u32, u32)) -> Result<(), SourceError> {
        check_position((row, column), self.limits)?;
        self.rows
            .resize_with(self.rows.len().max(row as usize + 1), Vec::new);
        self.width = self.width.max(column as usize + 1);
        Ok(())
    }

    fn set(
        &mut self,
        pos: (u32, u32),
        data: DataRef<'_>,
        epoch: ExcelEpoch,
    ) -> Result<(), SourceError> {
        self.check_dimensions(pos)?;
        if let DataRef::SharedString(value) = data {
            self.charge(value.len())?;
        } else if let DataRef::String(ref value) = data {
            self.charge(value.len())?;
        }
        let cell = convert_cell(data.into(), epoch)?;
        self.set_value(pos, cell)
    }

    fn set_value(&mut self, pos: (u32, u32), cell: CellValue) -> Result<(), SourceError> {
        self.check_dimensions(pos)?;
        cell.to_text(self.limits.max_cell_chars)
            .map_err(SourceError::Cell)?;
        let row = &mut self.rows[pos.0 as usize];
        row.resize(row.len().max(pos.1 as usize + 1), CellValue::Empty);
        row[pos.1 as usize] = cell;
        Ok(())
    }

    fn charge(&mut self, bytes: usize) -> Result<(), SourceError> {
        self.stored_chars = self.stored_chars.saturating_add(bytes as u64);
        if self.stored_chars > self.limits.max_expanded_bytes {
            return Err(SourceError::ExpandedTooLarge);
        }
        Ok(())
    }

    fn finish(mut self, name: &str, merged: Vec<Rect>) -> Grid {
        for row in &mut self.rows {
            row.resize(self.width, CellValue::Empty);
        }
        Grid::new(name.to_owned(), self.rows, merged)
    }
}

fn check_position((row, column): (u32, u32), limits: &TableLimits) -> Result<(), SourceError> {
    if column >= limits.max_columns {
        return Err(SourceError::TooManyColumns);
    }
    if row >= limits.max_rows {
        return Err(SourceError::TooManyRows);
    }
    Ok(())
}

fn read_xlsx<T: Read + io::Seek>(
    workbook: &mut Xlsx<T>,
    name: &str,
    builder: &mut SheetBuilder<'_>,
    mut precision: HashMap<(u32, u32), CellValue>,
) -> Result<Vec<Dimensions>, SourceError> {
    let epoch = ExcelEpoch::Xml {
        mac: workbook.has_1904_epoch(),
    };
    let mut reader = workbook
        .worksheet_cells_reader(name)
        .map_err(|_| SourceError::Malformed)?;
    let declared_end = reader.dimensions().end;
    check_position(declared_end, builder.limits)?;
    while let Some(cell) = reader
        .next_cell_with_formula_metadata()
        .map_err(|_| SourceError::Malformed)?
    {
        if cell.formula.is_some() {
            return Err(SourceError::FormulaOrErrorCell);
        }
        if matches!(cell.value, DataRef::Float(_)) {
            if let Some(exact) = precision.remove(&cell.pos) {
                builder.set_value(cell.pos, exact)?;
                continue;
            }
        }
        builder.set(cell.pos, cell.value, epoch)?;
    }
    if !builder.rows.is_empty() || declared_end != (0, 0) {
        builder.check_dimensions(declared_end)?;
    }
    drop(reader);
    workbook
        .merge_cells_by_sheet_name(name)
        .map_err(|_| SourceError::Malformed)
}

/// Calamine reads numeric OOXML value tags as f64. The legacy reader parsed
/// decimal integer tags losslessly, including identifiers above 2^53.
fn xlsx_integral_values(
    content: &[u8],
    workbook_part: &str,
    name: &str,
    limits: &TableLimits,
) -> Result<HashMap<(u32, u32), CellValue>, SourceError> {
    let mut archive = ZipArchive::new(Cursor::new(content)).map_err(|_| SourceError::Malformed)?;
    let mut relation = None;
    let member = archive
        .by_name(workbook_part)
        .map_err(|_| SourceError::Malformed)?;
    xml_elements(member, "sheet", |element| {
        if xml_attr(element, "name")?.as_deref() == Some(name) {
            relation = xml_attr(element, "id")?;
            return Ok(true);
        }
        Ok(false)
    })?;
    let relation = relation.ok_or(SourceError::Malformed)?;

    let (parent, file) = workbook_part
        .rsplit_once('/')
        .unwrap_or(("", workbook_part));
    let prefix = if parent.is_empty() {
        String::new()
    } else {
        format!("{parent}/")
    };
    let relationships = format!("{prefix}_rels/{file}.rels");
    let member = archive
        .by_name(&relationships)
        .map_err(|_| SourceError::Malformed)?;
    let mut sheet = None;
    xml_elements(member, "Relationship", |element| {
        if xml_attr(element, "Id")?.as_deref() == Some(relation.as_str()) {
            sheet = xml_attr(element, "Target")?;
            return Ok(true);
        }
        Ok(false)
    })?;
    let sheet = sheet.ok_or(SourceError::Malformed)?;
    let path = if let Some(absolute) = sheet.strip_prefix('/') {
        absolute.to_owned()
    } else {
        format!("{prefix}{sheet}")
    };
    let input = archive.by_name(&path).map_err(|_| SourceError::Malformed)?;
    let mut xml = XmlReader::from_reader(BufReader::new(input));
    xml.config_mut().expand_empty_elements = true;
    let mut buffer = Vec::new();
    let mut integers = HashMap::new();
    let mut position = (0_u32, 0_u32);
    let mut in_number_cell = false;
    let mut in_number_value = false;
    let mut value = String::new();
    loop {
        match xml
            .read_event_into(&mut buffer)
            .map_err(|_| SourceError::Malformed)?
        {
            Event::Start(ref element) => match element.local_name().as_ref() {
                "row" => {
                    if let Some(row) = xml_attr(element, "r")? {
                        let row = row.parse::<u32>().ok().and_then(|row| row.checked_sub(1));
                        position.0 = row.ok_or(SourceError::Malformed)?;
                    }
                }
                "c" => {
                    if let Some(reference) = xml_attr(element, "r")? {
                        let cell = Rect::from_a1(&reference)
                            .filter(|cell| cell.height == 1 && cell.width == 1)
                            .ok_or(SourceError::Malformed)?;
                        position = (cell.top, cell.left);
                    }
                    check_position(position, limits)?;
                    in_number_cell = matches!(xml_attr(element, "t")?.as_deref(), None | Some("n"));
                }
                "v" if in_number_cell => {
                    in_number_value = true;
                    value.clear();
                }
                "f" => return Err(SourceError::FormulaOrErrorCell),
                _ => {}
            },
            Event::Text(text) if in_number_value => {
                value.push_str(text.as_ref());
            }
            Event::End(element) => match element.local_name().as_ref() {
                "v" if in_number_value => {
                    in_number_value = false;
                    if let Some(cell) = precise_integer(&value)? {
                        integers.insert(position, cell);
                    }
                }
                "c" => {
                    in_number_cell = false;
                    position.1 = position
                        .1
                        .checked_add(1)
                        .ok_or(SourceError::TooManyColumns)?;
                }
                "row" => {
                    position.0 = position.0.checked_add(1).ok_or(SourceError::TooManyRows)?;
                    position.1 = 0;
                }
                _ => {}
            },
            Event::Eof => return Ok(integers),
            _ => {}
        }
        buffer.clear();
    }
}

fn precise_integer(value: &str) -> Result<Option<CellValue>, SourceError> {
    let value = value.trim();
    let digits = value.trim_start_matches(['+', '-']);
    if digits.len() < 16 || !digits.bytes().all(|byte| byte.is_ascii_digit()) {
        return Ok(None);
    }
    if let Ok(value) = value.parse::<i128>() {
        return Ok(Some(CellValue::Integer(value)));
    }
    // CPython limits decimal int conversion to 4,300 digits by default.
    if digits.len() > 4300 {
        return Err(SourceError::Malformed);
    }
    let integer = value
        .parse::<num_bigint::BigInt>()
        .map_err(|_| SourceError::Malformed)?;
    Ok(Some(CellValue::Text(integer.to_string())))
}

fn read_xlsb<T: Read + io::Seek>(
    workbook: &mut Xlsb<T>,
    name: &str,
    builder: &mut SheetBuilder<'_>,
) -> Result<Vec<Dimensions>, SourceError> {
    {
        let mut reader = workbook
            .worksheet_cells_reader(name)
            .map_err(|_| SourceError::Malformed)?;
        check_position(reader.dimensions().end, builder.limits)?;
        if reader
            .next_formula()
            .map_err(|_| SourceError::Malformed)?
            .is_some()
        {
            return Err(SourceError::FormulaOrErrorCell);
        }
    }
    let mut reader = workbook
        .worksheet_cells_reader(name)
        .map_err(|_| SourceError::Malformed)?;
    while let Some(cell) = reader.next_cell().map_err(|_| SourceError::Malformed)? {
        builder.set(
            cell.get_position(),
            cell.get_value().clone(),
            ExcelEpoch::Calamine,
        )?;
    }
    drop(reader);
    workbook
        .merge_cells_by_sheet_name(name)
        .map_err(|_| SourceError::Malformed)
}

fn read_range<T: Read + io::Seek, W: Reader<T>>(
    workbook: &mut W,
    name: &str,
    epoch: ExcelEpoch,
    builder: &mut SheetBuilder<'_>,
) -> Result<(), SourceError> {
    let formulas = workbook
        .worksheet_formula(name)
        .map_err(|_| SourceError::Malformed)?;
    if !formulas.is_empty() {
        return Err(SourceError::FormulaOrErrorCell);
    }
    let range = workbook
        .worksheet_range(name)
        .map_err(|_| SourceError::Malformed)?;
    append_range(range, epoch, builder)
}

fn append_range(
    range: Range<Data>,
    epoch: ExcelEpoch,
    builder: &mut SheetBuilder<'_>,
) -> Result<(), SourceError> {
    if let Some(end) = range.end() {
        builder.check_dimensions(end)?;
    }
    let origin = range.start().unwrap_or((0, 0));
    for (row, column, value) in range.used_cells() {
        let data = match value {
            Data::String(value) => DataRef::SharedString(value),
            Data::Int(value) => DataRef::Int(*value),
            Data::Float(value) => DataRef::Float(*value),
            Data::Bool(value) => DataRef::Bool(*value),
            Data::DateTime(value) => DataRef::DateTime(*value),
            Data::DateTimeIso(value) => DataRef::DateTimeIso(value.clone()),
            Data::DurationIso(value) => DataRef::DurationIso(value.clone()),
            Data::Error(error) => DataRef::Error(error.clone()),
            Data::Empty => DataRef::Empty,
        };
        builder.set(
            (origin.0 + row as u32, origin.1 + column as u32),
            data,
            epoch,
        )?;
    }
    Ok(())
}

#[derive(Clone, Copy)]
enum ExcelEpoch {
    Legacy { mac: bool },
    Xml { mac: bool },
    Calamine,
}

fn convert_cell(value: Data, epoch: ExcelEpoch) -> Result<CellValue, SourceError> {
    match value {
        Data::Empty => Ok(CellValue::Empty),
        Data::String(text) => Ok(CellValue::Text(text)),
        Data::Int(value) => Ok(CellValue::Integer(i128::from(value))),
        Data::Float(value) => Ok(CellValue::Number(value)),
        Data::Bool(value) if matches!(epoch, ExcelEpoch::Legacy { .. }) => {
            // xlrd returned a numeric value for legacy XLS booleans.
            Ok(CellValue::Integer(i128::from(value)))
        }
        Data::Bool(value) => Ok(CellValue::Bool(value)),
        Data::DateTime(value)
            if value.is_duration() && !matches!(epoch, ExcelEpoch::Legacy { .. }) =>
        {
            Err(SourceError::UnsupportedCellType)
        }
        Data::DateTime(value) => {
            let serial = value.as_f64();
            if !serial.is_finite() {
                return Err(SourceError::Cell(CellError::NonFinite));
            }
            if matches!(epoch, ExcelEpoch::Calamine) {
                value
                    .as_datetime()
                    .map(CellValue::DateTime)
                    .ok_or(SourceError::Malformed)
            } else {
                excel_datetime(serial, epoch).map(CellValue::DateTime)
            }
        }
        Data::DateTimeIso(text) => iso_date(&text, matches!(epoch, ExcelEpoch::Xml { .. })),
        Data::DurationIso(_) => Err(SourceError::UnsupportedCellType),
        Data::Error(_) => Err(SourceError::FormulaOrErrorCell),
    }
}

fn iso_date(text: &str, legacy_xml: bool) -> Result<CellValue, SourceError> {
    let mut plain = text.strip_suffix('Z').unwrap_or(text);
    if legacy_xml {
        if let Some(dot) = plain.find('.') {
            // openpyxl's ISO reader matches at most three fractional digits.
            let fraction = plain[dot + 1..]
                .bytes()
                .take_while(u8::is_ascii_digit)
                .count();
            if fraction > 3 {
                plain = &plain[..dot + 4];
            }
        }
    }
    if let Ok(date) = NaiveDate::parse_from_str(plain, "%Y-%m-%d") {
        return Ok(CellValue::Date(date));
    }
    for format in ["%Y-%m-%dT%H:%M:%S%.f", "%Y-%m-%dT%H:%M"] {
        if let Ok(datetime) = NaiveDateTime::parse_from_str(plain, format) {
            return Ok(CellValue::DateTime(datetime));
        }
    }
    if ["%H:%M:%S%.f", "%H:%M"]
        .iter()
        .any(|format| NaiveTime::parse_from_str(plain, format).is_ok())
    {
        return Err(SourceError::UnsupportedCellType);
    }
    Err(SourceError::Malformed)
}

fn excel_datetime(value: f64, epoch: ExcelEpoch) -> Result<NaiveDateTime, SourceError> {
    const MS_PER_DAY: f64 = 86_400_000.0;
    let (year, month, day, days) = match epoch {
        ExcelEpoch::Legacy { mac: true } => (1904, 1, 1, value.trunc()),
        ExcelEpoch::Legacy { mac: false } if value < 60.0 => (1899, 12, 31, value.trunc()),
        ExcelEpoch::Legacy { mac: false } => (1899, 12, 30, value.trunc()),
        ExcelEpoch::Xml { mac: true } => (1904, 1, 1, value.floor()),
        ExcelEpoch::Xml { mac: false } => (1899, 12, 30, value.floor()),
        ExcelEpoch::Calamine => return Err(SourceError::Malformed),
    };
    let fraction = ((value - days) * MS_PER_DAY).round_ties_even();
    let mut days = days as i64;
    if matches!(epoch, ExcelEpoch::Xml { .. })
        && (0.0..1.0).contains(&value)
        && fraction < MS_PER_DAY
    {
        // openpyxl returns datetime.time for these cells. The legacy
        // normalizer did not accept that type.
        return Err(SourceError::UnsupportedCellType);
    }
    if matches!(epoch, ExcelEpoch::Xml { mac: false }) && value > 0.0 && value < 60.0 {
        days += 1;
    }
    NaiveDate::from_ymd_opt(year, month, day)
        .and_then(|date| {
            let delta = TimeDelta::try_days(days)?
                .checked_add(&TimeDelta::milliseconds(fraction as i64))?;
            date.and_time(NaiveTime::MIN).checked_add_signed(delta)
        })
        .filter(|date| (1..=9999).contains(&chrono::Datelike::year(date)))
        .ok_or(SourceError::Malformed)
}

/// XLS eagerly decodes the workbook. Check BIFF geometry before it can build
/// dense ranges, and preserve the original date mode for legacy receipts.
fn preflight_biff(content: &[u8], limits: &TableLimits) -> Result<bool, SourceError> {
    let mut compound =
        cfb::CompoundFile::open(Cursor::new(content)).map_err(|_| SourceError::Malformed)?;
    let path = if compound.is_stream("/Workbook") {
        "/Workbook"
    } else {
        "/Book"
    };
    let stream = compound
        .open_stream(Path::new(path))
        .map_err(|_| SourceError::Malformed)?;
    let mut bytes = Vec::new();
    stream
        .take(limits.max_bytes as u64 + 1)
        .read_to_end(&mut bytes)
        .map_err(|_| SourceError::Malformed)?;
    if bytes.len() > limits.max_bytes {
        return Err(SourceError::TooLarge);
    }

    let mut globals = bytes.as_slice();
    let mut offsets = Vec::new();
    let mut epoch_1904 = false;
    let mut shared_strings = Vec::new();
    while let Some((kind, data)) = biff_record(&mut globals)? {
        match kind {
            0x000a => break,
            0x0022 => epoch_1904 = biff_u16(data)? != 0,
            0x00fc => shared_strings = biff_shared_string_sizes(data, &mut globals)?,
            0x0085 => {
                let offset = data.get(..4).ok_or(SourceError::Malformed)?;
                let encoded = <[u8; 4]>::try_from(offset).map_err(|_| SourceError::Malformed)?;
                offsets.push(u32::from_le_bytes(encoded) as usize);
            }
            _ => {}
        }
    }

    let mut remaining_cells = u64::from(limits.max_rows) * u64::from(limits.max_columns);
    let mut remaining_text = limits.max_expanded_bytes;
    offsets.sort_unstable();
    for index in 0..offsets.len() {
        let start = offsets[index];
        let end = offsets.get(index + 1).copied().unwrap_or(bytes.len());
        let mut sheet = bytes.get(start..end).ok_or(SourceError::Malformed)?;
        let mut max_row = 0;
        let mut max_col = 0;
        let mut first_bof = true;
        let mut nested = 0_u32;
        while let Some((kind, data)) = biff_record(&mut sheet)? {
            if kind == 0x0809 {
                if !first_bof {
                    nested = nested.checked_add(1).ok_or(SourceError::Malformed)?;
                }
                first_bof = false;
            }
            if kind == 0x000a {
                if nested == 0 {
                    break;
                }
                nested -= 1;
                continue;
            }
            if nested > 0 {
                continue;
            }
            match kind {
                0x0006 | 0x0203 | 0x0204 | 0x00d6 | 0x0205 | 0x027e | 0x00fd | 0x00bd => {
                    let row = u32::from(biff_u16(data)?);
                    let col_bytes = if kind == 0x00bd {
                        data.get(data.len().saturating_sub(2)..)
                    } else {
                        data.get(2..)
                    };
                    let col = u32::from(biff_u16(col_bytes.ok_or(SourceError::Malformed)?)?);
                    check_position((row, col), limits)?;
                    max_row = max_row.max(row + 1);
                    max_col = max_col.max(col + 1);
                    if kind == 0x00fd {
                        let index = biff_u32(data.get(6..).ok_or(SourceError::Malformed)?)?;
                        let bytes = *shared_strings
                            .get(index as usize)
                            .ok_or(SourceError::Malformed)?;
                        remaining_text = remaining_text
                            .checked_sub(bytes)
                            .ok_or(SourceError::ExpandedTooLarge)?;
                    }
                }
                _ => {}
            }
        }
        remaining_cells = remaining_cells
            .checked_sub(u64::from(max_row) * u64::from(max_col))
            .ok_or(SourceError::ExpandedTooLarge)?;
    }
    Ok(epoch_1904)
}

/// An SST record can span CONTINUE segments. Determine an upper bound on the
/// UTF-8 bytes for each entry without constructing strings. Calamine's legacy
/// reader copies the shared value into every referencing cell.
fn biff_shared_string_sizes(
    first: &[u8],
    remaining_records: &mut &[u8],
) -> Result<Vec<u64>, SourceError> {
    let count = biff_u32(first.get(4..).ok_or(SourceError::Malformed)?)?;
    let mut rest = first.get(8..).ok_or(SourceError::Malformed)?;
    let mut continuations = Vec::new();
    loop {
        let mut next_record = *remaining_records;
        match biff_record(&mut next_record)? {
            Some((0x003c, data)) => {
                continuations.push(data);
                *remaining_records = next_record;
            }
            _ => break,
        }
    }

    let mut segments = continuations.into_iter();
    let mut sizes = Vec::new();
    for _ in 0..count {
        if rest.is_empty() {
            rest = segments.next().ok_or(SourceError::Malformed)?;
        }
        let characters = usize::from(biff_u16(rest)?);
        let flags = *rest.get(2).ok_or(SourceError::Malformed)?;
        rest = rest.get(3..).ok_or(SourceError::Malformed)?;
        let runs = if flags & 0x08 != 0 {
            let count = biff_u16(rest)?;
            rest = rest.get(2..).ok_or(SourceError::Malformed)?;
            usize::from(count)
        } else {
            0
        };
        let ruby_bytes = if flags & 0x04 != 0 {
            let count = biff_u32(rest)?;
            rest = rest.get(4..).ok_or(SourceError::Malformed)?;
            count as usize
        } else {
            0
        };
        let mut units = characters;
        let mut width = 1 + usize::from(flags & 1);
        while units > 0 {
            if rest.is_empty() {
                let (continuation_flags, data) = segments
                    .next()
                    .and_then(<[u8]>::split_first)
                    .ok_or(SourceError::Malformed)?;
                width = 1 + usize::from(continuation_flags & 1);
                rest = data;
            }
            let consumed = units.min(rest.len() / width);
            if consumed == 0 {
                return Err(SourceError::Malformed);
            }
            rest = &rest[consumed * width..];
            units -= consumed;
        }
        let mut trailing = ruby_bytes
            .checked_add(runs * 4)
            .ok_or(SourceError::Malformed)?;
        while trailing > rest.len() {
            trailing -= rest.len();
            rest = segments.next().ok_or(SourceError::Malformed)?;
        }
        rest = &rest[trailing..];
        sizes.push(3 * characters as u64);
    }
    if !rest.is_empty() || segments.any(|segment| !segment.is_empty()) {
        return Err(SourceError::Malformed);
    }
    Ok(sizes)
}

fn biff_u32(bytes: &[u8]) -> Result<u32, SourceError> {
    let first = bytes.get(..4).ok_or(SourceError::Malformed)?;
    let encoded = <[u8; 4]>::try_from(first).map_err(|_| SourceError::Malformed)?;
    Ok(u32::from_le_bytes(encoded))
}

fn biff_u16(bytes: &[u8]) -> Result<u16, SourceError> {
    let first = bytes.get(..2).ok_or(SourceError::Malformed)?;
    let encoded = <[u8; 2]>::try_from(first).map_err(|_| SourceError::Malformed)?;
    Ok(u16::from_le_bytes(encoded))
}

fn biff_record<'a>(bytes: &mut &'a [u8]) -> Result<Option<(u16, &'a [u8])>, SourceError> {
    if bytes.is_empty() {
        return Ok(None);
    }
    let kind = biff_u16(bytes)?;
    let length = usize::from(biff_u16(bytes.get(2..).ok_or(SourceError::Malformed)?)?);
    let data = bytes.get(4..4 + length).ok_or(SourceError::Malformed)?;
    *bytes = bytes.get(4 + length..).ok_or(SourceError::Malformed)?;
    Ok(Some((kind, data)))
}

struct OdsPreflight<'a> {
    limits: &'a TableLimits,
    pending_cell: Option<(u64, u64, bool, u64)>,
    physical_rows: u32,
    row: u64,
    column: u64,
    repeat_rows: u64,
    max_row: u64,
    max_col: u64,
    remaining_bytes: u64,
    remaining_cells: u64,
}

impl OdsPreflight<'_> {
    fn start_row(&mut self, repeats: u64) -> Result<(), SourceError> {
        self.physical_rows += 1;
        if self.physical_rows > self.limits.max_rows {
            return Err(SourceError::TooManyRows);
        }
        self.repeat_rows = repeats;
        self.column = 0;
        Ok(())
    }

    fn finish_cell(
        &mut self,
        start: u64,
        end: u64,
        repeats: u64,
        has_value: bool,
        expanded_spaces: u64,
    ) -> Result<(), SourceError> {
        self.column = self
            .column
            .checked_add(repeats)
            .ok_or(SourceError::TooManyColumns)?;
        if !has_value {
            return Ok(());
        }
        let row_end = self
            .row
            .checked_add(self.repeat_rows)
            .ok_or(SourceError::TooManyRows)?;
        if row_end > u64::from(self.limits.max_rows) {
            return Err(SourceError::TooManyRows);
        }
        if self.column > u64::from(self.limits.max_columns) {
            return Err(SourceError::TooManyColumns);
        }
        self.max_row = self.max_row.max(row_end);
        self.max_col = self.max_col.max(self.column);
        let bytes = end
            .saturating_sub(start)
            .saturating_add(expanded_spaces)
            .saturating_mul(repeats)
            .saturating_mul(self.repeat_rows);
        self.remaining_bytes = self
            .remaining_bytes
            .checked_sub(bytes)
            .ok_or(SourceError::ExpandedTooLarge)?;
        Ok(())
    }

    fn finish_sheet(&mut self) -> Result<(), SourceError> {
        self.remaining_cells = self
            .remaining_cells
            .checked_sub(self.max_row * self.max_col)
            .ok_or(SourceError::ExpandedTooLarge)?;
        self.physical_rows = 0;
        self.row = 0;
        self.column = 0;
        self.max_row = 0;
        self.max_col = 0;
        Ok(())
    }
}

/// ODS encodes repeated rows and cells compactly. Check repeat metadata and
/// charge the projected value bytes before calamine expands them.
fn preflight_ods(
    archive: &mut ZipArchive<Cursor<&[u8]>>,
    limits: &TableLimits,
) -> Result<(), SourceError> {
    let content = archive
        .by_name("content.xml")
        .map_err(|_| SourceError::Malformed)?;
    let mut xml = XmlReader::from_reader(BufReader::new(content));
    xml.config_mut().expand_empty_elements = true;
    let mut buffer = Vec::new();
    let mut seen = OdsPreflight {
        limits,
        pending_cell: None,
        physical_rows: 0,
        row: 0,
        column: 0,
        repeat_rows: 1,
        max_row: 0,
        max_col: 0,
        remaining_bytes: limits.max_expanded_bytes,
        remaining_cells: u64::from(limits.max_rows) * u64::from(limits.max_columns),
    };

    loop {
        let start = xml.buffer_position();
        let event = xml
            .read_event_into(&mut buffer)
            .map_err(|_| SourceError::Malformed)?;
        let end = xml.buffer_position();
        match event {
            Event::Start(event) => match event.name().as_ref() {
                "table:table-row" => {
                    let repeats = repeat_count(&event, "table:number-rows-repeated")?;
                    seen.start_row(repeats)?;
                }
                "table:table-cell" | "table:covered-table-cell" => {
                    let repeats = repeat_count(&event, "table:number-columns-repeated")?;
                    let has_value = event.attributes().try_fold(false, |found, attribute| {
                        let attribute = attribute.map_err(|_| SourceError::Malformed)?;
                        let value = matches!(
                            attribute.key.as_ref(),
                            "office:value"
                                | "office:boolean-value"
                                | "office:date-value"
                                | "office:time-value"
                                | "office:string-value"
                                | "table:formula"
                        );
                        Ok::<_, SourceError>(found || value)
                    })?;
                    seen.pending_cell = Some((start, repeats, has_value, 0));
                }
                "text:s" => {
                    let count = repeat_count(&event, "text:c")?;
                    if let Some((_, _, has_value, spaces)) = &mut seen.pending_cell {
                        *has_value = true;
                        *spaces = spaces.saturating_add(count);
                        if *spaces > limits.max_expanded_bytes {
                            return Err(SourceError::ExpandedTooLarge);
                        }
                    }
                }
                _ => {}
            },
            Event::End(event) => match event.name().as_ref() {
                "table:table-row" => {
                    seen.row = seen
                        .row
                        .checked_add(seen.repeat_rows)
                        .ok_or(SourceError::TooManyRows)?;
                }
                "table:table-cell" | "table:covered-table-cell" => {
                    if let Some((start, repeats, has_value, spaces)) = seen.pending_cell.take() {
                        seen.finish_cell(start, end, repeats, has_value, spaces)?;
                    }
                }
                "table:table" => seen.finish_sheet()?,
                _ => {}
            },
            Event::Text(_) | Event::CData(_) | Event::GeneralRef(_) => {
                if let Some((_, _, has_value, _)) = &mut seen.pending_cell {
                    *has_value = true;
                }
            }
            Event::Eof => return Ok(()),
            _ => {}
        }
        buffer.clear();
    }
}

fn repeat_count(event: &quick_xml::events::BytesStart<'_>, name: &str) -> Result<u64, SourceError> {
    let Some(value) = event
        .try_get_attribute(name)
        .map_err(|_| SourceError::Malformed)?
    else {
        return Ok(1);
    };
    let count = value
        .value
        .parse::<u64>()
        .ok()
        .filter(|&value| value != 0)
        .ok_or(SourceError::Malformed)?;
    Ok(count)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;
    use zip::write::SimpleFileOptions;

    const LIMITS: TableLimits = TableLimits {
        max_bytes: 20 * 1024 * 1024,
        max_expanded_bytes: 100 * 1024 * 1024,
        max_rows: 10_000,
        max_columns: 500,
        max_cell_chars: 100_000,
    };

    fn zip_content(entries: &[(&str, &str)]) -> Vec<u8> {
        let bytes: Vec<_> = entries
            .iter()
            .map(|(name, value)| (*name, value.as_bytes()))
            .collect();
        zip_bytes(&bytes)
    }

    fn zip_bytes(entries: &[(&str, &[u8])]) -> Vec<u8> {
        let mut zip = zip::ZipWriter::new(Cursor::new(Vec::new()));
        for (name, bytes) in entries {
            zip.start_file(*name, SimpleFileOptions::default()).unwrap();
            zip.write_all(bytes).unwrap();
        }
        zip.finish().unwrap().into_inner()
    }

    fn ods_content(table_rows: &str) -> Vec<u8> {
        let xml = format!(
            r#"<?xml version="1.0"?>
<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0"
xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">
<office:body><office:spreadsheet><table:table table:name="Study">{table_rows}</table:table>
</office:spreadsheet></office:body></office:document-content>"#
        );
        zip_content(&[
            ("mimetype", std::str::from_utf8(ODS_MIME).unwrap()),
            ("content.xml", &xml),
            (
                "META-INF/manifest.xml",
                r#"<manifest:manifest xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0"/>"#,
            ),
        ])
    }

    fn xlsx_content(sheet: &str, content_type: &str) -> Vec<u8> {
        let manifest = format!(
            r#"<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Override PartName="/xl/workbook.xml" ContentType="{content_type}"/>
</Types>"#
        );
        zip_content(&[
            ("[Content_Types].xml", &manifest),
            (
                "_rels/.rels",
                r#"<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>"#,
            ),
            (
                "xl/workbook.xml",
                r#"<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
<sheets><sheet name="Study" sheetId="1" r:id="rId1"/></sheets></workbook>"#,
            ),
            (
                "xl/_rels/workbook.xml.rels",
                r#"<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
</Relationships>"#,
            ),
            ("xl/worksheets/sheet1.xml", sheet),
        ])
    }

    #[test]
    fn exact_xlsx_integral_values_and_whole_sheet_formula_rejection() {
        let literal = r#"<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
<dimension ref="A1:B2"/><sheetData>
<row r="1"><c r="A1" t="n"><v>9007199254740993</v></c>
<c r="B1" t="n"><v>1234567890123456789012345678901234567890</v></c></row>
<row r="2"><c r="A2" t="n"><v>1.5e-5</v></c><c r="B2" t="d"><v>2026-10-10T11:00:00.123456</v></c></row>
</sheetData></worksheet>"#;
        let bytes = xlsx_content(literal, XLSX_MAIN);
        let mut source = WorkbookSource::new(&bytes, TableFormat::Xlsx, &LIMITS).unwrap();
        let data = source.read_sheet(None, &LIMITS).unwrap();
        let rows: Vec<_> = data
            .rows
            .iter()
            .flatten()
            .map(|cell| cell.to_text(100).unwrap())
            .collect();
        assert_eq!(
            rows,
            [
                "9007199254740993",
                "1234567890123456789012345678901234567890",
                "1.5e-05",
                "2026-10-10T11:00:00.123000"
            ]
        );
        assert!(matches!(
            WorkbookSource::new(&bytes, TableFormat::Xlsm, &LIMITS),
            Err(SourceError::FormatMismatch)
        ));

        let sheet = literal.replace("<v>1.5e-5</v>", r#"<f t="dataTable" ref="A2"/><v>42</v>"#);
        let bytes = xlsx_content(&sheet, XLSM_MAIN);
        let mut source = WorkbookSource::new(&bytes, TableFormat::Xlsm, &LIMITS).unwrap();
        assert!(matches!(
            source.read_sheet(None, &LIMITS),
            Err(SourceError::FormulaOrErrorCell)
        ));
    }

    #[test]
    fn xlsb_reads_cells_after_checked_record_framing() {
        fn record(buffer: &mut Vec<u8>, id: u16, bytes: &[u8]) {
            if id < 128 {
                buffer.push(id as u8);
            } else {
                buffer.extend_from_slice(&[(id as u8 & 0x7f) | 0x80, (id >> 7) as u8]);
            }
            buffer.push(u8::try_from(bytes.len()).unwrap());
            buffer.extend_from_slice(bytes);
        }

        fn wide(buffer: &mut Vec<u8>, text: &str) {
            buffer.extend_from_slice(&(text.len() as u32).to_le_bytes());
            for unit in text.encode_utf16() {
                buffer.extend_from_slice(&unit.to_le_bytes());
            }
        }

        let mut workbook = Vec::new();
        let mut bundle = vec![0; 8];
        wide(&mut bundle, "rId1");
        wide(&mut bundle, "Study");
        record(&mut workbook, 0x009c, &bundle);
        record(&mut workbook, 0x0090, &[]);
        record(&mut workbook, 0x0084, &[]);

        let mut sheet = Vec::new();
        record(&mut sheet, 0x0081, &[]);
        record(&mut sheet, 0x0094, &[0; 16]);
        record(&mut sheet, 0x0091, &[]);
        record(&mut sheet, 0x0000, &[0; 4]);
        let mut cell = vec![0; 8];
        cell.extend_from_slice(&7_f64.to_le_bytes());
        record(&mut sheet, 0x0005, &cell);
        record(&mut sheet, 0x0092, &[]);
        record(&mut sheet, 0x0082, &[]);

        let content = zip_bytes(&[
            ("[Content_Types].xml",
             br#"<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Override PartName="/xl/workbook.bin" ContentType="application/vnd.ms-excel.sheet.binary.macroEnabled.main"/>
</Types>"#),
            ("xl/workbook.bin", &workbook),
            ("xl/_rels/workbook.bin.rels",
             br#"<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.bin"/>
</Relationships>"#),
            ("xl/worksheets/sheet1.bin", &sheet),
        ]);
        let mut workbook = WorkbookSource::new(&content, TableFormat::Xlsb, &LIMITS).unwrap();
        let grid = workbook.read_sheet(None, &LIMITS).unwrap();
        assert_eq!(grid.cell(0, 0).to_text(100).unwrap(), "7");
    }

    #[test]
    fn zip_bound_and_workbook_kind_are_checked() {
        let content = zip_content(&[("plain.txt", "data")]);
        let mut limits = LIMITS;
        limits.max_expanded_bytes = 3;
        assert!(matches!(
            bounded_zip(&content, &limits),
            Err(SourceError::ExpandedTooLarge)
        ));
        assert!(matches!(
            WorkbookSource::new(&content, TableFormat::Xlsx, &LIMITS),
            Err(SourceError::Malformed)
        ));
        assert!(matches!(
            WorkbookSource::new(&content, TableFormat::Ods, &LIMITS),
            Err(SourceError::FormatMismatch)
        ));
    }

    #[test]
    fn ods_uses_absolute_coordinates_and_bounds_repeated_values() {
        let row = r#"<table:table-row>
<table:table-cell table:number-columns-repeated="2"/>
<table:table-cell office:value-type="string"><text:p>Header</text:p></table:table-cell>
</table:table-row>"#;
        let content = ods_content(&format!(
            r#"<table:table-row table:number-rows-repeated="3"/>{row}"#
        ));
        let mut source = WorkbookSource::new(&content, TableFormat::Ods, &LIMITS).unwrap();
        let grid = source.read_sheet(None, &LIMITS).unwrap();
        assert_eq!(grid.sheet.used.unwrap().to_a1(), "C4");
        assert_eq!(grid.cell(3, 2).to_text(100).unwrap(), "Header");

        let repeated = ods_content(
            r#"<table:table-row table:number-rows-repeated="10001">
<table:table-cell office:value-type="float" office:value="7"/>
</table:table-row>"#,
        );
        assert!(matches!(
            WorkbookSource::new(&repeated, TableFormat::Ods, &LIMITS),
            Err(SourceError::TooManyRows)
        ));
    }

    #[test]
    fn xls_fixture_retains_legacy_row_values() {
        let bytes = include_bytes!("../../../../../../tests/assets/study_import.xls");
        let mut workbook = WorkbookSource::new(bytes, TableFormat::Xls, &LIMITS).unwrap();
        let grid = workbook.read_sheet(None, &LIMITS).unwrap();
        assert_eq!(grid.cell(0, 0).to_text(100).unwrap(), "id");
        assert_eq!(grid.cell(1, 0).to_text(100).unwrap(), "1");
    }

    #[test]
    fn legacy_xls_rejects_formula_records_with_cached_values() {
        let bytes = include_bytes!("../../../../../../tests/assets/study_import.xls");
        let mut compound = cfb::CompoundFile::open(Cursor::new(bytes.to_vec())).unwrap();
        let mut workbook = Vec::new();
        compound
            .open_stream("/Workbook")
            .unwrap()
            .read_to_end(&mut workbook)
            .unwrap();

        let mut records = workbook.as_slice();
        let start = loop {
            let (kind, contents) = biff_record(&mut records).unwrap().unwrap();
            if kind == 0x0085 {
                break biff_u32(contents).unwrap() as usize;
            }
        };
        let mut records = &workbook[start..];
        let end = loop {
            let offset = workbook.len() - records.len();
            if biff_record(&mut records).unwrap().unwrap().0 == 0x000a {
                break offset;
            }
        };

        // BIFF FORMULA record referring to A3, with numeric cache 42 and
        // a single PtgInt token encoding the same value.
        let mut formula = vec![0x06, 0x00, 25, 0, 2, 0, 0, 0, 0, 0];
        formula.extend_from_slice(&42_f64.to_le_bytes());
        formula.extend_from_slice(&[0, 0, 0, 0, 0, 0, 3, 0, 0x1e, 42, 0]);
        workbook.splice(end..end, formula);
        compound
            .create_stream("/Workbook")
            .unwrap()
            .write_all(&workbook)
            .unwrap();
        compound.flush().unwrap();

        let bytes = compound.into_inner().into_inner();
        let mut source = WorkbookSource::new(&bytes, TableFormat::Xls, &LIMITS).unwrap();
        assert!(matches!(
            source.read_sheet(None, &LIMITS),
            Err(SourceError::FormulaOrErrorCell)
        ));
    }

    #[test]
    fn excel_date_modes_preserve_legacy_rounding() {
        for (serial, epoch, expected) in [
            (59.0, ExcelEpoch::Xml { mac: false }, "1900-02-28"),
            (60.0, ExcelEpoch::Xml { mac: false }, "1900-02-28"),
            (61.0, ExcelEpoch::Xml { mac: false }, "1900-03-01"),
            (1.0, ExcelEpoch::Xml { mac: true }, "1904-01-02"),
            (
                0.25,
                ExcelEpoch::Legacy { mac: false },
                "1899-12-31T06:00:00",
            ),
            (
                0.25,
                ExcelEpoch::Legacy { mac: true },
                "1904-01-01T06:00:00",
            ),
            (
                40_000.500_000_01,
                ExcelEpoch::Legacy { mac: false },
                "2009-07-06T12:00:00.001000",
            ),
        ] {
            let value = CellValue::DateTime(excel_datetime(serial, epoch).unwrap());
            assert_eq!(value.to_text(100).unwrap(), expected);
        }
    }
}
