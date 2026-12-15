//! Decoded cells and the persisted text representation used for import receipts.

use chrono::{NaiveDate, NaiveDateTime, NaiveTime, Timelike};
use num_bigint::BigInt;
use num_traits::FromPrimitive;

#[derive(Clone, Debug, PartialEq)]
pub(crate) enum CellValue {
    Empty,
    Text(String),
    Integer(i128),
    Number(f64),
    Bool(bool),
    Date(NaiveDate),
    DateTime(NaiveDateTime),
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum CellError {
    TooLong,
    NulCharacter,
    NonFinite,
}

impl CellValue {
    pub(crate) fn to_text(&self, max_cell_chars: usize) -> Result<String, CellError> {
        let text = match self {
            Self::Empty => String::new(),
            Self::Text(text) => return checked_text(python_strip(text), max_cell_chars),
            Self::Integer(value) => value.to_string(),
            Self::Number(value) if !value.is_finite() => return Err(CellError::NonFinite),
            Self::Number(value) if value.fract() == 0.0 => BigInt::from_f64(*value)
                .ok_or(CellError::NonFinite)?
                .to_string(),
            Self::Number(value) => python_float_repr(*value),
            Self::Bool(value) => return Ok(value.to_string()),
            Self::Date(date) => return Ok(date.format("%Y-%m-%d").to_string()),
            Self::DateTime(value) if value.time() == NaiveTime::MIN => {
                return Ok(value.date().format("%Y-%m-%d").to_string());
            }
            Self::DateTime(value) => {
                let pattern = if value.nanosecond() == 0 {
                    "%Y-%m-%dT%H:%M:%S"
                } else {
                    "%Y-%m-%dT%H:%M:%S%.6f"
                };
                return Ok(value.format(pattern).to_string());
            }
        };
        checked_text(&text, max_cell_chars)
    }

    pub(crate) fn is_empty(&self) -> bool {
        match self {
            Self::Empty => true,
            Self::Text(text) => python_strip(text).is_empty(),
            _ => false,
        }
    }
}

fn checked_text(text: &str, max_cell_chars: usize) -> Result<String, CellError> {
    if text.contains('\0') {
        return Err(CellError::NulCharacter);
    }
    if text.len() > max_cell_chars && text.chars().nth(max_cell_chars).is_some() {
        return Err(CellError::TooLong);
    }
    Ok(text.to_owned())
}

pub(crate) fn python_strip(text: &str) -> &str {
    text.trim_matches(|c: char| c.is_whitespace() || matches!(c, '\u{001c}'..='\u{001f}'))
}

/// Ryu and CPython choose the closest shortest round-trip digits, but differ
/// in exponent spelling and between fixed and scientific notation.
fn python_float_repr(value: f64) -> String {
    let mut buffer = ryu::Buffer::new();
    let shortest = buffer.format_finite(value);
    if let Some((mantissa, exponent)) = shortest.split_once('e') {
        if let Ok(exponent) = exponent.parse::<i32>() {
            return format!("{mantissa}e{exponent:+03}");
        }
    }

    let (sign, unsigned) = shortest
        .strip_prefix('-')
        .map_or(("", shortest), |unsigned| ("-", unsigned));
    if let Some((first, rest)) = unsigned
        .strip_prefix("0.0000")
        .and_then(|digits| digits.split_at_checked(1))
    {
        return if rest.is_empty() {
            format!("{sign}{first}e-05")
        } else {
            format!("{sign}{first}.{rest}e-05")
        };
    }
    shortest.to_owned()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn text_uses_python_whitespace_and_unicode_length() {
        assert_eq!(
            CellValue::Text("\u{001f}\u{2003}ä🦀\u{001c}".into()).to_text(2),
            Ok("ä🦀".into())
        );
        assert_eq!(
            CellValue::Text("ä🦀".into()).to_text(1),
            Err(CellError::TooLong)
        );
        assert_eq!(
            CellValue::Text("a\0b".into()).to_text(4),
            Err(CellError::NulCharacter)
        );
    }

    #[test]
    fn numbers_match_python_text() {
        for (number, expected) in [
            (-0.0, "0"),
            (3.0, "3"),
            (1e20, "100000000000000000000"),
            (1e30, "1000000000000000019884624838656"),
            (1.5e-7, "1.5e-07"),
            (1.0e-5, "1e-05"),
            (-1.5e-5, "-1.5e-05"),
            (1.5e-4, "0.00015"),
            (-1.5e-4, "-0.00015"),
            (0.25, "0.25"),
            (f64::from_bits(1), "5e-324"),
        ] {
            assert_eq!(CellValue::Number(number).to_text(100), Ok(expected.into()));
        }
        assert_eq!(
            CellValue::Number(f64::INFINITY).to_text(100),
            Err(CellError::NonFinite)
        );
    }

    #[test]
    fn datetime_precision_matches_python_text() {
        for (input, expected) in [
            ("2025-01-02T00:00:00", "2025-01-02"),
            ("2025-01-02T08:03:04", "2025-01-02T08:03:04"),
            ("2025-01-02T08:03:04.007", "2025-01-02T08:03:04.007000"),
        ] {
            let time = NaiveDateTime::parse_from_str(input, "%Y-%m-%dT%H:%M:%S%.f").unwrap();
            assert_eq!(CellValue::DateTime(time).to_text(100), Ok(expected.into()));
        }
    }
}
