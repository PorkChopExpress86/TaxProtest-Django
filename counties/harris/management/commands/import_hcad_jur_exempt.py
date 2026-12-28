"""Load Harris County jurisdiction, exemption, and tax-rate data from HCAD's
``Real_jur_exempt.zip`` extract.

This is what makes the protest report's Tax Impact section work for Harris:
``calculate_tax_impact`` needs a ``PropertyJurisdictionExemption`` row per
(account, taxing unit) plus a ``TaxUnitRate`` per unit, and nothing populated
them before. The Brazos equivalent is ``load_brazos_cad``'s
``_load_entity_info``; this command is the same shape against HCAD's files.

Source files (all tab-delimited with a header row, latin-1):

  jur_value.txt                       acct, tax_district, tp_cd, pct_district,
                                      appraised_val, taxable_val
  jur_exempt.txt                      acct, tax_district, exempt_cat, exempt_val
  jur_exemption_dscr.txt              exempt_cat, exemption_dscr
  jur_tax_dist_exempt_value_rate.txt  RP_TYPE, tax_dist, name, exempt_cd, prop,
                                      curr, exempt_val, exempt_rate

Three things about this data are easy to get wrong, and all are load-bearing:

1. **Rates are quoted per $100 of value.** HOUSTON ISD is published as
   ``0.878300``. ``calculate_tax_impact`` multiplies a taxable value by
   ``adopted_rate`` directly, so the rate is stored fractional (0.00878300),
   matching how Brazos stores its scraped rates. Skipping the divide overstates
   every tax figure by 100x.

2. **``taxable_val`` is already net of exemptions, and it is authoritative.**
   Storing that net figure as ``taxable_value`` would make
   ``calculate_tax_impact`` subtract the exemptions a *second* time, so the base
   row stores the **gross** appraised value (after any cap) and a companion row
   carries the reduction.

   That reduction is **derived** as ``appraised_val - taxable_val`` rather than
   summed from ``jur_exempt.txt``, because the two files disagree on about
   0.26% of (account, district) pairs in the real 2025 export, in both
   directions: ~19k pairs itemise a homestead that ``taxable_val`` does not
   reflect, and ~7k pairs show a reduction that is never itemised. Summing the
   itemised amounts would therefore report a current tax bill that contradicts
   HCAD's own. Deriving it instead makes ``calculate_tax_impact`` reproduce
   ``taxable_val`` exactly, by construction -- while still applying the
   exemptions to the median-comparable scenario, which is what keeps the
   estimated-savings figure an apples-to-apples comparison on a homestead.

   The reduction is split into a percentage and a fixed amount, because a
   percentage exemption shrinks when the value falls and a fixed one does not.
   Storing it all as one amount overstates savings. For a gross value ``a``, a
   taxable value ``t`` and ``p``, the summed ``exempt_rate`` of the exemptions
   ``jur_exempt.txt`` itemises for the pair (never more than ``(a - t) / a``),
   the row stores ``p`` as the percentage and ``a - t / (1 - p)`` as the amount.
   HCAD applies the percentage to the homesite share of the value only, so using
   the full published rate can understate savings but never overstate them. The
   reduction stays one amount when ``t`` is 0, when no rate is published for what
   is itemised, or when ``p * a`` is at Texas's $5,000 minimum.

   ``jur_exempt.txt`` is still read, for the exemption *codes and descriptions*
   attached to the derived row. The size of the disagreement is reported on
   every run (``_itemisation_gaps``), and the stored result is verified against
   ``taxable_val`` after insert (``_verify_applied``).

3. **``appraised_val`` is the unit's part of the property, not always all of it.**
   Where ``pct_district`` is below 1, ``appraised_val`` is that share of the whole
   property's value, in the December 2026 export to within the share's rounding on 99.9%
   of the rows that can be compared. A target value is for the whole property, so the
   base row keeps the whole value as well and ``calculate_tax_impact`` reduces the
   target to the unit's share.

   The whole value is the ``appraised_val`` of the account's units with a share of
   1.0000. A property that crosses the county line has none; its largest share then
   gives ``appraised_val / (pct_district + 0.00005)``, the lowest value the rounded share
   allows, so savings are never overstated. The unit's share is always its value over the
   whole value, never ``pct_district`` itself: HCAD publishes 0.0000 for a few units that
   cover the whole property.

Row shape written per (account, taxing unit):

  * one **base** row, ``exemption_code=""``, carrying the unit's gross appraised value
    in ``taxable_value``, and in ``assessed_value`` too unless the unit covers part of
    the property, when that is the whole property's value. This is the row
    ``_dedupe_units`` picks as the unit's basis (empty code sorts first).
  * where a reduction was applied, one **offset** row carrying it as
    ``exemption_amount``, then ``exemption_percent`` of what is left, coded with
    whatever ``jur_exempt.txt`` itemises for that pair (``RES``, ``HIS+RES``, ...)
    or ``EXEMPT`` when it itemises nothing.

Without ``--path``, ``Real_jur_exempt.zip`` in ``HCAD_DOWNLOAD_DIR`` is extracted and loaded.
The ``Real_jur_exempt`` folder in ``HCAD_EXTRACT_DIR`` is loaded only when that archive is
absent, because a folder does not say which archive it came from.

Usage:
    python manage.py import_hcad_jur_exempt --tax-year 2025
    python manage.py import_hcad_jur_exempt --tax-year 2025 --all-accounts
"""

from __future__ import annotations

import hashlib
import logging
import shutil
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from io import StringIO
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

from counties.common.import_audit import audited_operation, record_sources
from counties.common.import_source_selection import scratch_root
from counties.common.import_writers import fenced_write
from counties.common.tax_models import TaxUnitRate
from counties.harris.etl_pipeline.extract import ZIP_READ_ERRORS, replace_extract
from counties.harris.etl_pipeline.header_keyed_reader import SourceLayoutError, iter_dict_rows
from counties.harris.models import PropertyRecord
from counties.harris.replacement_guard import check_replacement
from counties.harris.source_catalog import DEFAULT_HCAD_SOURCE_CATALOG, HcadSourceId

logger = logging.getLogger(__name__)

COUNTY = "harris"
SOURCE = "hcad_real_jur_exempt"

SOURCE_ID = HcadSourceId.REAL_JUR_EXEMPT
EXTRACT_DIRNAME = DEFAULT_HCAD_SOURCE_CATALOG.extract_dirname(SOURCE_ID)
ARCHIVE = DEFAULT_HCAD_SOURCE_CATALOG.source_for_id(SOURCE_ID)
ARCHIVE_FILENAME = ARCHIVE.filename
_MEMBERS = {member.label: member for member in DEFAULT_HCAD_SOURCE_CATALOG.members(SOURCE_ID)}

# Indexing _MEMBERS fails at import if the catalog stops declaring one of these files.
VALUE_FILE = _MEMBERS["jur_value.txt"].label
EXEMPT_FILE = _MEMBERS["jur_exempt.txt"].label
DESCRIPTION_FILE = _MEMBERS["jur_exemption_dscr.txt"].label
RATE_FILE = _MEMBERS["jur_tax_dist_exempt_value_rate.txt"].label

#: HCAD quotes tax rates per $100 of assessed value.
RATE_DIVISOR = Decimal("100")

#: Placeholder categories that mean "no exemption", not a real grant.
NON_EXEMPTION_CATEGORIES = {"", "NONE"}

#: Texas's minimum for a percentage homestead exemption (Tax Code 11.13(n)). At or below it
#: the exemption no longer shrinks with the value, so it is a fixed amount.
PERCENTAGE_EXEMPTION_MINIMUM = Decimal("5000")

#: The most that HCAD's four-decimal ``pct_district`` can differ from the share it rounds.
PCT_DISTRICT_ROUNDING = Decimal("0.00005")

#: Columns COPY'd into the staging table, in order.
STAGE_COLUMNS = (
    "account_number",
    "tax_year",
    "county",
    "tax_unit_code",
    "tax_unit_name",
    "exemption_code",
    "exemption_description",
    "exemption_amount",
    "taxable_value",
    "assessed_value",
    "source",
    "hcad_taxable",
    "published_rate",
    "pct_district",
)

COPY_CHUNK_ROWS = 250_000


def _clean(value: str | None) -> str:
    """Strip, and neutralise anything that would corrupt a COPY stream or a query.

    Beyond the characters COPY's text format treats specially, the real export
    contains a handful of taxing-district names that are a bare NUL byte, which
    PostgreSQL rejects in any string literal.
    """
    text = value or ""
    text = "".join(" " if ch == "\\" or ord(ch) < 32 or ord(ch) == 127 else ch for ch in text)
    return text.strip()


def _decimal_or_none(value: str | None) -> Decimal | None:
    text = (value or "").strip()
    if not text:
        return None
    try:
        return Decimal(text)
    except (InvalidOperation, ValueError):
        return None


#: Columns each file cannot be loaded without; the rate file also needs --rate-column.
REQUIRED_COLUMNS = {
    VALUE_FILE: ("acct", "tax_district", "pct_district", "appraised_val", "taxable_val"),
    EXEMPT_FILE: ("acct", "tax_district", "exempt_cat", "exempt_val"),
    DESCRIPTION_FILE: ("exempt_cat", "exemption_dscr"),
    RATE_FILE: ("RP_TYPE", "tax_dist", "name", "exempt_cd", "exempt_rate"),
}


def _read_rows(path: Path, *extra_required: str) -> Iterator[dict[str, str]]:
    return iter_dict_rows(path, (*REQUIRED_COLUMNS[path.name], *extra_required))


class Command(BaseCommand):
    help = (
        "Import Harris jurisdiction/exemption rows and tax unit rates. "
        f"Without --path, extracts and loads {ARCHIVE_FILENAME} from HCAD_DOWNLOAD_DIR; "
        f"only when there is no such archive, loads the {EXTRACT_DIRNAME} folder in "
        "HCAD_EXTRACT_DIR."
    )

    def add_arguments(self, parser):
        parser.add_argument("--actor", default="")
        parser.add_argument(
            "--tax-year",
            type=int,
            required=True,
            help="Tax year these files describe (they carry no year of their own).",
        )
        parser.add_argument(
            "--path",
            help="Directory holding the extracted jur_*.txt files to load instead, "
            "for example files edited by hand.",
        )
        parser.add_argument(
            "--rate-column",
            default="curr",
            choices=["curr", "prop"],
            help="Which published rate to store: curr (adopted, default) or prop (proposed).",
        )
        parser.add_argument(
            "--all-accounts",
            action="store_true",
            help="Load every account in the files, not just accounts already ingested "
            "as PropertyRecords (the files cover ~1.6M accounts including commercial).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Parse, stage, and reconcile without writing to the real tables.",
        )
        parser.add_argument(
            "--keep-extracted",
            action="store_true",
            help=(
                "Keep the extracted files, also after a dry run or a failure, until someone "
                "deletes them: no source cleanup does. They are in "
                f"HCAD_EXTRACT_DIR/.imports/<operation id>/{EXTRACT_DIRNAME}. "
                "(default: false, they are deleted when the import ends)"
            ),
        )

    # ------------------------------------------------------------------ setup

    def _working_extract(self, tax_year: int) -> tuple[Path, Path]:
        """Fill this operation's scratch folder from the current archive, or else folder.

        Returns the filled folder and its source.
        """
        archive = Path(settings.HCAD_DOWNLOAD_DIR) / ARCHIVE_FILENAME
        folder = Path(settings.HCAD_EXTRACT_DIR) / EXTRACT_DIRNAME
        directory = self._scratch / EXTRACT_DIRNAME
        if archive.exists():
            self._extract(archive, directory)
            return directory, archive
        if not folder.is_dir():
            raise CommandError(
                f"Neither {archive} nor the folder {folder} exists. Download the zip first "
                f'(python manage.py etl_pipeline download --source "{ARCHIVE.name}" '
                f"--year {tax_year}, and check that the URL it prints is of {tax_year})."
            )
        shutil.copytree(folder, directory)
        return directory, folder

    def _extract(self, archive: Path, directory: Path) -> None:
        self.stdout.write(f"Extracting {archive} -> {directory} ...")
        try:
            # One open file, so the digest is of the bytes extracted even if a download
            # replaces the archive meanwhile.
            with archive.open("rb") as stream:
                sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
                replace_extract(stream, directory)
        except ZIP_READ_ERRORS as exc:
            raise CommandError(
                f"Could not extract {archive}: {exc}. "
                "Replace it with a readable copy, then import again."
            ) from exc
        self._operation.evidence["source_archive"] = {"path": str(archive), "sha256": sha256}

    def _resolve_dir(self, option: str | None, tax_year: int) -> Path:
        if option:
            directory = source = Path(option)
            if not directory.is_dir():
                raise CommandError(f"Extract directory not found: {directory}")
        else:
            directory, source = self._working_extract(tax_year)
        # Errors name this one: without --path, directory is a copy that is not kept by default.
        self._source = source
        # The loader opens each member at the top of the directory, as HCAD's flat
        # archive extracts it, so a required member must be present there.
        missing = [
            member.label
            for member in _MEMBERS.values()
            if member.required and not (directory / member.label).is_file()
        ]
        if missing:
            raise CommandError(f"Missing required file(s) in {source}: {', '.join(missing)}")
        return directory

    def _load_rates(
        self, directory: Path, tax_year: int, rate_column: str, *, dry_run: bool
    ) -> tuple[dict[str, str], dict[tuple[str, str], Decimal]]:
        """Upsert TaxUnitRate rows; return district names and percentage exemption rates.

        The rate file has one row per (district, exemption code), so the tax rate
        and name repeat; collapse to one row per district. ``exempt_rate`` belongs to
        the pair and is a fraction (0.200000 = 20%); 0 means it is not a percentage.
        """
        names: dict[str, str] = {}
        rates: dict[str, Decimal] = {}
        exempt_rates: dict[tuple[str, str], Decimal] = {}

        for row in _read_rows(directory / RATE_FILE, rate_column):
            if _clean(row.get("RP_TYPE")).lower() != "real":
                continue
            code = _clean(row.get("tax_dist"))
            if not code:
                continue
            names.setdefault(code, _clean(row.get("name")))
            exempt_rate = _decimal_or_none(row.get("exempt_rate"))
            if exempt_rate is not None and exempt_rate > 0:
                category = _clean(row.get("exempt_cd")).upper()
                exempt_rates.setdefault((code, category), exempt_rate)
            if code in rates:
                continue
            published = _decimal_or_none(row.get(rate_column))
            # HCAD publishes 0.000000 until a unit adopts the rate: that is missing, not 0%.
            if published is not None and published > 0:
                # Published per $100; calculate_tax_impact multiplies directly.
                rates[code] = published / RATE_DIVISOR

        self.stdout.write(
            f"  {RATE_FILE}: {len(names):,} real taxing districts, {len(rates):,} with a rate"
        )
        if dry_run:
            return names, exempt_rates

        with transaction.atomic():
            TaxUnitRate.objects.filter(tax_year=tax_year, county=COUNTY).delete()
            TaxUnitRate.objects.bulk_create(
                [
                    TaxUnitRate(
                        tax_year=tax_year,
                        county=COUNTY,
                        tax_unit_code=code,
                        tax_unit_name=names.get(code, ""),
                        adopted_rate=rate,
                        source=f"{SOURCE}:{rate_column}",
                    )
                    for code, rate in sorted(rates.items())
                ],
                batch_size=1000,
            )
        return names, exempt_rates

    def _load_descriptions(self, directory: Path) -> dict[str, str]:
        path = directory / DESCRIPTION_FILE
        if not path.exists():
            self._operation.warnings.append(
                f"{DESCRIPTION_FILE} missing; exemption descriptions will be blank"
            )
            logger.warning("%s missing; exemption descriptions will be blank", DESCRIPTION_FILE)
            return {}
        return {
            _clean(row.get("exempt_cat")): _clean(row.get("exemption_dscr"))
            for row in _read_rows(path)
        }

    def _account_filter(self, *, all_accounts: bool) -> set[str] | None:
        if all_accounts:
            return None
        accounts = set(PropertyRecord.objects.values_list("account_number", flat=True))
        if not accounts:
            raise CommandError(
                "No PropertyRecord rows exist to scope the import to. Import property "
                "records first, or pass --all-accounts."
            )
        self.stdout.write(f"  scoping to {len(accounts):,} already-ingested accounts")
        return accounts

    # ------------------------------------------------------------------ row streams

    def _base_rows(
        self, directory: Path, tax_year: int, names: dict[str, str], accounts: set[str] | None
    ) -> Iterator[tuple]:
        """One row per (account, taxing unit), carrying the GROSS appraised value.

        ``hcad_taxable`` rides along only so the staged data can be reconciled;
        it is not copied into the real table.
        """
        for row in _read_rows(directory / VALUE_FILE):
            account = _clean(row.get("acct"))
            unit = _clean(row.get("tax_district"))
            if not account or not unit:
                continue
            if accounts is not None and account not in accounts:
                continue

            appraised = _decimal_or_none(row.get("appraised_val"))
            net_taxable = _decimal_or_none(row.get("taxable_val"))
            yield (
                account,
                tax_year,
                COUNTY,
                unit,
                names.get(unit, ""),
                "",  # base row: empty exemption code sorts first for _dedupe_units
                "",
                None,
                appraised,  # taxable_value: gross, exemptions subtracted downstream
                appraised,
                SOURCE,
                net_taxable,
                None,
                _decimal_or_none(row.get("pct_district")),
            )

    def _exemption_rows(
        self,
        directory: Path,
        tax_year: int,
        names: dict[str, str],
        descriptions: dict[str, str],
        exempt_rates: dict[tuple[str, str], Decimal],
        accounts: set[str] | None,
    ) -> Iterator[tuple]:
        for row in _read_rows(directory / EXEMPT_FILE):
            category = _clean(row.get("exempt_cat")).upper()
            if category in NON_EXEMPTION_CATEGORIES:
                continue
            amount = _decimal_or_none(row.get("exempt_val"))
            if amount is None or amount == 0:
                continue

            account = _clean(row.get("acct"))
            unit = _clean(row.get("tax_district"))
            if not account or not unit:
                continue
            if accounts is not None and account not in accounts:
                continue

            yield (
                account,
                tax_year,
                COUNTY,
                unit,
                names.get(unit, ""),
                category,
                descriptions.get(category, ""),
                amount,
                None,
                None,
                SOURCE,
                None,
                exempt_rates.get((unit, category)),
                None,
            )

    # ------------------------------------------------------------------ staging

    @staticmethod
    def _encode(value) -> str:
        return "\\N" if value is None else str(value)

    def _copy_into_stage(self, cursor, rows: Iterator[tuple]) -> int:
        """Stream rows into the staging table in bounded chunks."""
        total = 0
        buffer = StringIO()
        pending = 0

        def flush():
            nonlocal pending
            if not pending:
                return
            buffer.seek(0)
            cursor.cursor.copy_from(buffer, "jur_exempt_stage", columns=STAGE_COLUMNS)
            buffer.seek(0)
            buffer.truncate(0)
            pending = 0

        for row in rows:
            buffer.write("\t".join(self._encode(v) for v in row) + "\n")
            pending += 1
            total += 1
            if pending >= COPY_CHUNK_ROWS:
                flush()
        flush()
        return total

    def _itemisation_gaps(self, cursor) -> tuple[int, int, int]:
        """Measure how far ``jur_exempt.txt`` diverges from what was applied.

        HCAD's two files disagree about exemptions on a small fraction of
        properties, in both directions: an exemption itemised in
        ``jur_exempt.txt`` that ``taxable_val`` does not reflect, and a
        reduction in ``taxable_val`` that ``jur_exempt.txt`` never itemises.
        Neither is an error on our side and neither affects the stored figures
        (the applied offset is derived from ``taxable_val``, which is
        authoritative) -- but a sharp change in these counts between years is
        worth noticing, so they are reported rather than swallowed.

        Returns (pairs_checked, itemised_but_not_applied, applied_but_not_itemised).
        """
        cursor.execute("""
            WITH deduped AS (
                SELECT DISTINCT ON (account_number, tax_unit_code, exemption_code)
                    account_number, tax_unit_code, exemption_code,
                    taxable_value, hcad_taxable, exemption_amount
                FROM jur_exempt_stage
                ORDER BY account_number, tax_unit_code, exemption_code
            ),
            per_unit AS (
                SELECT
                    max(taxable_value) FILTER (WHERE exemption_code = '')  AS gross,
                    max(hcad_taxable)  FILTER (WHERE exemption_code = '')  AS hcad_net,
                    coalesce(
                        sum(exemption_amount) FILTER (WHERE exemption_code <> ''), 0
                    ) AS itemised
                FROM deduped
                GROUP BY account_number, tax_unit_code
            )
            SELECT
                count(*),
                count(*) FILTER (WHERE itemised > gross - hcad_net),
                count(*) FILTER (WHERE itemised < gross - hcad_net)
            FROM per_unit
            WHERE hcad_net IS NOT NULL AND gross IS NOT NULL
            """)
        return cursor.fetchone()

    def _verify_applied(self, cursor, tax_year: int) -> int:
        """Post-insert check: the stored rows reproduce HCAD's net to the cent.

        Repeats what ``calculate_tax_impact`` does with one offset row: subtract the
        amount, apply the percentage, round to the cent. True by construction, so a
        non-zero result means a bug in the INSERT, not a quirk of the source data.
        """
        cursor.execute(
            """
            WITH stored AS (
                SELECT
                    p.account_number,
                    p.tax_unit_code,
                    max(p.taxable_value) FILTER (WHERE p.exemption_code = '') AS gross,
                    coalesce(
                        sum(p.exemption_amount) FILTER (WHERE p.exemption_code <> ''), 0
                    ) AS applied,
                    coalesce(
                        max(p.exemption_percent) FILTER (WHERE p.exemption_code <> ''), 0
                    ) AS percent
                FROM data_propertyjurisdictionexemption p
                WHERE p.tax_year = %s AND p.county = %s
                GROUP BY p.account_number, p.tax_unit_code
            )
            SELECT count(*)
            FROM stored s
            JOIN (
                SELECT DISTINCT ON (account_number, tax_unit_code)
                    account_number, tax_unit_code, hcad_taxable
                FROM jur_exempt_stage
                WHERE exemption_code = ''
                ORDER BY account_number, tax_unit_code
            ) h USING (account_number, tax_unit_code)
            WHERE h.hcad_taxable IS NOT NULL
              AND round(greatest(s.gross - s.applied, 0) * (1 - s.percent / 100), 2)
                  IS DISTINCT FROM h.hcad_taxable
            """,
            [tax_year, COUNTY],
        )
        return cursor.fetchone()[0]

    # ------------------------------------------------------------------ main

    def handle(self, *args, **options):
        with audited_operation(
            "harris",
            "jurisdictions_exemptions_rates",
            actor=options["actor"],
            requested_year=options["tax_year"],
        ) as operation:
            self._operation = operation
            self._scratch = scratch_root(Path(settings.HCAD_EXTRACT_DIR))
            try:
                self._handle(operation, *args, **options)
            except SourceLayoutError as exc:
                raise CommandError(f"Could not read the files in {self._source}: {exc}") from exc
            finally:
                self._remove_scratch(keep_extracted=options["keep_extracted"])

    def _remove_scratch(self, *, keep_extracted: bool) -> None:
        # Not fenced: only this operation uses its scratch folder, and it must go even
        # when the import is ending because it lost the county writer.
        keeps_files = keep_extracted and (self._scratch / EXTRACT_DIRNAME).is_dir()
        if keeps_files or not self._scratch.exists():
            return
        try:
            shutil.rmtree(self._scratch)
        except OSError as exc:
            warning = f"Could not remove {self._scratch}: {exc}. No source cleanup removes it."
            self._operation.warnings.append(warning)
            self.stdout.write(self.style.WARNING(warning))

    def _handle(self, operation, *args, **options):
        tax_year: int = options["tax_year"]
        dry_run: bool = options["dry_run"]

        if connection.vendor != "postgresql":
            raise CommandError(
                "This command streams ~17 million rows via PostgreSQL COPY and requires "
                f"a PostgreSQL database (current vendor: {connection.vendor})."
            )

        with fenced_write():
            directory = self._resolve_dir(options.get("path"), tax_year)
        record_sources(
            operation, sorted(directory.glob("*.txt")), target_year=tax_year, source_year=None
        )
        operation.evidence.update(target_year=tax_year, dry_run=dry_run)
        self.stdout.write(f"Reading HCAD jurisdiction data from {directory}")

        stamp = datetime.now(UTC)

        # Rates and exemption rows are written in one transaction: a failed
        # verification must not leave the rates behind without the rows they
        # apply to, which would silently change every account's tax figures.
        with fenced_write():
            names, exempt_rates = self._load_rates(
                directory, tax_year, options["rate_column"], dry_run=dry_run
            )
            descriptions = self._load_descriptions(directory)
            self.stdout.write(f"  {DESCRIPTION_FILE}: {len(descriptions)} exemption codes")
            accounts = self._account_filter(all_accounts=options["all_accounts"])

            with connection.cursor() as cursor:
                # Dropped explicitly as well as ON COMMIT: under a TestCase the
                # surrounding atomic() is a savepoint, so the commit that would
                # clean this up never arrives between calls.
                cursor.execute("DROP TABLE IF EXISTS jur_exempt_stage")
                cursor.execute("""
                    CREATE TEMP TABLE jur_exempt_stage (
                        account_number        VARCHAR(20),
                        tax_year              INTEGER,
                        county                VARCHAR(16),
                        tax_unit_code         VARCHAR(32),
                        tax_unit_name         VARCHAR(255),
                        exemption_code        VARCHAR(32),
                        exemption_description VARCHAR(255),
                        exemption_amount      NUMERIC(14, 2),
                        taxable_value         NUMERIC(14, 2),
                        assessed_value        NUMERIC(14, 2),
                        source                VARCHAR(64),
                        hcad_taxable          NUMERIC(14, 2),
                        published_rate        NUMERIC,
                        pct_district          NUMERIC
                    ) ON COMMIT DROP
                    """)

                base_count = self._copy_into_stage(
                    cursor, self._base_rows(directory, tax_year, names, accounts)
                )
                self.stdout.write(f"  {VALUE_FILE}: staged {base_count:,} base rows")

                exempt_count = self._copy_into_stage(
                    cursor,
                    self._exemption_rows(
                        directory, tax_year, names, descriptions, exempt_rates, accounts
                    ),
                )
                self.stdout.write(f"  {EXEMPT_FILE}: staged {exempt_count:,} exemption rows")

                pairs, over_itemised, under_itemised = self._itemisation_gaps(cursor)
                operation.evidence.update(
                    base_rows=base_count,
                    exemption_rows=exempt_count,
                    pairs=pairs,
                    over_itemised=over_itemised,
                    under_itemised=under_itemised,
                    rates_parsed=len(names),
                )
                self.stdout.write(
                    f"  {pairs:,} (account, taxing unit) pairs; jur_exempt.txt itemises more "
                    f"than was applied on {over_itemised:,} and less on {under_itemised:,}"
                )

                # Base rows are one per (account, taxing unit) on both sides.
                cursor.execute(
                    "SELECT count(*) FROM data_propertyjurisdictionexemption "
                    "WHERE tax_year = %s AND county = %s AND exemption_code = ''",
                    [tax_year, COUNTY],
                )
                replacing = cursor.fetchone()[0]
                cursor.execute(
                    "SELECT count(*) FROM (SELECT DISTINCT account_number, tax_unit_code "
                    "FROM jur_exempt_stage WHERE exemption_code = '') pairs"
                )
                check_replacement(
                    f"Harris PropertyJurisdictionExemption {tax_year}",
                    replacing=replacing,
                    staged=cursor.fetchone()[0],
                )

                if dry_run:
                    self.stdout.write(self.style.WARNING("[dry-run] nothing written"))
                    transaction.set_rollback(True)
                    return

                cursor.execute(
                    "DELETE FROM data_propertyjurisdictionexemption "
                    "WHERE tax_year = %s AND county = %s",
                    [tax_year, COUNTY],
                )
                deleted = cursor.rowcount

                # Two rows per (account, taxing unit):
                #
                #   base       exemption_code='', taxable_value = gross appraised,
                #              assessed_value = the whole property's value
                #   applied    exemption_amount and exemption_percent, which together
                #              turn gross into HCAD's taxable_val
                #
                # The offset is derived from taxable_val rather than summed from
                # jur_exempt.txt because the two disagree on ~0.26% of pairs and
                # taxable_val is the authoritative figure (see _itemisation_gaps).
                #
                # ``share`` is the part of the value the percentage exemptions take: their
                # published rates, but never more than HCAD took off, truncated to the six
                # decimals that exemption_percent holds as a percentage. The amount is what
                # is left once the percentage has been applied, so calculate_tax_impact
                # still reproduces HCAD's net to the cent. Where no percentage applies, or
                # it is at the statutory minimum, the whole reduction stays one amount.
                #
                # ``whole_value`` is what the property is worth across every unit. A base row
                # below it is a unit covering part of the property, and calculate_tax_impact
                # gives that unit the same share of the target. It is a window over the sorted
                # units because a join on the account alone made this statement at least seven
                # times slower on a sample of 32,000 accounts.
                #
                # DISTINCT ON enforces the model's uniqueness key here rather
                # than trusting the source files to be duplicate-free.
                cursor.execute(
                    """
                    WITH units AS (
                        SELECT DISTINCT ON (account_number, tax_unit_code)
                            account_number, tax_year, county, tax_unit_code, tax_unit_name,
                            taxable_value AS gross, hcad_taxable AS net, source, pct_district
                        FROM jur_exempt_stage
                        WHERE exemption_code = ''
                        ORDER BY account_number, tax_unit_code
                    ),
                    largest AS (
                        SELECT
                            units.*,
                            -- [share, value] of the account's largest share, then value.
                            max(ARRAY[pct_district, gross]) FILTER (
                                WHERE pct_district > 0 AND pct_district <= 1
                                  AND gross IS NOT NULL
                            ) OVER (PARTITION BY account_number) AS unit
                        FROM units
                    ),
                    base AS (
                        SELECT
                            largest.*,
                            CASE WHEN unit[1] = 1 THEN unit[2]
                                ELSE trunc(unit[2] / (unit[1] + %s), 2)
                            END AS whole_value
                        FROM largest
                    ),
                    codes AS (
                        SELECT
                            account_number,
                            tax_unit_code,
                            left(
                                string_agg(exemption_code, '+' ORDER BY exemption_code), 32
                            ) AS code,
                            left(
                                string_agg(DISTINCT exemption_description, ' + '), 255
                            ) AS descr,
                            sum(published_rate) AS published_rate
                        FROM (
                            SELECT DISTINCT ON (account_number, tax_unit_code, exemption_code)
                                account_number, tax_unit_code, exemption_code,
                                exemption_description, published_rate
                            FROM jur_exempt_stage
                            WHERE exemption_code <> ''
                            ORDER BY account_number, tax_unit_code, exemption_code
                        ) itemised
                        GROUP BY account_number, tax_unit_code
                    ),
                    reduced AS (
                        SELECT
                            b.*, c.code, c.descr,
                            CASE WHEN b.net > 0 AND c.published_rate > 0 THEN
                                trunc(
                                    least(
                                        c.published_rate,
                                        div((b.gross - b.net) * 1000000, b.gross) / 1000000
                                    ),
                                    6
                                )
                            ELSE 0 END AS share
                        FROM base b
                        LEFT JOIN codes c
                            ON c.account_number = b.account_number
                           AND c.tax_unit_code = b.tax_unit_code
                        WHERE b.net IS NOT NULL AND b.gross IS NOT NULL AND b.gross > b.net
                    )
                    INSERT INTO data_propertyjurisdictionexemption (
                        account_number, tax_year, county, tax_unit_code, tax_unit_name,
                        exemption_code, exemption_description, exemption_amount,
                        exemption_percent, taxable_value, assessed_value, source,
                        created_at, updated_at
                    )
                    SELECT
                        b.account_number, b.tax_year, b.county, b.tax_unit_code, b.tax_unit_name,
                        '', '',
                        NULL::numeric, NULL::numeric,
                        b.gross,
                        CASE WHEN b.pct_district < 1
                            THEN greatest(b.gross, b.whole_value) ELSE b.gross
                        END,
                        b.source, %s, %s
                    FROM base b
                    UNION ALL
                    SELECT
                        r.account_number, r.tax_year, r.county, r.tax_unit_code, r.tax_unit_name,
                        coalesce(r.code, 'EXEMPT'),
                        coalesce(
                            r.descr, 'Exemption applied by HCAD (category not itemised)'
                        ),
                        CASE WHEN r.share * r.gross > %s
                            THEN round(r.gross - r.net / (1 - r.share), 2)
                            ELSE r.gross - r.net
                        END,
                        CASE WHEN r.share * r.gross > %s THEN r.share * 100 END,
                        NULL::numeric, NULL::numeric, r.source, %s, %s
                    FROM reduced r
                    """,
                    [
                        PCT_DISTRICT_ROUNDING,
                        stamp,
                        stamp,
                        PERCENTAGE_EXEMPTION_MINIMUM,
                        PERCENTAGE_EXEMPTION_MINIMUM,
                        stamp,
                        stamp,
                    ],
                )
                inserted = cursor.rowcount
                operation.evidence.update(rows_deleted=deleted, rows_inserted=inserted)

                wrong = self._verify_applied(cursor, tax_year)
                if wrong:
                    raise CommandError(
                        f"Post-insert verification failed on {wrong:,} (account, unit) pairs: "
                        "stored gross minus stored exemptions does not reproduce HCAD's "
                        "taxable_val. Rolling back."
                    )

        operation.evidence["committed"] = True

        self.stdout.write(
            self.style.SUCCESS(
                f"Harris jurisdiction data for {tax_year}: replaced {deleted:,} rows with "
                f"{inserted:,}, every one reproducing HCAD's own taxable value."
            )
        )
