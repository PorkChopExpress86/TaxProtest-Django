"""Contract tests for scripts/check_runtime_imports.py, which CI runs in the production image."""

from __future__ import annotations

import importlib.util
import sys
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import SimpleTestCase

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_runtime_imports.py"
_spec = importlib.util.spec_from_file_location("check_runtime_imports", _SCRIPT)
assert _spec is not None and _spec.loader is not None
check_runtime_imports = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_runtime_imports)

# No such package exists, so importing one fails as it does for one only dev.txt installs.
MISSING = "package_only_the_dev_lock_has"


class RuntimeImportsCheckTests(SimpleTestCase):
    def run_check(self, files: dict[str, str]) -> tuple[int, str]:
        with TemporaryDirectory() as directory, redirect_stdout(StringIO()) as output:
            root = Path(directory)
            for name, source in {"taxprotest/__init__.py": "", **files}.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(source, encoding="utf-8")
            status = check_runtime_imports.main(root)
        return status, output.getvalue()

    def test_this_checkout_passes_in_the_dev_image(self):
        with redirect_stdout(StringIO()) as output:
            status = check_runtime_imports.main()

        self.assertEqual(status, 0, output.getvalue())

    def test_a_missing_package_fails_and_names_the_file_that_needs_it(self):
        for statement in (f"import {MISSING}.part", f"from {MISSING} import thing"):
            for source in (statement, f"def load():\n    {statement}\n"):
                with self.subTest(source=source):
                    status, output = self.run_check({"counties/harris/loader.py": source})

                    self.assertEqual(status, 1)
                    self.assertIn(MISSING, output)
                    self.assertIn("counties/harris/loader.py", output)

    def test_a_missing_package_that_no_import_names_fails(self):
        for module in ("lxml", "whitenoise", "gunicorn", "psycopg2", "pyogrio"):
            # None in sys.modules makes importing the module fail as if it were not installed.
            with self.subTest(module=module), patch.dict(sys.modules, {module: None}):
                status, output = self.run_check({"counties/harris/app.py": "import requests"})

                self.assertEqual(status, 1)
                self.assertIn(f"{module} (used by name)", output)

    def test_packages_only_tests_import_are_not_needed(self):
        status, output = self.run_check(
            {
                "counties/harris/app.py": "import json\nimport requests\nfrom . import models\n",
                "counties/harris/tests/test_app.py": f"import {MISSING}",
                "counties/harris/etl_pipeline/tests/helpers.py": f"import {MISSING}",
            }
        )

        self.assertEqual(status, 0, output)

    def test_a_checkout_without_code_fails(self):
        status, _output = self.run_check({})

        self.assertEqual(status, 1)
