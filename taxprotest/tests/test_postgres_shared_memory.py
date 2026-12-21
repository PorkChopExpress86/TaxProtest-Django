"""PostgreSQL's /dev/shm holds the parallel hash tables its work_mem allows.

A parallel hash join keeps its hash table in dynamic shared memory under /dev/shm. Docker
gives a container 64 MB there by default. Each participant (the leader and its workers) may
use ``work_mem * hash_mem_multiplier``, so with ``work_mem=32MB`` one full-table join in the
Harris completeness check asked for more than 64 MB and failed with "could not resize
shared memory segment ... No space left on device". ``shm_size`` must hold several such
joins at once, so that a later ``work_mem`` raise cannot silently outgrow it.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml
from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "docker-compose.yml"
PRODUCTION_COMPOSE = ROOT / "docker-compose.prod.yml"

# PostgreSQL 15 defaults; the compose command overrides neither.
HASH_MEM_MULTIPLIER = 2
MAX_PARALLEL_WORKERS_PER_GATHER = 2
# Full-table parallel hash joins that may run at once: an import's completeness check, a
# candidate's coverage comparison, and web or admin reads beside them.
CONCURRENT_PARALLEL_HASH_JOINS = 4

_UNITS = {"kb": 1024, "mb": 1024**2, "gb": 1024**3}


def _bytes(size: str) -> int:
    match = re.fullmatch(r"(\d+)\s*([kmg])b?", size.strip().lower())
    if match is None:
        raise ValueError(f"Unreadable size {size!r}")
    number, unit = match.groups()
    return int(number) * _UNITS[f"{unit}b"]


class PostgresSharedMemoryTests(SimpleTestCase):
    def postgres(self) -> dict:
        return yaml.safe_load(COMPOSE.read_text())["services"]["postgres"]

    def work_mem(self) -> int:
        settings = dict(
            argument.split("=", 1) for argument in self.postgres()["command"] if "=" in argument
        )
        return _bytes(settings["work_mem"])

    def test_shared_memory_holds_several_parallel_hash_joins(self):
        per_join = self.work_mem() * HASH_MEM_MULTIPLIER * (MAX_PARALLEL_WORKERS_PER_GATHER + 1)

        self.assertIn("shm_size", self.postgres())
        self.assertGreaterEqual(
            _bytes(str(self.postgres()["shm_size"])), per_join * CONCURRENT_PARALLEL_HASH_JOINS
        )

    def test_production_keeps_the_base_shared_memory_size(self):
        # docker-compose.prod.yml layers on the base file; it must not shrink /dev/shm.
        self.assertNotIn("shm_size", PRODUCTION_COMPOSE.read_text())

    def test_size_reader(self):
        self.assertEqual(
            [_bytes(size) for size in ("64m", "32MB", "1g", "1gb", "512 kb")],
            [64 * 1024**2, 32 * 1024**2, 1024**3, 1024**3, 512 * 1024],
        )
