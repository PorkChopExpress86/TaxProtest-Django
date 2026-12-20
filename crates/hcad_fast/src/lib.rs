use std::path::Path;

use pyo3::prelude::*;
use pyo3::types::{PyDict, PyFrozenSet, PyString};

pub mod fixtures;

use fixtures::{BEDROOM_BIT, FULL_BATH_BIT, FixturesTable, HALF_BATH_BIT, RoomCounts};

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
    fn room_records_found(&self) -> u64 {
        self.inner.room_records_found()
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

    fn get_bedroom_count(&self, account_number: &str, building_number: i64) -> i64 {
        self.inner
            .get_bedroom_count(account_number, building_number)
    }

    fn get_bathroom_count(&self, account_number: &str, building_number: i64) -> f64 {
        self.inner
            .get_bathroom_count(account_number, building_number)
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
        Ok(dict.unbind())
    }

    fn to_fixtures_cache(&self, py: Python<'_>) -> PyResult<Py<PyDict>> {
        let k_bedrooms = PyString::intern(py, "bedrooms");
        let k_full = PyString::intern(py, "full_baths");
        let k_half = PyString::intern(py, "half_baths");
        let out = PyDict::new(py);
        for (key, counts) in self.inner.iter() {
            let entry = PyDict::new(py);
            entry.set_item(&k_bedrooms, counts.bedrooms)?;
            entry.set_item(&k_full, counts.full_baths)?;
            entry.set_item(&k_half, counts.half_baths)?;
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
                &sets[(counts.present_mask & 0b111) as usize],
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
                    &sets[(counts.conflict_mask & 0b111) as usize],
                )?;
            }
        }
        Ok(out.unbind())
    }
}

fn room_counts_dict(py: Python<'_>, counts: RoomCounts) -> PyResult<Py<PyDict>> {
    let dict = PyDict::new(py);
    dict.set_item("bedrooms", counts.bedrooms)?;
    dict.set_item("full_baths", counts.full_baths)?;
    dict.set_item("half_baths", counts.half_baths)?;
    Ok(dict.unbind())
}

fn build_mask_frozensets(py: Python<'_>) -> PyResult<[Py<PyFrozenSet>; 8]> {
    let k_bedrooms = PyString::intern(py, "bedrooms");
    let k_full = PyString::intern(py, "full_baths");
    let k_half = PyString::intern(py, "half_baths");
    let mut out = Vec::with_capacity(8);
    for mask in 0u8..8u8 {
        let mut items = Vec::with_capacity(3);
        if (mask & BEDROOM_BIT) != 0 {
            items.push(k_bedrooms.as_any());
        }
        if (mask & FULL_BATH_BIT) != 0 {
            items.push(k_full.as_any());
        }
        if (mask & HALF_BATH_BIT) != 0 {
            items.push(k_half.as_any());
        }
        out.push(PyFrozenSet::new(py, items)?.unbind());
    }
    Ok(out.try_into().expect("8 frozensets"))
}

#[pyfunction]
fn load_fixtures_file(py: Python<'_>, path: &str) -> PyResult<PyFixturesTable> {
    let inner = py.detach(|| FixturesTable::load_from_path(Path::new(path)))?;
    Ok(PyFixturesTable { inner })
}

#[pymodule(name = "hcad_fast")]
mod hcad_fast {
    #[pymodule_export]
    use super::PyFixturesTable;
    #[pymodule_export]
    use super::load_fixtures_file;
    #[pymodule_export]
    use super::module_version;
}

#[cfg(test)]
mod tests {
    use super::module_version;

    #[test]
    fn module_version_matches_cargo_package_version() {
        assert_eq!(module_version(), env!("CARGO_PKG_VERSION"));
    }
}
