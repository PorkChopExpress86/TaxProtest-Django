//! Reader of the fixed-width text files that the appraisal software PACS exports (ADR-0026).
//!
//! It knows the format and no county. A caller gives the layout of one file and its rules, and
//! gets back, block by block, the rows and what is wrong with the records. It refuses nothing.
//!
//! - One byte is one character (latin-1), so a field keeps its position whatever its text holds.
//! - A line ends with LF, CR or CRLF. Blank lines between records are skipped and counted.
//! - A file's records have one length, the commonest of its first lines. A line break inside a
//!   field splits a record; the pieces are joined when they add up to exactly that length.
//! - Values are those of Python's `str.strip`, `\s`, `int` and `decimal.Decimal`. No number goes
//!   through floating point.

use std::collections::hash_map::{Entry, RandomState};
use std::collections::{BTreeMap, HashMap};
use std::fmt::Write;
use std::fs::File;
use std::hash::BuildHasher;
use std::io::{self, Read};
use std::ops::Range;
use std::path::Path;

use crate::fixtures::{FxBuildHasher, is_py_latin1_whitespace, parse_py_int_i64, trim_py_latin1};
use crate::pacs_decimal::{Limits, PacsDecimal};

/// How much is read at once, and about how much of a file one batch covers.
const BLOCK: usize = 1024 * 1024;
/// How many of a file's first lines show its record length.
const RECORD_LENGTH_SAMPLE: usize = 1000;
/// The widest number field. Its digits and its exponent then fit every type used here.
pub const WIDEST_NUMBER: usize = 18;

// ---------------------------------------------------------------------------
// Lines and records
// ---------------------------------------------------------------------------

/// A line's end without and with its terminator, counted from the start of the unread bytes.
#[derive(Clone, Copy)]
struct Line {
    text_end: usize,
    next: usize,
}

/// One record: where its text stands in the buffer, and the line it starts on, from 1.
struct Record {
    text: Range<usize>,
    line: u64,
}

struct Records<R> {
    source: R,
    buffer: Vec<u8>,
    /// Where the unread bytes start in `buffer`.
    start: usize,
    at_end: bool,
    lines: u64,
    record_length: usize,
    block: usize,
}

impl<R: Read> Records<R> {
    fn new(source: R, block: usize) -> io::Result<Self> {
        let mut records = Self {
            source,
            buffer: Vec::new(),
            start: 0,
            at_end: false,
            lines: 0,
            record_length: 0,
            block,
        };
        records.record_length = records.commonest_length()?;
        Ok(records)
    }

    /// The commonest length of the first lines, the longest of those that tie, 0 without any.
    fn commonest_length(&mut self) -> io::Result<usize> {
        let mut counts: HashMap<usize, usize> = HashMap::new();
        let mut from = 0;
        for _ in 0..RECORD_LENGTH_SAMPLE {
            let Some(line) = self.line(from)? else { break };
            if !is_blank(&self.unread()[from..line.text_end]) {
                *counts.entry(line.text_end - from).or_default() += 1;
            }
            from = line.next;
        }
        Ok(counts
            .into_iter()
            .max_by_key(|&(length, count)| (count, length))
            .map_or(0, |(length, _)| length))
    }

    fn unread(&self) -> &[u8] {
        &self.buffer[self.start..]
    }

    /// Reads another block, and says whether there was one. The unread bytes move to the front.
    fn read_block(&mut self) -> io::Result<bool> {
        self.buffer.drain(..self.start);
        self.start = 0;
        let filled = self.buffer.len();
        self.buffer.resize(filled + self.block, 0);
        let read = loop {
            match self.source.read(&mut self.buffer[filled..]) {
                Err(error) if error.kind() == io::ErrorKind::Interrupted => {}
                result => break result,
            }
        };
        self.buffer
            .truncate(filled + read.as_ref().copied().unwrap_or(0));
        self.at_end = read? == 0;
        Ok(!self.at_end)
    }

    /// The line that starts `from` bytes into the unread ones, or `None` at the end of the file.
    fn line(&mut self, from: usize) -> io::Result<Option<Line>> {
        let mut searched = from;
        loop {
            let unread = self.unread();
            if let Some(found) = find_line_end(&unread[searched..]) {
                let text_end = searched + found;
                let is_cr = unread[text_end] == b'\r';
                if !is_cr || text_end + 1 < unread.len() || self.at_end {
                    let is_crlf = is_cr && unread.get(text_end + 1) == Some(&b'\n');
                    let next = text_end + 1 + usize::from(is_crlf);
                    return Ok(Some(Line { text_end, next }));
                }
                // The LF of this CR can be in the next block.
                searched = text_end;
            } else {
                searched = unread.len();
            }
            if self.at_end || !self.read_block()? {
                let length = self.unread().len();
                if searched < length {
                    continue;
                }
                let line = Line {
                    text_end: length,
                    next: length,
                };
                return Ok((from < length).then_some(line));
            }
        }
    }

    fn next(&mut self) -> io::Result<Option<Record>> {
        let (first, line) = loop {
            let Some(first) = self.line(0)? else {
                return Ok(None);
            };
            self.lines += 1;
            if !is_blank(&self.unread()[..first.text_end]) {
                break (first, self.lines);
            }
            self.start += first.next;
        };
        let (mut last, mut pieces) = (first, 1);
        while last.text_end < self.record_length {
            let Some(piece) = self.line(last.next)? else {
                break;
            };
            last = piece;
            pieces += 1;
        }
        // Pieces that do not add up are records of their own, read again one by one.
        if last.text_end != self.record_length {
            (last, pieces) = (first, 1);
        }
        self.lines += pieces - 1;
        let text = self.start..self.start + last.text_end;
        self.start += last.next;
        Ok(Some(Record { text, line }))
    }
}

/// Like `position`, but it looks at many bytes at once, which the long records need.
fn find_line_end(bytes: &[u8]) -> Option<usize> {
    let is_end = |byte: u8| byte == b'\n' || byte == b'\r';
    let chunks = bytes.chunks(64);
    for (number, chunk) in chunks.enumerate() {
        if chunk.iter().fold(false, |any, &byte| any | is_end(byte)) {
            let within = chunk.iter().position(|&byte| is_end(byte))?;
            return Some(number * 64 + within);
        }
    }
    None
}

fn is_blank(bytes: &[u8]) -> bool {
    bytes.iter().all(|&byte| is_py_latin1_whitespace(byte))
}

// ---------------------------------------------------------------------------
// What the caller gives
// ---------------------------------------------------------------------------

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Kind {
    /// Without the spaces around it, and with one space for each run of them inside.
    Text,
    /// A whole number. Blank, all zeros, or unreadable: no value.
    Whole,
    /// A whole number. Blank or unreadable: 0.
    WholeOrZero,
    /// An exact decimal. Blank or unreadable: no value. The number is divided by ten to the
    /// power of `implied_places`, where that is not 0.
    Decimal { implied_places: u32 },
}

pub struct Field {
    pub name: String,
    pub position: Range<usize>,
    pub kind: Kind,
}

/// The rules of one file. Each `usize` is the number of a field.
#[derive(Default)]
pub struct Rules {
    pub fields: Vec<Field>,
    /// Rows with one key are copies when all their fields are equal, and in conflict otherwise.
    /// Without a key, only copies are found.
    pub key: Vec<usize>,
    pub required: Vec<usize>,
    pub expected: Vec<(usize, i64)>,
    pub digits: Vec<(usize, usize)>,
    pub limits: Vec<(usize, Limits)>,
    /// The fields to give as values, and the ones to give as `COPY` text, each in its order.
    pub rows: Vec<usize>,
    pub copy: Vec<usize>,
    /// What ends every row of the `COPY` text, tabs and line end included.
    pub copy_tail: Vec<u8>,
}

// ---------------------------------------------------------------------------
// What the caller gets
// ---------------------------------------------------------------------------

/// What can be wrong with a record. Those of one record are reported in this order.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub enum ProblemKind {
    /// The record does not have the length of the file's records.
    Length,
    /// It ends before the last field of the layout does.
    Short,
    /// A field does not hold the number that was expected.
    Unexpected,
    /// A required field is blank.
    Blank,
    /// A text does not consist of exactly so many digits.
    Digits,
    /// A number field holds something else, or a whole-number field a fraction.
    Malformed,
    /// A whole-number field holds a number with other characters than the digits 0 to 9.
    NotPlain,
    /// PostgreSQL cannot store the number in its column.
    TooLarge,
    /// An earlier row has the same key and other values.
    Conflict,
    /// A text for `COPY` has a NUL character, which PostgreSQL cannot store.
    Nul,
}

impl ProblemKind {
    pub fn name(self) -> &'static str {
        match self {
            Self::Length => "length",
            Self::Short => "short",
            Self::Unexpected => "unexpected",
            Self::Blank => "blank",
            Self::Digits => "digits",
            Self::Malformed => "malformed",
            Self::NotPlain => "not_plain",
            Self::TooLarge => "too_large",
            Self::Conflict => "conflict",
            Self::Nul => "nul",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Problem {
    /// The record's number in the file, and the number of its first line, both from 1.
    pub record: u64,
    pub line: u64,
    pub kind: ProblemKind,
    pub field: Option<usize>,
    /// The record's length for `Length` and `Short`, the number that was read for `Unexpected`.
    pub value: Option<i64>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum CellKind {
    Empty,
    Text,
    Whole,
    Decimal,
}

/// The rows of one batch: their record numbers, and their cells one row after another.
#[derive(Default)]
pub struct Rows {
    pub records: Vec<u64>,
    /// Each cell's kind and where its characters end in `text`.
    pub cells: Vec<(CellKind, usize)>,
    pub text: String,
}

#[derive(Default)]
pub struct Batch {
    pub rows: Rows,
    pub copy_text: Vec<u8>,
    pub problems: Vec<Problem>,
}

// ---------------------------------------------------------------------------
// The reader
// ---------------------------------------------------------------------------

/// One record's fields as text that is equal for equal values only: a decimal keeps its zeros
/// and its exponent, as Python's `str` gives it. A cell never holds a tab.
#[derive(Default)]
struct Cells {
    text: String,
    kinds: Vec<(CellKind, Range<usize>)>,
}

impl Cells {
    fn clear(&mut self) {
        self.text.clear();
        self.kinds.clear();
    }

    fn end(&mut self, kind: CellKind, start: usize) {
        self.kinds.push((kind, start..self.text.len()));
        self.text.push('\t');
    }

    fn get(&self, field: usize) -> &str {
        &self.text[self.kinds[field].1.clone()]
    }
}

pub struct PacsReader<R> {
    records: Records<R>,
    rules: Rules,
    /// Where the field that ends last ends.
    shortest: usize,
    /// The digest of each key, with that of the first row that had it. Two digests of 64 bits
    /// with random keys of their own stand for the text, so that a large file fits in memory.
    seen: HashMap<u128, u128, FxBuildHasher>,
    digests: [RandomState; 2],
    cells: Cells,
    key: String,
    read: u64,
    duplicates: u64,
    problem_counts: BTreeMap<ProblemKind, u64>,
    batch: Batch,
}

impl PacsReader<File> {
    /// Opens the file and finds its record length. Reading goes on in `next_batch`.
    pub fn open(path: &Path, rules: Rules) -> io::Result<Self> {
        Self::new(File::open(path)?, rules, BLOCK)
    }
}

impl<R: Read> PacsReader<R> {
    fn new(source: R, rules: Rules, block: usize) -> io::Result<Self> {
        let ends = rules.fields.iter().map(|field| field.position.end);
        Ok(Self {
            records: Records::new(source, block)?,
            shortest: ends.max().unwrap_or(0),
            rules,
            seen: HashMap::default(),
            digests: [RandomState::new(), RandomState::new()],
            cells: Cells::default(),
            key: String::new(),
            read: 0,
            duplicates: 0,
            problem_counts: BTreeMap::new(),
            batch: Batch::default(),
        })
    }

    pub fn rules(&self) -> &Rules {
        &self.rules
    }

    /// The length that the file's records have, 0 without any.
    pub fn record_length(&self) -> usize {
        self.records.record_length
    }

    /// The records read so far, with the copies and the bad ones.
    pub fn records(&self) -> u64 {
        self.read
    }

    /// The copies left out so far.
    pub fn duplicates(&self) -> u64 {
        self.duplicates
    }

    pub fn problem_counts(&self) -> &BTreeMap<ProblemKind, u64> {
        &self.problem_counts
    }

    /// The next records, or `None` at the end of the file.
    pub fn next_batch(&mut self) -> io::Result<Option<Batch>> {
        let (before, mut taken) = (self.read, 0);
        while taken < self.records.block {
            let Some(record) = self.records.next()? else {
                break;
            };
            taken += record.text.len() + 1;
            self.take(record);
        }
        let batch = std::mem::take(&mut self.batch);
        Ok((self.read > before).then_some(batch))
    }

    fn report(&mut self, line: u64, kind: ProblemKind, field: Option<usize>, value: Option<i64>) {
        *self.problem_counts.entry(kind).or_default() += 1;
        self.batch.problems.push(Problem {
            record: self.read,
            line,
            kind,
            field,
            value,
        });
    }

    fn take(&mut self, record: Record) {
        self.read += 1;
        let line = record.line;
        let length = record.text.len();
        let length_value = i64::try_from(length).ok();
        if length != self.records.record_length {
            self.report(line, ProblemKind::Length, None, length_value);
        }
        if length < self.shortest {
            self.report(line, ProblemKind::Short, None, length_value);
        }

        let mut found = Findings::default();
        {
            let text = &self.records.buffer[record.text];
            self.cells.clear();
            for (number, field) in self.rules.fields.iter().enumerate() {
                let end = field.position.end.min(length);
                let raw = trim_py_latin1(&text[field.position.start.min(end)..end]);
                found.read(number, field.kind, raw, &self.rules, &mut self.cells);
            }
        }
        // The checks follow each other for the whole record, not for one field after another.
        for &(field, actual) in &found.unexpected {
            self.report(line, ProblemKind::Unexpected, Some(field), actual);
        }
        for index in 0..self.rules.required.len() {
            let field = self.rules.required[index];
            if self.cells.get(field).is_empty() {
                self.report(line, ProblemKind::Blank, Some(field), None);
            }
        }
        for index in 0..self.rules.digits.len() {
            let (field, count) = self.rules.digits[index];
            if !is_so_many_digits(self.cells.get(field), count) {
                self.report(line, ProblemKind::Digits, Some(field), None);
            }
        }
        for (kind, fields) in [
            (ProblemKind::Malformed, &found.malformed),
            (ProblemKind::NotPlain, &found.not_plain),
            (ProblemKind::TooLarge, &found.too_large),
        ] {
            for &field in fields {
                self.report(line, kind, Some(field), None);
            }
        }

        match self.compare() {
            Seen::Copy => {
                self.duplicates += 1;
                return;
            }
            Seen::Conflict => self.report(line, ProblemKind::Conflict, None, None),
            Seen::New => {}
        }
        self.write_row();
        self.write_copy_text(line);
    }

    fn digest(&self, text: &str) -> u128 {
        let [high, low] = [0, 1].map(|number| u128::from(self.digests[number].hash_one(text)));
        high << 64 | low
    }

    fn compare(&mut self) -> Seen {
        let row = self.digest(&self.cells.text);
        let key = if self.rules.key.is_empty() {
            row
        } else {
            self.key.clear();
            for &field in &self.rules.key {
                self.key.push_str(self.cells.get(field));
                self.key.push('\t');
            }
            self.digest(&self.key)
        };
        match self.seen.entry(key) {
            Entry::Vacant(entry) => {
                entry.insert(row);
                Seen::New
            }
            Entry::Occupied(entry) if *entry.get() == row => Seen::Copy,
            Entry::Occupied(_) => Seen::Conflict,
        }
    }

    fn write_row(&mut self) {
        if self.rules.rows.is_empty() {
            return;
        }
        let rows = &mut self.batch.rows;
        rows.records.push(self.read);
        for &field in &self.rules.rows {
            rows.text.push_str(self.cells.get(field));
            rows.cells
                .push((self.cells.kinds[field].0, rows.text.len()));
        }
    }

    fn write_copy_text(&mut self, line: u64) {
        if self.rules.copy.is_empty() {
            return;
        }
        let mut nul = None;
        let out = &mut self.batch.copy_text;
        for (index, &field) in self.rules.copy.iter().enumerate() {
            if index > 0 {
                out.push(b'\t');
            }
            let text = self.cells.get(field).as_bytes();
            match self.cells.kinds[field].0 {
                CellKind::Empty => out.extend_from_slice(br"\N"),
                // A tab or a line break is a space by now, so only this one is markup.
                CellKind::Text if text.contains(&b'\\') => {
                    for &byte in text {
                        if byte == b'\\' {
                            out.push(byte);
                        }
                        out.push(byte);
                    }
                }
                _ => out.extend_from_slice(text),
            }
            if nul.is_none() && text.contains(&0) {
                nul = Some(field);
            }
        }
        out.extend_from_slice(&self.rules.copy_tail);
        if nul.is_some() {
            self.report(line, ProblemKind::Nul, nul, None);
        }
    }
}

enum Seen {
    New,
    Copy,
    Conflict,
}

/// What the fields of one record show on the way, in the order of the layout.
#[derive(Default)]
struct Findings {
    unexpected: Vec<(usize, Option<i64>)>,
    malformed: Vec<usize>,
    not_plain: Vec<usize>,
    too_large: Vec<usize>,
}

impl Findings {
    /// Adds the value of one field, whose text has no spaces around it, to `cells`.
    fn read(&mut self, number: usize, kind: Kind, raw: &[u8], rules: &Rules, cells: &mut Cells) {
        let start = cells.text.len();
        let limits = || rules.limits.iter().find(|(field, _)| *field == number);
        let (cell, fits) = match kind {
            Kind::Text => {
                push_collapsed(&mut cells.text, raw);
                (CellKind::Text, true)
            }
            Kind::Whole | Kind::WholeOrZero => {
                let value = if kind == Kind::WholeOrZero {
                    Some(parse_py_int_i64(raw).unwrap_or(0))
                } else if raw.iter().all(|&byte| byte == b'0') {
                    None
                } else {
                    parse_py_int_i64(raw)
                };
                for &(field, expected) in &rules.expected {
                    if field == number && value != Some(expected) {
                        self.unexpected.push((field, value));
                    }
                }
                if !raw.iter().all(u8::is_ascii_digit) {
                    if !PacsDecimal::parse(raw).is_some_and(|read| read.is_whole()) {
                        self.malformed.push(number);
                    }
                    self.not_plain.push(number);
                }
                value.map_or((CellKind::Empty, true), |value| {
                    let _ = write!(cells.text, "{value}");
                    let read = PacsDecimal::from(value);
                    let fits = limits().is_none_or(|(_, limits)| limits.hold(&read));
                    (CellKind::Whole, fits)
                })
            }
            Kind::Decimal { implied_places } => {
                let read = PacsDecimal::parse(raw);
                if !raw.is_empty() && !read.as_ref().is_some_and(PacsDecimal::is_finite) {
                    self.malformed.push(number);
                }
                read.map_or((CellKind::Empty, true), |read| {
                    let value = if implied_places == 0 {
                        read
                    } else {
                        read.divided_by_power_of_ten(implied_places)
                    };
                    let _ = write!(cells.text, "{value}");
                    let fits = limits().is_none_or(|(_, limits)| limits.hold(&value));
                    (CellKind::Decimal, fits)
                })
            }
        };
        if !fits {
            self.too_large.push(number);
        }
        cells.end(cell, start);
    }
}

/// Latin-1 text as UTF-8, with one space for each run of spaces inside it.
fn push_collapsed(out: &mut String, text: &[u8]) {
    let words = text.split(|&byte| is_py_latin1_whitespace(byte));
    for (number, word) in words.filter(|word| !word.is_empty()).enumerate() {
        if number > 0 {
            out.push(' ');
        }
        out.extend(word.iter().map(|&byte| char::from(byte)));
    }
}

/// As Python's `isdigit`, which also takes the three raised digits of latin-1.
fn is_so_many_digits(text: &str, count: usize) -> bool {
    let is_digit = |character: char| matches!(character, '0'..='9' | '¹' | '²' | '³');
    text.chars().all(is_digit) && text.chars().count() == count
}

#[cfg(test)]
mod tests {
    use super::*;

    fn read_all(source: &[u8], block: usize) -> (Vec<(u64, String)>, usize) {
        let mut records = Records::new(source, block).unwrap();
        let mut found = Vec::new();
        while let Some(record) = records.next().unwrap() {
            let text = &records.buffer[record.text];
            found.push((record.line, String::from_utf8_lossy(text).into_owned()));
        }
        (found, records.record_length)
    }

    /// A block can end anywhere: in a record, in the break that splits it, or inside a CRLF.
    #[test]
    fn records_are_the_same_whatever_the_size_of_a_block() {
        for end in ["\n", "\r", "\r\n"] {
            let source = [
                "0123456789",
                "",
                "abc\ndefghi",
                "ABCD\r\nEFGH",
                "short",
                "0123456789",
            ]
            .join(end);
            let expected = vec![
                (1, "0123456789".to_owned()),
                (3, "abc\ndefghi".to_owned()),
                (5, "ABCD\r\nEFGH".to_owned()),
                (7, "short".to_owned()),
                (8, "0123456789".to_owned()),
            ];
            for block in 1..=source.len() + 1 {
                assert_eq!(
                    read_all(source.as_bytes(), block),
                    (expected.clone(), 10),
                    "{end:?}, {block}"
                );
            }
        }
    }

    #[test]
    fn a_line_end_is_found_at_every_distance() {
        for distance in 0..200 {
            for end in *b"\n\r" {
                let mut line = vec![b'x'; 200];
                line[distance] = end;
                assert_eq!(find_line_end(&line), Some(distance));
            }
        }
        assert_eq!(find_line_end(&[b'x'; 200]), None);
    }
}
