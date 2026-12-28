//! Streaming translators and PostgreSQL `COPY` (`FORMAT text`) UTF-8 emitters
//! for Harris County HCAD flat files (`real_acct`, `building_res`, `extra_features`).
//!
//! Matches the exact semantics of `counties/harris/etl_pipeline/row_reader.py`
//! and `CopyPersistenceAdapter._copy_value` (ADR-0026):
//! - `latin-1` byte-to-codepoint decoding with `QUOTE_NONE` tab splitting
//! - Exact `\r\n` / `\n` / `\r` handling (reusing `fixtures::stream_lines`)
//! - Header normalization via `.lower()` (no `.strip()`), last-index-wins on duplicates,
//!   first-matching-alias-wins across `*_SOURCES`
//! - Exact Python `coerce_str`, `coerce_int` (`int(float(...))`), `coerce_decimal` (`$`/`,`)
//! - Exact Python `str(float)` formatting (`.0`, `-0.0`, `[-4, 15]` fixed threshold,
//!   2-digit scientific exponent, `nan`, `inf`, `-inf`)
//! - Exact `CopyPersistenceAdapter._copy_value` escaping (`\\`, `\t`, `\n`, `\r`, `\N`, `t`/`f`)
//! - Direct zero-round-trip Rust borrowing of `FixturesTable` for `building_res`
//! - Cross-file `source_ordinal` continuity across multiple `extra_features*.txt` files
//! - Shared translation engine backing both `DatasetCopyReader` and `validate_dataset`
//! - Lossless-read, HCAD range and column-fit problems per file in `validate_files` (#230);
//!   the translated values, counts and COPY bytes are unchanged

use std::collections::{BTreeSet, HashMap};
use std::fs::File;
use std::io::{self, Read};
use std::path::{Path, PathBuf};

use crate::fixtures::{
    FixturesTable, FxBuildHasher, consume_py_digits, is_py_latin1_whitespace, parse_py_int_i64,
    trim_py_latin1,
};
use crate::problems::{ProblemKind, ProblemLog};

const READ_BUF_SIZE: usize = 1024 * 1024;
const DEFAULT_COMPACT_THRESHOLD: usize = 64 * 1024;

// ---------------------------------------------------------------------------
// Public dataset / account-map / validation types
// ---------------------------------------------------------------------------

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum DatasetKind {
    Property,
    Building,
    ExtraFeature,
}

impl DatasetKind {
    pub fn from_schema_name(name: &str) -> Option<Self> {
        match name {
            "real_acct" => Some(Self::Property),
            "building_res" => Some(Self::Building),
            "extra_features" => Some(Self::ExtraFeature),
            _ => None,
        }
    }

    pub fn schema_name(self) -> &'static str {
        match self {
            Self::Property => "real_acct",
            Self::Building => "building_res",
            Self::ExtraFeature => "extra_features",
        }
    }

    /// The database columns of one COPY row, in order, without the caller's metadata columns.
    pub fn column_names(self) -> &'static [&'static str] {
        match self {
            Self::Property => PROPERTY_COLUMNS,
            Self::Building => BUILDING_COLUMNS,
            Self::ExtraFeature => EXTRA_FEATURE_COLUMNS,
        }
    }
}

/// Reusable residential account-number -> property_id map for Rust translators.
#[derive(Clone, Debug, Default)]
pub struct AccountMap {
    entries: HashMap<Box<str>, i64, FxBuildHasher>,
}

impl AccountMap {
    pub fn with_capacity(cap: usize) -> Self {
        Self {
            entries: HashMap::with_capacity_and_hasher(cap, FxBuildHasher::default()),
        }
    }

    #[inline]
    pub fn insert(&mut self, account: Box<str>, property_id: i64) {
        self.entries.insert(account, property_id);
    }

    #[inline]
    pub fn get(&self, account: &str) -> Option<i64> {
        self.entries.get(account).copied()
    }

    #[inline]
    pub fn len(&self) -> usize {
        self.entries.len()
    }

    #[inline]
    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }
}

/// Canonical conflict identity matching Python tuple formatting in `source_validation.py`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum ConflictIdentity {
    Property(String),
    Building(String, i64),
    ExtraFeature(String, String, i64, i64),
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct IdentityConflict {
    pub file_name: String,
    pub identity: ConflictIdentity,
}

/// One source file's validation counts and cell problems.
#[derive(Debug, Default)]
pub struct FileValidation {
    pub path: PathBuf,
    /// Data rows read (every line after the header).
    pub records: u64,
    pub loaded: u64,
    pub invalid: u64,
    pub skipped: u64,
    /// Rows whose field count did not match the header (excluding wholly blank lines).
    pub misaligned: u64,
    /// Wholly blank/whitespace lines after the header.
    pub blank: u64,
    /// Sorted unique years parsed from the `yr`/`tax_year` column during validation.
    pub observed_source_years: Vec<i64>,
    pub problems: ProblemLog,
}

/// Summary returned by `validate_dataset`, mirroring `source_validation.py` counters.
#[derive(Debug)]
pub struct ValidationResult {
    pub loaded: u64,
    pub invalid: u64,
    pub skipped: u64,
    pub conflicts: Vec<IdentityConflict>,
    pub account_map: Option<AccountMap>,
    pub files: Vec<FileValidation>,
}

// ---------------------------------------------------------------------------
// Source header alias layouts (exact match to row_reader.py *_SOURCES)
// ---------------------------------------------------------------------------

/// A logical field's name and its header aliases, in priority order.
type AliasGroup = (&'static str, &'static [&'static [u8]]);

const REAL_ACCT_ALIAS_GROUPS: [AliasGroup; 13] = [
    (
        "account_number",
        &[b"acct", b"account_num", b"account_number", b"account"],
    ), // 0
    ("owner_name", &[b"mailto", b"owner_name", b"owner"]), // 1
    ("street_number", &[b"str_num", b"site_addr_num"]),    // 2
    ("street_name", &[b"str", b"site_addr_street"]),       // 3
    ("street_suffix", &[b"str_sfx"]),                      // 4
    ("site_addr_1", &[b"site_addr_1", b"site_addr"]),      // 5
    ("city", &[b"site_addr_2", b"situs_city", b"city"]),   // 6
    ("zipcode", &[b"site_addr_3", b"zip", b"zip_code"]),   // 7
    ("state_class", &[b"state_class"]),                    // 8
    ("value", &[b"tot_appr_val", b"mkt_val"]),             // 9
    ("assessed_value", &[b"assessed_val"]),                // 10
    ("building_area", &[b"bld_ar", b"bldg_ar"]),           // 11
    ("land_area", &[b"land_ar"]),                          // 12
];

const BUILDING_ALIAS_GROUPS: [AliasGroup; 20] = [
    ("account_number", &[b"acct"]),                // 0
    ("building_number", &[b"bld_num"]),            // 1
    ("building_type", &[b"impr_tp"]),              // 2
    ("building_style", &[b"building_style_code"]), // 3
    ("building_class", &[b"bldg_class"]),          // 4
    ("quality_code", &[b"qa_cd"]),                 // 5
    ("year_built", &[b"date_erected"]),            // 6
    ("year_remodeled", &[b"yr_remodel"]),          // 7
    ("effective_year", &[b"eff_yr"]),              // 8
    ("heat_area", &[b"heat_ar"]),                  // 9
    ("base_area", &[b"base_ar"]),                  // 10
    ("gross_area", &[b"gross_ar"]),                // 11
    ("foundation_type", &[b"foundation"]),         // 12
    ("exterior_wall", &[b"exterior_wall"]),        // 13
    ("roof_cover", &[b"roof_cover"]),              // 14
    ("roof_type", &[b"roof_typ"]),                 // 15
    ("bedrooms", &[b"bed_rm"]),                    // 16
    ("full_baths", &[b"full_bath"]),               // 17
    ("half_baths", &[b"half_bath"]),               // 18
    ("fireplaces", &[b"fireplace"]),               // 19
];

const EXTRA_FEATURE_ALIAS_GROUPS: [AliasGroup; 12] = [
    ("account_number", &[b"acct"]),                 // 0
    ("feature_number", &[b"bld_num"]),              // 1
    ("feature_code", &[b"cd"]),                     // 2
    ("feature_description", &[b"l_dscr", b"dscr"]), // 3
    ("quantity", &[b"count", b"units"]),            // 4
    ("length", &[b"length"]),                       // 5
    ("width", &[b"width"]),                         // 6
    ("quality_code", &[b"grade"]),                  // 7
    ("condition_code", &[b"cond_cd"]),              // 8
    ("year_built", &[b"act_yr"]),                   // 9
    ("value", &[b"uts", b"asd_val"]),               // 10
    ("area", &[b"area"]),                           // 11
];

const MAX_LOGICAL_FIELDS: usize = 22;

/// Fields a file must have a column for, by index into its alias groups (matching
/// `source_validation._LAYOUTS`).
const REAL_ACCT_REQUIRED: &[usize] = &[0, 8];
const BUILDING_REQUIRED: &[usize] = &[0, 1];
const EXTRA_FEATURE_REQUIRED: &[usize] = &[0, 1, 2];

#[derive(Clone, Debug)]
struct HeaderLayout {
    field_count: usize,
    indices: [Option<usize>; MAX_LOGICAL_FIELDS],
    /// Optional `yr` / `tax_year` column checked only when validation supplies `expected_year`.
    year_index: Option<usize>,
    /// File-level problems: a required field with no column, or a field whose resolved
    /// name names two columns.
    problems: RowProblems,
}

impl HeaderLayout {
    fn from_header(line: &[u8], dataset: DatasetKind) -> Self {
        let mut field_count = 0usize;
        let (groups, required): (&[AliasGroup], &[usize]) = match dataset {
            DatasetKind::Property => (&REAL_ACCT_ALIAS_GROUPS, REAL_ACCT_REQUIRED),
            DatasetKind::Building => (&BUILDING_ALIAS_GROUPS, BUILDING_REQUIRED),
            DatasetKind::ExtraFeature => (&EXTRA_FEATURE_ALIAS_GROUPS, EXTRA_FEATURE_REQUIRED),
        };

        // Match Python `row_reader._resolve_indices`:
        // - `name.lower()` with NO `.strip()`
        // - last header index wins on duplicate lowercased names
        // - first matching alias in `groups[field]` wins
        let mut raw_cols: Vec<&[u8]> = Vec::new();
        if !line.is_empty() {
            for col in line.split(|&b| b == b'\t') {
                raw_cols.push(col);
            }
            field_count = raw_cols.len();
        }

        let mut indices = [None; MAX_LOGICAL_FIELDS];
        let mut problems = RowProblems::new();
        for (field_idx, (field, aliases)) in groups.iter().enumerate() {
            'alias: for alias in *aliases {
                for (col_idx, col) in raw_cols.iter().enumerate().rev() {
                    if col.eq_ignore_ascii_case(alias) {
                        indices[field_idx] = Some(col_idx);
                        if raw_cols[..col_idx]
                            .iter()
                            .any(|c| c.eq_ignore_ascii_case(alias))
                        {
                            problems.push((field, ProblemKind::DuplicateColumns));
                        }
                        break 'alias;
                    }
                }
            }
            if indices[field_idx].is_none() && required.contains(&field_idx) {
                problems.push((field, ProblemKind::MissingColumn));
            }
        }

        let year_index = [b"yr".as_slice(), b"tax_year".as_slice()]
            .into_iter()
            .find_map(|name| raw_cols.iter().position(|c| c.eq_ignore_ascii_case(name)));

        Self {
            field_count,
            indices,
            year_index,
            problems,
        }
    }
}

/// Reusable scratch buffer for splitting a single TSV line into byte slices without allocating.
#[derive(Default)]
struct RowSplitter {
    bounds: Vec<(usize, usize)>,
}

impl RowSplitter {
    #[inline]
    fn split(&mut self, line: &[u8]) {
        self.bounds.clear();
        if line.is_empty() {
            // Python `csv.reader` yields `[]` for an empty line (`b"\n"`).
            return;
        }
        let mut start = 0usize;
        for (i, &b) in line.iter().enumerate() {
            if b == b'\t' {
                self.bounds.push((start, i));
                start = i + 1;
            }
        }
        self.bounds.push((start, line.len()));
    }

    #[inline]
    fn is_misaligned(&self, line: &[u8], expected_cols: usize) -> bool {
        if self.bounds.len() == expected_cols {
            return false;
        }
        line.iter()
            .any(|&b| b != b'\t' && !is_py_latin1_whitespace(b))
    }

    #[inline]
    fn get<'a>(&self, line: &'a [u8], idx: Option<usize>) -> Option<&'a [u8]> {
        let i = idx?;
        let &(start, end) = self.bounds.get(i)?;
        Some(&line[start..end])
    }
}

// ---------------------------------------------------------------------------
// Python coercers and COPY text escaping
// ---------------------------------------------------------------------------

#[inline]
fn coerce_str_bytes(raw: Option<&[u8]>, maxlen: Option<usize>) -> &[u8] {
    let Some(bytes) = raw else {
        return b"";
    };
    if bytes.is_empty() {
        return b"";
    }
    let trimmed = trim_py_latin1(bytes);
    match maxlen {
        Some(limit) if trimmed.len() > limit => &trimmed[..limit],
        _ => trimmed,
    }
}

#[inline]
fn is_residential_state_class(bytes: &[u8]) -> bool {
    bytes.len() == 2
        && matches!(
            (bytes[0].to_ascii_uppercase(), bytes[1].to_ascii_uppercase()),
            (b'A', b'1') | (b'A', b'2') | (b'A', b'4') | (b'E', b'1')
        )
}

#[inline]
fn decode_latin1_into(bytes: &[u8], out: &mut String) {
    out.clear();
    if bytes.is_ascii() {
        // Safe because `is_ascii()` guarantees valid UTF-8.
        out.push_str(std::str::from_utf8(bytes).expect("ASCII is valid UTF-8"));
    } else {
        out.reserve(bytes.len());
        for &b in bytes {
            out.push(char::from(b));
        }
    }
}

/// Parses Python `float(s)` (already trimmed, allowing `nan`/`inf`/`-inf`/`_`).
#[inline]
fn parse_py_f64(bytes: &[u8]) -> Option<f64> {
    if bytes.is_empty() || !bytes.is_ascii() {
        return None;
    }
    if !bytes.contains(&b'_') {
        let s = std::str::from_utf8(bytes).ok()?;
        return parse_non_underscore_py_f64(s);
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
    let s = std::str::from_utf8(&clean).ok()?;
    s.parse::<f64>().ok()
}

#[inline]
fn parse_non_underscore_py_f64(s: &str) -> Option<f64> {
    if let Ok(v) = s.parse::<f64>() {
        return Some(v);
    }
    None
}

#[inline]
fn coerce_decimal(raw: Option<&[u8]>, scratch: &mut Vec<u8>) -> Option<f64> {
    let bytes = raw?;
    if bytes.is_empty() {
        return None;
    }
    let trimmed = trim_py_latin1(bytes);
    if trimmed.is_empty() {
        return None;
    }
    if !trimmed.contains(&b'$') && !trimmed.contains(&b',') {
        return parse_py_f64(trimmed);
    }
    scratch.clear();
    scratch.reserve(trimmed.len());
    for &b in trimmed {
        if b != b'$' && b != b',' {
            scratch.push(b);
        }
    }
    let cleaned = trim_py_latin1(scratch);
    if cleaned.is_empty() {
        return None;
    }
    parse_py_f64(cleaned)
}

#[inline]
fn coerce_int(raw: Option<&[u8]>) -> Option<i64> {
    let bytes = raw?;
    if bytes.is_empty() {
        return None;
    }
    let trimmed = trim_py_latin1(bytes);
    if trimmed.is_empty() {
        return None;
    }
    // Fast path for plain ASCII integer literals strictly inside f64 exact range
    // (15 digits max < 2^53). Longer literals go through f64 to match Python `int(float(s))`.
    if trimmed.len() <= 15 && trimmed.iter().all(u8::is_ascii_digit) {
        return std::str::from_utf8(trimmed).ok()?.parse::<i64>().ok();
    }
    let v = parse_py_f64(trimmed)?;
    if !v.is_finite() {
        return None;
    }
    let trunc = v.trunc();
    // Exact representable range of i64 in f64: [-2^63, 2^63).
    if trunc < (i64::MIN as f64) || trunc >= 9_223_372_036_854_775_808.0 {
        return None;
    }
    Some(trunc as i64)
}

// ---------------------------------------------------------------------------
// Lossless read, HCAD range and column-fit rules (#230)
// ---------------------------------------------------------------------------
//
// Each `read_*` returns exactly what its `coerce_*` returns, so the load does not change,
// and notes a problem when a non-blank cell would be truncated, replaced by a default,
// turned into NULL, or would drop its row. Blank cells are not problems, except in
// identity fields. Money and decimal fields may still drop `$` and `,`: that loses no value.

type RowProblems = Vec<(&'static str, ProblemKind)>;

/// HCAD numbers buildings from 1.
pub(crate) const MIN_BUILDING_NUMBER: i64 = 1;
/// HCAD feature number 0 is a site feature that belongs to no building.
const MIN_FEATURE_NUMBER: i64 = 0;
/// `account_number` is `varchar(20)`.
pub(crate) const MAX_ACCOUNT_LEN: usize = 20;

/// Smallest magnitude a `Decimal(max_digits, 2)` column cannot store once PostgreSQL rounds
/// the value to 2 places: `10^(max_digits - 2)` less half a cent.
pub(crate) const DECIMAL_4_2: f64 = 100.0 - 0.005;
const DECIMAL_10_2: f64 = 1e8 - 0.005;
const DECIMAL_14_2: f64 = 1e12 - 0.005;

#[inline]
fn is_blank(raw: Option<&[u8]>) -> bool {
    raw.is_none_or(|bytes| trim_py_latin1(bytes).is_empty())
}

/// The account must be non-blank and fit its column; the translator would truncate it.
#[inline]
fn read_account<'a>(raw: Option<&'a [u8]>, problems: &mut RowProblems) -> &'a [u8] {
    let account = raw.map_or(&b""[..], trim_py_latin1);
    if account.is_empty() {
        problems.push(("account_number", ProblemKind::Blank));
    } else if account.len() > MAX_ACCOUNT_LEN {
        problems.push(("account_number", ProblemKind::DoesNotFit));
    }
    coerce_str_bytes(raw, Some(MAX_ACCOUNT_LEN))
}

/// Integer fields accept only an exact integer (`3.0`) that fits `int32`.
#[inline]
fn read_int(raw: Option<&[u8]>, field: &'static str, problems: &mut RowProblems) -> Option<i64> {
    let value = coerce_int(raw);
    let Some(bytes) = raw.map(trim_py_latin1).filter(|b| !b.is_empty()) else {
        return value;
    };
    match value {
        // Finite but beyond i64: a number, just not one any column holds.
        None if parse_py_f64(bytes).is_some_and(f64::is_finite) => {
            problems.push((field, ProblemKind::DoesNotFit));
        }
        None => problems.push((field, ProblemKind::InvalidNumeric)),
        Some(_)
            if !bytes.iter().all(u8::is_ascii_digit)
                && parse_py_f64(bytes).is_some_and(|v| v.fract() != 0.0) =>
        {
            problems.push((field, ProblemKind::NotInteger));
        }
        Some(_) => check_int32_fit(value, field, problems),
    }
    value
}

/// Identity integers must be present and at least `min`.
#[inline]
fn read_identity_int(
    raw: Option<&[u8]>,
    field: &'static str,
    min: i64,
    problems: &mut RowProblems,
) -> Option<i64> {
    if is_blank(raw) {
        problems.push((field, ProblemKind::Blank));
    }
    let value = read_int(raw, field, problems);
    if value.is_some_and(|v| v < min) {
        problems.push((field, ProblemKind::OutOfRange));
    }
    value
}

#[inline]
fn check_int32_fit(value: Option<i64>, field: &'static str, problems: &mut RowProblems) {
    if value.is_some_and(|v| i32::try_from(v).is_err()) {
        problems.push((field, ProblemKind::DoesNotFit));
    }
}

/// Decimal fields accept any finite number whose magnitude fits `limit`.
#[inline]
fn read_decimal(
    raw: Option<&[u8]>,
    field: &'static str,
    limit: f64,
    scratch: &mut Vec<u8>,
    problems: &mut RowProblems,
) -> Option<f64> {
    let value = coerce_decimal(raw, scratch);
    if is_blank(raw) {
        return value;
    }
    match value {
        Some(v) if v.is_finite() => check_decimal_fit(Some(v), field, limit, problems),
        _ => problems.push((field, ProblemKind::InvalidNumeric)),
    }
    value
}

#[inline]
fn check_decimal_fit(
    value: Option<f64>,
    field: &'static str,
    limit: f64,
    problems: &mut RowProblems,
) {
    if value.is_some_and(|v| v.abs() >= limit) {
        problems.push((field, ProblemKind::DoesNotFit));
    }
}

/// Writes `value` into `out` formatted identically to Python 3 `str(float)`.
#[inline]
fn write_py_float(value: f64, out: &mut Vec<u8>) {
    use std::io::Write as _;

    if value.is_nan() {
        out.extend_from_slice(b"nan");
        return;
    }
    if value.is_infinite() {
        if value.is_sign_negative() {
            out.extend_from_slice(b"-inf");
        } else {
            out.extend_from_slice(b"inf");
        }
        return;
    }
    if value == 0.0 {
        if value.is_sign_negative() {
            out.extend_from_slice(b"-0.0");
        } else {
            out.extend_from_slice(b"0.0");
        }
        return;
    }

    // Fast path for positive/negative exact integers in [-1e15, 1e15].
    let abs = value.abs();
    if value.fract() == 0.0 && abs < 1e15 {
        if value.is_sign_negative() {
            out.push(b'-');
        }
        let mut int_buf = [0u8; 24];
        let mut cursor = io::Cursor::new(&mut int_buf[..]);
        write!(&mut cursor, "{}", abs as u64).expect("u64 fits in 24 bytes");
        let len = cursor.position() as usize;
        out.extend_from_slice(&int_buf[..len]);
        out.extend_from_slice(b".0");
        return;
    }

    // General path: Rust's `{:e}` emits shortest round-trip decimal digits.
    let mut exp_buf = [0u8; 40];
    let mut cursor = io::Cursor::new(&mut exp_buf[..]);
    write!(&mut cursor, "{:e}", value).expect("f64 {:e} fits in 40 bytes");
    let total = cursor.position() as usize;
    let formatted = &exp_buf[..total];

    let mut pos = 0usize;
    let negative = formatted[0] == b'-';
    if negative {
        pos = 1;
    }
    let e_pos = formatted[pos..]
        .iter()
        .position(|&b| b == b'e')
        .expect("scientific notation has e")
        + pos;
    let exp: i32 = std::str::from_utf8(&formatted[e_pos + 1..])
        .expect("ascii exponent")
        .parse()
        .expect("valid integer exponent");

    let mut digits = [0u8; 24];
    let mut digit_len = 0usize;
    for &b in &formatted[pos..e_pos] {
        if b != b'.' {
            digits[digit_len] = b;
            digit_len += 1;
        }
    }
    while digit_len > 1 && digits[digit_len - 1] == b'0' {
        digit_len -= 1;
    }
    let digits = &digits[..digit_len];

    if negative {
        out.push(b'-');
    }

    if (-4..16).contains(&exp) {
        if exp >= 0 {
            let int_digits = (exp + 1) as usize;
            if int_digits >= digits.len() {
                out.extend_from_slice(digits);
                out.resize(out.len() + (int_digits - digits.len()), b'0');
                out.extend_from_slice(b".0");
            } else {
                out.extend_from_slice(&digits[..int_digits]);
                out.push(b'.');
                out.extend_from_slice(&digits[int_digits..]);
            }
        } else {
            out.extend_from_slice(b"0.");
            out.resize(out.len() + ((-exp - 1) as usize), b'0');
            out.extend_from_slice(digits);
        }
    } else {
        out.push(digits[0]);
        if digits.len() > 1 {
            out.push(b'.');
            out.extend_from_slice(&digits[1..]);
        }
        out.push(b'e');
        if exp < 0 {
            out.push(b'-');
        } else {
            out.push(b'+');
        }
        let exp_abs = exp.unsigned_abs();
        let mut ebuf = [0u8; 16];
        let mut ecur = io::Cursor::new(&mut ebuf[..]);
        write!(&mut ecur, "{exp_abs:02}").expect("exp fits");
        let elen = ecur.position() as usize;
        out.extend_from_slice(&ebuf[..elen]);
    }
}

#[inline]
fn write_i64(value: i64, out: &mut Vec<u8>) {
    use std::io::Write as _;

    let mut buf = [0u8; 24];
    let mut cursor = io::Cursor::new(&mut buf[..]);
    write!(&mut cursor, "{value}").expect("i64 fits in 24 bytes");
    let len = cursor.position() as usize;
    out.extend_from_slice(&buf[..len]);
}

#[inline]
fn write_opt_i64(value: Option<i64>, out: &mut Vec<u8>) {
    match value {
        Some(v) => write_i64(v, out),
        None => out.extend_from_slice(br"\N"),
    }
}

#[inline]
fn write_opt_f64(value: Option<f64>, out: &mut Vec<u8>) {
    match value {
        Some(v) => write_py_float(v, out),
        None => out.extend_from_slice(br"\N"),
    }
}

/// Escapes `latin-1` bytes into UTF-8 PostgreSQL `COPY FORMAT text` bytes.
/// Matches `CopyPersistenceAdapter._copy_value`.
#[inline]
fn write_copy_latin1(bytes: &[u8], out: &mut Vec<u8>) {
    if bytes.is_empty() {
        return;
    }
    if bytes.is_ascii()
        && !bytes
            .iter()
            .any(|&b| matches!(b, b'\\' | b'\t' | b'\n' | b'\r'))
    {
        out.extend_from_slice(bytes);
        return;
    }
    out.reserve(bytes.len());
    for &b in bytes {
        match b {
            b'\\' => out.extend_from_slice(br"\\"),
            b'\t' => out.extend_from_slice(br"\t"),
            b'\n' => out.extend_from_slice(br"\n"),
            b'\r' => out.extend_from_slice(br"\r"),
            0x00..=0x7f => out.push(b),
            0x80..=0xff => {
                out.push(0xc0 | (b >> 6));
                out.push(0x80 | (b & 0x3f));
            }
        }
    }
}

/// Escapes UTF-8 strings (e.g. metadata timestamp/batch_id) for `COPY FORMAT text`.
pub fn escape_copy_utf8(s: &str) -> String {
    if !s
        .bytes()
        .any(|b| matches!(b, b'\\' | b'\t' | b'\n' | b'\r'))
    {
        return s.to_owned();
    }
    let mut out = String::with_capacity(s.len());
    for ch in s.chars() {
        match ch {
            '\\' => out.push_str(r"\\"),
            '\t' => out.push_str(r"\t"),
            '\n' => out.push_str(r"\n"),
            '\r' => out.push_str(r"\r"),
            other => out.push(other),
        }
    }
    out
}

// ---------------------------------------------------------------------------
// Core row translator (single source of truth for COPY stream & validation)
// ---------------------------------------------------------------------------

/// Column of each value that `translate_property_row` writes, in that order.
const PROPERTY_COLUMNS: &[&str] = &[
    "account_number",
    "address",
    "city",
    "zipcode",
    "owner_name",
    "value",
    "assessed_value",
    "building_area",
    "land_area",
    "state_class",
    "is_residential",
    "is_data_ready",
    "street_number",
    "street_name",
    "source_url",
    "parcel_id",
];

/// Column of each value that `translate_building_row` writes, in that order.
const BUILDING_COLUMNS: &[&str] = &[
    "property_id",
    "account_number",
    "building_number",
    "building_type",
    "building_style",
    "building_class",
    "quality_code",
    "condition_code",
    "year_built",
    "year_remodeled",
    "effective_year",
    "heat_area",
    "base_area",
    "gross_area",
    "stories",
    "foundation_type",
    "exterior_wall",
    "roof_cover",
    "roof_type",
    "bedrooms",
    "bathrooms",
    "half_baths",
    "fireplaces",
    "is_active",
];

/// Column of each value that `translate_extra_feature_row` writes, in that order.
const EXTRA_FEATURE_COLUMNS: &[&str] = &[
    "property_id",
    "account_number",
    "feature_number",
    "feature_code",
    "feature_description",
    "quantity",
    "area",
    "length",
    "width",
    "quality_code",
    "condition_code",
    "year_built",
    "value",
    "is_active",
    "source_ordinal",
];

enum RowOutcome {
    Skipped,
    Invalid,
    Loaded {
        account: Box<str>,
        building_number: i64,
        feature_code: Box<str>,
        feature_number: i64,
        source_ordinal: i64,
    },
}

#[derive(Default)]
struct TranslatorScratch {
    splitter: RowSplitter,
    decimal_buf: Vec<u8>,
    acct_str: String,
    code_str: String,
    combined_buf: Vec<u8>,
    street_buf: Vec<u8>,
    row_buf: Vec<u8>,
    /// Cell problems of the last translated row, in read order.
    problems: RowProblems,
    /// Whether the last translated row failed `is_misaligned`.
    misaligned: bool,
}

/// Translates one data row and writes its tab-separated COPY payload (no trailing newline
/// or metadata) into `scratch.row_buf`.
#[inline]
fn translate_property_row(
    line: &[u8],
    layout: &HeaderLayout,
    scratch: &mut TranslatorScratch,
    capture_identity: bool,
) -> RowOutcome {
    scratch.problems.clear();
    scratch.misaligned = false;
    scratch.splitter.split(line);
    if scratch.splitter.is_misaligned(line, layout.field_count) {
        scratch.misaligned = true;
        return RowOutcome::Invalid;
    }

    let acct = read_account(
        scratch.splitter.get(line, layout.indices[0]),
        &mut scratch.problems,
    );
    if acct.is_empty() {
        return RowOutcome::Skipped;
    }
    let state_class = coerce_str_bytes(scratch.splitter.get(line, layout.indices[8]), Some(10));
    if !is_residential_state_class(state_class) {
        return RowOutcome::Skipped;
    }

    let street_num = coerce_str_bytes(scratch.splitter.get(line, layout.indices[2]), Some(16));
    let street_name_base = coerce_str_bytes(scratch.splitter.get(line, layout.indices[3]), None);
    let street_suffix = coerce_str_bytes(scratch.splitter.get(line, layout.indices[4]), None);

    let street_name: &[u8] = if street_suffix.is_empty() {
        let end = street_name_base.len().min(128);
        &street_name_base[..end]
    } else {
        scratch.street_buf.clear();
        scratch
            .street_buf
            .reserve(street_name_base.len() + 1 + street_suffix.len());
        scratch.street_buf.extend_from_slice(street_name_base);
        scratch.street_buf.push(b' ');
        scratch.street_buf.extend_from_slice(street_suffix);
        let trimmed = trim_py_latin1(&scratch.street_buf);
        &trimmed[..trimmed.len().min(128)]
    };

    let site_addr = coerce_str_bytes(scratch.splitter.get(line, layout.indices[5]), Some(255));
    let address: &[u8] = if !site_addr.is_empty() {
        site_addr
    } else {
        scratch.combined_buf.clear();
        scratch
            .combined_buf
            .reserve(street_num.len() + 1 + street_name.len());
        scratch.combined_buf.extend_from_slice(street_num);
        scratch.combined_buf.push(b' ');
        scratch.combined_buf.extend_from_slice(street_name);
        let trimmed = trim_py_latin1(&scratch.combined_buf);
        &trimmed[..trimmed.len().min(255)]
    };

    let city = coerce_str_bytes(scratch.splitter.get(line, layout.indices[6]), Some(100));
    let zipcode = coerce_str_bytes(scratch.splitter.get(line, layout.indices[7]), Some(20));
    let owner_name = coerce_str_bytes(scratch.splitter.get(line, layout.indices[1]), Some(255));
    let value = read_decimal(
        scratch.splitter.get(line, layout.indices[9]),
        "value",
        DECIMAL_14_2,
        &mut scratch.decimal_buf,
        &mut scratch.problems,
    );
    let assessed_value = read_decimal(
        scratch.splitter.get(line, layout.indices[10]),
        "assessed_value",
        DECIMAL_14_2,
        &mut scratch.decimal_buf,
        &mut scratch.problems,
    );
    let building_area = read_decimal(
        scratch.splitter.get(line, layout.indices[11]),
        "building_area",
        DECIMAL_14_2,
        &mut scratch.decimal_buf,
        &mut scratch.problems,
    );
    let land_area = read_decimal(
        scratch.splitter.get(line, layout.indices[12]),
        "land_area",
        DECIMAL_14_2,
        &mut scratch.decimal_buf,
        &mut scratch.problems,
    );

    let out = &mut scratch.row_buf;
    out.clear();

    // In the order of PROPERTY_COLUMNS
    write_copy_latin1(acct, out);
    out.push(b'\t');
    write_copy_latin1(address, out);
    out.push(b'\t');
    write_copy_latin1(city, out);
    out.push(b'\t');
    write_copy_latin1(zipcode, out);
    out.push(b'\t');
    write_copy_latin1(owner_name, out);
    out.push(b'\t');
    write_opt_f64(value, out);
    out.push(b'\t');
    write_opt_f64(assessed_value, out);
    out.push(b'\t');
    write_opt_f64(building_area, out);
    out.push(b'\t');
    write_opt_f64(land_area, out);
    out.push(b'\t');
    // Match `normalize_state_class`: ASCII-uppercased
    for &b in state_class {
        out.push(b.to_ascii_uppercase());
    }
    out.extend_from_slice(b"\tt\tf\t");
    write_copy_latin1(street_num, out);
    out.push(b'\t');
    write_copy_latin1(street_name, out);
    out.extend_from_slice(b"\t\t");

    let account = if capture_identity {
        decode_latin1_into(acct, &mut scratch.acct_str);
        scratch.acct_str.as_str().into()
    } else {
        "".into()
    };

    RowOutcome::Loaded {
        account,
        building_number: 0,
        feature_code: "".into(),
        feature_number: 0,
        source_ordinal: 0,
    }
}

#[inline]
fn translate_building_row(
    line: &[u8],
    layout: &HeaderLayout,
    account_map: &AccountMap,
    fixtures: &FixturesTable,
    scratch: &mut TranslatorScratch,
    capture_identity: bool,
) -> RowOutcome {
    scratch.problems.clear();
    scratch.misaligned = false;
    scratch.splitter.split(line);
    if scratch.splitter.is_misaligned(line, layout.field_count) {
        scratch.misaligned = true;
        return RowOutcome::Invalid;
    }

    let acct = read_account(
        scratch.splitter.get(line, layout.indices[0]),
        &mut scratch.problems,
    );
    if acct.is_empty() {
        return RowOutcome::Skipped;
    }

    decode_latin1_into(acct, &mut scratch.acct_str);
    let Some(property_id) = account_map.get(scratch.acct_str.as_str()) else {
        return RowOutcome::Invalid;
    };

    let bnum = read_identity_int(
        scratch.splitter.get(line, layout.indices[1]),
        "building_number",
        MIN_BUILDING_NUMBER,
        &mut scratch.problems,
    )
    .unwrap_or(1);

    // Zero-round-trip Rust fixtures lookup reusing RoomCounts::bathroom_count()
    let counts = fixtures
        .get(scratch.acct_str.as_str(), bnum)
        .unwrap_or_default();

    let bedroom_count = counts.bedrooms as i64;
    let bedrooms_val = if bedroom_count > 0 {
        check_int32_fit(Some(bedroom_count), "bedrooms", &mut scratch.problems);
        Some(bedroom_count)
    } else {
        read_int(
            scratch.splitter.get(line, layout.indices[16]),
            "bedrooms",
            &mut scratch.problems,
        )
    };

    // `half_bath` feeds both the bathroom total and `half_baths`; read it (and note its
    // problems) once when either needs it.
    let bathroom_count = counts.bathroom_count();
    let half_bath_count = counts.half_baths as i64;
    let half_bath_cell = if bathroom_count > 0.0 && half_bath_count > 0 {
        None
    } else {
        read_int(
            scratch.splitter.get(line, layout.indices[18]),
            "half_baths",
            &mut scratch.problems,
        )
    };
    let bathrooms_val = if bathroom_count > 0.0 {
        Some(bathroom_count)
    } else {
        let full = read_decimal(
            scratch.splitter.get(line, layout.indices[17]),
            "full_baths",
            // Only the bathroom total is stored; its fit is checked below.
            f64::INFINITY,
            &mut scratch.decimal_buf,
            &mut scratch.problems,
        )
        .unwrap_or(0.0);
        let half = half_bath_cell.unwrap_or(0) as f64;
        let total = full + half * 0.5;
        if total > 0.0 { Some(total) } else { None }
    };
    check_decimal_fit(
        bathrooms_val,
        "bathrooms",
        DECIMAL_4_2,
        &mut scratch.problems,
    );
    let half_baths_val = if half_bath_count > 0 {
        check_int32_fit(Some(half_bath_count), "half_baths", &mut scratch.problems);
        Some(half_bath_count)
    } else {
        half_bath_cell
    };

    let out = &mut scratch.row_buf;
    out.clear();

    // In the order of BUILDING_COLUMNS
    write_i64(property_id, out);
    out.push(b'\t');
    write_copy_latin1(acct, out);
    out.push(b'\t');
    write_i64(bnum, out);
    out.push(b'\t');
    write_copy_latin1(
        coerce_str_bytes(scratch.splitter.get(line, layout.indices[2]), Some(10)),
        out,
    );
    out.push(b'\t');
    write_copy_latin1(
        coerce_str_bytes(scratch.splitter.get(line, layout.indices[3]), Some(10)),
        out,
    );
    out.push(b'\t');
    write_copy_latin1(
        coerce_str_bytes(scratch.splitter.get(line, layout.indices[4]), Some(10)),
        out,
    );
    out.push(b'\t');
    write_copy_latin1(
        coerce_str_bytes(scratch.splitter.get(line, layout.indices[5]), Some(10)),
        out,
    );
    out.push(b'\t');
    out.extend_from_slice(counts.condition().as_bytes());
    out.push(b'\t');
    write_opt_i64(
        read_int(
            scratch.splitter.get(line, layout.indices[6]),
            "year_built",
            &mut scratch.problems,
        ),
        out,
    );
    out.push(b'\t');
    write_opt_i64(
        read_int(
            scratch.splitter.get(line, layout.indices[7]),
            "year_remodeled",
            &mut scratch.problems,
        ),
        out,
    );
    out.push(b'\t');
    write_opt_i64(
        read_int(
            scratch.splitter.get(line, layout.indices[8]),
            "effective_year",
            &mut scratch.problems,
        ),
        out,
    );
    out.push(b'\t');
    write_opt_f64(
        read_decimal(
            scratch.splitter.get(line, layout.indices[9]),
            "heat_area",
            DECIMAL_10_2,
            &mut scratch.decimal_buf,
            &mut scratch.problems,
        ),
        out,
    );
    out.push(b'\t');
    write_opt_f64(
        read_decimal(
            scratch.splitter.get(line, layout.indices[10]),
            "base_area",
            DECIMAL_10_2,
            &mut scratch.decimal_buf,
            &mut scratch.problems,
        ),
        out,
    );
    out.push(b'\t');
    write_opt_f64(
        read_decimal(
            scratch.splitter.get(line, layout.indices[11]),
            "gross_area",
            DECIMAL_10_2,
            &mut scratch.decimal_buf,
            &mut scratch.problems,
        ),
        out,
    );
    out.push(b'\t');
    // The fixtures table reports a height that does not fit; 0 or less is an unknown one, as
    // for room counts.
    write_opt_f64(Some(counts.stories).filter(|v| *v > 0.0), out);
    out.push(b'\t');
    write_copy_latin1(
        coerce_str_bytes(scratch.splitter.get(line, layout.indices[12]), Some(10)),
        out,
    );
    out.push(b'\t');
    write_copy_latin1(
        coerce_str_bytes(scratch.splitter.get(line, layout.indices[13]), Some(10)),
        out,
    );
    out.push(b'\t');
    write_copy_latin1(
        coerce_str_bytes(scratch.splitter.get(line, layout.indices[14]), Some(10)),
        out,
    );
    out.push(b'\t');
    write_copy_latin1(
        coerce_str_bytes(scratch.splitter.get(line, layout.indices[15]), Some(10)),
        out,
    );
    out.push(b'\t');
    write_opt_i64(bedrooms_val, out);
    out.push(b'\t');
    write_opt_f64(bathrooms_val, out);
    out.push(b'\t');
    write_opt_i64(half_baths_val, out);
    out.push(b'\t');
    write_opt_i64(
        read_int(
            scratch.splitter.get(line, layout.indices[19]),
            "fireplaces",
            &mut scratch.problems,
        ),
        out,
    );
    out.extend_from_slice(b"\tt");

    let account = if capture_identity {
        scratch.acct_str.as_str().into()
    } else {
        "".into()
    };

    RowOutcome::Loaded {
        account,
        building_number: bnum,
        feature_code: "".into(),
        feature_number: 0,
        source_ordinal: 0,
    }
}

type OrdinalKey = (Box<str>, Box<str>, i64);

#[inline]
fn translate_extra_feature_row(
    line: &[u8],
    layout: &HeaderLayout,
    account_map: &AccountMap,
    ordinals: &mut HashMap<OrdinalKey, i64, FxBuildHasher>,
    scratch: &mut TranslatorScratch,
    capture_identity: bool,
) -> RowOutcome {
    scratch.problems.clear();
    scratch.misaligned = false;
    scratch.splitter.split(line);
    if scratch.splitter.is_misaligned(line, layout.field_count) {
        scratch.misaligned = true;
        return RowOutcome::Invalid;
    }

    let acct = read_account(
        scratch.splitter.get(line, layout.indices[0]),
        &mut scratch.problems,
    );
    if acct.is_empty() {
        return RowOutcome::Invalid;
    }

    decode_latin1_into(acct, &mut scratch.acct_str);
    let Some(property_id) = account_map.get(scratch.acct_str.as_str()) else {
        return RowOutcome::Invalid;
    };

    let Some(feature_number) = read_identity_int(
        scratch.splitter.get(line, layout.indices[1]),
        "feature_number",
        MIN_FEATURE_NUMBER,
        &mut scratch.problems,
    ) else {
        return RowOutcome::Invalid;
    };
    let feature_code = coerce_str_bytes(scratch.splitter.get(line, layout.indices[2]), Some(10));
    if feature_code.is_empty() {
        return RowOutcome::Invalid;
    }

    decode_latin1_into(feature_code, &mut scratch.code_str);
    let key: OrdinalKey = (
        scratch.acct_str.as_str().into(),
        scratch.code_str.as_str().into(),
        feature_number,
    );
    let ordinal = {
        let entry = ordinals.entry(key).or_insert(0);
        *entry += 1;
        *entry
    };

    // HCAD writes `Pending` for a feature it has not appraised yet: NULL, and not a problem.
    let value_cell = scratch.splitter.get(line, layout.indices[10]);
    let value = if value_cell.is_some_and(|cell| trim_py_latin1(cell) == b"Pending") {
        coerce_decimal(value_cell, &mut scratch.decimal_buf)
    } else {
        read_decimal(
            value_cell,
            "value",
            DECIMAL_14_2,
            &mut scratch.decimal_buf,
            &mut scratch.problems,
        )
    };

    let out = &mut scratch.row_buf;
    out.clear();

    // In the order of EXTRA_FEATURE_COLUMNS
    write_i64(property_id, out);
    out.push(b'\t');
    write_copy_latin1(acct, out);
    out.push(b'\t');
    write_i64(feature_number, out);
    out.push(b'\t');
    write_copy_latin1(feature_code, out);
    out.push(b'\t');
    write_copy_latin1(
        coerce_str_bytes(scratch.splitter.get(line, layout.indices[3]), Some(255)),
        out,
    );
    out.push(b'\t');
    write_opt_f64(
        read_decimal(
            scratch.splitter.get(line, layout.indices[4]),
            "quantity",
            DECIMAL_10_2,
            &mut scratch.decimal_buf,
            &mut scratch.problems,
        ),
        out,
    );
    out.push(b'\t');
    write_opt_f64(
        read_decimal(
            scratch.splitter.get(line, layout.indices[11]),
            "area",
            DECIMAL_10_2,
            &mut scratch.decimal_buf,
            &mut scratch.problems,
        ),
        out,
    );
    out.push(b'\t');
    write_opt_f64(
        read_decimal(
            scratch.splitter.get(line, layout.indices[5]),
            "length",
            DECIMAL_10_2,
            &mut scratch.decimal_buf,
            &mut scratch.problems,
        ),
        out,
    );
    out.push(b'\t');
    write_opt_f64(
        read_decimal(
            scratch.splitter.get(line, layout.indices[6]),
            "width",
            DECIMAL_10_2,
            &mut scratch.decimal_buf,
            &mut scratch.problems,
        ),
        out,
    );
    out.push(b'\t');
    write_copy_latin1(
        coerce_str_bytes(scratch.splitter.get(line, layout.indices[7]), Some(10)),
        out,
    );
    out.push(b'\t');
    write_copy_latin1(
        coerce_str_bytes(scratch.splitter.get(line, layout.indices[8]), Some(10)),
        out,
    );
    out.push(b'\t');
    write_opt_i64(
        read_int(
            scratch.splitter.get(line, layout.indices[9]),
            "year_built",
            &mut scratch.problems,
        ),
        out,
    );
    out.push(b'\t');
    write_opt_f64(value, out);
    out.extend_from_slice(b"\tt\t");
    write_i64(ordinal, out);

    if capture_identity {
        RowOutcome::Loaded {
            account: scratch.acct_str.as_str().into(),
            building_number: 0,
            feature_code: scratch.code_str.as_str().into(),
            feature_number,
            source_ordinal: ordinal,
        }
    } else {
        RowOutcome::Loaded {
            account: "".into(),
            building_number: 0,
            feature_code: "".into(),
            feature_number: 0,
            source_ordinal: ordinal,
        }
    }
}

// ---------------------------------------------------------------------------
// Incremental line reader with exact \r\n / \n / \r handling
// ---------------------------------------------------------------------------

struct ChunkLineReader {
    file: File,
    buf: Vec<u8>,
    pos: usize,
    filled: usize,
    carry: Vec<u8>,
    pending_cr: bool,
    eof: bool,
}

impl ChunkLineReader {
    fn open(path: &Path) -> io::Result<Self> {
        Ok(Self {
            file: File::open(path)?,
            buf: vec![0u8; READ_BUF_SIZE],
            pos: 0,
            filled: 0,
            carry: Vec::with_capacity(512),
            pending_cr: false,
            eof: false,
        })
    }

    /// Calls `on_line` for each line in the file until `on_line` returns `false` or EOF.
    /// Returns `Ok(true)` if EOF was reached, `Ok(false)` if paused early by `on_line`.
    fn drive(&mut self, mut on_line: impl FnMut(&[u8]) -> bool) -> io::Result<bool> {
        if self.eof {
            return Ok(true);
        }
        loop {
            if self.pos >= self.filled {
                let n = self.file.read(&mut self.buf)?;
                if n == 0 {
                    self.eof = true;
                    if !self.carry.is_empty() {
                        let line = std::mem::take(&mut self.carry);
                        on_line(&line);
                    }
                    return Ok(true);
                }
                self.pos = 0;
                self.filled = n;
            }

            if self.pending_cr {
                self.pending_cr = false;
                if self.buf[self.pos] == b'\n' {
                    self.pos += 1;
                    continue;
                }
            }

            while self.pos < self.filled {
                let chunk = &self.buf[self.pos..self.filled];
                let Some(rel) = chunk.iter().position(|&b| b == b'\n' || b == b'\r') else {
                    self.carry.extend_from_slice(chunk);
                    self.pos = self.filled;
                    break;
                };
                let delim = chunk[rel];
                let segment = &chunk[..rel];
                self.pos += rel + 1;
                if delim == b'\r' {
                    if self.pos < self.filled {
                        if self.buf[self.pos] == b'\n' {
                            self.pos += 1;
                        }
                    } else {
                        self.pending_cr = true;
                    }
                }
                let keep_going = if self.carry.is_empty() {
                    on_line(segment)
                } else {
                    self.carry.extend_from_slice(segment);
                    let keep = on_line(&self.carry);
                    self.carry.clear();
                    keep
                };
                if !keep_going {
                    return Ok(false);
                }
            }
        }
    }
}

// ---------------------------------------------------------------------------
// Pull-based streaming COPY emitter
// ---------------------------------------------------------------------------

pub struct CopyStream {
    dataset: DatasetKind,
    paths: Vec<PathBuf>,
    file_idx: usize,
    reader: Option<ChunkLineReader>,
    header_seen: bool,
    layout: Option<HeaderLayout>,
    metadata_suffix: Vec<u8>,
    limit: Option<u64>,
    seen_rows: u64,
    candidates: u64,
    invalid: u64,
    skipped: u64,
    ordinals: HashMap<OrdinalKey, i64, FxBuildHasher>,
    scratch: TranslatorScratch,
    out_buf: Vec<u8>,
    out_pos: usize,
    eof: bool,
}

impl CopyStream {
    pub fn new(
        dataset: DatasetKind,
        paths: Vec<PathBuf>,
        metadata_values: &[String],
        limit: Option<u64>,
    ) -> Self {
        let mut metadata_suffix = Vec::new();
        for val in metadata_values {
            metadata_suffix.push(b'\t');
            metadata_suffix.extend_from_slice(val.as_bytes());
        }
        metadata_suffix.push(b'\n');
        let eof = paths.is_empty() || limit == Some(0);
        Self {
            dataset,
            paths,
            file_idx: 0,
            reader: None,
            header_seen: false,
            layout: None,
            metadata_suffix,
            limit,
            seen_rows: 0,
            candidates: 0,
            invalid: 0,
            skipped: 0,
            ordinals: HashMap::with_hasher(FxBuildHasher::default()),
            scratch: TranslatorScratch::default(),
            out_buf: Vec::with_capacity(256 * 1024),
            out_pos: 0,
            eof,
        }
    }

    pub fn column_names(&self) -> &'static [&'static str] {
        self.dataset.column_names()
    }

    pub fn candidates(&self) -> u64 {
        self.candidates
    }

    pub fn invalid(&self) -> u64 {
        self.invalid
    }

    pub fn skipped(&self) -> u64 {
        self.skipped
    }

    pub fn is_eof(&self) -> bool {
        self.eof && self.out_pos >= self.out_buf.len()
    }

    /// Reads up to `max_bytes` (or all remaining bytes when `max_bytes < 0`) into a `Vec<u8>`.
    pub fn read_chunk(
        &mut self,
        max_bytes: isize,
        account_map: Option<&AccountMap>,
        fixtures: Option<&FixturesTable>,
    ) -> io::Result<Vec<u8>> {
        if max_bytes == 0 {
            return Ok(Vec::new());
        }
        if max_bytes < 0 {
            self.fill_until(usize::MAX, account_map, fixtures)?;
            let out = self.out_buf[self.out_pos..].to_vec();
            self.out_buf.clear();
            self.out_pos = 0;
            return Ok(out);
        }
        let target = max_bytes as usize;
        self.fill_until(target, account_map, fixtures)?;
        let avail = self.out_buf.len() - self.out_pos;
        let take = avail.min(target);
        let out = self.out_buf[self.out_pos..self.out_pos + take].to_vec();
        self.out_pos += take;
        self.maybe_compact();
        Ok(out)
    }

    /// Copies up to `dest.len()` bytes into `dest`, returning the number of bytes written.
    pub fn read_into(
        &mut self,
        dest: &mut [u8],
        account_map: Option<&AccountMap>,
        fixtures: Option<&FixturesTable>,
    ) -> io::Result<usize> {
        if dest.is_empty() {
            return Ok(0);
        }
        self.fill_until(dest.len(), account_map, fixtures)?;
        let avail = self.out_buf.len() - self.out_pos;
        let take = avail.min(dest.len());
        dest[..take].copy_from_slice(&self.out_buf[self.out_pos..self.out_pos + take]);
        self.out_pos += take;
        self.maybe_compact();
        Ok(take)
    }

    fn maybe_compact(&mut self) {
        if self.out_pos == self.out_buf.len() {
            self.out_buf.clear();
            self.out_pos = 0;
        } else if self.out_pos >= DEFAULT_COMPACT_THRESHOLD {
            self.out_buf.drain(..self.out_pos);
            self.out_pos = 0;
        }
    }

    fn fill_until(
        &mut self,
        target: usize,
        account_map: Option<&AccountMap>,
        fixtures: Option<&FixturesTable>,
    ) -> io::Result<()> {
        while !self.eof && (self.out_buf.len() - self.out_pos) < target {
            if self.reader.is_none() {
                if self.file_idx >= self.paths.len() {
                    self.eof = true;
                    break;
                }
                let path = &self.paths[self.file_idx];
                self.file_idx += 1;
                self.reader = Some(ChunkLineReader::open(path)?);
                self.header_seen = false;
                self.layout = None;
            }

            let dataset = self.dataset;
            let limit = self.limit;
            let header_seen = &mut self.header_seen;
            let layout = &mut self.layout;
            let seen_rows = &mut self.seen_rows;
            let candidates = &mut self.candidates;
            let invalid = &mut self.invalid;
            let skipped = &mut self.skipped;
            let ordinals = &mut self.ordinals;
            let scratch = &mut self.scratch;
            let out_buf = &mut self.out_buf;
            let out_pos = self.out_pos;
            let metadata_suffix = &self.metadata_suffix;
            let mut hit_limit = false;

            let reader = self.reader.as_mut().expect("reader opened");
            let reached_eof = reader.drive(|line| {
                if !*header_seen {
                    *header_seen = true;
                    *layout = Some(HeaderLayout::from_header(line, dataset));
                    return true;
                }
                if let Some(max_rows) = limit
                    && *seen_rows >= max_rows
                {
                    hit_limit = true;
                    return false;
                }
                *seen_rows += 1;
                let hdr = layout.as_ref().expect("header set");
                let outcome = match dataset {
                    DatasetKind::Property => translate_property_row(line, hdr, scratch, false),
                    DatasetKind::Building => translate_building_row(
                        line,
                        hdr,
                        account_map.expect("building stream requires account_map"),
                        fixtures.expect("building stream requires fixtures"),
                        scratch,
                        false,
                    ),
                    DatasetKind::ExtraFeature => translate_extra_feature_row(
                        line,
                        hdr,
                        account_map.expect("extra_feature stream requires account_map"),
                        ordinals,
                        scratch,
                        false,
                    ),
                };
                match outcome {
                    RowOutcome::Skipped => *skipped += 1,
                    RowOutcome::Invalid => *invalid += 1,
                    RowOutcome::Loaded { .. } => {
                        *candidates += 1;
                        out_buf.extend_from_slice(&scratch.row_buf);
                        out_buf.extend_from_slice(metadata_suffix);
                    }
                }
                if let Some(max_rows) = limit
                    && *seen_rows >= max_rows
                {
                    hit_limit = true;
                    return false;
                }
                (out_buf.len() - out_pos) < target
            })?;

            if hit_limit {
                self.reader = None;
                self.eof = true;
                break;
            }
            if reached_eof {
                self.reader = None;
            }
        }
        Ok(())
    }
}

// ---------------------------------------------------------------------------
// Validation engine (reuses exact same row translators + SHA-256 identity check)
// ---------------------------------------------------------------------------

type ExtraFeatureIdentityKey = (Box<str>, Box<str>, i64, i64);

pub fn validate_files(
    dataset: DatasetKind,
    paths: &[PathBuf],
    account_map: Option<&AccountMap>,
    fixtures_per_file: Option<&[&FixturesTable]>,
    expected_year: Option<i64>,
) -> io::Result<ValidationResult> {
    let mut loaded = 0u64;
    let mut invalid = 0u64;
    let mut skipped = 0u64;
    let mut conflicts: Vec<IdentityConflict> = Vec::new();
    let mut ordinals: HashMap<OrdinalKey, i64, FxBuildHasher> =
        HashMap::with_hasher(FxBuildHasher::default());
    let mut scratch = TranslatorScratch::default();

    let mut seen_prop: HashMap<Box<str>, [u8; 32], FxBuildHasher> =
        HashMap::with_hasher(FxBuildHasher::default());
    let mut seen_bldg: HashMap<(Box<str>, i64), [u8; 32], FxBuildHasher> =
        HashMap::with_hasher(FxBuildHasher::default());
    let mut seen_ef: HashMap<ExtraFeatureIdentityKey, [u8; 32], FxBuildHasher> =
        HashMap::with_hasher(FxBuildHasher::default());
    let mut built_account_map = if dataset == DatasetKind::Property {
        Some(AccountMap::default())
    } else {
        None
    };
    let mut files: Vec<FileValidation> = Vec::with_capacity(paths.len());

    for (idx, path) in paths.iter().enumerate() {
        let file_name = path
            .file_name()
            .map(|n| n.to_string_lossy().into_owned())
            .unwrap_or_default();
        let fixtures = fixtures_per_file.and_then(|list| list.get(idx).copied());
        let mut reader = ChunkLineReader::open(path)?;
        let mut header_seen = false;
        let mut layout: Option<HeaderLayout> = None;
        let mut file = FileValidation {
            path: path.clone(),
            ..FileValidation::default()
        };
        let before = (loaded, invalid, skipped);
        let mut line_number = 0u64;
        let mut years: BTreeSet<i64> = BTreeSet::new();

        reader.drive(|line| {
            line_number += 1;
            if !header_seen {
                header_seen = true;
                let hdr = HeaderLayout::from_header(line, dataset);
                for &(field, kind) in &hdr.problems {
                    file.problems.record(line_number, field, kind);
                }
                layout = Some(hdr);
                return true;
            }
            file.records += 1;
            let hdr = layout.as_ref().expect("header set");
            let outcome = match dataset {
                DatasetKind::Property => translate_property_row(line, hdr, &mut scratch, true),
                DatasetKind::Building => translate_building_row(
                    line,
                    hdr,
                    account_map.expect("building validation requires account_map"),
                    fixtures.expect("building validation requires fixtures"),
                    &mut scratch,
                    true,
                ),
                DatasetKind::ExtraFeature => translate_extra_feature_row(
                    line,
                    hdr,
                    account_map.expect("extra_feature validation requires account_map"),
                    &mut ordinals,
                    &mut scratch,
                    true,
                ),
            };
            // A wholly blank line keeps its current handling and is not a problem.
            let is_blank = line.iter().all(|&b| is_py_latin1_whitespace(b));
            if is_blank {
                file.blank += 1;
            } else if scratch.misaligned {
                file.misaligned += 1;
            } else {
                for &(field, kind) in &scratch.problems {
                    file.problems.record(line_number, field, kind);
                }
                if let (Some(yidx), Some(exp_year)) = (hdr.year_index, expected_year) {
                    let raw = trim_py_latin1(scratch.splitter.get(line, Some(yidx)).unwrap_or(b""));
                    match parse_py_int_i64(raw) {
                        Some(actual) => {
                            years.insert(actual);
                            if actual != exp_year {
                                file.problems.record(
                                    line_number,
                                    "source_year",
                                    ProblemKind::WrongSourceYear {
                                        actual,
                                        expected: exp_year,
                                    },
                                );
                            }
                        }
                        None => {
                            file.problems.record(
                                line_number,
                                "source_year",
                                ProblemKind::InvalidSourceYear,
                            );
                        }
                    }
                }
            }
            match outcome {
                RowOutcome::Skipped => skipped += 1,
                RowOutcome::Invalid => invalid += 1,
                RowOutcome::Loaded {
                    account,
                    building_number,
                    feature_code,
                    feature_number,
                    source_ordinal,
                } => {
                    let digest = sha256(&scratch.row_buf);
                    match dataset {
                        DatasetKind::Property => {
                            if let Some(prev) = seen_prop.get(account.as_ref()) {
                                if *prev != digest {
                                    conflicts.push(IdentityConflict {
                                        file_name: file_name.clone(),
                                        identity: ConflictIdentity::Property(account.into_string()),
                                    });
                                }
                                skipped += 1;
                            } else {
                                seen_prop.insert(account.clone(), digest);
                                loaded += 1;
                                if let Some(map) = built_account_map.as_mut() {
                                    map.insert(account, loaded as i64);
                                }
                            }
                        }
                        DatasetKind::Building => {
                            let key = (account, building_number);
                            if let Some(prev) = seen_bldg.get(&key) {
                                if *prev != digest {
                                    conflicts.push(IdentityConflict {
                                        file_name: file_name.clone(),
                                        identity: ConflictIdentity::Building(
                                            key.0.into_string(),
                                            building_number,
                                        ),
                                    });
                                }
                                skipped += 1;
                            } else {
                                seen_bldg.insert(key, digest);
                                loaded += 1;
                            }
                        }
                        DatasetKind::ExtraFeature => {
                            let key = (account, feature_code, feature_number, source_ordinal);
                            if let Some(prev) = seen_ef.get(&key) {
                                if *prev != digest {
                                    conflicts.push(IdentityConflict {
                                        file_name: file_name.clone(),
                                        identity: ConflictIdentity::ExtraFeature(
                                            key.0.into_string(),
                                            key.1.into_string(),
                                            feature_number,
                                            source_ordinal,
                                        ),
                                    });
                                }
                                skipped += 1;
                            } else {
                                seen_ef.insert(key, digest);
                                loaded += 1;
                            }
                        }
                    }
                }
            }
            true
        })?;
        file.loaded = loaded - before.0;
        file.invalid = invalid - before.1;
        file.skipped = skipped - before.2;
        file.observed_source_years = years.into_iter().collect();
        files.push(file);
    }

    Ok(ValidationResult {
        loaded,
        invalid,
        skipped,
        conflicts,
        account_map: built_account_map,
        files,
    })
}

// ---------------------------------------------------------------------------
// Minimal zero-dependency FIPS 180-4 SHA-256 (avoids Cargo.lock churn)
// ---------------------------------------------------------------------------

const SHA256_K: [u32; 64] = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
];

fn sha256(data: &[u8]) -> [u8; 32] {
    let mut state: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab,
        0x5be0cd19,
    ];

    let full_blocks = data.len() / 64;
    for i in 0..full_blocks {
        sha256_compress(&mut state, &data[i * 64..(i + 1) * 64]);
    }

    let rem = &data[full_blocks * 64..];
    let mut tail = [0u8; 128];
    tail[..rem.len()].copy_from_slice(rem);
    tail[rem.len()] = 0x80;
    let total_bits = (data.len() as u64).wrapping_mul(8);
    if rem.len() < 56 {
        tail[56..64].copy_from_slice(&total_bits.to_be_bytes());
        sha256_compress(&mut state, &tail[..64]);
    } else {
        tail[120..128].copy_from_slice(&total_bits.to_be_bytes());
        sha256_compress(&mut state, &tail[..64]);
        sha256_compress(&mut state, &tail[64..128]);
    }

    let mut out = [0u8; 32];
    for (i, word) in state.iter().enumerate() {
        out[i * 4..(i + 1) * 4].copy_from_slice(&word.to_be_bytes());
    }
    out
}

#[inline]
fn sha256_compress(state: &mut [u32; 8], block: &[u8]) {
    let mut w = [0u32; 64];
    for i in 0..16 {
        w[i] = u32::from_be_bytes([
            block[i * 4],
            block[i * 4 + 1],
            block[i * 4 + 2],
            block[i * 4 + 3],
        ]);
    }
    for i in 16..64 {
        let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
        let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
        w[i] = w[i - 16]
            .wrapping_add(s0)
            .wrapping_add(w[i - 7])
            .wrapping_add(s1);
    }

    let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut h] = *state;
    for i in 0..64 {
        let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
        let ch = (e & f) ^ ((!e) & g);
        let temp1 = h
            .wrapping_add(s1)
            .wrapping_add(ch)
            .wrapping_add(SHA256_K[i])
            .wrapping_add(w[i]);
        let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
        let maj = (a & b) ^ (a & c) ^ (b & c);
        let temp2 = s0.wrapping_add(maj);

        h = g;
        g = f;
        f = e;
        e = d.wrapping_add(temp1);
        d = c;
        c = b;
        b = a;
        a = temp1.wrapping_add(temp2);
    }

    state[0] = state[0].wrapping_add(a);
    state[1] = state[1].wrapping_add(b);
    state[2] = state[2].wrapping_add(c);
    state[3] = state[3].wrapping_add(d);
    state[4] = state[4].wrapping_add(e);
    state[5] = state[5].wrapping_add(f);
    state[6] = state[6].wrapping_add(g);
    state[7] = state[7].wrapping_add(h);
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fmt_py_float(v: f64) -> String {
        let mut out = Vec::new();
        write_py_float(v, &mut out);
        String::from_utf8(out).unwrap()
    }

    fn sha256_hex(data: &[u8]) -> String {
        sha256(data)
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect::<String>()
    }

    #[test]
    fn python_float_formatting_matches_cpython_rules() {
        assert_eq!(fmt_py_float(0.0), "0.0");
        assert_eq!(fmt_py_float(-0.0), "-0.0");
        assert_eq!(fmt_py_float(f64::NAN), "nan");
        assert_eq!(fmt_py_float(f64::INFINITY), "inf");
        assert_eq!(fmt_py_float(f64::NEG_INFINITY), "-inf");
        assert_eq!(fmt_py_float(250000.0), "250000.0");
        assert_eq!(fmt_py_float(-12.5), "-12.5");
        assert_eq!(fmt_py_float(0.0001), "0.0001");
        assert_eq!(fmt_py_float(0.00009), "9e-05");
        assert_eq!(fmt_py_float(1e-5), "1e-05");
        assert_eq!(fmt_py_float(1.23e-12), "1.23e-12");
        assert_eq!(fmt_py_float(1e15), "1000000000000000.0");
        assert_eq!(fmt_py_float(1e16), "1e+16");
        assert_eq!(fmt_py_float(1.5e16), "1.5e+16");
        assert_eq!(fmt_py_float(999_999_999_999_999.0), "999999999999999.0");
    }

    #[test]
    fn sha256_matches_nist_vectors() {
        assert_eq!(
            sha256_hex(b""),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        );
        assert_eq!(
            sha256_hex(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
        // 56-byte input exercises the 2-block padding branch.
        assert_eq!(
            sha256_hex(b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq"),
            "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1"
        );
    }

    #[test]
    fn header_resolution_uses_last_duplicate_and_first_alias_without_strip() {
        let layout = HeaderLayout::from_header(
            b"mkt_val\tTOT_APPR_VAL\tacct\tACCT\t state_class ",
            DatasetKind::Property,
        );
        assert_eq!(layout.field_count, 5);
        assert_eq!(layout.indices[0], Some(3)); // last `acct` wins
        assert_eq!(layout.indices[9], Some(1)); // `tot_appr_val` alias beats `mkt_val`
        assert_eq!(layout.indices[8], None); // padded header is NOT stripped in row_reader.py
    }

    #[test]
    fn coerce_int_matches_python_float_precision_above_2_pow_53() {
        assert_eq!(
            coerce_int(Some(b"9007199254740993")),
            Some(9_007_199_254_740_992)
        );
        assert_eq!(
            coerce_int(Some(b"999999999999999")),
            Some(999_999_999_999_999)
        );
    }

    #[test]
    fn copy_escaping_handles_backslashes_and_latin1() {
        let mut out = Vec::new();
        write_copy_latin1(b"a\\b\tc\nd\re\xfe", &mut out);
        assert_eq!(out, "a\\\\b\\tc\\nd\\reþ".as_bytes());
    }

    #[test]
    fn property_row_filters_non_residential_and_escapes_fields() {
        let layout = HeaderLayout::from_header(
            b"acct\tmailto\tstr_num\tstr\tstr_sfx\tsite_addr_1\tsite_addr_2\tsite_addr_3\tstate_class\ttot_appr_val",
            DatasetKind::Property,
        );
        let mut scratch = TranslatorScratch::default();
        let line = b"P1\tJos\xe9 \\ \"One\"\t100\tOAK\tST\t\tHouston\t77001\t a1 \t$250,000";
        assert!(matches!(
            translate_property_row(line, &layout, &mut scratch, false),
            RowOutcome::Loaded { .. }
        ));
        assert_eq!(
            String::from_utf8(scratch.row_buf.clone()).unwrap(),
            "P1\t100 OAK ST\tHouston\t77001\tJosé \\\\ \"One\"\t250000.0\t\\N\t\\N\t\\N\tA1\tt\tf\t100\tOAK ST\t\t"
        );

        let comm = b"C1\tCorp\t1\tMAIN\tST\t\tHouston\t77001\tF1\t900000";
        assert!(matches!(
            translate_property_row(comm, &layout, &mut scratch, false),
            RowOutcome::Skipped
        ));
    }

    #[test]
    fn building_row_reuses_fixtures_table_and_falls_back_on_conflicts() {
        let fixtures = FixturesTable::from_bytes(
            b"acct\tbld_num\ttype\tunits\n\
P1\t1\tRMB\t3.00\n\
P1\t1\tRMB\t4.00\n\
P1\t1\tRMF\t2.00\n\
P1\t1\tRMH\t1.00\n",
        );
        let mut amap = AccountMap::default();
        amap.insert("P1".into(), 42);
        let layout = HeaderLayout::from_header(
            b"acct\tbld_num\tbed_rm\tfull_bath\thalf_bath",
            DatasetKind::Building,
        );
        let mut scratch = TranslatorScratch::default();
        let line = b"P1\t1\t5\t9\t9";
        assert!(matches!(
            translate_building_row(line, &layout, &amap, &fixtures, &mut scratch, false),
            RowOutcome::Loaded { .. }
        ));
        // Bedrooms conflicted -> falls back to building_res `5`.
        // Full/half baths non-conflicting -> fixtures wins (`2.5`, `1`).
        let got = String::from_utf8(scratch.row_buf.clone()).unwrap();
        let cols: Vec<&str> = got.split('\t').collect();
        assert_eq!(cols.len(), 24);
        assert_eq!(cols[0], "42");
        assert_eq!(cols[19], "5");
        assert_eq!(cols[20], "2.5");
        assert_eq!(cols[21], "1");
        assert_eq!(cols[23], "t");
    }

    fn temp_file(name: &str, contents: &[u8]) -> PathBuf {
        use std::sync::atomic::{AtomicUsize, Ordering};
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let dir = std::env::temp_dir().join(format!(
            "hcad_fast_problems_{}_{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join(name);
        std::fs::write(&path, contents).unwrap();
        path
    }

    /// Validates `header` + `rows` as one file and returns its `(line, field, reason)` problems.
    fn file_problems(
        dataset: DatasetKind,
        header: &str,
        rows: &[&str],
    ) -> Vec<(u64, &'static str, String)> {
        let mut contents = format!("{header}\n");
        for row in rows {
            contents.push_str(row);
            contents.push('\n');
        }
        let path = temp_file("source.txt", contents.as_bytes());
        let mut amap = AccountMap::default();
        amap.insert("P1".into(), 1);
        let fixtures = FixturesTable::empty();
        let fixtures_list = [&fixtures];
        let (map, fx) = match dataset {
            DatasetKind::Property => (None, None),
            DatasetKind::Building => (Some(&amap), Some(&fixtures_list[..])),
            DatasetKind::ExtraFeature => (Some(&amap), None),
        };
        let result = validate_files(dataset, std::slice::from_ref(&path), map, fx, None).unwrap();
        let _ = std::fs::remove_dir_all(path.parent().unwrap());
        assert_eq!(result.files.len(), 1);
        result.files[0]
            .problems
            .listed()
            .iter()
            .map(|p| (p.line, p.field, p.reason()))
            .collect()
    }

    const BUILDING_HEADER: &str = "acct\tbld_num\tdate_erected\tbase_ar\theat_ar";

    #[test]
    fn integer_field_accepts_exact_integer_and_rejects_fraction() {
        assert!(
            file_problems(
                DatasetKind::Building,
                BUILDING_HEADER,
                &["P1\t1\t1985.0\t\t"]
            )
            .is_empty()
        );
        assert_eq!(
            file_problems(
                DatasetKind::Building,
                BUILDING_HEADER,
                &["P1\t1\t1985.7\t\t"]
            ),
            vec![(2, "year_built", "year_built is not an integer".to_string())]
        );
    }

    fn reasons(problems: Vec<(u64, &'static str, String)>) -> Vec<String> {
        problems.into_iter().map(|(_, _, reason)| reason).collect()
    }

    fn building_reasons(row: &str) -> Vec<String> {
        reasons(file_problems(
            DatasetKind::Building,
            BUILDING_HEADER,
            &[row],
        ))
    }

    #[test]
    fn integer_field_rejects_thousands_separator() {
        assert!(building_reasons("P1\t1\t1985\t\t").is_empty());
        assert_eq!(
            building_reasons("P1\t1\t1,985\t\t"),
            ["invalid numeric year_built"]
        );
    }

    #[test]
    fn blank_building_number_is_a_problem() {
        assert_eq!(
            building_reasons("P1\t \t\t\t"),
            ["building_number is blank"]
        );
    }

    #[test]
    fn building_number_starts_at_one() {
        assert!(building_reasons("P1\t1\t\t\t").is_empty());
        assert_eq!(
            building_reasons("P1\t0\t\t\t"),
            ["building_number out of range"]
        );
    }

    const EXTRA_FEATURE_HEADER: &str = "acct\tbld_num\tcd\tasd_val";

    fn extra_feature_reasons(row: &str) -> Vec<String> {
        reasons(file_problems(
            DatasetKind::ExtraFeature,
            EXTRA_FEATURE_HEADER,
            &[row],
        ))
    }

    #[test]
    fn feature_number_zero_is_a_site_feature_and_negative_is_out_of_range() {
        assert!(extra_feature_reasons("P1\t0\tRRS1\t100").is_empty());
        assert_eq!(
            extra_feature_reasons("P1\t-1\tRRS1\t100"),
            ["feature_number out of range"]
        );
    }

    #[test]
    fn pending_feature_value_is_exempt() {
        assert!(extra_feature_reasons("P1\t0\tRRS1\tPending").is_empty());
        assert_eq!(
            extra_feature_reasons("P1\t0\tRRS1\tPend"),
            ["invalid numeric value"]
        );
    }

    const PROPERTY_HEADER: &str = "acct\tstate_class\ttot_appr_val";

    fn property_reasons(row: &str) -> Vec<String> {
        reasons(file_problems(
            DatasetKind::Property,
            PROPERTY_HEADER,
            &[row],
        ))
    }

    #[test]
    fn account_must_fit_twenty_characters() {
        assert!(property_reasons("12345678901234567890\tA1\t1").is_empty());
        assert_eq!(
            property_reasons("123456789012345678901\tA1\t1"),
            ["account_number does not fit the column"]
        );
    }

    #[test]
    fn money_rejects_nan_and_inf_but_drops_dollar_and_comma() {
        assert!(property_reasons("P1\tA1\t$250,000.50").is_empty());
        assert_eq!(property_reasons("P1\tA1\tnan"), ["invalid numeric value"]);
        assert_eq!(property_reasons("P1\tA1\t-inf"), ["invalid numeric value"]);
    }

    #[test]
    fn areas_must_fit_decimal_10_2() {
        // PostgreSQL rounds to 2 places before checking the precision.
        assert_eq!(
            building_reasons("P1\t1\t\t99999999.995\t"),
            ["base_area does not fit the column"]
        );
        assert!(building_reasons("P1\t1\t\t\t99999999.99").is_empty());
        assert_eq!(
            building_reasons("P1\t1\t\t\t100000000"),
            ["heat_area does not fit the column"]
        );
    }

    #[test]
    fn integers_must_fit_int32() {
        assert!(building_reasons("P1\t1\t2147483647\t\t").is_empty());
        assert_eq!(
            building_reasons("P1\t1\t2147483648\t\t"),
            ["year_built does not fit the column"]
        );
        assert_eq!(
            building_reasons("P1\t2147483648\t\t\t"),
            ["building_number does not fit the column"]
        );
    }

    #[test]
    fn header_with_trailing_space_is_a_missing_column() {
        let problems = file_problems(
            DatasetKind::Building,
            "acct\tbld_num \tdate_erected",
            &["P1\t1\t1985"],
        );
        assert_eq!(
            problems[0],
            (
                1,
                "building_number",
                "invalid layout; missing building_number".to_string()
            )
        );
        assert!(file_problems(DatasetKind::Building, "acct\tbld_num", &["P1\t1"]).is_empty());
    }

    #[test]
    fn header_naming_one_field_twice_is_a_layout_problem() {
        assert_eq!(
            reasons(file_problems(
                DatasetKind::Property,
                "acct\tstate_class\tACCT",
                &[]
            )),
            ["invalid layout; duplicate account_number columns"]
        );
    }

    #[test]
    fn header_with_two_aliases_of_one_field_is_not_a_layout_problem() {
        // The real extra_features.txt carries both `l_dscr` and `dscr`; the first alias wins,
        // so only one column resolves to `feature_description` (#230, decision open on #180).
        assert!(
            file_problems(
                DatasetKind::ExtraFeature,
                "acct\tbld_num\tcd\tl_dscr\tdscr",
                &[]
            )
            .is_empty()
        );
    }

    #[test]
    fn blank_account_is_a_problem_but_a_blank_line_is_not() {
        assert_eq!(property_reasons(" \tA1\t1"), ["account_number is blank"]);
        assert!(property_reasons("\t\t").is_empty());
    }

    #[test]
    fn file_validation_counts_rows_and_problems_by_reason() {
        let path = temp_file(
            "real_acct.txt",
            b"acct\tstate_class\ttot_appr_val\nP1\tA1\tnan\nP2\tF1\tnan\nP3\tA1\tinf\n",
        );
        let result = validate_files(
            DatasetKind::Property,
            std::slice::from_ref(&path),
            None,
            None,
            None,
        )
        .unwrap();
        let _ = std::fs::remove_dir_all(path.parent().unwrap());
        let file = &result.files[0];
        assert_eq!(file.path, path);
        assert_eq!(
            (file.records, file.loaded, file.invalid, file.skipped),
            (3, 2, 0, 1)
        );
        // The non-residential P2 row is not read past its account.
        let lines: Vec<u64> = file.problems.listed().iter().map(|p| p.line).collect();
        assert_eq!(lines, [2, 4]);
        assert_eq!(
            file.problems.counts_by_reason().collect::<Vec<_>>(),
            [("invalid numeric value".to_string(), 2)]
        );
    }

    #[test]
    fn file_validation_checks_source_year_misaligned_and_blank_rows() {
        let path = temp_file(
            "real_acct_year.txt",
            b"acct\tstate_class\tyr\n\
              P1\tA1\t2026\n\
              P2\tF1\t2025\n\
              P3\tA1\t\n\
              P4\t\tA1\t2026\n\
              \t\t\n",
        );
        let result = validate_files(
            DatasetKind::Property,
            std::slice::from_ref(&path),
            None,
            None,
            Some(2026),
        )
        .unwrap();
        let _ = std::fs::remove_dir_all(path.parent().unwrap());
        let file = &result.files[0];
        assert_eq!(file.records, 5);
        assert_eq!(file.misaligned, 1);
        assert_eq!(file.blank, 1);
        assert_eq!(file.observed_source_years, [2025, 2026]);
        let listed: Vec<(u64, &str, String)> = file
            .problems
            .listed()
            .iter()
            .map(|p| (p.line, p.field, p.reason()))
            .collect();
        assert_eq!(
            listed,
            [
                (
                    3,
                    "source_year",
                    "source year 2025 differs from requested 2026".to_string(),
                ),
                (4, "source_year", "invalid source year".to_string()),
            ]
        );
    }

    #[test]
    fn extra_feature_ordinals_continue_across_files() {
        let dir = std::env::temp_dir().join(format!("hcad_fast_ef_test_{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let f1 = dir.join("extra_features_detail1.txt");
        let f2 = dir.join("extra_features_detail2.txt");
        std::fs::write(
            &f1,
            b"acct\tbld_num\tcd\tdscr\tasd_val\nP1\t0\tRRS1\tShed\t100\nP1\t0\tRRS1\tShed\t100\n",
        )
        .unwrap();
        std::fs::write(
            &f2,
            b"acct\tbld_num\tcd\tdscr\tasd_val\nP1\t0\tRRS1\tShed\tPending\n",
        )
        .unwrap();

        let mut amap = AccountMap::default();
        amap.insert("P1".into(), 7);
        let mut stream = CopyStream::new(DatasetKind::ExtraFeature, vec![f1, f2], &[], None);
        let bytes = stream.read_chunk(-1, Some(&amap), None).unwrap();
        let text = String::from_utf8(bytes).unwrap();
        let lines: Vec<&str> = text.lines().collect();
        assert_eq!(lines.len(), 3);
        assert!(lines[0].ends_with("\tt\t1"));
        assert!(lines[1].ends_with("\tt\t2"));
        assert!(lines[2].ends_with("\t\\N\tt\t3"));
        assert_eq!(stream.candidates(), 3);
        assert_eq!(stream.invalid(), 0);
        assert_eq!(stream.skipped(), 0);

        let _ = std::fs::remove_dir_all(&dir);
    }
}
