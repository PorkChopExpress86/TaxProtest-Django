"""Boundary guard: shared lifecycle code names no county and production code imports no tests.

It also requires recorded import sources to come in a deterministic order: a directory
listing passed to ``record_sources`` goes through ``sorted``. A candidate's bindings hash
its sources and its operation's evidence in recorded order (ADR-0024), and for every other
import the order keeps the recorded sources identical across machines.

Shared Import operation, candidate lifecycle, review, recovery, retention and writer code
reads county facts only through the County registration (ADR-0018, ADR-0022). This one
module scans those files for county names and bare candidate-state or operation-status
strings, against one exact allow-list, and scans all of ``counties/common`` outside its
tests for county imports.

It also keeps Candidate transitions in one place: only the Candidate transition owner
writes Candidate state, and a candidate's staged schema is dropped only by that owner,
source retention's sweep, and the benchmark harness (#190, #193).
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

from django.test import SimpleTestCase

from counties.common.county_registry import registered_slugs
from counties.common.import_states import CandidateState, LegacyOperationStatus, OperationStatus
from counties.common.tests.fake_county import FAKE_COUNTY

ROOT = Path(__file__).resolve().parents[3]
COMMON = ROOT / "counties" / "common"
PRODUCTION_PACKAGES = ("counties", "taxprotest")

# check_deployment_readiness.py is not scanned: its core-table list is a small static
# list maintained explicitly for each registered county (ADR-0022).
SHARED_MODULES = (
    *sorted(COMMON.glob("import_*.py")),
    *sorted(COMMON.glob("candidate_*.py")),
    COMMON / "county_registry.py",
    COMMON / "admin.py",
    COMMON / "benchmarking.py",
    COMMON / "first_load.py",
    COMMON / "management" / "commands" / "cleanup_import_sources.py",
    COMMON / "management" / "commands" / "run_first_load.py",
    COMMON / "management" / "commands" / "show_import_sources.py",
)

# Source abbreviations used for county identifiers; the fake third county's slug is
# included so no shared file can be edited to make the fake county work.
COUNTY_ALIASES = ("hcad", "bcad", "brazoria_cad")

VOCABULARIES = (OperationStatus, LegacyOperationStatus, CandidateState)
STATUS_VOCABULARY = frozenset(member.value for vocabulary in VOCABULARIES for member in vocabulary)
VOCABULARY_CLASSES = frozenset(vocabulary.__name__ for vocabulary in VOCABULARIES)

# The one allow-list: (module, literal) -> occurrences. It must match exactly, so a new
# leak fails and so does a stale entry once its literal is removed.
ALLOWED: dict[tuple[str, str], int] = {
    # Not statuses: the candidate port's question names.
    ("county_registry.py", "published"): 1,
    # Not statuses: a persisted evidence key (ADR-0024), written and read.
    ("candidate_lifecycle.py", "already_applied"): 1,
    ("import_disposition.py", "already_applied"): 1,
    # Not statuses: ImportAuditEntry.result values of publication, supersession, a
    # rejected review attempt, writer recovery and source cleanup, a separate vocabulary.
    ("candidate_lifecycle.py", "published"): 1,
    ("import_recovery.py", "published"): 1,
    ("candidate_transitions.py", "superseded"): 1,
    ("import_retention.py", "running"): 1,
    ("import_retention.py", "completed"): 1,
    ("import_retention.py", "completed_with_warnings"): 1,
    ("import_review.py", "rejected"): 1,
    ("import_writers.py", "rejected"): 1,
    # Not statuses: a per-source or per-directory cleanup result.
    ("import_retention.py", "failed"): 3,
}


def _relative(path: Path) -> str:
    return path.relative_to(COMMON).as_posix()


def county_name_pattern() -> re.Pattern[str]:
    names = (*registered_slugs(), *COUNTY_ALIASES, FAKE_COUNTY)
    return re.compile("|".join(re.escape(name) for name in names), re.IGNORECASE)


def county_names(source: str) -> list[str]:
    """Every county name in the source text, including comments and identifiers."""
    return county_name_pattern().findall(source)


def imported_modules(source: str) -> set[str]:
    modules: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            modules.add(node.module)
    return modules


def names_imported_from(source: str, module: str) -> set[str]:
    """Names a ``from <module> import ...`` statement brings in, wherever it appears."""
    return {
        alias.name
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ImportFrom) and node.module == module
        for alias in node.names
    }


def county_imports(source: str) -> list[str]:
    """Imports of any ``counties`` package other than ``counties.common``."""
    return sorted(
        module
        for module in imported_modules(source)
        if module.split(".")[0] == "counties" and module.split(".")[:2] != ["counties", "common"]
    )


def bare_status_strings(source: str) -> list[str]:
    """String literals spelling a status, outside the shared vocabulary definitions."""
    tree = ast.parse(source)
    vocabulary_definition = {
        id(node)
        for cls in ast.walk(tree)
        if isinstance(cls, ast.ClassDef) and cls.name in VOCABULARY_CLASSES
        for node in ast.walk(cls)
    }
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value in STATUS_VOCABULARY
        and id(node) not in vocabulary_definition
    ]


DIRECTORY_LISTINGS = frozenset({"glob", "rglob", "iterdir", "listdir", "scandir", "walk"})


def _unsorted_listing(expression: ast.AST) -> bool:
    """True when the expression holds a directory listing that no ``sorted(...)`` wraps."""
    if (
        isinstance(expression, ast.Call)
        and isinstance(expression.func, ast.Name)
        and expression.func.id == "sorted"
    ):
        return False
    if (
        isinstance(expression, ast.Call)
        and isinstance(expression.func, ast.Attribute)
        and expression.func.attr in DIRECTORY_LISTINGS
    ):
        return True
    return any(_unsorted_listing(child) for child in ast.iter_child_nodes(expression))


FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)


def _scope_nodes(scope: ast.AST) -> Iterator[ast.AST]:
    """Nodes in the scope's own body, not those of the functions defined inside it."""
    pending = list(ast.iter_child_nodes(scope))
    while pending:
        node = pending.pop()
        yield node
        if not isinstance(node, FUNCTION_NODES):
            pending.extend(ast.iter_child_nodes(node))


def unsorted_recorded_listings(source: str) -> list[int]:
    """Lines of ``record_sources`` calls whose paths are an unsorted directory listing.

    A paths argument named by a local variable is followed to that variable's
    assignments, ``+=``, ``.extend`` and ``.append`` calls in the same function. It is
    not followed into a variable of an enclosing function or the module, through an
    alias, nor through a ``for`` loop over a listing. A listing sorted only after it is
    collected still counts as unsorted: sort it where it is listed.
    """
    lines: list[int] = []
    for function in ast.walk(ast.parse(source)):
        if not isinstance(function, (*FUNCTION_NODES, ast.Module)):
            continue
        assigned: dict[str, list[ast.AST]] = {}
        for node in _scope_nodes(function):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        assigned.setdefault(target.id, []).append(node.value)
            elif (
                isinstance(node, (ast.AugAssign, ast.AnnAssign))
                and isinstance(node.target, ast.Name)
                and node.value is not None
            ):
                assigned.setdefault(node.target.id, []).append(node.value)
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("extend", "append")
                and isinstance(node.func.value, ast.Name)
                and node.args
            ):
                assigned.setdefault(node.func.value.id, []).append(node.args[0])
        for call in _scope_nodes(function):
            if not (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Name)
                and call.func.id == "record_sources"
            ):
                continue
            paths = call.args[1] if len(call.args) > 1 else None
            for keyword in call.keywords:
                if keyword.arg == "paths":
                    paths = keyword.value
            if paths is None:
                continue
            candidates = assigned.get(paths.id, []) if isinstance(paths, ast.Name) else [paths]
            if any(_unsorted_listing(candidate) for candidate in candidates):
                lines.append(call.lineno)
    return sorted(set(lines))


# Query methods that write rows; ``state`` passed to one of them writes Candidate state.
# The query's receiver is not followed, so one held in a variable is caught too.
WRITE_METHODS = frozenset(
    {"update", "create", "get_or_create", "update_or_create", "bulk_create", "bulk_update"}
)


def _names_state(node: ast.AST) -> bool:
    """True when a dict key or listed field among the node's own values is ``"state"``."""
    values: list[ast.AST | None] = []
    if isinstance(node, ast.Dict):
        values = list(node.keys)
    elif isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        values = list(node.elts)
    return any(isinstance(value, ast.Constant) and value.value == "state" for value in values)


def _writes_state(call: ast.Call) -> bool:
    return any(keyword.arg == "state" for keyword in call.keywords) or any(
        _names_state(value) for value in (*call.args, *(kw.value for kw in call.keywords))
    )


def candidate_state_writes(source: str) -> list[int]:
    """Lines that write Candidate state.

    Found: an assignment to any ``.state`` attribute, ``setattr(..., "state", ...)``,
    ``state`` given to ``ImportCandidate(...)`` or to any receiver's query write method
    (as a keyword, a ``defaults`` key or a listed field), and a ``save`` whose
    ``update_fields`` names ``state``. Reads, filters, and other models' fields such as
    an Import operation's ``status`` are not writes.
    """
    lines: list[int] = []
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.Attribute)
            and node.attr == "state"
            and isinstance(node.ctx, ast.Store)
        ):
            lines.append(node.lineno)
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id == "setattr":
                if len(node.args) > 1 and isinstance(node.args[1], ast.Constant):
                    if node.args[1].value == "state":
                        lines.append(node.lineno)
            elif isinstance(func, ast.Name) and func.id == "ImportCandidate":
                if _writes_state(node):
                    lines.append(node.lineno)
            elif isinstance(func, ast.Attribute) and func.attr in WRITE_METHODS:
                if _writes_state(node):
                    lines.append(node.lineno)
            elif isinstance(func, ast.Attribute) and func.attr == "save":
                if any(
                    keyword.arg == "update_fields" and _names_state(keyword.value)
                    for keyword in node.keywords
                ):
                    lines.append(node.lineno)
    return sorted(set(lines))


def local_names(tree: ast.AST, name: str) -> set[str]:
    """``name`` and every alias a ``from ... import name as alias`` gives it, wherever it is."""
    return {name} | {
        alias.asname
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if alias.name == name and alias.asname
    }


def calls_by_function(source: str, name: str) -> list[tuple[str, int]]:
    """(innermost enclosing function, line) of every call of ``name``.

    A plain call matches ``name`` or a name it was imported as; a dotted call matches
    ``name`` as the attribute.
    """
    tree = ast.parse(source)
    plain = local_names(tree, name)
    found: list[tuple[str, int]] = []

    def visit(node: ast.AST, function: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Call):
                callee = child.func
                if (isinstance(callee, ast.Name) and callee.id in plain) or (
                    isinstance(callee, ast.Attribute) and callee.attr == name
                ):
                    found.append((function, child.lineno))
            visit(child, child.name if isinstance(child, FUNCTION_NODES) else function)

    visit(tree, "<module>")
    return sorted(found, key=lambda item: item[1])


def _is_test_path(path: Path) -> bool:
    return "tests" in path.parts or path.name.startswith("test_")


def _production_modules() -> Iterator[tuple[str, str]]:
    """(path relative to the repository, source) of every production module."""
    for package in PRODUCTION_PACKAGES:
        for path in sorted((ROOT / package).rglob("*.py")):
            relative = path.relative_to(ROOT)
            if _is_test_path(relative) or "migrations" in relative.parts:
                continue
            yield relative.as_posix(), path.read_text(encoding="utf-8")


# The Candidate transition owner: the only module that writes Candidate state.
TRANSITION_OWNER = "counties/common/candidate_transitions.py"

# Who may drop a candidate's staged schema, by function; None allows the whole module.
# The fenced drop is the owner's, apart from source retention's sweep of schemas that
# candidates retired by earlier releases left behind. Its unfenced primitive runs only
# inside the fenced drop and in the benchmark harness, which holds no county writer.
SCHEMA_DROPS: dict[str, dict[str, frozenset[str] | None]] = {
    "drop_candidate_schema": {
        TRANSITION_OWNER: None,
        "counties/common/import_retention.py": frozenset({"cleanup_sources"}),
    },
    "drop_candidate_schema_unfenced": {
        "counties/common/candidate_staging.py": frozenset({"drop_candidate_schema"}),
        "counties/common/benchmarking.py": frozenset({"_discard_candidate"}),
    },
}


def _is_test_module(module: str) -> bool:
    parts = module.split(".")
    return "tests" in parts or any(part.startswith("test_") for part in parts)


class BoundaryScannerTests(SimpleTestCase):
    """The scanners catch the leaks the guard exists to stop."""

    def test_county_names_are_found_in_literals_comments_and_identifiers(self):
        source = 'LOCK = {"harris": 1}  # Brazos too\nbcad_root = None\ntravis_key = 2\n'

        self.assertEqual(county_names(source), ["harris", "Brazos", "bcad", "travis"])

    def test_county_imports_are_found_wherever_they_appear(self):
        source = (
            "from counties.common.models import ImportOperation\n"
            "import counties.harris.models\n"
            "def run():\n"
            "    from counties.brazos.candidate import BrazosCandidatePort\n"
        )

        self.assertEqual(
            county_imports(source), ["counties.brazos.candidate", "counties.harris.models"]
        )

    def test_bare_status_strings_are_found_outside_the_vocabulary_definition(self):
        source = (
            "class OperationStatus(StrEnum):\n"
            '    FAILED = "failed"\n'
            "class CandidateState(StrEnum):\n"
            '    PREPARED = "prepared"\n'
            "class LegacyOperationStatus(StrEnum):\n"
            '    VALIDATED = "validated"\n'
            'candidate.state = "awaiting_review"\n'
            'filter(status__in=("validated", OperationStatus.FAILED))\n'
            'reason = "awaiting review is fine as prose"\n'
        )

        self.assertEqual(bare_status_strings(source), ["awaiting_review", "validated"])

    def test_unsorted_directory_listings_passed_to_record_sources_are_found(self):
        source = (
            "def unsorted(operation, root):\n"
            '    record_sources(operation, list(root.glob("*")))\n'
            "def unsorted_variable(operation, layer):\n"
            '    paths = list(layer.rglob("*"))\n'
            "    record_sources(operation, paths, source_id=1)\n"
            "def unsorted_keyword(operation, root):\n"
            "    record_sources(operation, paths=[*root.iterdir()])\n"
            "def sorted_listing(operation, root):\n"
            '    record_sources(operation, sorted(root.glob("*.txt")))\n'
            "def explicit_list(operation, archive, paths):\n"
            "    record_sources(operation, [archive, *paths])\n"
        )

        self.assertEqual(unsorted_recorded_listings(source), [2, 5, 7])

    def test_a_variable_is_followed_only_within_its_own_function(self):
        source = (
            "def recorded(operation, root):\n"
            '    paths = sorted(root.glob("*"))\n'
            "    record_sources(operation, paths)\n"
            "def unrelated(root):\n"
            '    paths = list(root.glob("*"))\n'
            "    return len(paths)\n"
        )

        self.assertEqual(unsorted_recorded_listings(source), [])

    def test_a_variable_is_not_followed_into_or_out_of_a_nested_function(self):
        source = (
            "def outer(operation, root):\n"
            '    paths = sorted(root.glob("*"))\n'
            "    def helper():\n"
            '        paths = list(root.glob("*"))\n'
            "        return paths\n"
            "    record_sources(operation, paths)\n"
            "def enclosing(operation, root):\n"
            '    paths = list(root.glob("*"))\n'
            "    def inner(paths):\n"
            "        record_sources(operation, paths)\n"
            "    return inner\n"
        )

        self.assertEqual(unsorted_recorded_listings(source), [])

    def test_listings_added_to_a_variable_after_it_is_assigned_are_found(self):
        source = (
            "def augmented(operation, root):\n"
            "    paths = []\n"
            '    paths += list(root.glob("*"))\n'
            "    record_sources(operation, paths)\n"
            "def extended(operation, root):\n"
            "    paths = []\n"
            "    paths.extend(root.iterdir())\n"
            "    record_sources(operation, paths)\n"
            "def sorted_addition(operation, root):\n"
            '    paths = [root / "archive.zip"]\n'
            '    paths += sorted(root.glob("*"))\n'
            "    record_sources(operation, paths)\n"
        )

        self.assertEqual(unsorted_recorded_listings(source), [4, 8])

    def test_a_listing_entry_appended_to_a_variable_is_found(self):
        source = (
            "def appended(operation, root):\n"
            "    paths = []\n"
            '    paths.append(next(root.glob("*.shp")))\n'
            "    record_sources(operation, paths)\n"
            "def sorted_entry(operation, root):\n"
            "    paths = []\n"
            '    paths.append(sorted(root.glob("*.shp"))[0])\n'
            "    record_sources(operation, paths)\n"
        )

        self.assertEqual(unsorted_recorded_listings(source), [4])

    def test_an_annotated_variable_is_followed_like_a_plain_one(self):
        source = (
            "def annotated(operation, root):\n"
            '    paths: list[Path] = list(root.glob("*"))\n'
            "    record_sources(operation, paths)\n"
            "def declared_only(operation, root):\n"
            "    paths: list[Path]\n"
            "    record_sources(operation, paths)\n"
        )

        self.assertEqual(unsorted_recorded_listings(source), [3])

    def test_candidate_state_writes_are_found_however_they_are_spelled(self):
        source = (
            "candidate.state = CandidateState.BLOCKED\n"
            "previous.state: str = decision\n"
            "setattr(candidate, 'state', decision)\n"
            "ImportCandidate.objects.filter(pk=pk).update(state=decision, evidence={})\n"
            "ImportCandidate.objects.create(county=county, state=CandidateState.PREPARED)\n"
            "ImportCandidate.objects.update_or_create(pk=pk, defaults={'state': decision})\n"
            "ImportCandidate.objects.bulk_update(candidates, ['state'])\n"
            "ImportCandidate.objects.bulk_create([ImportCandidate(state=decision)])\n"
            "candidate.save(update_fields=['state', 'rejected_at'])\n"
            "abandoned.filter(pk=pk).update(state=CandidateState.BLOCKED)\n"
        )

        self.assertEqual(candidate_state_writes(source), [1, 2, 3, 4, 5, 6, 7, 8, 9, 10])

    def test_reads_filters_and_other_state_are_not_candidate_state_writes(self):
        source = (
            "if candidate.state == CandidateState.BLOCKED:\n"
            "    status = operation_status_for(candidate.state)\n"
            "ImportCandidate.objects.filter(state=CandidateState.PUBLISHED).exists()\n"
            "ImportCandidate.objects.select_for_update().filter(state=decision).first()\n"
            "rows = ImportCandidate.objects.filter(state__in=retired).update(evidence={})\n"
            "label = result.state\n"
            "task.update_state(state='SUCCESS', meta={})\n"
            "operation.status = OperationStatus.FAILED\n"
            "operation.save(update_fields=['status', 'evidence'])\n"
            "ImportOperation.objects.filter(pk=pk).update(status='failed')\n"
            "state = 'removed'\n"
            "candidate.save()\n"
        )

        self.assertEqual(candidate_state_writes(source), [])

    def test_calls_are_found_with_their_innermost_enclosing_function(self):
        source = (
            "drop_candidate_schema(candidate)\n"
            "def sweep():\n"
            "    staging.drop_candidate_schema(candidate)\n"
            "    def nested():\n"
            "        drop_candidate_schema(candidate)\n"
            "    return drop_candidate_schema_unfenced(candidate)\n"
            "from counties.common.candidate_staging import drop_candidate_schema\n"
            "callback = drop_candidate_schema\n"
        )

        self.assertEqual(
            calls_by_function(source, "drop_candidate_schema"),
            [("<module>", 1), ("sweep", 3), ("nested", 5)],
        )

    def test_calls_through_an_imported_alias_are_found(self):
        source = (
            "def sweep(candidate, cursor):\n"
            "    from counties.common.candidate_staging import drop_candidate_schema as drop\n"
            "    drop(candidate)\n"
            "    cursor.drop(candidate)\n"
            "def relative(candidate):\n"
            "    from .candidate_staging import drop_candidate_schema as retire\n"
            "    retire(candidate)\n"
        )

        self.assertEqual(
            calls_by_function(source, "drop_candidate_schema"),
            [("sweep", 3), ("relative", 7)],
        )


class SharedLifecycleBoundaryTests(SimpleTestCase):
    def test_shared_lifecycle_modules_name_no_county(self):
        for module in SHARED_MODULES:
            with self.subTest(module=_relative(module)):
                self.assertEqual(county_names(module.read_text(encoding="utf-8")), [])

    def test_shared_modules_import_no_county_package(self):
        offenders = [
            f"{_relative(path)}: {module}"
            for path in sorted(COMMON.rglob("*.py"))
            if not _is_test_path(path.relative_to(ROOT))
            for module in county_imports(path.read_text(encoding="utf-8"))
        ]
        self.assertEqual(offenders, [])

    def test_bare_status_strings_are_exactly_the_allow_list(self):
        found = Counter(
            (_relative(module), literal)
            for module in SHARED_MODULES
            for literal in bare_status_strings(module.read_text(encoding="utf-8"))
        )

        self.assertEqual(dict(found), ALLOWED)


class ProductionImportBoundaryTests(SimpleTestCase):
    def test_no_production_module_imports_a_test_module(self):
        offenders = [
            f"{path.relative_to(ROOT).as_posix()}: {module}"
            for package in PRODUCTION_PACKAGES
            for path in sorted((ROOT / package).rglob("*.py"))
            if not _is_test_path(path.relative_to(ROOT))
            for module in sorted(imported_modules(path.read_text(encoding="utf-8")))
            if _is_test_module(module)
        ]
        self.assertEqual(offenders, [])


class RecordedSourceOrderTests(SimpleTestCase):
    def test_recorded_directory_listings_are_sorted(self):
        offenders = [
            f"{path.relative_to(ROOT).as_posix()}:{line}"
            for package in PRODUCTION_PACKAGES
            for path in sorted((ROOT / package).rglob("*.py"))
            if not _is_test_path(path.relative_to(ROOT))
            for line in unsorted_recorded_listings(path.read_text(encoding="utf-8"))
        ]
        self.assertEqual(offenders, [])


class CandidateTransitionOwnerTests(SimpleTestCase):
    """Candidate state has one writer, and retiring a candidate drops its schema there."""

    def test_only_the_transition_owner_writes_candidate_state(self):
        writes = {path: candidate_state_writes(source) for path, source in _production_modules()}

        self.assertTrue(writes[TRANSITION_OWNER])
        offenders = [
            f"{path}:{line}"
            for path, lines in writes.items()
            if path != TRANSITION_OWNER
            for line in lines
        ]
        self.assertEqual(offenders, [])

    def test_candidate_schemas_are_dropped_only_where_allowed(self):
        offenders = [
            f"{path}:{line} {function} calls {name}"
            for path, source in _production_modules()
            for name, allowed in SCHEMA_DROPS.items()
            for function, line in calls_by_function(source, name)
            if path not in allowed or (allowed[path] is not None and function not in allowed[path])
        ]

        self.assertEqual(offenders, [])
