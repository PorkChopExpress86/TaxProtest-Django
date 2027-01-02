"""Run the Harris first load as a process of its own, which a test can hold up and kill.

    python -m counties.harris.tests.first_load_process <folder> <hold>

``<folder>`` has ``site.pickle``, what HCAD serves at each address, and becomes the home of the
files. ``DATABASE_URL`` names the database. The process says ``HOLDING`` and waits for a line on its
standard input at the moment that ``<hold>`` names: ``never``, ``at:<address>`` when that address is
first asked for, or ``before-history-ends``, once the history step is committed and before the first
load stores that it ended.
"""

from __future__ import annotations

import os
import pickle
import sys
from pathlib import Path


def hold() -> None:
    print("HOLDING", flush=True)
    sys.stdin.readline()


def main(folder: Path, moment: str) -> None:
    os.environ.update(
        DJANGO_SETTINGS_MODULE="taxprotest.settings",
        HCAD_DOWNLOAD_DIR=str(folder / "downloads"),
        HCAD_EXTRACT_DIR=str(folder / "extracted"),
        HCAD_LOG_DIR=str(folder / "logs"),
    )
    import django

    django.setup()
    from django.core.management import execute_from_command_line
    from django.db import connection

    # Before the site is served, whose downloads do not pause: the first load keeps its own pauses.
    import counties.common.first_load  # noqa: F401
    from counties.harris.tests.hcad_imports import HcadSite

    site = HcadSite()
    site.site = pickle.loads((folder / "site.pickle").read_bytes())
    site.dated, site.requested, site.methods = {}, [], []
    waits = [moment]

    def during_request(address: str) -> None:
        if f"at:{address}" in waits:
            waits.clear()
            hold()

    site.during_request = during_request

    def before_history_ends(execute, sql, params, many, context):
        if waits == ["before-history-ends"] and sql.startswith('UPDATE "data_firstload"'):
            waits[:] = ["history-runs"] if "history" in params else waits
        elif waits == ["history-runs"] and sql.startswith('UPDATE "data_firstload"'):
            waits.clear()
            hold()
        return execute(sql, params, many, context)

    with site.serving(), connection.execute_wrapper(before_history_ends):
        execute_from_command_line(["manage.py", "run_first_load"])


if __name__ == "__main__":
    main(Path(sys.argv[1]), sys.argv[2])
