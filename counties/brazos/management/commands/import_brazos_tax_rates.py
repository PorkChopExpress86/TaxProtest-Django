"""Custom management command: scrape Brazos County's (BCAD) published adopted
tax rates into the shared counties.common.tax_models.TaxUnitRate table (county="brazos").

BCAD publishes adopted rates as a static, scrapable HTML table -- no bulk export
file exists for this (see docs/research/brazos-entity-tax-rates.md, wayfinder
ticket #8). This command scrapes that page directly. Harris's rates come from
import_hcad_jur_exempt.

TaxUnitRate is shared with Harris (wayfinder ticket #9): counties.common.tax_impact
.calculate_tax_impact() is reused verbatim across counties once its three
backing tables carry a matching county's rows. A unit that BCAD publishes with
rate 0 has not adopted its rate yet: it gets no row, and loses the one of the
same year (ADR-0019). Writes and deletes here are always keyed with
county="brazos" so they never collide with Harris's rows in the same
table, even if a tax_unit_code happens to match (e.g. a short code like "C1"
existing in both counties' data independently).

Usage:
  python manage.py import_brazos_tax_rates [--year YYYY] [--dry-run]

--year must be the year in the page's heading. It decides only when the heading names none.
"""

from __future__ import annotations

import hashlib
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path

import requests
from bs4 import BeautifulSoup
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from counties.brazos.portal import USER_AGENT, YEAR_RE
from counties.common.import_audit import audited_operation, record_sources
from counties.common.import_source_selection import scratch_root
from counties.common.import_writers import fenced_write
from counties.common.tax_models import TaxUnitRate

BCAD_RATES_URL = "https://brazoscad.org/tax-information/adopted-tax-rates/"
SOURCE = "brazoscad_adopted_rates_scrape"

# "G1 – Brazos County" -> code="G1", name="Brazos County"
JURISDICTION_RE = re.compile(r"^(?P<code>\S+)\s*–\s*(?P<name>.+)$")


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

        soup = BeautifulSoup(response.text, "lxml")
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
        tables = soup.find_all("table")
        if not tables:
            raise CommandError(
                f"No <table> found at {BCAD_RATES_URL}. The page layout may have changed."
            )

        rows = tables[0].find_all("tr")
        if len(rows) < 3:
            raise CommandError(
                f"Expected a heading row + header row + data rows at {BCAD_RATES_URL}, "
                f"found only {len(rows)} <tr> elements."
            )

        heading_text = rows[0].get_text(strip=True)
        year_match = YEAR_RE.search(heading_text)
        source_year = int(year_match.group(0)) if year_match else None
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
            raise CommandError(
                f"BCAD's tax-rate page is headed {source_year}, not {target_year}. The rates "
                f"stored for {target_year} are unchanged. Without --year, the command stores the "
                f"page's rates for {source_year}."
            )
        if not target_year:
            raise CommandError(
                f"Could not determine a tax year from heading {heading_text!r}. Pass --year YYYY."
            )

        parsed: list[tuple[str, str, str]] = []
        not_adopted: dict[str, str] = {}  # names by code
        skipped = 0
        for row in rows[2:]:
            cells = [c.get_text(strip=True) for c in row.find_all(["th", "td"])]
            if len(cells) < 4:
                skipped += 1
                continue
            match = JURISDICTION_RE.match(cells[0])
            if not match:
                skipped += 1
                continue
            # BCAD publishes "Total Rate" per Texas convention: dollars per
            # $100 of value (e.g. "$0.419700" for Brazos County). tax_impact
            # .py multiplies taxable_value * adopted_rate directly expecting
            # a true fraction (confirmed against data/tests/test_tax_impact
            # .py's fixtures, e.g. adopted_rate=0.02 for a 2% rate) -- divide
            # by 100 here so $0.419700/$100 becomes the fraction 0.004197,
            # not the raw table value (which would overcharge every Brazos
            # tax estimate by exactly 100x).
            raw_rate = cells[3].lstrip("$").strip()
            try:
                fraction = Decimal(raw_rate) / 100
            except InvalidOperation:
                skipped += 1
                continue
            if not fraction.is_finite() or fraction < Decimal("0") or fraction >= Decimal("1"):
                raise CommandError(
                    f"Out-of-range tax rate {cells[3]!r} for {match.group('code').strip()}"
                )
            code, name = match.group("code").strip(), match.group("name").strip()
            if fraction:
                parsed.append((code, name, str(fraction)))
            else:
                # Published until the unit adopts its rate, and stored as no rate (ADR-0019).
                not_adopted[code] = name

        if skipped:
            operation.warnings.append(f"Skipped {skipped} source rows")
            self.stdout.write(
                self.style.WARNING(
                    f"Skipped {skipped} row(s) that didn't match the expected shape."
                )
            )
        if not parsed and not not_adopted:
            raise CommandError("No jurisdiction rows parsed; the page layout may have changed.")
        operation.evidence.update(rows_parsed=len(parsed) + len(not_adopted), rows_skipped=skipped)
        if not_adopted:
            units = ", ".join(f"{code} ({name})" for code, name in not_adopted.items())
            warning = f"No adopted {target_year} rate yet (published as 0) for: {units}"
            operation.warnings.append(warning)
            self.stdout.write(self.style.WARNING(warning))

        if dry_run:
            for code, name, rate_text in parsed:
                self.stdout.write(f"[dry-run] {target_year} {code} ({name}): {rate_text}")
            return

        upserted = 0
        with fenced_write():
            TaxUnitRate.objects.filter(
                county="brazos", tax_year=target_year, tax_unit_code__in=not_adopted
            ).delete()
            for code, name, rate_text in parsed:
                TaxUnitRate.objects.update_or_create(
                    tax_year=target_year,
                    tax_unit_code=code,
                    county="brazos",
                    defaults={
                        "tax_unit_name": name,
                        "adopted_rate": rate_text,
                        "source": SOURCE,
                    },
                )
                upserted += 1
        operation.evidence.update(rows_upserted=upserted, committed=True)

        self.stdout.write(
            self.style.SUCCESS(f"Upserted {upserted} Brazos tax-unit rate rows for {target_year}.")
        )
