"""Pure-Python reference oracle for Harris FixturesAggregator parity tests (ADR-0026).

Lives strictly under ``tests/`` so production code never falls back to Python.
"""

from __future__ import annotations

import csv
import math
from collections import defaultdict
from pathlib import Path


class PythonFixturesOracle:
    """Reference implementation matching the original Python FixturesAggregator."""

    BEDROOM_CODE = "RMB"
    FULL_BATH_CODE = "RMF"
    HALF_BATH_CODE = "RMH"
    STORIES_CODE = "STY"
    FIELD_CODES = {
        BEDROOM_CODE: "bedrooms",
        FULL_BATH_CODE: "full_baths",
        HALF_BATH_CODE: "half_baths",
        STORIES_CODE: "stories",
    }

    def __init__(self) -> None:
        self.fixtures_cache: dict[tuple[str, int], dict[str, float]] = {}
        self.fixture_fields: dict[tuple[str, int], frozenset[str]] = {}
        self.conflicting_fields: dict[tuple[str, int], frozenset[str]] = {}
        self.total_fixture_records = 0
        self.records_used = 0

    def load_fixtures_file(self, file_path: Path) -> None:
        self.fixtures_cache = {}
        self.fixture_fields = {}
        self.conflicting_fields = {}
        self.total_fixture_records = 0
        self.records_used = 0

        fixtures_data: defaultdict[tuple[str, int], dict[str, float]] = defaultdict(
            lambda: {"bedrooms": 0.0, "full_baths": 0.0, "half_baths": 0.0, "stories": 0.0}
        )
        fixture_fields: defaultdict[tuple[str, int], set[str]] = defaultdict(set)
        conflicting_fields: defaultdict[tuple[str, int], set[str]] = defaultdict(set)

        line_count = 0
        processed_count = 0

        try:
            with open(file_path, encoding="latin-1", newline="") as f:
                reader = csv.reader(f, delimiter="\t", quoting=csv.QUOTE_NONE)
                header = next(reader, [])
                field_positions = {name.strip().lower(): index for index, name in enumerate(header)}
                required_fields = ("acct", "bld_num", "type", "units")
                if any(field not in field_positions for field in required_fields):
                    return
                for parts in reader:
                    line_count += 1
                    try:
                        if len(parts) != len(header):
                            continue

                        account_num = parts[field_positions["acct"]].strip()
                        building_num = int(parts[field_positions["bld_num"]].strip())
                        fixture_type = parts[field_positions["type"]].strip()
                        units = float(parts[field_positions["units"]].strip())
                        if not math.isfinite(units):
                            raise ValueError(f"Non-finite fixture units: {units}")

                        room_field = self.FIELD_CODES.get(fixture_type)
                        if room_field is None:
                            continue

                        key = (account_num, building_num)
                        if room_field in fixture_fields[key] and (
                            fixtures_data[key][room_field] != units
                        ):
                            conflicting_fields[key].add(room_field)
                        fixtures_data[key][room_field] = units
                        fixture_fields[key].add(room_field)

                        processed_count += 1
                    except (ValueError, IndexError):
                        continue
        except FileNotFoundError:
            return

        for key, fields in conflicting_fields.items():
            for room_field in fields:
                fixtures_data[key][room_field] = 0.0
            fixture_fields[key] -= fields

        self.fixtures_cache = dict(fixtures_data)
        self.fixture_fields = {key: frozenset(fields) for key, fields in fixture_fields.items()}
        self.conflicting_fields = {
            key: frozenset(fields) for key, fields in conflicting_fields.items()
        }
        self.total_fixture_records = line_count
        self.records_used = processed_count

    def get_fixtures(self, account_number: str, building_number: int) -> dict[str, float]:
        key = (account_number, building_number)
        return self.fixtures_cache.get(
            key, {"bedrooms": 0.0, "full_baths": 0.0, "half_baths": 0.0, "stories": 0.0}
        )

    def get_bedroom_count(self, account_number: str, building_number: int) -> int:
        return int(self.get_fixtures(account_number, building_number)["bedrooms"])

    def get_bathroom_count(self, account_number: str, building_number: int) -> float:
        conflicting = self.conflicting_fields.get((account_number, building_number), frozenset())
        if {"full_baths", "half_baths"} & conflicting:
            return 0.0
        fixtures = self.get_fixtures(account_number, building_number)
        return fixtures["full_baths"] + (fixtures["half_baths"] * 0.5)

    def clear_cache(self) -> None:
        self.fixtures_cache.clear()

    def get_stats(self) -> dict[str, int]:
        if not self.fixtures_cache:
            return {
                "total_buildings": 0,
                "with_bedrooms": 0,
                "with_bathrooms": 0,
                "with_both": 0,
                "with_stories": 0,
            }

        with_bedrooms = sum(1 for f in self.fixtures_cache.values() if f["bedrooms"] > 0)
        with_full_baths = sum(1 for f in self.fixtures_cache.values() if f["full_baths"] > 0)
        with_half_baths = sum(1 for f in self.fixtures_cache.values() if f["half_baths"] > 0)
        with_bathrooms = sum(
            1 for f in self.fixtures_cache.values() if f["full_baths"] > 0 or f["half_baths"] > 0
        )
        with_both = sum(
            1
            for f in self.fixtures_cache.values()
            if f["bedrooms"] > 0 and (f["full_baths"] > 0 or f["half_baths"] > 0)
        )

        with_stories = sum(1 for f in self.fixtures_cache.values() if f["stories"] > 0)

        return {
            "total_buildings": len(self.fixtures_cache),
            "with_bedrooms": with_bedrooms,
            "with_full_baths": with_full_baths,
            "with_half_baths": with_half_baths,
            "with_bathrooms": with_bathrooms,
            "with_both": with_both,
            "with_stories": with_stories,
        }
