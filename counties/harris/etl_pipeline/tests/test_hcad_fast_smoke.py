"""Smoke test verifying the mandatory hcad_fast Rust PyO3 extension (ADR-0026)."""

from __future__ import annotations

import importlib
import tomllib
from pathlib import Path

from django.test import SimpleTestCase

_CRATE_CARGO_TOML = Path(__file__).resolve().parents[4] / "crates" / "hcad_fast" / "Cargo.toml"


class HcadFastSmokeTests(SimpleTestCase):
    def test_hcad_fast_imports_and_reports_cargo_package_version(self) -> None:
        cargo_data = tomllib.loads(_CRATE_CARGO_TOML.read_text(encoding="utf-8"))
        expected_version = cargo_data["package"]["version"]

        module = importlib.import_module("hcad_fast")

        self.assertEqual(module.module_version(), expected_version)
