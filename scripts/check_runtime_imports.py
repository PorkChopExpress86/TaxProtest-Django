"""Import every third-party module the application names, to prove the image has them.

CI runs this in the production image. A package listed only in ``requirements/dev.in`` passes
the test suite, which runs in the development image, and would break production. ``pip check``
and ``manage.py check`` miss it when the import is inside a function.
"""

from __future__ import annotations

import ast
import importlib
import os
import sys
from pathlib import Path

import django

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ("counties", "taxprotest")
# Used by name only, so no import statement leads here: BeautifulSoup and geopandas pick lxml
# and pyogrio, Django picks psycopg2 and whitenoise, and the entrypoint starts gunicorn.
USED_BY_NAME = ("lxml", "whitenoise", "gunicorn", "psycopg2", "pyogrio")


def _is_test(path: Path) -> bool:
    return "tests" in path.parts or path.name.startswith("test_") or path.name == "conftest.py"


def third_party_modules(root: Path) -> dict[str, str]:
    """Each third-party module that non-test code imports, with the first place that does."""
    modules: dict[str, str] = {}
    for package in PACKAGES:
        for path in sorted((root / package).rglob("*.py")):
            relative = path.relative_to(root)
            if _is_test(relative):
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    names = [node.module]
                else:
                    continue
                for name in names:
                    top = name.partition(".")[0]
                    if top not in sys.stdlib_module_names and top not in PACKAGES:
                        modules.setdefault(name, f"{relative.as_posix()}:{node.lineno}")
    return modules


def main(root: Path = ROOT) -> int:
    named = third_party_modules(root)
    if not named:
        print(f"No third-party import found under {root}; the check would prove nothing.")
        return 1

    needed = {**dict.fromkeys(USED_BY_NAME, "used by name"), **named}
    failed = 0
    for module, place in needed.items():
        try:
            importlib.import_module(module)
        except Exception as error:
            failed += 1
            print(f"{module} ({place}): {type(error).__name__}: {error}")
    if failed:
        print(f"{failed} modules cannot be imported. A package the application needs belongs in")
        print("requirements/runtime.in, not dev.in; then run scripts/dc scripts/lock-requirements.")
        return 1
    print(f"All {len(needed)} third-party modules can be imported.")
    return 0


if __name__ == "__main__":
    # Some Django modules read the settings or the models when they are imported.
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "taxprotest.settings")
    sys.path.insert(0, str(ROOT))
    django.setup()
    raise SystemExit(main())
