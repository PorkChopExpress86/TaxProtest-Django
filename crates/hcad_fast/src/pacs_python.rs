//! `PacsReader` as Python sees it. `hcad_fast.pyi` describes it for callers.

use std::collections::HashMap;
use std::fs::File;
use std::io;
use std::path::PathBuf;

use pyo3::exceptions::{PyOSError, PyValueError};
use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;
use pyo3::types::{PyBytes, PyDict, PyList, PyString, PyTuple, PyType};

use crate::pacs::{Batch, CellKind, Field, Kind, PacsReader, Problem, Rows, Rules, WIDEST_NUMBER};
use crate::pacs_decimal::{Limits, PacsDecimal};
use crate::rows::escape_copy_utf8;

#[pyclass(name = "PacsProblem", frozen, get_all)]
pub struct PyPacsProblem {
    record: u64,
    line: u64,
    kind: &'static str,
    field: Option<String>,
    value: Option<i64>,
}

#[pyclass(name = "PacsBatch", frozen, get_all)]
pub struct PyPacsBatch {
    rows: Py<PyList>,
    copy_text: Py<PyBytes>,
    problems: Py<PyList>,
}

#[pyclass(name = "PacsReader")]
pub struct PyPacsReader {
    inner: PacsReader<File>,
}

#[pymethods]
impl PyPacsReader {
    #[new]
    #[pyo3(signature = (
        path, fields, *, implied_places = HashMap::new(), key = Vec::new(),
        required = Vec::new(), expected = HashMap::new(), digits = HashMap::new(),
        limits = HashMap::new(), rows = Vec::new(), copy = Vec::new(), constants = Vec::new(),
    ))]
    #[allow(clippy::too_many_arguments)]
    fn new(
        py: Python<'_>,
        path: PathBuf,
        fields: Vec<(String, usize, usize, String)>,
        implied_places: HashMap<String, u32>,
        key: Vec<String>,
        required: Vec<String>,
        expected: HashMap<String, i64>,
        digits: HashMap<String, usize>,
        limits: HashMap<String, (Bound<'_, PyAny>, Bound<'_, PyAny>)>,
        rows: Vec<String>,
        copy: Vec<String>,
        constants: Vec<Option<String>>,
    ) -> PyResult<Self> {
        let layout = Layout::new(fields, &implied_places)?;
        let rules = Rules {
            key: layout.numbers(&key, Any)?,
            required: layout.numbers(&required, Any)?,
            expected: layout.keyed(expected, Whole)?,
            digits: layout.keyed(digits, Text)?,
            limits: layout.keyed(
                limits
                    .into_iter()
                    .map(|(name, bounds)| Ok((name, read_limits(&bounds)?)))
                    .collect::<PyResult<_>>()?,
                Number,
            )?,
            rows: layout.numbers(&rows, Any)?,
            copy: layout.numbers(&copy, Any)?,
            copy_tail: copy_tail(&constants),
            fields: layout.fields,
        };
        let inner = py
            .detach(|| PacsReader::open(&path, rules))
            .map_err(|error| os_error(py, error, Some(&path)))?;
        Ok(Self { inner })
    }

    /// The length of the file's records, found from its first lines, 0 when it has none.
    #[getter]
    fn record_length(&self) -> usize {
        self.inner.record_length()
    }

    #[getter]
    fn records(&self) -> u64 {
        self.inner.records()
    }

    #[getter]
    fn duplicates(&self) -> u64 {
        self.inner.duplicates()
    }

    #[getter]
    fn problem_counts<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let counts = PyDict::new(py);
        for (kind, count) in self.inner.problem_counts() {
            counts.set_item(kind.name(), count)?;
        }
        Ok(counts)
    }

    fn __iter__(this: PyRef<'_, Self>) -> PyRef<'_, Self> {
        this
    }

    fn __next__(&mut self, py: Python<'_>) -> PyResult<Option<PyPacsBatch>> {
        let batch = py
            .detach(|| self.inner.next_batch())
            .map_err(|error| os_error(py, error, None))?;
        batch.map(|batch| self.to_python(py, batch)).transpose()
    }
}

impl PyPacsReader {
    fn to_python(&self, py: Python<'_>, batch: Batch) -> PyResult<PyPacsBatch> {
        let fields = &self.inner.rules().fields;
        let problem = |problem: &Problem| PyPacsProblem {
            record: problem.record,
            line: problem.line,
            kind: problem.kind.name(),
            field: problem.field.map(|field| fields[field].name.clone()),
            value: problem.value,
        };
        let problems = batch.problems.iter().map(problem);
        Ok(PyPacsBatch {
            rows: rows_to_python(py, &batch.rows)?,
            copy_text: PyBytes::new(py, &batch.copy_text).unbind(),
            problems: PyList::new(py, problems.collect::<Vec<_>>())?.unbind(),
        })
    }
}

/// The type of fields that a rule can be for.
#[derive(Clone, Copy)]
enum Wanted {
    Any,
    Text,
    Whole,
    Number,
}
use Wanted::{Any, Number, Text, Whole};

struct Layout {
    fields: Vec<Field>,
}

impl Layout {
    fn new(
        given: Vec<(String, usize, usize, String)>,
        implied_places: &HashMap<String, u32>,
    ) -> PyResult<Self> {
        let mut fields: Vec<Field> = Vec::with_capacity(given.len());
        for (name, start, end, kind) in given {
            let implied_places = implied_places.get(&name).copied();
            let kind = match (kind.as_str(), implied_places) {
                ("decimal", places) => Kind::Decimal {
                    implied_places: places.unwrap_or(0),
                },
                (_, Some(_)) => return refuse(format!("{name} is no decimal field")),
                ("text", None) => Kind::Text,
                ("whole", None) => Kind::Whole,
                ("whole_or_zero", None) => Kind::WholeOrZero,
                (kind, None) => return refuse(format!("unknown kind of field: {kind}")),
            };
            if start >= end {
                return refuse(format!("{name} ends where it starts, or before"));
            }
            if kind != Kind::Text && end - start > WIDEST_NUMBER {
                return refuse(format!(
                    "{name} is wider than {WIDEST_NUMBER} characters, the most for a number"
                ));
            }
            if fields.iter().any(|field| field.name == name) {
                return refuse(format!("two fields are named {name}"));
            }
            fields.push(Field {
                name,
                position: start..end,
                kind,
            });
        }
        let layout = Self { fields };
        for name in implied_places.keys() {
            layout.number(name, Number)?;
        }
        Ok(layout)
    }

    fn number(&self, name: &str, wanted: Wanted) -> PyResult<usize> {
        let found = self.fields.iter().position(|field| field.name == name);
        let Some(number) = found else {
            return refuse(format!("unknown field: {name}"));
        };
        let kind = self.fields[number].kind;
        let suits = match wanted {
            Any => true,
            Text => kind == Kind::Text,
            Whole => matches!(kind, Kind::Whole | Kind::WholeOrZero),
            Number => kind != Kind::Text,
        };
        if suits {
            Ok(number)
        } else {
            refuse(format!(
                "the rule does not suit the kind of field of {name}"
            ))
        }
    }

    fn numbers(&self, names: &[String], wanted: Wanted) -> PyResult<Vec<usize>> {
        names.iter().map(|name| self.number(name, wanted)).collect()
    }

    /// In the order of the layout, because a mapping from Python has none here.
    fn keyed<T>(&self, rules: HashMap<String, T>, wanted: Wanted) -> PyResult<Vec<(usize, T)>> {
        let mut found = Vec::with_capacity(rules.len());
        for (name, rule) in rules {
            found.push((self.number(&name, wanted)?, rule));
        }
        found.sort_by_key(|&(number, _)| number);
        Ok(found)
    }
}

fn refuse<T>(message: String) -> PyResult<T> {
    Err(PyValueError::new_err(message))
}

fn read_limits((low, high): &(Bound<'_, PyAny>, Bound<'_, PyAny>)) -> PyResult<Limits> {
    let read = |bound: &Bound<'_, PyAny>| {
        let text = bound.str()?.to_string();
        match PacsDecimal::parse(text.as_bytes()) {
            Some(number) if number.is_finite() => Ok(number),
            _ => refuse(format!("no limit for a number: {text}")),
        }
    };
    Ok(Limits {
        low: read(low)?,
        high: read(high)?,
    })
}

fn copy_tail(constants: &[Option<String>]) -> Vec<u8> {
    let mut tail = String::new();
    for constant in constants {
        tail.push('\t');
        match constant {
            Some(text) => tail.push_str(&escape_copy_utf8(text)),
            None => tail.push_str(r"\N"),
        }
    }
    tail.push('\n');
    tail.into_bytes()
}

/// The exception, with the text, that Python's own `open` and `read` raise.
fn os_error(py: Python<'_>, error: io::Error, path: Option<&PathBuf>) -> PyErr {
    let Some(code) = error.raw_os_error() else {
        return error.into();
    };
    let text = py
        .import("os")
        .and_then(|os| os.call_method1("strerror", (code,)))
        .and_then(|text| text.extract::<String>());
    match (text, path) {
        (Ok(text), Some(path)) => {
            PyOSError::new_err((code, text, path.to_string_lossy().into_owned()))
        }
        (Ok(text), None) => PyOSError::new_err((code, text)),
        (Err(error), _) => error,
    }
}

fn rows_to_python(py: Python<'_>, rows: &Rows) -> PyResult<Py<PyList>> {
    static DECIMAL: PyOnceLock<Py<PyType>> = PyOnceLock::new();
    let decimal = DECIMAL.import(py, "decimal", "Decimal")?;
    let list = PyList::empty(py);
    if rows.records.is_empty() {
        return Ok(list.unbind());
    }
    let width = rows.cells.len() / rows.records.len();
    let (mut start, mut cells) = (0, rows.cells.iter());
    let mut row: Vec<Bound<'_, PyAny>> = Vec::with_capacity(width + 1);
    for &record in &rows.records {
        row.push(record.into_pyobject(py)?.into_any());
        for &(kind, end) in cells.by_ref().take(width) {
            let text = &rows.text[start..end];
            start = end;
            row.push(match kind {
                CellKind::Empty => py.None().into_bound(py),
                CellKind::Text => PyString::new(py, text).into_any(),
                CellKind::Whole => text.parse::<i64>()?.into_pyobject(py)?.into_any(),
                CellKind::Decimal => decimal.call1((text,))?,
            });
        }
        list.append(PyTuple::new(py, row.drain(..))?)?;
    }
    Ok(list.unbind())
}
