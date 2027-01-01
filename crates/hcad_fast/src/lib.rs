use std::fs::File;
use std::io;
use std::path::{Path, PathBuf};

use pyo3::buffer::PyBuffer;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyFrozenSet, PyList, PyString, PyTuple};

pub mod fixtures;
pub mod pacs;
pub mod pacs_decimal;
mod pacs_python;
pub mod problems;
pub mod rows;

use fixtures::{BEDROOM_BIT, FULL_BATH_BIT, FixturesTable, HALF_BATH_BIT, RoomCounts, STORIES_BIT};
use problems::ProblemLog;
use rows::{
    AccountMap, ConflictIdentity, CopyStream, DatasetKind, escape_copy_utf8, validate_files,
};

#[pyfunction]
fn module_version() -> &'static str {
    env!("CARGO_PKG_VERSION")
}

#[pyclass(name = "FixturesTable", frozen)]
pub struct PyFixturesTable {
    inner: FixturesTable,
}

impl PyFixturesTable {
    pub fn inner(&self) -> &FixturesTable {
        &self.inner
    }
}

#[pymethods]
impl PyFixturesTable {
    #[staticmethod]
    fn empty() -> Self {
        Self {
            inner: FixturesTable::empty(),
        }
    }

    #[getter]
    fn total_fixture_records(&self) -> u64 {
        self.inner.total_fixture_records()
    }

    #[getter]
    fn records_used(&self) -> u64 {
        self.inner.records_used()
    }

    #[getter]
    fn invalid(&self) -> u64 {
        self.inner.invalid_records()
    }

    #[getter]
    fn skipped(&self) -> u64 {
        self.inner.skipped_records()
    }

    #[getter]
    fn misaligned(&self) -> u64 {
        self.inner.misaligned_records()
    }

    #[getter]
    fn blank(&self) -> u64 {
        self.inner.blank_records()
    }

    #[getter]
    fn building_count(&self) -> usize {
        self.inner.building_count()
    }

    #[getter]
    fn conflict_building_count(&self) -> usize {
        self.inner.conflict_buildings()
    }

    #[getter]
    fn conflict_field_count(&self) -> usize {
        self.inner.conflict_fields()
    }

    #[getter]
    fn missing_required_columns(&self) -> bool {
        self.inner.missing_required_columns()
    }

    #[getter]
    fn problems(&self, py: Python<'_>) -> PyResult<Py<PyList>> {
        listed_problems(py, self.inner.problems())
    }

    #[getter]
    fn problem_counts(&self, py: Python<'_>) -> PyResult<Py<PyDict>> {
        problem_counts(py, self.inner.problems())
    }

    fn get_bedroom_count(&self, account_number: &str, building_number: i64) -> i64 {
        self.inner
            .get_bedroom_count(account_number, building_number)
    }

    fn get_bathroom_count(&self, account_number: &str, building_number: i64) -> f64 {
        self.inner
            .get_bathroom_count(account_number, building_number)
    }

    /// HCAD's word for the building's physical condition, or an empty string when unknown.
    fn get_condition(&self, account_number: &str, building_number: i64) -> &'static str {
        self.inner
            .get(account_number, building_number)
            .unwrap_or_default()
            .condition()
    }

    /// The row counts of the structural elements file, or `None` when none was read.
    #[getter]
    fn condition_counts(&self, py: Python<'_>) -> PyResult<Option<Py<PyDict>>> {
        let Some(counts) = self.inner.condition_counts() else {
            return Ok(None);
        };
        let dict = PyDict::new(py);
        dict.set_item("records", counts.records)?;
        dict.set_item("loaded", counts.used)?;
        dict.set_item("invalid", counts.invalid)?;
        dict.set_item("skipped", counts.skipped)?;
        Ok(Some(dict.unbind()))
    }

    fn get_fixtures(
        &self,
        py: Python<'_>,
        account_number: &str,
        building_number: i64,
    ) -> PyResult<Py<PyDict>> {
        let counts = self
            .inner
            .get(account_number, building_number)
            .unwrap_or_default();
        room_counts_dict(py, counts)
    }

    fn get_stats(&self, py: Python<'_>) -> PyResult<Py<PyDict>> {
        let stats = self.inner.stats();
        let dict = PyDict::new(py);
        dict.set_item("total_buildings", stats.total_buildings)?;
        dict.set_item("with_bedrooms", stats.with_bedrooms)?;
        if stats.total_buildings > 0 {
            dict.set_item("with_full_baths", stats.with_full_baths)?;
            dict.set_item("with_half_baths", stats.with_half_baths)?;
        }
        dict.set_item("with_bathrooms", stats.with_bathrooms)?;
        dict.set_item("with_both", stats.with_both)?;
        dict.set_item("with_stories", stats.with_stories)?;
        Ok(dict.unbind())
    }

    fn to_fixtures_cache(&self, py: Python<'_>) -> PyResult<Py<PyDict>> {
        let k_bedrooms = PyString::intern(py, "bedrooms");
        let k_full = PyString::intern(py, "full_baths");
        let k_half = PyString::intern(py, "half_baths");
        let k_stories = PyString::intern(py, "stories");
        let out = PyDict::new(py);
        for (key, counts) in self.inner.iter() {
            let entry = PyDict::new(py);
            entry.set_item(&k_bedrooms, counts.bedrooms)?;
            entry.set_item(&k_full, counts.full_baths)?;
            entry.set_item(&k_half, counts.half_baths)?;
            entry.set_item(&k_stories, counts.stories)?;
            out.set_item((key.account(), key.building_num()), entry)?;
        }
        Ok(out.unbind())
    }

    fn to_fixture_fields(&self, py: Python<'_>) -> PyResult<Py<PyDict>> {
        let sets = build_mask_frozensets(py)?;
        let out = PyDict::new(py);
        for (key, counts) in self.inner.iter() {
            out.set_item(
                (key.account(), key.building_num()),
                &sets[(counts.present_mask & 0b1111) as usize],
            )?;
        }
        Ok(out.unbind())
    }

    fn to_conflicting_fields(&self, py: Python<'_>) -> PyResult<Py<PyDict>> {
        let sets = build_mask_frozensets(py)?;
        let out = PyDict::new(py);
        for (key, counts) in self.inner.iter() {
            if counts.conflict_mask != 0 {
                out.set_item(
                    (key.account(), key.building_num()),
                    &sets[(counts.conflict_mask & 0b1111) as usize],
                )?;
            }
        }
        Ok(out.unbind())
    }
}

#[pyclass(name = "AccountMap", frozen)]
pub struct PyAccountMap {
    inner: AccountMap,
}

impl PyAccountMap {
    pub fn inner(&self) -> &AccountMap {
        &self.inner
    }
}

#[pymethods]
impl PyAccountMap {
    #[staticmethod]
    fn from_dict(mapping: &Bound<'_, PyDict>) -> PyResult<Self> {
        let mut map = AccountMap::with_capacity(mapping.len());
        for (key, value) in mapping.iter() {
            let acct: String = key.extract()?;
            let property_id: i64 = value.extract()?;
            map.insert(acct.into_boxed_str(), property_id);
        }
        Ok(Self { inner: map })
    }

    fn __len__(&self) -> usize {
        self.inner.len()
    }

    fn get(&self, account: &str) -> Option<i64> {
        self.inner.get(account)
    }
}

#[pyclass(name = "DatasetCopyReader")]
pub struct PyDatasetCopyReader {
    stream: CopyStream,
    account_map: Option<Py<PyAccountMap>>,
    fixtures: Option<Py<PyFixturesTable>>,
}

#[pymethods]
impl PyDatasetCopyReader {
    /// The columns the stream writes, in order, without the caller's metadata columns.
    #[getter]
    fn column_names<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyTuple>> {
        PyTuple::new(py, self.stream.column_names())
    }

    #[getter]
    fn candidates(&self) -> u64 {
        self.stream.candidates()
    }

    #[getter]
    fn invalid(&self) -> u64 {
        self.stream.invalid()
    }

    #[getter]
    fn skipped(&self) -> u64 {
        self.stream.skipped()
    }

    #[getter]
    fn eof(&self) -> bool {
        self.stream.is_eof()
    }

    fn readable(&self) -> bool {
        true
    }

    #[pyo3(signature = (size = -1))]
    fn read(&mut self, py: Python<'_>, size: isize) -> PyResult<Py<PyBytes>> {
        let map_ref = self.account_map.as_ref().map(|m| m.get().inner());
        let fx_ref = self.fixtures.as_ref().map(|f| f.get().inner());
        let data = py.detach(|| self.stream.read_chunk(size, map_ref, fx_ref))?;
        Ok(PyBytes::new(py, &data).unbind())
    }

    fn readinto(&mut self, py: Python<'_>, buffer: &Bound<'_, PyAny>) -> PyResult<usize> {
        let py_buf: PyBuffer<u8> = PyBuffer::get(buffer)?;
        if py_buf.readonly() {
            return Err(PyValueError::new_err("buffer must be writable"));
        }
        if !py_buf.is_c_contiguous() {
            return Err(PyValueError::new_err("buffer must be C-contiguous"));
        }
        let len = py_buf.item_count();
        let mut temp = vec![0u8; len];
        let map_ref = self.account_map.as_ref().map(|m| m.get().inner());
        let fx_ref = self.fixtures.as_ref().map(|f| f.get().inner());
        let count = py.detach(|| self.stream.read_into(&mut temp, map_ref, fx_ref))?;
        if count > 0 {
            // SAFETY: GIL is held (`py`), buffer is verified writable and C-contiguous,
            // `count <= len == py_buf.len_bytes()`, and `temp` is a disjoint local Vec.
            unsafe {
                std::ptr::copy_nonoverlapping(temp.as_ptr(), py_buf.buf_ptr().cast::<u8>(), count);
            }
        }
        Ok(count)
    }
}

#[pyclass(name = "ValidationSummary", frozen)]
pub struct PyValidationSummary {
    #[pyo3(get)]
    loaded: u64,
    #[pyo3(get)]
    invalid: u64,
    #[pyo3(get)]
    skipped: u64,
    conflicts: Py<PyList>,
    account_map: Option<Py<PyAccountMap>>,
    files: Py<PyList>,
}

#[pymethods]
impl PyValidationSummary {
    #[getter]
    fn conflicts(&self, py: Python<'_>) -> Py<PyList> {
        self.conflicts.clone_ref(py)
    }

    #[getter]
    fn files(&self, py: Python<'_>) -> Py<PyList> {
        self.files.clone_ref(py)
    }

    #[getter]
    fn account_map(&self, py: Python<'_>) -> Option<Py<PyAccountMap>> {
        self.account_map.as_ref().map(|m| m.clone_ref(py))
    }
}

/// One validated file: its counts and the first problems as `(line, field, reason)`.
#[pyclass(name = "FileValidation", frozen)]
pub struct PyFileValidation {
    #[pyo3(get)]
    path: String,
    #[pyo3(get)]
    records: u64,
    #[pyo3(get)]
    loaded: u64,
    #[pyo3(get)]
    invalid: u64,
    #[pyo3(get)]
    skipped: u64,
    #[pyo3(get)]
    misaligned: u64,
    #[pyo3(get)]
    blank: u64,
    #[pyo3(get)]
    observed_source_years: Vec<i64>,
    #[pyo3(get)]
    problems: Py<PyList>,
    #[pyo3(get)]
    problem_counts: Py<PyDict>,
}

fn listed_problems(py: Python<'_>, log: &ProblemLog) -> PyResult<Py<PyList>> {
    let out = PyList::empty(py);
    for problem in log.listed() {
        out.append((problem.line, problem.field, problem.reason()))?;
    }
    Ok(out.unbind())
}

fn problem_counts(py: Python<'_>, log: &ProblemLog) -> PyResult<Py<PyDict>> {
    let out = PyDict::new(py);
    for (reason, count) in log.counts_by_reason() {
        out.set_item(reason, count)?;
    }
    Ok(out.unbind())
}

fn room_counts_dict(py: Python<'_>, counts: RoomCounts) -> PyResult<Py<PyDict>> {
    let dict = PyDict::new(py);
    dict.set_item("bedrooms", counts.bedrooms)?;
    dict.set_item("full_baths", counts.full_baths)?;
    dict.set_item("half_baths", counts.half_baths)?;
    dict.set_item("stories", counts.stories)?;
    Ok(dict.unbind())
}

fn build_mask_frozensets(py: Python<'_>) -> PyResult<[Py<PyFrozenSet>; 16]> {
    let k_bedrooms = PyString::intern(py, "bedrooms");
    let k_full = PyString::intern(py, "full_baths");
    let k_half = PyString::intern(py, "half_baths");
    let k_stories = PyString::intern(py, "stories");
    let mut out = Vec::with_capacity(16);
    for mask in 0u8..16u8 {
        let mut items = Vec::with_capacity(4);
        if (mask & BEDROOM_BIT) != 0 {
            items.push(k_bedrooms.as_any());
        }
        if (mask & FULL_BATH_BIT) != 0 {
            items.push(k_full.as_any());
        }
        if (mask & HALF_BATH_BIT) != 0 {
            items.push(k_half.as_any());
        }
        if (mask & STORIES_BIT) != 0 {
            items.push(k_stories.as_any());
        }
        out.push(PyFrozenSet::new(py, items)?.unbind());
    }
    Ok(out.try_into().expect("16 frozensets"))
}

fn extract_account_map(py: Python<'_>, obj: &Bound<'_, PyAny>) -> PyResult<Py<PyAccountMap>> {
    if let Ok(existing) = obj.extract::<Py<PyAccountMap>>() {
        return Ok(existing);
    }
    let dict = obj.cast::<PyDict>()?;
    let map = PyAccountMap::from_dict(dict)?;
    Py::new(py, map)
}

fn escape_metadata(metadata: Option<Vec<String>>) -> Vec<String> {
    metadata
        .unwrap_or_default()
        .into_iter()
        .map(|s| escape_copy_utf8(&s))
        .collect()
}

/// Reads `fixtures.txt` and, when given, the conditions of `structural_elem1.txt`.
#[pyfunction]
#[pyo3(signature = (path, structural_elements = None))]
fn load_fixtures_file(
    py: Python<'_>,
    path: &str,
    structural_elements: Option<&str>,
) -> PyResult<PyFixturesTable> {
    let inner = py.detach(|| {
        let mut table = FixturesTable::load_from_path(Path::new(path))?;
        if let Some(path) = structural_elements {
            File::open(path)
                .and_then(|file| table.load_conditions(file))
                .map_err(|error| io::Error::new(error.kind(), format!("{path}: {error}")))?;
        }
        io::Result::Ok(table)
    })?;
    Ok(PyFixturesTable { inner })
}

#[pyfunction]
#[pyo3(signature = (paths, metadata = None, limit = None))]
fn open_property_copy_stream(
    paths: Vec<String>,
    metadata: Option<Vec<String>>,
    limit: Option<u64>,
) -> PyDatasetCopyReader {
    let escaped = escape_metadata(metadata);
    let path_bufs = paths.into_iter().map(PathBuf::from).collect();
    PyDatasetCopyReader {
        stream: CopyStream::new(DatasetKind::Property, path_bufs, &escaped, limit),
        account_map: None,
        fixtures: None,
    }
}

#[pyfunction]
#[pyo3(signature = (paths, account_map, fixtures, metadata = None))]
fn open_building_copy_stream(
    py: Python<'_>,
    paths: Vec<String>,
    account_map: &Bound<'_, PyAny>,
    fixtures: Py<PyFixturesTable>,
    metadata: Option<Vec<String>>,
) -> PyResult<PyDatasetCopyReader> {
    let map_py = extract_account_map(py, account_map)?;
    let escaped = escape_metadata(metadata);
    let path_bufs = paths.into_iter().map(PathBuf::from).collect();
    Ok(PyDatasetCopyReader {
        stream: CopyStream::new(DatasetKind::Building, path_bufs, &escaped, None),
        account_map: Some(map_py),
        fixtures: Some(fixtures),
    })
}

#[pyfunction]
#[pyo3(signature = (paths, account_map, metadata = None))]
fn open_extra_feature_copy_stream(
    py: Python<'_>,
    paths: Vec<String>,
    account_map: &Bound<'_, PyAny>,
    metadata: Option<Vec<String>>,
) -> PyResult<PyDatasetCopyReader> {
    let map_py = extract_account_map(py, account_map)?;
    let escaped = escape_metadata(metadata);
    let path_bufs = paths.into_iter().map(PathBuf::from).collect();
    Ok(PyDatasetCopyReader {
        stream: CopyStream::new(DatasetKind::ExtraFeature, path_bufs, &escaped, None),
        account_map: Some(map_py),
        fixtures: None,
    })
}

#[pyfunction]
#[pyo3(signature = (dataset, paths, account_map = None, fixtures = None, expected_year = None))]
fn validate_dataset(
    py: Python<'_>,
    dataset: &str,
    paths: Vec<String>,
    account_map: Option<&Bound<'_, PyAny>>,
    fixtures: Option<Vec<Py<PyFixturesTable>>>,
    expected_year: Option<i64>,
) -> PyResult<PyValidationSummary> {
    let kind = DatasetKind::from_schema_name(dataset)
        .ok_or_else(|| PyValueError::new_err(format!("unknown HCAD dataset: {dataset}")))?;
    let path_bufs: Vec<PathBuf> = paths.into_iter().map(PathBuf::from).collect();

    let map_py: Option<Py<PyAccountMap>> = match account_map {
        Some(obj) => Some(extract_account_map(py, obj)?),
        None => None,
    };

    let fixtures_list: Vec<Py<PyFixturesTable>> = fixtures.unwrap_or_default();

    let map_ref = map_py.as_ref().map(|m| m.get().inner());
    let fx_refs: Vec<&FixturesTable> = fixtures_list.iter().map(|f| f.get().inner()).collect();
    let fx_slice = if kind == DatasetKind::Building {
        Some(fx_refs.as_slice())
    } else {
        None
    };

    if kind == DatasetKind::Building && fx_refs.len() != path_bufs.len() {
        return Err(PyValueError::new_err(
            "building_res validation requires one FixturesTable per file",
        ));
    }
    if matches!(kind, DatasetKind::Building | DatasetKind::ExtraFeature) && map_ref.is_none() {
        return Err(PyValueError::new_err(format!(
            "{dataset} validation requires account_map"
        )));
    }

    let result =
        py.detach(|| validate_files(kind, &path_bufs, map_ref, fx_slice, expected_year))?;

    let conflicts = PyList::empty(py);
    for conflict in result.conflicts {
        let identity_tuple = match conflict.identity {
            ConflictIdentity::Property(acct) => {
                PyTuple::new(py, [acct.into_pyobject(py)?.into_any()])?
            }
            ConflictIdentity::Building(acct, bnum) => PyTuple::new(
                py,
                [
                    acct.into_pyobject(py)?.into_any(),
                    bnum.into_pyobject(py)?.into_any(),
                ],
            )?,
            ConflictIdentity::ExtraFeature(acct, code, fnum, ord) => PyTuple::new(
                py,
                [
                    acct.into_pyobject(py)?.into_any(),
                    code.into_pyobject(py)?.into_any(),
                    fnum.into_pyobject(py)?.into_any(),
                    ord.into_pyobject(py)?.into_any(),
                ],
            )?,
        };
        conflicts.append((conflict.file_name, identity_tuple))?;
    }

    let out_map = match result.account_map {
        Some(m) => Some(Py::new(py, PyAccountMap { inner: m })?),
        None => None,
    };

    let files = PyList::empty(py);
    for file in &result.files {
        files.append(PyFileValidation {
            path: file.path.to_string_lossy().into_owned(),
            records: file.records,
            loaded: file.loaded,
            invalid: file.invalid,
            skipped: file.skipped,
            misaligned: file.misaligned,
            blank: file.blank,
            observed_source_years: file.observed_source_years.clone(),
            problems: listed_problems(py, &file.problems)?,
            problem_counts: problem_counts(py, &file.problems)?,
        })?;
    }

    Ok(PyValidationSummary {
        loaded: result.loaded,
        invalid: result.invalid,
        skipped: result.skipped,
        conflicts: conflicts.unbind(),
        account_map: out_map,
        files: files.unbind(),
    })
}

#[pymodule(name = "hcad_fast")]
mod hcad_fast {
    #[pymodule_export]
    use super::PyAccountMap;
    #[pymodule_export]
    use super::PyDatasetCopyReader;
    #[pymodule_export]
    use super::PyFileValidation;
    #[pymodule_export]
    use super::PyFixturesTable;
    #[pymodule_export]
    use super::PyValidationSummary;
    #[pymodule_export]
    use super::load_fixtures_file;
    #[pymodule_export]
    use super::module_version;
    #[pymodule_export]
    use super::open_building_copy_stream;
    #[pymodule_export]
    use super::open_extra_feature_copy_stream;
    #[pymodule_export]
    use super::open_property_copy_stream;
    #[pymodule_export]
    use super::pacs_python::PyPacsBatch;
    #[pymodule_export]
    use super::pacs_python::PyPacsProblem;
    #[pymodule_export]
    use super::pacs_python::PyPacsReader;
    #[pymodule_export]
    use super::validate_dataset;
}

#[cfg(test)]
mod tests {
    use super::module_version;

    #[test]
    fn module_version_matches_cargo_package_version() {
        assert_eq!(module_version(), env!("CARGO_PKG_VERSION"));
    }
}
