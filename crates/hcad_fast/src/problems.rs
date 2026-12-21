//! Per-file record of cells the import cannot read losslessly or store as read (#230).
//!
//! The translators note each problem as a `(field, kind)` pair; validation adds the
//! 1-based file line (header = 1), keeps the first [`MAX_LISTED_PROBLEMS`] and counts
//! every problem by reason. Reasons are short, stable phrases.

use std::collections::BTreeMap;

pub const MAX_LISTED_PROBLEMS: usize = 50;

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum ProblemKind {
    /// An identity cell that must have a value is blank.
    Blank,
    /// A non-blank cell the reader cannot parse as the number it needs.
    InvalidNumeric,
    /// A fractional value in an integer field, which the reader would truncate.
    NotInteger,
    /// A value outside its HCAD domain range.
    OutOfRange,
    /// A value outside its database column's range or precision.
    DoesNotFit,
    /// A required field has no header column.
    MissingColumn,
    /// Two header columns resolve to the same field.
    DuplicateColumns,
    /// A source-year cell (`yr` / `tax_year`) is blank or not an integer.
    InvalidSourceYear,
    /// A source-year cell does not equal the requested import year.
    WrongSourceYear { actual: i64, expected: i64 },
}

impl ProblemKind {
    pub fn reason(self, field: &str) -> String {
        match self {
            Self::Blank => format!("{field} is blank"),
            Self::InvalidNumeric => format!("invalid numeric {field}"),
            Self::NotInteger => format!("{field} is not an integer"),
            Self::OutOfRange => format!("{field} out of range"),
            Self::DoesNotFit => format!("{field} does not fit the column"),
            Self::MissingColumn => format!("invalid layout; missing {field}"),
            Self::DuplicateColumns => format!("invalid layout; duplicate {field} columns"),
            Self::InvalidSourceYear => "invalid source year".to_owned(),
            Self::WrongSourceYear { actual, expected } => {
                format!("source year {actual} differs from requested {expected}")
            }
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Problem {
    pub line: u64,
    pub field: &'static str,
    pub kind: ProblemKind,
}

impl Problem {
    pub fn reason(&self) -> String {
        self.kind.reason(self.field)
    }
}

#[derive(Debug, Default)]
pub struct ProblemLog {
    listed: Vec<Problem>,
    counts: BTreeMap<(&'static str, ProblemKind), u64>,
}

impl ProblemLog {
    pub fn record(&mut self, line: u64, field: &'static str, kind: ProblemKind) {
        if self.listed.len() < MAX_LISTED_PROBLEMS {
            self.listed.push(Problem { line, field, kind });
        }
        *self.counts.entry((field, kind)).or_insert(0) += 1;
    }

    /// The first [`MAX_LISTED_PROBLEMS`] problems in file order.
    pub fn listed(&self) -> &[Problem] {
        &self.listed
    }

    /// Every problem counted by reason.
    pub fn counts_by_reason(&self) -> impl Iterator<Item = (String, u64)> + '_ {
        self.counts
            .iter()
            .map(|(&(field, kind), &count)| (kind.reason(field), count))
    }
}
