"""Import BCAD's published annual adopted tax rates into shared TaxUnitRate rows.

BCAD publishes rates as an annual workbook (sheet ``Entities``) with rates in dollars
per $100 of value. Only an xlsx workbook can be read, not one of BCAD's old xls files.
The workbook is retained as source evidence, the rate is converted to a fraction, and
rows are written with ``county="brazoria"``. Blank, unadopted and "Will not Collect"
entries are not stored as zero and remove any stale rate for that unit/year (ADR-0019).
But a workbook without any adopted rate is refused, and the year's stored rates stay (#710).
A row with a rate and no code is not stored either, and the import warns of it.

The rates are stored only when the heading of the rate column names the year that they are
stored under. Otherwise the import fails and the stored rates stay.

Usage:
  python manage.py import_brazoria_tax_rates [--year YYYY] [--dry-run]
"""

from __future__ import annotations

import hashlib
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from counties.brazoria.portal import (
    fetch_bytes,
    incomplete_rate_workbooks,
    offered_rate_workbooks,
    select_rate_workbook,
    tax_rate_workbook_name,
)
from counties.brazoria.xlsx import read_xlsx_rows
from counties.common.import_audit import audited_operation, record_sources
from counties.common.import_source_selection import scratch_root
from counties.common.import_writers import fenced_write
from counties.common.tax_models import TaxUnitRate

SOURCE = "brazoriacad_adopted_rates_xlsx"
OLD_XLS = bytes.fromhex("D0CF11E0A1B11AE1")  # What each of BCAD's .xls files starts with.
YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")


def _rate_column(header: list, year: int, url: str) -> int:
    """The one column whose rate heading names ``year`` and no other year."""
    headings = {
        index: str(cell).strip()
        for index, cell in enumerate(header)
        if cell is not None and "tax rate" in str(cell).lower()
    }
    if not headings:
        raise CommandError("BCAD tax-rate workbook has no TAX RATE header.")
    columns = [
        index for index, heading in headings.items() if set(YEAR.findall(heading)) == {str(year)}
    ]
    if len(columns) != 1:
        named = ", ".join(f"'{heading}'" for heading in headings.values())
        raise CommandError(
            f"BCAD's tax-rate workbook {url} does not have one rate column for {year}. Its rate "
            f"headings: {named}. The rates stored for {year} are unchanged."
        )
    return columns[0]


class Command(BaseCommand):
    help = "Import BCAD's annual adopted tax-rate workbook into the shared TaxUnitRate table."

    def add_arguments(self, parser):
        parser.add_argument("--actor", default="")
        parser.add_argument("--year", type=int, help="Tax year to record these rates under.")
        parser.add_argument(
            "--dry-run", action="store_true", help="Parse and print without writing."
        )
        parser.add_argument("--url", help="Use this workbook URL instead of discovering it.")

    def handle(self, *args, **options):
        with audited_operation(
            "brazoria", "tax_rates", actor=options["actor"], requested_year=options.get("year")
        ) as operation:
            self._handle(operation, **options)

    def _fetch_workbook(self, url: str) -> bytes:
        return fetch_bytes(url)

    def _handle(self, operation, **options):
        dry_run = bool(options["dry_run"])
        requested_year = options.get("year")
        if options.get("url"):
            url, target_year = options["url"], requested_year
            if target_year is None:
                raise CommandError("Pass --year YYYY with --url.")
        else:
            workbooks, gaps = offered_rate_workbooks()
            url, target_year = select_rate_workbook(workbooks, requested_year, gaps)
            if gaps:
                warning = incomplete_rate_workbooks(gaps)
                operation.warnings.append(warning)
                self.stdout.write(self.style.WARNING(warning))
        content = self._fetch_workbook(url)
        operation.evidence.update(
            source_url=url,
            source_sha256=hashlib.sha256(content).hexdigest(),
            source_year=target_year,
            target_year=target_year,
            dry_run=dry_run,
        )
        if not dry_run:
            with fenced_write():
                folder = scratch_root(Path(settings.BRAZORIA_DOWNLOAD_DIR))
                folder.mkdir(parents=True)
                retained = folder / tax_rate_workbook_name(target_year)
                retained.write_bytes(content)
                record_sources(
                    operation,
                    [retained],
                    source_url=url,
                    source_id="adopted_tax_rates",
                    source_year=target_year,
                )
        try:
            rows = read_xlsx_rows(content)
        except ValueError as exc:
            if content.startswith(OLD_XLS):
                raise CommandError(
                    f"BCAD's tax-rate workbook {url} is in the old .xls format, which the import "
                    f"cannot read. The rates stored for {target_year} are unchanged."
                ) from exc
            raise CommandError(f"Could not read BCAD tax-rate workbook: {exc}") from exc
        if not rows:
            raise CommandError("BCAD tax-rate workbook is empty.")
        header = [str(cell).strip().lower() if cell is not None else "" for cell in rows[0]]
        try:
            code_col = header.index("code")
            name_col = header.index("tax entity")
        except ValueError as exc:
            raise CommandError("BCAD tax-rate workbook has no CODE / TAX ENTITY header.") from exc
        rate_col = _rate_column(rows[0], target_year, url)

        parsed: dict[str, tuple[str, Decimal]] = {}
        not_adopted: dict[str, str] = {}
        invalid_rows: list[str] = []
        without_code: list[str] = []
        skipped = 0
        for cells in rows[1:]:
            # A row holds no cells after its last filled one: the missing ones are blank.
            row = cells + [None] * (len(header) - len(cells))
            raw_code = row[code_col]
            code = str(raw_code).strip() if raw_code is not None else ""
            name = str(row[name_col]).strip() if row[name_col] is not None else ""
            raw_rate = row[rate_col]
            blank = raw_rate is None or str(raw_rate).strip() == ""
            if not code:
                if not blank:  # Otherwise it is a heading or an empty row.
                    without_code.append(f"{name or 'no name'}: {raw_rate!r}")
                continue
            if isinstance(raw_rate, str) and "will not collect" in raw_rate.lower():
                not_adopted[code] = name
                continue
            if blank:
                not_adopted[code] = name
                continue
            try:
                value = Decimal(str(raw_rate).strip().lstrip("$"))
                fraction = value / Decimal(100)
            except (InvalidOperation, ValueError):
                skipped += 1
                invalid_rows.append(f"{code}: {raw_rate!r}")
                continue
            if not fraction.is_finite() or fraction < 0 or fraction >= 1:
                raise CommandError(f"Out-of-range tax rate {raw_rate!r} for {code}")
            if fraction:
                parsed[code] = (name, fraction)
            else:
                not_adopted[code] = name

        # A unit that has a rate in one row and none in another has a rate.
        not_adopted = {code: name for code, name in not_adopted.items() if code not in parsed}

        if skipped:
            detail = ", ".join(invalid_rows[:10])
            operation.warnings.append(
                f"Skipped {skipped} source rows with invalid rates"
                + (f": {detail}" if detail else "")
            )
            operation.evidence["invalid_rate_rows"] = invalid_rows
            self.stdout.write(self.style.WARNING(f"Skipped {skipped} row(s): {detail}"))
        if without_code:
            warning = (
                f"Skipped {len(without_code)} source rows with a rate but no code: "
                + ", ".join(without_code[:10])
            )
            operation.warnings.append(warning)
            operation.evidence["rate_rows_without_code"] = without_code
            self.stdout.write(self.style.WARNING(warning))
        if not parsed and not not_adopted:
            raise CommandError("No jurisdiction rows parsed; the workbook layout may have changed.")
        if not parsed:
            advice = "Run the import again when BCAD has posted a workbook with adopted rates."
            if skipped or without_code:
                advice = (
                    "If a skipped row has a rate, the workbook layout may have changed. Otherwise "
                    "run the import again when BCAD has posted a workbook with adopted rates."
                )
            raise CommandError(
                f"BCAD's tax-rate workbook {url} has no adopted tax rates for {target_year}. "
                f"The rates stored for {target_year} are unchanged. {advice}"
            )
        operation.evidence.update(
            rows_parsed=len(parsed) + len(not_adopted),
            rows_skipped=skipped,
            no_rate_units=sorted(not_adopted),
        )
        if not_adopted:
            warning = "No adopted rate published for: " + ", ".join(sorted(not_adopted))
            operation.warnings.append(warning)
            self.stdout.write(self.style.WARNING(warning))
        if dry_run:
            for code, (name, fraction) in sorted(parsed.items()):
                self.stdout.write(f"[dry-run] {target_year} {code} ({name}): {fraction}")
            return

        with fenced_write():
            TaxUnitRate.objects.filter(county="brazoria", tax_year=target_year).exclude(
                tax_unit_code__in=parsed
            ).delete()
            for code, (name, fraction) in parsed.items():
                TaxUnitRate.objects.update_or_create(
                    tax_year=target_year,
                    tax_unit_code=code,
                    county="brazoria",
                    defaults={
                        "tax_unit_name": name,
                        "adopted_rate": fraction,
                        "source": SOURCE,
                    },
                )
        operation.evidence.update(rows_upserted=len(parsed), committed=True)
        self.stdout.write(
            self.style.SUCCESS(
                f"Upserted {len(parsed)} Brazoria tax-unit rate rows for {target_year}."
            )
        )
