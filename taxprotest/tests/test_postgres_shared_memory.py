"""PostgreSQL's /dev/shm holds the parallel hash tables its settings allow.

A parallel hash join keeps its hash table in dynamic shared memory under /dev/shm. Docker
gives a container 64 MB there by default. Each participant (the leader and its workers) may
use ``work_mem * hash_mem_multiplier``, so with ``work_mem=32MB`` one full-table join in the
Harris completeness check asked for more than 64 MB and failed with "could not resize
shared memory segment ... No space left on device". ``shm_size`` must hold several such
joins at once, so that a later raise of any of those settings cannot silently outgrow it.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path

import yaml
from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "docker-compose.yml"
PRODUCTION_COMPOSE = ROOT / "docker-compose.prod.yml"

# PostgreSQL 15 defaults, used when the compose command does not set them.
POSTGRES_DEFAULTS = {
    "work_mem": "4MB",
    "hash_mem_multiplier": "2.0",
    "max_parallel_workers_per_gather": "2",
}
# Full-table parallel hash joins that may run at once: an import's completeness check, a
# candidate's coverage comparison, and web or admin reads beside them.
CONCURRENT_PARALLEL_HASH_JOINS = 4

_UNITS = {"": 1, "b": 1, "k": 1024, "m": 1024**2, "g": 1024**3}


def _bytes(size: str | int, *, bare_unit: int = 1) -> int:
    """A size such as ``1gb``, ``32MB`` or ``512 kb``; a bare number counts ``bare_unit``s."""
    match = re.fullmatch(r"(\d+)\s*([kmg]?)b?", str(size).strip().lower())
    if match is None:
        raise ValueError(f"Unreadable size {size!r}")
    number, unit = match.groups()
    return int(number) * (_UNITS[unit] if unit else bare_unit)


def _settings(command: str | list[str]) -> dict[str, str]:
    """The ``-c name=value`` and ``--name=value`` settings of a postgres command line."""
    arguments = shlex.split(command) if isinstance(command, str) else list(command)
    settings = dict(POSTGRES_DEFAULTS)
    for argument in arguments:
        name, separator, value = argument.lstrip("-").partition("=")
        if separator:
            settings[name.replace("-", "_")] = value
    return settings


class _ComposeLoader(yaml.SafeLoader):
    """Reads Compose's ``!override`` and ``!reset`` merge tags as plain values."""


def _merge_tag(loader: yaml.SafeLoader, node: yaml.Node):
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node)
    return loader.construct_scalar(node)  # type: ignore[arg-type]


for _tag in ("!override", "!reset"):
    _ComposeLoader.add_constructor(_tag, _merge_tag)


def _postgres(path: Path) -> dict:
    return yaml.load(path.read_text(), Loader=_ComposeLoader)["services"]["postgres"]


class PostgresSharedMemoryTests(SimpleTestCase):
    def test_shared_memory_holds_several_parallel_hash_joins(self):
        postgres = _postgres(COMPOSE)
        settings = _settings(postgres["command"])
        # work_mem with no unit is in kB; shm_size with no unit is in bytes.
        per_participant = _bytes(settings["work_mem"], bare_unit=1024) * float(
            settings["hash_mem_multiplier"]
        )
        per_join = per_participant * (int(settings["max_parallel_workers_per_gather"]) + 1)

        self.assertIn("shm_size", postgres)
        self.assertGreaterEqual(
            _bytes(postgres["shm_size"]), per_join * CONCURRENT_PARALLEL_HASH_JOINS
        )

    def test_production_keeps_the_base_shared_memory(self):
        # docker-compose.prod.yml layers on the base file; it must not replace /dev/shm.
        postgres = _postgres(PRODUCTION_COMPOSE)

        self.assertNotIn("shm_size", postgres)
        self.assertNotIn("ipc", postgres)
        mounts = [*postgres.get("volumes", []), *postgres.get("tmpfs", [])]
        self.assertEqual([mount for mount in mounts if "/dev/shm" in str(mount)], [])


class ReaderTests(SimpleTestCase):
    def test_sizes(self):
        self.assertEqual(
            [_bytes(size) for size in ("64m", "32MB", "1g", "1gb", "512 kb", 1073741824)],
            [64 * 1024**2, 32 * 1024**2, 1024**3, 1024**3, 512 * 1024, 1024**3],
        )
        self.assertEqual(_bytes("32768", bare_unit=1024), 32 * 1024**2)

    def test_command_settings_fall_back_to_postgres_defaults(self):
        self.assertEqual(
            _settings("postgres -c work_mem=32MB --max-parallel-workers-per-gather=4"),
            {
                "work_mem": "32MB",
                "hash_mem_multiplier": "2.0",
                "max_parallel_workers_per_gather": "4",
            },
        )
        self.assertEqual(_settings(["postgres"]), POSTGRES_DEFAULTS)
