"""Load everything that a county still lacks, without an approval (ADR-0030).

Only a person starts this command today. ``counties.common.first_load`` does the work.
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand

from counties.common.first_load import first_load_counties, run_first_loads


class Command(BaseCommand):
    help = (
        "Load everything that a county still lacks: homes, map data, exemptions, tax rates and "
        "assessment history. It downloads the files itself, skips what is in the database, and "
        "does nothing for a county whose first load is finished. It exits with 1 when a part is "
        "still missing, and names it."
    )

    def handle(self, *args: Any, **options: Any) -> None:
        run_first_loads(first_load_counties(), self.stdout)
