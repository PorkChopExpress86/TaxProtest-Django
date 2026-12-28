//! Streaming parser and aggregator for HCAD `fixtures.txt` (ADR-0026).
//!
//! Matches the exact semantics of the legacy Python `FixturesAggregator`:
//! - `latin-1` byte-to-codepoint decoding (never rejects invalid UTF-8)
//! - `csv.reader(..., delimiter="\t", quoting=csv.QUOTE_NONE)` line/field splitting
//! - Header normalization via `.strip().lower()` with last-index-wins on duplicates
//! - Exact required columns: `acct`, `bld_num`, `type`, `units`
//! - Malformed row skipping (wrong column count, non-integer `bld_num`, non-float/non-finite `units`)
//! - Only `RMB` (`bedrooms`), `RMF` (`full_baths`), `RMH` (`half_baths`) and `STY` (`stories`)
//!   aggregated
//! - Their rows dropped for an unreadable `bld_num` or `units`, or kept with `bld_num` < 1, a
//!   fractional bedroom or half-bath count, a story height too large for its column, or a blank
//!   or overlong `acct`, are recorded as problems (#230); the table itself is unchanged
//! - Duplicate `(acct, bld_num, field)` with different units marks the field conflicting,
//!   resets its stored value to `0.0`, and removes it from `fixture_fields`
//!
//! `load_conditions` adds each building's physical condition from `structural_elem1.txt` (#478).
//! It keeps two bytes a building, in room that `RoomCounts` already has.

use std::borrow::Borrow;
use std::collections::HashMap;
use std::fs::File;
use std::hash::{BuildHasherDefault, Hash, Hasher};
use std::io::{self, Read};
use std::path::Path;

use crate::problems::{ProblemKind, ProblemLog};
use crate::rows::{DECIMAL_4_2, MAX_ACCOUNT_LEN, MIN_BUILDING_NUMBER};

pub const BEDROOM_BIT: u8 = 1 << 0;
pub const FULL_BATH_BIT: u8 = 1 << 1;
pub const HALF_BATH_BIT: u8 = 1 << 2;
pub const STORIES_BIT: u8 = 1 << 3;

const READ_BUF_SIZE: usize = 1024 * 1024;

/// HCAD's words for the physical condition of a building, best first. Similarity ranks them
/// (`CONDITION_RANK` in `counties/harris/similarity.py`).
const CONDITIONS: [&str; 8] = [
    "Excellent",
    "Very Good",
    "Good",
    "Average",
    "Fair",
    "Poor",
    "Very Poor",
    "Unsound",
];
/// The `type` of the rows that hold it. `CDU` mixes in desirability and utility.
const CONDITION_TYPE: &[u8] = b"PCR";

#[derive(Default)]
pub struct FxHasher {
    hash: u64,
}

impl FxHasher {
    const K: u64 = 0x517cc1b727220a95;

    #[inline]
    fn add_to_hash(&mut self, word: u64) {
        self.hash = (self.hash.rotate_left(5) ^ word).wrapping_mul(Self::K);
    }
}

impl Hasher for FxHasher {
    #[inline]
    fn finish(&self) -> u64 {
        self.hash
    }

    #[inline]
    fn write(&mut self, mut bytes: &[u8]) {
        while bytes.len() >= 8 {
            let word = u64::from_ne_bytes(bytes[..8].try_into().expect("8-byte slice"));
            self.add_to_hash(word);
            bytes = &bytes[8..];
        }
        if bytes.len() >= 4 {
            let word = u32::from_ne_bytes(bytes[..4].try_into().expect("4-byte slice")) as u64;
            self.add_to_hash(word);
            bytes = &bytes[4..];
        }
        if bytes.len() >= 2 {
            let word = u16::from_ne_bytes(bytes[..2].try_into().expect("2-byte slice")) as u64;
            self.add_to_hash(word);
            bytes = &bytes[2..];
        }
        if let Some(&b) = bytes.first() {
            self.add_to_hash(b as u64);
        }
    }

    #[inline]
    fn write_u64(&mut self, i: u64) {
        self.add_to_hash(i);
    }

    #[inline]
    fn write_i64(&mut self, i: i64) {
        self.add_to_hash(i as u64);
    }

    #[inline]
    fn write_usize(&mut self, i: usize) {
        self.add_to_hash(i as u64);
    }
}

pub type FxBuildHasher = BuildHasherDefault<FxHasher>;

/// What the condition rows of one building say.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
enum Condition {
    #[default]
    NoRow,
    /// Index into `CONDITIONS`.
    Listed(u8),
    /// A word that is not listed, or two different ones.
    Unknown,
}

/// Room counts, story height and condition of a single `(account_number, building_number)` pair.
#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct RoomCounts {
    pub bedrooms: f64,
    pub full_baths: f64,
    pub half_baths: f64,
    /// 0 when unknown: no row, HCAD's own 0, or rows that disagree.
    pub stories: f64,
    pub present_mask: u8,
    pub conflict_mask: u8,
    condition: Condition,
}

impl RoomCounts {
    #[inline]
    fn get_by_bit(&self, bit: u8) -> f64 {
        match bit {
            BEDROOM_BIT => self.bedrooms,
            FULL_BATH_BIT => self.full_baths,
            HALF_BATH_BIT => self.half_baths,
            STORIES_BIT => self.stories,
            _ => 0.0,
        }
    }

    #[inline]
    fn set_by_bit(&mut self, bit: u8, value: f64) {
        match bit {
            BEDROOM_BIT => self.bedrooms = value,
            FULL_BATH_BIT => self.full_baths = value,
            HALF_BATH_BIT => self.half_baths = value,
            STORIES_BIT => self.stories = value,
            _ => {}
        }
    }

    #[inline]
    pub fn record(&mut self, bit: u8, units: f64) {
        if (self.present_mask & bit) != 0 && self.get_by_bit(bit) != units {
            self.conflict_mask |= bit;
        }
        self.set_by_bit(bit, units);
        self.present_mask |= bit;
    }

    #[inline]
    pub fn finalize(&mut self) {
        if self.conflict_mask == 0 {
            return;
        }
        if (self.conflict_mask & BEDROOM_BIT) != 0 {
            self.bedrooms = 0.0;
        }
        if (self.conflict_mask & FULL_BATH_BIT) != 0 {
            self.full_baths = 0.0;
        }
        if (self.conflict_mask & HALF_BATH_BIT) != 0 {
            self.half_baths = 0.0;
        }
        if (self.conflict_mask & STORIES_BIT) != 0 {
            self.stories = 0.0;
        }
        self.present_mask &= !self.conflict_mask;
    }

    #[inline]
    pub fn bathroom_count(&self) -> f64 {
        if (self.conflict_mask & (FULL_BATH_BIT | HALF_BATH_BIT)) != 0 {
            return 0.0;
        }
        self.full_baths + (self.half_baths * 0.5)
    }

    fn record_condition(&mut self, read: Condition) {
        self.condition = match self.condition {
            Condition::NoRow => read,
            same if same == read => same,
            _ => Condition::Unknown,
        };
    }

    /// HCAD's word for the physical condition, or an empty one when it is unknown.
    #[inline]
    pub fn condition(&self) -> &'static str {
        match self.condition {
            Condition::Listed(index) => CONDITIONS[index as usize],
            Condition::NoRow | Condition::Unknown => "",
        }
    }
}

/// How the rows of `structural_elem1.txt` were read.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct ConditionCounts {
    pub records: u64,
    /// Condition rows with a listed word.
    pub used: u64,
    /// Rows of another width than the header, and condition rows with an unlisted word or without
    /// a readable building number.
    pub invalid: u64,
    /// Rows of other types, and condition rows without a word.
    pub skipped: u64,
}

/// Summary statistics matching Python `FixturesAggregator.get_stats()`.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct FixtureStats {
    pub total_buildings: usize,
    pub with_bedrooms: usize,
    pub with_full_baths: usize,
    pub with_half_baths: usize,
    pub with_bathrooms: usize,
    pub with_both: usize,
    pub with_stories: usize,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct BuildingKey {
    account: Box<str>,
    building_num: i64,
}

impl BuildingKey {
    #[inline]
    pub fn new(account: Box<str>, building_num: i64) -> Self {
        Self {
            account,
            building_num,
        }
    }

    #[inline]
    pub fn account(&self) -> &str {
        &self.account
    }

    #[inline]
    pub fn building_num(&self) -> i64 {
        self.building_num
    }
}

trait BuildingKeyLike {
    fn key_parts(&self) -> (&str, i64);
}

impl BuildingKeyLike for BuildingKey {
    #[inline]
    fn key_parts(&self) -> (&str, i64) {
        (&self.account, self.building_num)
    }
}

impl BuildingKeyLike for (&str, i64) {
    #[inline]
    fn key_parts(&self) -> (&str, i64) {
        *self
    }
}

impl<'a> Borrow<dyn BuildingKeyLike + 'a> for BuildingKey {
    #[inline]
    fn borrow(&self) -> &(dyn BuildingKeyLike + 'a) {
        self
    }
}

impl PartialEq for dyn BuildingKeyLike + '_ {
    #[inline]
    fn eq(&self, other: &Self) -> bool {
        self.key_parts() == other.key_parts()
    }
}

impl Eq for dyn BuildingKeyLike + '_ {}

impl Hash for dyn BuildingKeyLike + '_ {
    #[inline]
    fn hash<H: Hasher>(&self, state: &mut H) {
        let (acct, bnum) = self.key_parts();
        acct.hash(state);
        bnum.hash(state);
    }
}

impl Hash for BuildingKey {
    #[inline]
    fn hash<H: Hasher>(&self, state: &mut H) {
        self.account.hash(state);
        self.building_num.hash(state);
    }
}

/// Where one typed value per building stands: `units` in fixtures, `category_dscr` in
/// structural elements.
struct HeaderLayout {
    field_count: usize,
    acct_idx: usize,
    bld_num_idx: usize,
    type_idx: usize,
    value_idx: usize,
}

/// Pure-Rust fixtures lookup table reusable by future Rust translators (e.g., `building_res`).
#[derive(Debug, Default)]
pub struct FixturesTable {
    entries: HashMap<BuildingKey, RoomCounts, FxBuildHasher>,
    total_fixture_records: u64,
    records_used: u64,
    invalid_records: u64,
    skipped_records: u64,
    misaligned_records: u64,
    blank_records: u64,
    missing_required_columns: bool,
    conflict_buildings: usize,
    conflict_fields: usize,
    stats: FixtureStats,
    problems: ProblemLog,
    condition_counts: Option<ConditionCounts>,
}

impl FixturesTable {
    pub fn empty() -> Self {
        Self::default()
    }

    pub fn load_from_path(path: &Path) -> io::Result<Self> {
        let file = File::open(path)?;
        Self::from_reader(file)
    }

    pub fn from_bytes(data: &[u8]) -> Self {
        let mut parser = Parser::default();
        stream_lines(data, |line| parser.process_line(line))
            .expect("in-memory slice read cannot fail");
        parser.finish()
    }

    pub fn from_reader<R: Read>(reader: R) -> io::Result<Self> {
        let mut parser = Parser::default();
        stream_lines(reader, |line| parser.process_line(line))?;
        Ok(parser.finish())
    }

    /// Adds the condition of each building from HCAD's `structural_elem1.txt`.
    ///
    /// The file is optional, so nothing in it is a problem that stops an import: a building
    /// whose condition cannot be read has none.
    pub fn load_conditions<R: Read>(&mut self, reader: R) -> io::Result<()> {
        let mut layout = None;
        let mut header_seen = false;
        let mut counts = ConditionCounts::default();
        let mut scratch = String::new();
        stream_lines(reader, |line| {
            if !header_seen {
                header_seen = true;
                layout = parse_header(line, b"category_dscr");
                return;
            }
            counts.records += 1;
            let Some(layout) = &layout else {
                counts.invalid += 1;
                return;
            };
            if line.is_empty() {
                counts.skipped += 1;
                return;
            }
            let Some(fields) = extract_fields(line, layout) else {
                counts.invalid += 1;
                return;
            };
            let word = trim_py_latin1(fields.value);
            if trim_py_latin1(fields.row_type) != CONDITION_TYPE || word.is_empty() {
                counts.skipped += 1;
                return;
            }
            let Some(building_num) = parse_py_int_i64(trim_py_latin1(fields.bld_num)) else {
                counts.invalid += 1;
                return;
            };
            let listed = CONDITIONS
                .iter()
                .position(|known| word.eq_ignore_ascii_case(known.as_bytes()));
            let condition = match listed {
                Some(index) => {
                    counts.used += 1;
                    Condition::Listed(index as u8)
                }
                None => {
                    counts.invalid += 1;
                    Condition::Unknown
                }
            };
            update_entry(
                &mut self.entries,
                &mut scratch,
                trim_py_latin1(fields.acct),
                building_num,
                |building| building.record_condition(condition),
            );
        })?;
        self.condition_counts = Some(counts);
        Ok(())
    }

    /// `None` when no condition file was read.
    #[inline]
    pub fn condition_counts(&self) -> Option<ConditionCounts> {
        self.condition_counts
    }

    #[inline]
    pub fn get(&self, account: &str, building_num: i64) -> Option<RoomCounts> {
        let key: (&str, i64) = (account, building_num);
        self.entries.get(&key as &dyn BuildingKeyLike).copied()
    }

    #[inline]
    pub fn get_bedroom_count(&self, account: &str, building_num: i64) -> i64 {
        self.get(account, building_num)
            .map_or(0, |counts| counts.bedrooms as i64)
    }

    #[inline]
    pub fn get_bathroom_count(&self, account: &str, building_num: i64) -> f64 {
        self.get(account, building_num)
            .map_or(0.0, |counts| counts.bathroom_count())
    }

    #[inline]
    pub fn total_fixture_records(&self) -> u64 {
        self.total_fixture_records
    }

    #[inline]
    pub fn records_used(&self) -> u64 {
        self.records_used
    }

    #[inline]
    pub fn invalid_records(&self) -> u64 {
        self.invalid_records
    }

    #[inline]
    pub fn skipped_records(&self) -> u64 {
        self.skipped_records
    }

    /// Rows whose field count did not match the header, without blank lines. They are invalid too.
    #[inline]
    pub fn misaligned_records(&self) -> u64 {
        self.misaligned_records
    }

    /// Lines after the header that are empty or hold only whitespace. They are also skipped, or
    /// invalid when their field count did not match the header.
    #[inline]
    pub fn blank_records(&self) -> u64 {
        self.blank_records
    }

    /// Buildings with fixtures. A building with only a condition has an entry too.
    #[inline]
    pub fn building_count(&self) -> usize {
        self.stats.total_buildings
    }

    #[inline]
    pub fn missing_required_columns(&self) -> bool {
        self.missing_required_columns
    }

    #[inline]
    pub fn conflict_buildings(&self) -> usize {
        self.conflict_buildings
    }

    #[inline]
    pub fn conflict_fields(&self) -> usize {
        self.conflict_fields
    }

    #[inline]
    pub fn stats(&self) -> FixtureStats {
        self.stats
    }

    /// Rows of the aggregated types that the parser ignores or stores out of range (#230).
    #[inline]
    pub fn problems(&self) -> &ProblemLog {
        &self.problems
    }

    pub fn iter(&self) -> impl Iterator<Item = (&BuildingKey, &RoomCounts)> {
        self.entries.iter()
    }
}

#[derive(Default)]
struct Parser {
    header_seen: bool,
    layout: Option<HeaderLayout>,
    entries: HashMap<BuildingKey, RoomCounts, FxBuildHasher>,
    total_fixture_records: u64,
    records_used: u64,
    invalid_records: u64,
    skipped_records: u64,
    misaligned_records: u64,
    blank_records: u64,
    scratch: String,
    problems: ProblemLog,
}

impl Parser {
    fn process_line(&mut self, line: &[u8]) {
        if !self.header_seen {
            self.header_seen = true;
            self.layout = parse_header(line, b"units");
            return;
        }
        let Some(layout) = &self.layout else {
            return;
        };
        self.total_fixture_records += 1;

        let is_blank = line.iter().all(|&b| is_py_latin1_whitespace(b));
        if is_blank {
            self.blank_records += 1;
        }
        if line.is_empty() {
            self.skipped_records += 1;
            return;
        }

        let Some(fields) = extract_fields(line, layout) else {
            self.invalid_records += 1;
            if !is_blank {
                self.misaligned_records += 1;
            }
            return;
        };

        let Some(bit) = field_bit(trim_py_latin1(fields.row_type)) else {
            self.skipped_records += 1;
            return;
        };

        // Every line after the header counts as a record, so this is its 1-based file line.
        let line_number = self.total_fixture_records + 1;
        // The translator looks the account up as read, truncated to its column, so a blank or
        // overlong account is a value no building row can find.
        let acct_trimmed = trim_py_latin1(fields.acct);
        if acct_trimmed.is_empty() {
            self.problems
                .record(line_number, "acct", ProblemKind::Blank);
        } else if acct_trimmed.len() > MAX_ACCOUNT_LEN {
            self.problems
                .record(line_number, "acct", ProblemKind::DoesNotFit);
        }
        let bld_num = trim_py_latin1(fields.bld_num);
        let Some(building_num) = parse_py_int_i64(bld_num) else {
            let kind = if bld_num.is_empty() {
                ProblemKind::Blank
            } else {
                ProblemKind::InvalidNumeric
            };
            self.problems.record(line_number, "bld_num", kind);
            self.invalid_records += 1;
            return;
        };
        if building_num < MIN_BUILDING_NUMBER {
            self.problems
                .record(line_number, "bld_num", ProblemKind::OutOfRange);
        }

        // A blank units cell keeps its current handling; any other unreadable one drops the row.
        let units_raw = trim_py_latin1(fields.value);
        let Some(units) = parse_py_finite_f64(units_raw) else {
            if !units_raw.is_empty() {
                self.problems
                    .record(line_number, "units", ProblemKind::InvalidNumeric);
                self.invalid_records += 1;
            } else {
                self.skipped_records += 1;
            }
            return;
        };
        // Bedrooms and half baths are stored as integers; the translator truncates a fraction.
        if (bit & (BEDROOM_BIT | HALF_BATH_BIT)) != 0 && units.fract() != 0.0 {
            self.problems
                .record(line_number, "units", ProblemKind::NotInteger);
        }
        if bit == STORIES_BIT && units.abs() >= DECIMAL_4_2 {
            self.problems
                .record(line_number, "units", ProblemKind::DoesNotFit);
        }

        update_entry(
            &mut self.entries,
            &mut self.scratch,
            acct_trimmed,
            building_num,
            |counts| counts.record(bit, units),
        );

        self.records_used += 1;
    }

    fn finish(mut self) -> FixturesTable {
        if self.layout.is_none() {
            return FixturesTable {
                missing_required_columns: true,
                ..FixturesTable::default()
            };
        }

        let mut conflict_buildings = 0usize;
        let mut conflict_fields = 0usize;
        let mut stats = FixtureStats {
            total_buildings: self.entries.len(),
            ..FixtureStats::default()
        };

        for counts in self.entries.values_mut() {
            counts.finalize();
            if counts.conflict_mask != 0 {
                conflict_buildings += 1;
                conflict_fields += counts.conflict_mask.count_ones() as usize;
            }
            let has_bed = counts.bedrooms > 0.0;
            let has_full = counts.full_baths > 0.0;
            let has_half = counts.half_baths > 0.0;
            let has_bath = has_full || has_half;
            if has_bed {
                stats.with_bedrooms += 1;
            }
            if has_full {
                stats.with_full_baths += 1;
            }
            if has_half {
                stats.with_half_baths += 1;
            }
            if has_bath {
                stats.with_bathrooms += 1;
            }
            if has_bed && has_bath {
                stats.with_both += 1;
            }
            if counts.stories > 0.0 {
                stats.with_stories += 1;
            }
        }

        FixturesTable {
            entries: self.entries,
            total_fixture_records: self.total_fixture_records,
            records_used: self.records_used,
            invalid_records: self.invalid_records,
            skipped_records: self.skipped_records,
            misaligned_records: self.misaligned_records,
            blank_records: self.blank_records,
            missing_required_columns: false,
            conflict_buildings,
            conflict_fields,
            stats,
            problems: self.problems,
            condition_counts: None,
        }
    }
}

/// Changes the entry of a building, which it adds first when there is none.
#[inline]
fn update_entry(
    entries: &mut HashMap<BuildingKey, RoomCounts, FxBuildHasher>,
    scratch: &mut String,
    account: &[u8],
    building_num: i64,
    update: impl FnOnce(&mut RoomCounts),
) {
    let account = if account.is_ascii() {
        // Safe because `is_ascii()` guarantees valid UTF-8.
        std::str::from_utf8(account).expect("ASCII is valid UTF-8")
    } else {
        scratch.clear();
        scratch.extend(account.iter().copied().map(char::from));
        scratch.as_str()
    };
    let lookup: (&str, i64) = (account, building_num);
    if let Some(existing) = entries.get_mut(&lookup as &dyn BuildingKeyLike) {
        update(existing);
    } else {
        let mut added = RoomCounts::default();
        update(&mut added);
        entries.insert(BuildingKey::new(account.into(), building_num), added);
    }
}

fn stream_lines<R: Read>(mut reader: R, mut on_line: impl FnMut(&[u8])) -> io::Result<()> {
    let mut buf = vec![0u8; READ_BUF_SIZE];
    let mut carry = Vec::with_capacity(256);
    let mut pending_cr = false;

    loop {
        let n = reader.read(&mut buf)?;
        if n == 0 {
            if !carry.is_empty() {
                on_line(&carry);
                carry.clear();
            }
            break;
        }
        let mut chunk = &buf[..n];
        if pending_cr {
            pending_cr = false;
            if chunk.first() == Some(&b'\n') {
                chunk = &chunk[1..];
            }
        }

        while !chunk.is_empty() {
            let Some(pos) = chunk.iter().position(|&b| b == b'\n' || b == b'\r') else {
                carry.extend_from_slice(chunk);
                break;
            };
            let segment = &chunk[..pos];
            if carry.is_empty() {
                on_line(segment);
            } else {
                carry.extend_from_slice(segment);
                on_line(&carry);
                carry.clear();
            }
            if chunk[pos] == b'\r' {
                if pos + 1 < chunk.len() {
                    if chunk[pos + 1] == b'\n' {
                        chunk = &chunk[pos + 2..];
                    } else {
                        chunk = &chunk[pos + 1..];
                    }
                } else {
                    pending_cr = true;
                    break;
                }
            } else {
                chunk = &chunk[pos + 1..];
            }
        }
    }

    Ok(())
}

fn parse_header(line: &[u8], value_column: &[u8]) -> Option<HeaderLayout> {
    if line.is_empty() {
        return None;
    }
    let mut acct_idx = None;
    let mut bld_num_idx = None;
    let mut type_idx = None;
    let mut value_idx = None;
    let mut field_count = 0usize;

    for raw in line.split(|&b| b == b'\t') {
        let trimmed = trim_py_latin1(raw);
        if trimmed.eq_ignore_ascii_case(b"acct") {
            acct_idx = Some(field_count);
        } else if trimmed.eq_ignore_ascii_case(b"bld_num") {
            bld_num_idx = Some(field_count);
        } else if trimmed.eq_ignore_ascii_case(b"type") {
            type_idx = Some(field_count);
        } else if trimmed.eq_ignore_ascii_case(value_column) {
            value_idx = Some(field_count);
        }
        field_count += 1;
    }

    Some(HeaderLayout {
        field_count,
        acct_idx: acct_idx?,
        bld_num_idx: bld_num_idx?,
        type_idx: type_idx?,
        value_idx: value_idx?,
    })
}

struct RawFields<'a> {
    acct: &'a [u8],
    bld_num: &'a [u8],
    row_type: &'a [u8],
    value: &'a [u8],
}

#[inline]
fn extract_fields<'a>(line: &'a [u8], layout: &HeaderLayout) -> Option<RawFields<'a>> {
    let mut acct: &'a [u8] = &[];
    let mut bld: &'a [u8] = &[];
    let mut row_type: &'a [u8] = &[];
    let mut value: &'a [u8] = &[];
    let mut idx = 0usize;
    let mut start = 0usize;

    for (i, &b) in line.iter().enumerate() {
        if b == b'\t' {
            let field = &line[start..i];
            if idx == layout.acct_idx {
                acct = field;
            } else if idx == layout.bld_num_idx {
                bld = field;
            } else if idx == layout.type_idx {
                row_type = field;
            } else if idx == layout.value_idx {
                value = field;
            }
            idx += 1;
            start = i + 1;
        }
    }

    let last = &line[start..];
    if idx == layout.acct_idx {
        acct = last;
    } else if idx == layout.bld_num_idx {
        bld = last;
    } else if idx == layout.type_idx {
        row_type = last;
    } else if idx == layout.value_idx {
        value = last;
    }
    let field_count = idx + 1;
    if field_count != layout.field_count {
        return None;
    }

    Some(RawFields {
        acct,
        bld_num: bld,
        row_type,
        value,
    })
}

#[inline]
fn field_bit(fixture_type: &[u8]) -> Option<u8> {
    match fixture_type {
        b"RMB" => Some(BEDROOM_BIT),
        b"RMF" => Some(FULL_BATH_BIT),
        b"RMH" => Some(HALF_BATH_BIT),
        b"STY" => Some(STORIES_BIT),
        _ => None,
    }
}

/// Matches Python `str.strip()` for all 256 `latin-1` byte values.
#[inline]
pub(crate) fn is_py_latin1_whitespace(b: u8) -> bool {
    matches!(
        b,
        b' ' | b'\t' | b'\n' | b'\x0b' | b'\x0c' | b'\r' | 0x1c..=0x1f | 0x85 | 0xa0
    )
}

#[inline]
pub(crate) fn trim_py_latin1(mut bytes: &[u8]) -> &[u8] {
    while let Some(&first) = bytes.first() {
        if is_py_latin1_whitespace(first) {
            bytes = &bytes[1..];
        } else {
            break;
        }
    }
    while let Some(&last) = bytes.last() {
        if is_py_latin1_whitespace(last) {
            bytes = &bytes[..bytes.len() - 1];
        } else {
            break;
        }
    }
    bytes
}

/// Parses an already-trimmed Python `int(s)` literal in base 10 into `i64`.
#[inline]
pub(crate) fn parse_py_int_i64(bytes: &[u8]) -> Option<i64> {
    if bytes.is_empty() {
        return None;
    }
    if !bytes.contains(&b'_') {
        let s = std::str::from_utf8(bytes).ok()?;
        return s.parse::<i64>().ok();
    }

    let mut clean = Vec::with_capacity(bytes.len());
    let mut i = 0usize;
    if matches!(bytes[0], b'+' | b'-') {
        clean.push(bytes[0]);
        i = 1;
    }
    let mut saw_digit = false;
    let mut prev_digit = false;
    while i < bytes.len() {
        let b = bytes[i];
        if b.is_ascii_digit() {
            clean.push(b);
            saw_digit = true;
            prev_digit = true;
        } else if b == b'_' && prev_digit && bytes.get(i + 1).is_some_and(u8::is_ascii_digit) {
            prev_digit = false;
        } else {
            return None;
        }
        i += 1;
    }
    if !saw_digit {
        return None;
    }
    std::str::from_utf8(&clean).ok()?.parse::<i64>().ok()
}

/// Parses an already-trimmed Python `float(s)` literal, rejecting `NaN` and `inf`.
#[inline]
fn parse_py_finite_f64(bytes: &[u8]) -> Option<f64> {
    if bytes.is_empty() || !bytes.is_ascii() {
        return None;
    }
    if !bytes.contains(&b'_') {
        let s = std::str::from_utf8(bytes).ok()?;
        return s.parse::<f64>().ok().filter(|v| v.is_finite());
    }

    let mut clean = Vec::with_capacity(bytes.len());
    let mut i = 0usize;
    if matches!(bytes[0], b'+' | b'-') {
        clean.push(bytes[0]);
        i = 1;
    }
    let mut saw_mantissa_digit = false;
    i = consume_py_digits(bytes, i, &mut clean, &mut saw_mantissa_digit)?;
    if bytes.get(i) == Some(&b'.') {
        clean.push(b'.');
        i += 1;
        i = consume_py_digits(bytes, i, &mut clean, &mut saw_mantissa_digit)?;
    }
    if !saw_mantissa_digit {
        return None;
    }
    if matches!(bytes.get(i), Some(b'e' | b'E')) {
        clean.push(bytes[i]);
        i += 1;
        if matches!(bytes.get(i), Some(b'+' | b'-')) {
            clean.push(bytes[i]);
            i += 1;
        }
        let mut saw_exp_digit = false;
        i = consume_py_digits(bytes, i, &mut clean, &mut saw_exp_digit)?;
        if !saw_exp_digit {
            return None;
        }
    }
    if i != bytes.len() {
        return None;
    }
    std::str::from_utf8(&clean)
        .ok()?
        .parse::<f64>()
        .ok()
        .filter(|v| v.is_finite())
}

pub(crate) fn consume_py_digits(
    bytes: &[u8],
    mut i: usize,
    out: &mut Vec<u8>,
    saw_digit: &mut bool,
) -> Option<usize> {
    let mut prev_digit = false;
    while let Some(&b) = bytes.get(i) {
        if b.is_ascii_digit() {
            out.push(b);
            *saw_digit = true;
            prev_digit = true;
            i += 1;
        } else if b == b'_' {
            if !prev_digit || !bytes.get(i + 1).is_some_and(u8::is_ascii_digit) {
                return None;
            }
            prev_digit = false;
            i += 1;
        } else {
            break;
        }
    }
    Some(i)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_crlf_and_three_way_conflicts() {
        let data = b"acct\tbld_num\ttype\ttype_dscr\tunits\r\n\
P1\t1\tRMB\tBedroom\t3.00\r\n\
P1\t1\tRMB\tBedroom\t1.00\r\n\
P1\t1\tRMB\tBedroom\t3.00\r\n\
P1\t1\tRMF\tFull\t2.00\r\n";
        let table = FixturesTable::from_bytes(data);
        assert!(!table.missing_required_columns());
        assert_eq!(table.total_fixture_records(), 4);
        assert_eq!(table.records_used(), 4);
        assert_eq!(table.building_count(), 1);
        assert_eq!(table.conflict_buildings(), 1);
        assert_eq!(table.conflict_fields(), 1);
        assert_eq!(table.get_bedroom_count("P1", 1), 0);
        assert_eq!(table.get_bathroom_count("P1", 1), 2.0);
        assert_eq!(table.get("P1", 1).unwrap().present_mask, FULL_BATH_BIT);
    }

    #[test]
    fn crlf_split_across_read_chunks_is_handled() {
        struct SplitReader<'a> {
            chunks: Vec<&'a [u8]>,
            idx: usize,
        }
        impl Read for SplitReader<'_> {
            fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
                if self.idx >= self.chunks.len() {
                    return Ok(0);
                }
                let c = self.chunks[self.idx];
                self.idx += 1;
                buf[..c.len()].copy_from_slice(c);
                Ok(c.len())
            }
        }
        let reader = SplitReader {
            chunks: vec![
                b"acct\tbld_num\ttype\tunits\r",
                b"\nP1\t1\tRMB\t3.00\r",
                b"\nP2\t1\tRMF\t2.00",
            ],
            idx: 0,
        };
        let table = FixturesTable::from_reader(reader).unwrap();
        assert_eq!(table.total_fixture_records(), 2);
        assert_eq!(table.get_bedroom_count("P1", 1), 3);
        assert_eq!(table.get_bathroom_count("P2", 1), 2.0);
    }

    #[test]
    fn blank_lines_are_not_misaligned_rows() {
        let table = FixturesTable::from_bytes(
            b"acct\tbld_num\ttype\tunits\nP1\t1\tRMB\t3\nP1\t\t1\tRMF\t2\n\n   \n\t\t\t\n",
        );
        assert_eq!((table.misaligned_records(), table.blank_records()), (1, 3));
        assert_eq!(table.total_fixture_records(), 5);
        assert_eq!((table.invalid_records(), table.skipped_records()), (2, 2));
    }

    fn fixture_problems(row: &str) -> Vec<(u64, &'static str, String)> {
        let data = format!("acct\tbld_num\ttype\tunits\nP1\t1\tRMB\t3\n{row}\n");
        FixturesTable::from_bytes(data.as_bytes())
            .problems()
            .listed()
            .iter()
            .map(|p| (p.line, p.field, p.reason()))
            .collect()
    }

    #[test]
    fn room_row_units_with_dollar_sign_is_a_problem() {
        assert!(fixture_problems("P2\t1\tRMF\t2").is_empty());
        assert_eq!(
            fixture_problems("P2\t1\tRMF\t$2"),
            [(3, "units", "invalid numeric units".to_string())]
        );
    }

    #[test]
    fn room_row_units_with_thousands_separator_is_a_problem() {
        assert!(fixture_problems("P2\t1\tRMB\t1000").is_empty());
        assert_eq!(
            fixture_problems("P2\t1\tRMB\t1,000"),
            [(3, "units", "invalid numeric units".to_string())]
        );
    }

    #[test]
    fn room_row_bld_num_must_be_an_integer_literal_from_one() {
        assert_eq!(
            fixture_problems("P2\t1.0\tRMH\t1"),
            [(3, "bld_num", "invalid numeric bld_num".to_string())]
        );
        assert_eq!(
            fixture_problems("P2\t0\tRMH\t1"),
            [(3, "bld_num", "bld_num out of range".to_string())]
        );
        assert_eq!(
            fixture_problems("P2\t\tRMH\t1"),
            [(3, "bld_num", "bld_num is blank".to_string())]
        );
    }

    #[test]
    fn room_row_bedroom_and_half_bath_units_must_be_integers() {
        assert!(fixture_problems("P2\t1\tRMB\t2.0").is_empty());
        assert_eq!(
            fixture_problems("P2\t1\tRMB\t2.5"),
            [(3, "units", "units is not an integer".to_string())]
        );
        assert_eq!(
            fixture_problems("P2\t1\tRMH\t0.5"),
            [(3, "units", "units is not an integer".to_string())]
        );
        // Full baths only feed the decimal bathroom total.
        assert!(fixture_problems("P2\t1\tRMF\t1.5").is_empty());
    }

    #[test]
    fn story_height_must_fit_its_column() {
        assert!(fixture_problems("P2\t1\tSTY\t1.5").is_empty());
        assert!(fixture_problems("P2\t1\tSTY\t99.99").is_empty());
        for height in ["99.995", "100"] {
            assert_eq!(
                fixture_problems(&format!("P2\t1\tSTY\t{height}")),
                [(3, "units", "units does not fit the column".to_string())]
            );
        }
        // The building row checks the room counts against their own columns.
        assert!(fixture_problems("P2\t1\tRMB\t100").is_empty());
    }

    #[test]
    fn story_heights_that_disagree_are_unknown() {
        let table = FixturesTable::from_bytes(
            b"acct\tbld_num\ttype\tunits\nP1\t1\tSTY\t1.5\nP1\t1\tSTY\t1.5\n\
P2\t1\tSTY\t1\nP2\t1\tSTY\t2\n",
        );
        assert_eq!(table.get("P1", 1).unwrap().stories, 1.5);
        assert_eq!(table.get("P2", 1).unwrap().stories, 0.0);
        assert_eq!(table.stats().with_stories, 1);
        assert_eq!(table.conflict_fields(), 1);
    }

    #[test]
    fn room_row_account_must_be_non_blank_and_fit_twenty_characters() {
        let twenty = "A".repeat(20);
        let twenty_one = "A".repeat(21);
        assert!(fixture_problems(&format!("{twenty}\t1\tRMB\t2")).is_empty());
        assert_eq!(
            fixture_problems(&format!("{twenty_one}\t1\tRMB\t2")),
            [(3, "acct", "acct does not fit the column".to_string())]
        );
        assert_eq!(
            fixture_problems(" \t1\tRMB\t2"),
            [(3, "acct", "acct is blank".to_string())]
        );
        // Rows no room count reads keep their current handling.
        assert!(fixture_problems(&format!("{twenty_one}\t1\tRMX\t2")).is_empty());
    }

    #[test]
    fn rows_no_room_count_reads_are_not_problems() {
        assert!(fixture_problems("P2\t1.0\tRMX\t$2").is_empty());
        assert!(fixture_problems("P2\t1.0\t\t$2").is_empty());
        // A blank units cell keeps its current handling.
        assert!(fixture_problems("P2\t1\tRMB\t").is_empty());
    }

    const STRUCTURAL_HEADER: &str =
        "acct\tbld_num\tcode\tadj\ttype\ttype_dscr\tcategory_dscr\tdor_cd\r\n";

    fn with_conditions(text: &str) -> FixturesTable {
        let mut table = FixturesTable::from_bytes(
            b"acct\tbld_num\ttype\tunits\nP1\t1\tRMB\t3\nP1\t2\tRMB\t2\n",
        );
        table.load_conditions(text.as_bytes()).unwrap();
        table
    }

    #[test]
    fn conditions_come_from_the_pcr_rows_of_each_building() {
        // HCAD pads the type with a space.
        let table = with_conditions(&format!(
            "{STRUCTURAL_HEADER}\
P1\t1\t4\t0.93\tCDU \tCond / Desir / Util\tPoor\tA1  \r\n\
P1\t1\t4\t0\tPCR \tPhysical Condition\tVery Good\tA1  \r\n\
P1\t2\t4\t0\tPCR \tPhysical Condition\tunsound \tA1  \r\n\
P9\t1\t4\t0\tPCR \tPhysical Condition\tFair\tA1  \r\n"
        ));
        let condition = |acct, number| table.get(acct, number).unwrap().condition();
        assert_eq!(condition("P1", 1), "Very Good");
        assert_eq!(condition("P1", 2), "Unsound");
        assert_eq!(condition("P9", 1), "Fair");
        assert_eq!(table.get_bedroom_count("P1", 1), 3);
        // The fixtures alone give the statistics.
        assert_eq!(table.building_count(), 2);
        assert_eq!(
            table.condition_counts(),
            Some(ConditionCounts {
                records: 4,
                used: 3,
                invalid: 0,
                skipped: 1
            })
        );
    }

    #[test]
    fn a_condition_that_is_unlisted_missing_or_ambiguous_is_unknown() {
        let row = |acct: &str, word: &str| format!("{acct}\t1\t4\t0\tPCR\t\t{word}\t\n");
        let table = with_conditions(&format!(
            "{STRUCTURAL_HEADER}{}{}{}{}{}{}{}{}{}P1\tx\t4\t0\tPCR\t\tGood\t\nshort\t1\n\n",
            row("P1", ""),
            row("P2", "Good"),
            row("P2", "Good"),
            row("P3", "Good"),
            row("P3", "Fair"),
            row("P3", "Good"),
            row("P4", "Splendid"),
            row("P5", "Good"),
            row("P5", "Splendid"),
        ));
        for (account, expected) in [
            ("P1", ""),
            ("P2", "Good"),
            ("P3", ""),
            ("P4", ""),
            ("P5", ""),
        ] {
            assert_eq!(table.get(account, 1).unwrap().condition(), expected);
        }
        assert_eq!(
            table.condition_counts(),
            Some(ConditionCounts {
                records: 12,
                used: 6,
                invalid: 4,
                skipped: 2
            })
        );
        assert!(table.problems().listed().is_empty());
    }

    #[test]
    fn a_condition_file_without_its_columns_gives_no_condition() {
        let table = with_conditions("acct\tbld_num\ttype\nP1\t1\tPCR\n");
        assert_eq!(table.get("P1", 1).unwrap().condition(), "");
        assert_eq!(table.condition_counts().unwrap().invalid, 1);
    }

    #[test]
    fn the_condition_takes_no_more_memory() {
        assert_eq!(std::mem::size_of::<RoomCounts>(), 40);
    }

    #[test]
    fn missing_header_returns_empty_table_with_flag() {
        let table = FixturesTable::from_bytes(b"acct\tbld_num\ttype\nP1\t1\tRMB\n");
        assert!(table.missing_required_columns());
        assert_eq!(table.building_count(), 0);
        assert_eq!(table.total_fixture_records(), 0);
    }
}
