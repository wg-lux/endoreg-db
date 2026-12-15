fn is_line_break(character: char) -> bool {
    matches!(
        character,
        '\n' | '\r' | '\x0b' | '\x0c' | '\x1c'..='\x1e' | '\u{85}' | '\u{2028}' | '\u{2029}'
    )
}

pub(crate) fn python_splitlines(text: &str) -> impl Iterator<Item = &str> {
    // Match Python's splitlines behavior, including CRLF and a final line break.
    text.split_inclusive(is_line_break)
        .scan(false, |previous_ended_with_cr, part| {
            let crlf_continuation = *previous_ended_with_cr && part == "\n";
            *previous_ended_with_cr = part.ends_with('\r');
            Some((!crlf_continuation).then(|| part.trim_end_matches(is_line_break)))
        })
        .flatten()
}
