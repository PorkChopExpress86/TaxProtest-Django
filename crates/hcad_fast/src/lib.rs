use pyo3::prelude::*;

#[pyfunction]
fn module_version() -> &'static str {
    env!("CARGO_PKG_VERSION")
}

#[pymodule(name = "hcad_fast")]
mod hcad_fast {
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
