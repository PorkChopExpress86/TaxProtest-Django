"""Custom management command: scrape Brazos County's (BCAD) published adopted
tax rates into the shared counties.common.tax_models.TaxUnitRate table (county="brazos").

BCAD publishes adopted rates as a static, scrapable HTML table -- no bulk export
file exists for this (see docs/research/brazos-entity-tax-rates.md, wayfinder
ticket #8). This command scrapes that page directly. Harris's rates come from
import_hcad_jur_exempt.

TaxUnitRate is shared with the other counties (wayfinder ticket #9):
counties.common.tax_impact.calculate_tax_impact() is reused verbatim across
counties once its three backing tables carry a matching county's rows. A unit
that BCAD publishes with rate 0, and with no other rate, has not adopted its
rate yet: it gets no row, and loses the one of the same year (ADR-0019). Writes
and deletes here are always keyed with county="brazos" so they never collide
with another county's rows in the same table, even if a tax_unit_code happens
to match (e.g. a short code like "C1" existing in Harris's data independently).

Usage:
  python manage.py import_brazos_tax_rates [--year YYYY] [--dry-run]

--year must be the year in the page's heading. It decides only when the heading names none.
For another year the command raises ``RatesNotShown``, which a caller in Python can tell
from a failed download.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import requests
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from counties.brazos.portal import (
    BCAD_RATES_URL,
    NO_UNIT_ROWS,
    USER_AGENT,
    RatesNotShown,
    adopted_rates_page,
    quoted,
)
from counties.common.import_audit import audited_operation, record_sources
from counties.common.import_source_selection import scratch_root
from counties.common.import_writers import fenced_write
from counties.common.tax_models import TaxUnitRate

SOURCE = "brazoscad_adopted_rates_scrape"


class Command(BaseCommand):
    help = "Scrape BCAD's published adopted tax rates into the shared TaxUnitRate table."

    def add_arguments(self, parser):
        parser.add_argument("--actor", default="")
        parser.add_argument(
            "--year",
            type=int,
            help="Tax year of the rates. It must be the year in the page's '<year> TAX RATES' "
            "heading, and is only needed when the heading names none.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Parse and print rows without writing to the database.",
        )

    def handle(self, *args, **options):
        with audited_operation(
            "brazos", "tax_rates", actor=options["actor"], requested_year=options.get("year")
        ) as operation:
            self._handle(operation, *args, **options)

    def _handle(self, operation, *args, **options):
        dry_run: bool = options["dry_run"]
        requested_year: int | None = options.get("year")

        self.stdout.write(f"Fetching {BCAD_RATES_URL}")
        try:
            response = requests.get(BCAD_RATES_URL, headers={"User-Agent": USER_AGENT}, timeout=30)
            response.raise_for_status()
        except requests.RequestException as exc:
            raise CommandError(f"Failed to fetch BCAD adopted-rates page: {exc}") from exc

        if not dry_run:
            # Nothing removes this page: it is the evidence of the rates.
            folder = scratch_root(Path(settings.BCAD_DOWNLOAD_DIR))
            folder.mkdir(parents=True)
            retained = folder / "adopted-tax-rates.html"
            retained.write_bytes(response.content)
            record_sources(
                operation,
                [retained],
                source_url=BCAD_RATES_URL,
                source_id="adopted_tax_rates",
                source_year=None,
            )
        page = adopted_rates_page(response.text, BCAD_RATES_URL)
        source_year = page.year
        target_year = requested_year or (source_year or 0)
        if not dry_run and operation.evidence.get("sources"):
            operation.evidence["sources"][-1]["source_year"] = source_year
        operation.evidence.update(
            source_url=BCAD_RATES_URL,
            source_sha256=hashlib.sha256(response.content).hexdigest(),
            source_year=source_year,
            target_year=target_year,
            dry_run=dry_run,
        )
        if source_year and target_year != source_year:
            raise RatesNotShown(
                f"BCAD's tax-rate page is headed {source_year}, not {target_year}. The rates "
                f"stored for {target_year} are unchanged. Without --year, the command stores the "
                f"page's rates for {source_year}."
            )
        if not target_year:
            raise CommandError(
                f"Could not determine a tax year from heading {page.heading!r}. Pass --year YYYY."
            )

        adopted = page.read()
        if adopted.unread:
            warning = f"Skipped {len(adopted.unread)} source rows: {quoted(adopted.unread)}"
            operation.warnings.append(warning)
            self.stdout.write(self.style.WARNING(warning))
        if not adopted.rates and not adopted.at_zero:
            raise CommandError(NO_UNIT_ROWS)
        operation.evidence.update(
            rows_parsed=len(adopted.rates) + len(adopted.at_zero),
            rows_skipped=len(adopted.unread),
        )
        # A 0 is published until the unit adopts its rate, and stored as no rate (ADR-0019).
        with_rate = {code for code, _, _ in adopted.rates}
        not_adopted = {
            code: name for code, name in adopted.at_zero.items() if code not in with_rate
        }
        if not_adopted:
            units = ", ".join(f"{code} ({name})" for code, name in not_adopted.items())
            warning = f"No adopted {target_year} rate yet (published as 0) for: {units}"
            operation.warnings.append(warning)
            self.stdout.write(self.style.WARNING(warning))

        if dry_run:
            for code, name, rate in adopted.rates:
                self.stdout.write(f"[dry-run] {target_year} {code} ({name}): {rate}")
            return

        upserted = 0
        with fenced_write():
            TaxUnitRate.objects.filter(
                county="brazos", tax_year=target_year, tax_unit_code__in=not_adopted
            ).delete()
            for code, name, rate in adopted.rates:
                TaxUnitRate.objects.update_or_create(
                    tax_year=target_year,
                    tax_unit_code=code,
                    county="brazos",
                    defaults={
                        "tax_unit_name": name,
                        "adopted_rate": str(rate),
                        "source": SOURCE,
                    },
                )
                upserted += 1
        operation.evidence.update(rows_upserted=upserted, committed=True)

        self.stdout.write(
            self.style.SUCCESS(f"Upserted {upserted} Brazos tax-unit rate rows for {target_year}.")
        )
