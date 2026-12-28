"""
Fixtures aggregator for bedroom and bathroom counts, story heights and conditions.

Delegates streaming ``fixtures.txt`` and ``structural_elem1.txt`` parsing and
aggregation to the mandatory ``hcad_fast`` Rust PyO3 extension (ADR-0026). There is
no silent Python fallback. ``tests/test_fixtures_aggregator.py`` holds the expected
tables as literals.
"""

from __future__ import annotations

import logging
from pathlib import Path

import hcad_fast

logger = logging.getLogger(__name__)


class FixturesAggregator:
    """Aggregates fixture data for buildings using ``hcad_fast.FixturesTable``."""

    def __init__(self) -> None:
        self._table: hcad_fast.FixturesTable = hcad_fast.FixturesTable.empty()
        self._fixtures_cache: dict[tuple[str, int], dict[str, float]] | None = None
        self._fixture_fields: dict[tuple[str, int], frozenset[str]] | None = None
        self._conflicting_fields: dict[tuple[str, int], frozenset[str]] | None = None

    def _reset_lazy_caches(self) -> None:
        self._fixtures_cache = None
        self._fixture_fields = None
        self._conflicting_fields = None

    @property
    def table(self) -> hcad_fast.FixturesTable:
        """Return the underlying Rust table for direct consumption by ``hcad_fast``."""
        return self._table

    @property
    def total_fixture_records(self) -> int:
        return self._table.total_fixture_records

    @property
    def records_used(self) -> int:
        return self._table.records_used

    @property
    def building_count(self) -> int:
        return self._table.building_count

    @property
    def conflict_building_count(self) -> int:
        return self._table.conflict_building_count

    @property
    def conflict_field_count(self) -> int:
        return self._table.conflict_field_count

    @property
    def fixtures_cache(self) -> dict[tuple[str, int], dict[str, float]]:
        """Lazily materialized Python dict view (avoid calling on the hot ETL path)."""
        if self._fixtures_cache is None:
            self._fixtures_cache = self._table.to_fixtures_cache()
        return self._fixtures_cache

    @property
    def fixture_fields(self) -> dict[tuple[str, int], frozenset[str]]:
        """Lazily materialized present-fields view (excludes conflicting fields)."""
        if self._fixture_fields is None:
            self._fixture_fields = self._table.to_fixture_fields()
        return self._fixture_fields

    @property
    def conflicting_fields(self) -> dict[tuple[str, int], frozenset[str]]:
        """Lazily materialized conflicting-fields view."""
        if self._conflicting_fields is None:
            self._conflicting_fields = self._table.to_conflicting_fields()
        return self._conflicting_fields

    def load_fixtures_file(self, file_path: Path, structural_elements: Path | None = None) -> None:
        """Load and aggregate fixtures from ``fixtures.txt`` via ``hcad_fast``.

        ``structural_elements`` is HCAD's ``structural_elem1.txt``, which has the conditions.
        """
        logger.info(f"Loading fixtures from {file_path}")
        self._table = hcad_fast.FixturesTable.empty()
        self._reset_lazy_caches()

        try:
            table = hcad_fast.load_fixtures_file(
                str(file_path), str(structural_elements) if structural_elements else None
            )
        except FileNotFoundError as exc:
            # Either file can be the missing one; the error names the file of conditions.
            logger.warning(f"Fixtures not loaded from {file_path}: {exc}")
            return

        # Kept when it lacks columns, so that source validation sees the flag and the import stops.
        self._table = table
        if table.missing_required_columns:
            logger.warning("Fixtures file has no usable columns: %s", file_path)
            return

        logger.info(
            f"Loaded fixtures for {table.building_count:,} buildings "
            f"from {table.total_fixture_records:,} lines "
            f"({table.records_used:,} bedroom/bathroom/stories records)"
        )

    def get_fixtures(self, account_number: str, building_number: int) -> dict[str, float]:
        """Get aggregated fixtures for a specific building (0.0 if not found)."""
        return self._table.get_fixtures(account_number, building_number)

    def get_condition(self, account_number: str, building_number: int) -> str:
        """Get HCAD's word for a building's physical condition, or "" when it is unknown."""
        return self._table.get_condition(account_number, building_number)

    def get_bedroom_count(self, account_number: str, building_number: int) -> int:
        """Get bedroom count for a building."""
        return self._table.get_bedroom_count(account_number, building_number)

    def get_bathroom_count(self, account_number: str, building_number: int) -> float:
        """Get total bathroom count, or 0.0 (unknown) when either count conflicts."""
        return self._table.get_bathroom_count(account_number, building_number)

    def clear_cache(self) -> None:
        """Clear the fixtures table and any lazily materialized views."""
        self._table = hcad_fast.FixturesTable.empty()
        self._reset_lazy_caches()
        logger.info("Fixtures cache cleared")

    def get_stats(self) -> dict[str, int]:
        """Get statistics about loaded fixtures."""
        return self._table.get_stats()
