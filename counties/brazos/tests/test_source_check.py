"""The weekly BCAD source check warns the operator and loads nothing (#509).

Each case runs the scheduled task and reads what it stored. The published dataset comes from the
real import commands, and ``FakeBcad`` answers the requests. The warnings are written out here as
literals from the ticket.
"""

from __future__ import annotations

import os
import re
import tempfile
import zipfile
from datetime import UTC, datetime
from decimal import Decimal
from email.utils import format_datetime
from html import unescape
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import requests
from celery.schedules import crontab
from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.html import strip_tags

from counties.brazos.models import BrazosPropertySnapshot, PropertyAccount
from counties.brazos.parsers.pacs import ENTITY_INFO_DESCRIPTION
from counties.brazos.portal import BCAD_PORTAL_URL, BCAD_RATES_URL, GIS_PORTAL_URL
from counties.brazos.tasks import check_bcad_sources
from counties.brazos.tests.fake_bcad import FakeBcad
from counties.brazos.tests.test_bcad_archives import (
    NEWER_LONGITUDE,
    NEWER_PARCELS,
    NEWER_VALUE,
    OLDER_PARCELS,
    OLDER_VALUE,
    PROP_ID,
    YEAR,
    BcadArchiveTestCase,
)
from counties.brazos.tests.test_import_brazos_assessment_history import _entity_info_line
from counties.brazos.tests.test_property_import import _stage_complete_pacs_export
from counties.common.import_writers import WriterConflict
from counties.common.models import CountyWriter, ImportCandidate, ImportOperation
from counties.common.tax_models import TaxUnitRate

CAD, GIS = "cad", "gis"
POSTED = datetime(2026, 8, 11, 20, tzinfo=UTC)
#: When the published archives were kept: after BCAD posted them.
KEPT = datetime(2026, 9, 30, 12, tzinfo=UTC)
#: Already 21 December in UTC, but still the 20th in Texas.
POSTED_AGAIN = datetime(2026, 12, 21, 4, tzinfo=UTC)

ANOTHER = (
    "BCAD has posted another 2026 {files}, dated {dated}. Load it with: python manage.py "
    "refresh_brazos_annual --year 2026 --force. It publishes at once unless it is held for review."
)
ANOTHER_BLOCKED = (
    "BCAD has posted another 2026 certified export, dated 2026-12-20. refresh_brazos_annual "
    "cannot load it now, because BCAD lists no GIS archive for 2026."
)
NEWER_YEAR = (
    "BCAD has posted property data for 2027. The published data is for 2026. Load it with: "
    "python manage.py refresh_brazos_annual --year 2027 --force. It publishes at once unless it is "
    "held for review."
)
HALF_A_YEAR = (
    "BCAD has posted the 2027 certified export, but its newest GIS archive is for 2026. The "
    "published data is for 2026. refresh_brazos_annual cannot load 2027 until its GIS archive is "
    "there too."
)
YEARS_APART = (
    "BCAD has posted the 2027 certified export, but its newest GIS archive is for 2028. The "
    "published data is for 2026. refresh_brazos_annual cannot load 2027 until its GIS archive is "
    "there too, and cannot load 2028 until its certified export is there too."
)


RATES = {"G1 – Brazos County": "$0.419700", "S1 – Bryan ISD": "$0.946900"}
NO_RATES = (
    "BCAD has posted the 2026 tax rates, and none are stored, so reports show no tax totals. Load "
    "them with: python manage.py import_brazos_tax_rates."
)
OTHER_RATES = (
    "BCAD's 2026 tax rates differ from the stored ones for: {units}. Load them with: python "
    "manage.py import_brazos_tax_rates."
)
RATES_NOT_CHECKED = "BCAD's tax-rate page could not be checked: {reason}"


def rates_page(heading: str, rates: dict[str, str] | list[tuple[str, str]]) -> bytes:
    """BCAD's tax-rate page with a row for each unit and its total rate."""
    pairs = rates.items() if isinstance(rates, dict) else rates
    rows = "".join(
        f"<tr><td>{unit}</td><td></td><td></td><td>{rate}</td></tr>" for unit, rate in pairs
    )
    return (
        f'<html><meta charset="utf-8"><table><tr><th colspan="4">{heading}</th></tr>'
        f"<tr><th>JURISDICTION</th><th>M&amp;O</th><th>I&amp;S</th><th>TOTAL RATE</th></tr>{rows}"
        "</table></html>"
    ).encode()


def certified_archive(year: int, assessed: int) -> bytes:
    """A complete certified export of ``year`` with one property."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _stage_complete_pacs_export(root, year)
        export = root / "extracted" / str(year)
        info = export / "APPRAISAL_INFO.TXT"
        row = info.read_text().rstrip("\n")
        info.write_text(row[:608] + "Candidate owner" + row[623:] + "\n")
        value = f"{assessed:015d}"
        (export / ENTITY_INFO_DESCRIPTION.filename).write_text(
            _entity_info_line(
                PROP_ID,
                f"0{year}",
                "G1",
                assessed_raw=value,
                market_raw=value,
                appraised_raw=value,
            )
            + "\n"
        )
        with zipfile.ZipFile(root / "export.zip", "w") as archive:
            for source in export.iterdir():
                archive.write(source, source.name)
        return (root / "export.zip").read_bytes()


class SourceCheckTestCase(BcadArchiveTestCase):
    """BCAD's site with one certified export and one GIS archive for 2026."""

    maxDiff = None

    def setUp(self):
        super().setUp()
        self.bcad = FakeBcad()
        self.offered: dict[tuple[str, int], list[str]] = {}
        self.offer(CAD, YEAR, certified_archive(YEAR, OLDER_VALUE))
        self.offer(GIS, YEAR, self.parcels())
        self.show_rates(RATES)
        for code, rate in (("G1", "0.004197"), ("S1", "0.009469")):
            TaxUnitRate.objects.create(
                county="brazos", tax_year=YEAR, tax_unit_code=code, adopted_rate=Decimal(rate)
            )

    def show_rates(
        self, rates: dict[str, str] | list[tuple[str, str]], heading: str = f"{YEAR} TAX RATES"
    ) -> None:
        self.bcad.files[BCAD_RATES_URL] = rates_page(heading, rates)

    def parcels(self, *, newer: bool = False) -> bytes:
        self.stage_gis(NEWER_PARCELS if newer else OLDER_PARCELS, newer=newer)
        content = self.gis_archive.read_bytes()
        self.gis_archive.unlink()
        return content

    def offer(
        self,
        stage: str,
        year: int,
        content: bytes,
        *,
        posted: datetime = POSTED,
        address: str = "file",
    ) -> str:
        """Put ``content`` on BCAD's site as the one archive of ``stage`` for ``year``."""
        url = f"https://brazoscad.org/{stage}-{year}-{address}.zip"
        self.bcad.files[url] = content
        self.date(url, posted)
        self.list_links(stage, year, [url])
        return url

    def date(self, url: str, posted: datetime) -> None:
        self.bcad.heads[url] = (
            200,
            {
                "Content-Length": str(len(self.bcad.files[url])),
                "Last-Modified": format_datetime(posted, usegmt=True),
            },
        )

    def list_links(self, stage: str, year: int, urls: list[str]) -> None:
        self.offered[stage, year] = urls
        for page, kind, text in (
            (BCAD_PORTAL_URL, CAD, "Download {} Certified Data"),
            (GIS_PORTAL_URL, GIS, "{} Certified Shapefiles Download"),
        ):
            self.bcad.links[page] = [
                (text.format(linked), url)
                for (listed, linked), listed_urls in self.offered.items()
                if listed == kind
                for url in listed_urls
            ]

    def publish_offered(self, command: str = "refresh_brazos_annual", *flags: str) -> None:
        """Publish what BCAD offers, and date the kept archives after BCAD's."""
        with self.bcad.online():
            candidate = self.publish(command, *flags, download=True)
        for source in candidate.sources:
            if source["path"].endswith(".zip"):
                os.utime(source["path"], (KEPT.timestamp(), KEPT.timestamp()))

    def follow(self, warning: str) -> None:
        """Run the command that ``warning`` names, as it is written there."""
        (command,) = re.findall(r"python manage\.py (.+?)\. ", warning)
        with self.bcad.online():
            self.run_command(*command.split(), download=True)
        self.assertEqual(ImportCandidate.objects.latest("created_at").state, "published")

    def untouched(self) -> dict[str, object]:
        """Everything the check must leave as it is."""
        return {
            "candidates": list(ImportCandidate.objects.order_by("pk").values()),
            "properties": list(PropertyAccount.objects.order_by("pk").values()),
            "rates": list(TaxUnitRate.objects.order_by("pk").values()),
            "files": {
                str(path): (path.stat().st_size, path.stat().st_mtime)
                for path in sorted(self.root.rglob("*"))
            },
        }

    def check(self) -> ImportOperation:
        """Run the scheduled task and return the operation it recorded."""
        before, operations = self.untouched(), ImportOperation.objects.count()
        with self.bcad.online():
            result = check_bcad_sources.apply(throw=True).get()

        self.assertEqual(self.untouched(), before)
        self.assertEqual(self.bcad.downloaded, [])
        self.assertEqual(ImportOperation.objects.count(), operations + 1)
        operation = ImportOperation.objects.get(pk=result["operation_id"])
        self.assertEqual(
            (operation.county, operation.intent, operation.origin),
            ("brazos", "source_check", "celery"),
        )
        self.assertEqual(
            operation.status, "completed_with_warnings" if operation.warnings else "completed"
        )
        self.assertEqual(
            (result["status"], result["warnings"]), (operation.status, operation.warnings)
        )
        self.assertEqual(operation.errors, [])
        return operation


class NothingNewTests(SourceCheckTestCase):
    def test_the_published_files_are_still_the_ones_offered(self):
        self.publish_offered()

        self.assertEqual(self.check().warnings, [])
        self.assertCountEqual(
            self.bcad.requests,
            [
                ("GET", BCAD_PORTAL_URL),
                ("GET", GIS_PORTAL_URL),
                ("HEAD", self.offered[CAD, YEAR][0]),
                ("HEAD", self.offered[GIS, YEAR][0]),
                ("GET", BCAD_RATES_URL),
            ],
        )

    def test_without_a_published_dataset_nothing_is_asked(self):
        self.assertEqual(self.check().warnings, [])
        self.assertEqual(self.bcad.requests, [])


class AnotherFileTests(SourceCheckTestCase):
    """BCAD offers another file for the published year."""

    def setUp(self):
        super().setUp()
        self.publish_offered()

    def test_a_later_date_alone_counts(self):
        for stage, files in ((CAD, "certified export"), (GIS, "GIS archive")):
            with self.subTest(stage):
                (url,) = self.offered[stage, YEAR]
                self.date(url, POSTED_AGAIN)

                self.assertEqual(
                    self.check().warnings, [ANOTHER.format(files=files, dated="2026-12-20")]
                )

                self.date(url, POSTED)

    def test_another_size_alone_counts(self):
        for stage, files in ((CAD, "certified export"), (GIS, "GIS archive")):
            with self.subTest(stage):
                (url,) = self.offered[stage, YEAR]
                published = self.bcad.files[url]
                self.bcad.files[url] = published + b"!"
                self.date(url, datetime(2026, 7, 1, 15, tzinfo=UTC))

                self.assertEqual(
                    self.check().warnings, [ANOTHER.format(files=files, dated="2026-07-01")]
                )

                self.bcad.files[url] = published
                self.date(url, POSTED)

    def test_two_other_files_share_a_warning_with_the_later_date(self):
        self.date(self.offered[CAD, YEAR][0], POSTED_AGAIN)
        self.date(self.offered[GIS, YEAR][0], datetime(2026, 11, 3, 15, tzinfo=UTC))

        self.assertEqual(
            self.check().warnings,
            [ANOTHER.format(files="certified export and GIS archive", dated="2026-12-20")],
        )

    def test_a_second_of_difference_is_not_another_file(self):
        (url,) = self.offered[CAD, YEAR]
        self.date(url, KEPT.replace(second=1))
        self.assertEqual(self.check().warnings, [])

        self.date(url, KEPT.replace(second=2))
        self.assertEqual(
            self.check().warnings, [ANOTHER.format(files="certified export", dated="2026-09-30")]
        )

    def test_a_new_address_alone_does_not_count(self):
        for stage in (CAD, GIS):
            self.offer(stage, YEAR, self.bcad.files[self.offered[stage, YEAR][0]], address="moved")

        self.assertEqual(self.check().warnings, [])

    def test_the_warning_is_in_the_admin_list_and_the_worker_log_each_week(self):
        self.date(self.offered[CAD, YEAR][0], POSTED_AGAIN)
        expected = ANOTHER.format(files="certified export", dated="2026-12-20")

        with self.assertLogs("counties.brazos.source_check", level="WARNING") as logs:
            self.check()

        self.assertEqual([record.getMessage() for record in logs.records], [expected])
        self.client.force_login(
            get_user_model().objects.create_superuser("operator", password="test")
        )
        page = self.client.get(reverse("admin:data_importoperation_changelist")).content.decode()
        listed = re.findall(r'<td class="field-stored_warnings">(.*?)</td>', page)
        self.assertIn(expected, [unescape(strip_tags(cell)) for cell in listed])

        self.assertEqual(self.check().warnings, [expected], "It is repeated until it is loaded.")

    def test_following_the_warning_loads_the_files_and_ends_it(self):
        self.offer(CAD, YEAR, certified_archive(YEAR, NEWER_VALUE), posted=POSTED_AGAIN)
        self.offer(GIS, YEAR, self.parcels(newer=True), posted=POSTED_AGAIN)
        (warning,) = self.check().warnings

        self.follow(warning)

        account = PropertyAccount.objects.get(prop_id=PROP_ID, tax_year=YEAR)
        self.assertEqual(account.assessed_value, NEWER_VALUE)
        self.assertEqual(self.longitude(YEAR), NEWER_LONGITUDE)
        self.assertEqual(self.check().warnings, [])

    def test_no_command_is_named_while_bcad_lists_no_gis_archive_of_the_year(self):
        self.offer(CAD, YEAR, certified_archive(YEAR, NEWER_VALUE), posted=POSTED_AGAIN)
        self.offer(GIS, YEAR + 1, self.parcels(newer=True))
        self.list_links(GIS, YEAR, [])

        self.assertEqual(self.check().warnings, [ANOTHER_BLOCKED])

        with self.bcad.online(), self.assertRaisesMessage(CommandError, "no GIS archive for 2026"):
            self.run_command("refresh_brazos_annual", "--year", str(YEAR), "--force", download=True)

    def test_a_newer_gis_archive_hides_no_file_of_the_published_year(self):
        """The refresh takes the archive of the year that it is given (#693)."""
        self.offer(CAD, YEAR, certified_archive(YEAR, NEWER_VALUE), posted=POSTED_AGAIN)
        self.offer(GIS, YEAR, self.parcels(newer=True), posted=POSTED_AGAIN)
        self.offer(GIS, YEAR + 1, self.parcels())
        (warning,) = self.check().warnings
        self.assertEqual(
            warning, ANOTHER.format(files="certified export and GIS archive", dated="2026-12-20")
        )

        self.follow(warning)

        self.assertEqual(self.longitude(YEAR), NEWER_LONGITUDE)
        self.assertEqual(self.check().warnings, [])


class TaxRateTests(SourceCheckTestCase):
    """BCAD's adopted rates against the stored ones of the published year (#628)."""

    def setUp(self):
        super().setUp()
        self.publish_offered()

    def load_rates(self, warning: str) -> None:
        """Run the command that ``warning`` names, after which the check has nothing to say."""
        self.assertTrue(warning.endswith("python manage.py import_brazos_tax_rates."), warning)
        with self.bcad.online():
            self.run_command("import_brazos_tax_rates", download=True)
        self.assertEqual(self.check().warnings, [])

    def test_no_rates_are_stored(self):
        TaxUnitRate.objects.all().delete()
        TaxUnitRate.objects.create(
            county="harris", tax_year=YEAR, tax_unit_code="G1", adopted_rate=Decimal("0.01")
        )
        TaxUnitRate.objects.create(
            county="brazos", tax_year=YEAR - 1, tax_unit_code="G1", adopted_rate=Decimal("0.01")
        )

        self.assertEqual(self.check().warnings, [NO_RATES])

        self.load_rates(NO_RATES)

    def test_a_unit_differs(self):
        cases = [
            ("a changed rate", {"S1 – Bryan ISD": "$0.95"}, "S1 (Bryan ISD)"),
            ("a new unit", {"A9 – Fire District": "$0.1"}, "A9 (Fire District)"),
            ("a rate that went to 0", {"S1 – Bryan ISD": "$0.000000"}, "S1 (Bryan ISD)"),
            (
                "several",
                {"S1 – Bryan ISD": "$0", "G1 – Brazos County": "$0.5"},
                "G1 (Brazos County), S1 (Bryan ISD)",
            ),
        ]
        stored = list(TaxUnitRate.objects.all())
        for case, change, units in cases:
            with self.subTest(case):
                TaxUnitRate.objects.all().delete()
                TaxUnitRate.objects.bulk_create(stored)
                self.show_rates(dict(reversed((RATES | change).items())))
                warning = OTHER_RATES.format(units=units)

                self.assertEqual(self.check().warnings, [warning])

                self.load_rates(warning)

    def test_there_is_nothing_to_load(self):
        zero = dict.fromkeys(RATES, "$0.000000")
        cases = [
            ("an earlier year", dict.fromkeys(RATES, "$0.5"), "2025 TAX RATES", True),
            ("a later year", dict.fromkeys(RATES, "$7000"), "2027 TAX RATES", True),
            ("another year without rows to read", {"Total": "?"}, "2025 TAX RATES", True),
            ("nothing adopted yet", zero, "2026 TAX RATES", False),
            ("a unit left the page", {"S1 – Bryan ISD": "$0.9469"}, "2026 TAX RATES", True),
            (
                "another name",
                {"G1 – The County": "$0.4197", "S1 – Bryan ISD": "$0.9469"},
                "2026 TAX RATES",
                True,
            ),
        ]
        for case, rates, heading, stored in cases:
            with self.subTest(case):
                self.show_rates(rates, heading)
                if stored:
                    self.assertEqual(self.check().warnings, [])
                    continue
                kept = list(TaxUnitRate.objects.all())
                TaxUnitRate.objects.all().delete()
                self.assertEqual(self.check().warnings, [])
                TaxUnitRate.objects.bulk_create(kept)

    def test_a_rate_is_compared_as_it_is_stored(self):
        for case, rates in (
            ("more digits than the column", [("G1 – Brazos County", "$0.4434745")]),
            (
                "a unit with a rate and a 0",
                [("G1 – A", "$0.4"), ("G1 – B", "$0"), ("S1 – C", "$1")],
            ),
            ("a 0 before the rate", [("G1 – A", "$0"), ("G1 – B", "$0.45"), ("S1 – C", "$1")]),
            ("two rates of a unit", [("G1 – A", "$0.4"), ("G1 – B", "$0.7"), ("S1 – C", "$1")]),
        ):
            with self.subTest(case):
                self.show_rates(rates)
                (warning,) = self.check().warnings
                self.load_rates(warning)

    def test_the_page_cannot_be_checked(self):
        url = BCAD_RATES_URL
        table = "<table><tr><th>2026 TAX RATES</th></tr></table>"
        cases = [
            (ConnectionError("down"), None, f"the request for {url} failed: down"),
            (503, None, f"BCAD answered 503 for {url}"),
            (
                None,
                b"<p>Moved</p>",
                f"No <table> found at {url}. The page layout may have changed.",
            ),
            (
                None,
                table.encode(),
                f"Expected a heading row + header row + data rows at {url}, found only 1 <tr> "
                "elements.",
            ),
            (None, rates_page("TAX RATES", RATES), "its heading names no year: 'TAX RATES'"),
            (
                None,
                rates_page("2026 TAX RATES", {"G1 – Brazos County": "$419.7"}),
                "Out-of-range tax rate '$419.7' for G1",
            ),
            (
                None,
                rates_page("2026 TAX RATES", {"Total": "$1"}),
                "No jurisdiction rows parsed; the page layout may have changed.",
            ),
        ]
        self.date(self.offered[CAD, YEAR][0], POSTED_AGAIN)
        another = ANOTHER.format(files="certified export", dated="2026-12-20")
        for failure, content, reason in cases:
            with self.subTest(reason):
                if isinstance(failure, ConnectionError):
                    failure = requests.ConnectionError(*failure.args)
                self.bcad.pages = {url: failure} if failure else {}
                if content:
                    self.bcad.files[url] = content

                self.assertEqual(
                    self.check().warnings, [another, RATES_NOT_CHECKED.format(reason=reason)]
                )

    def test_the_rows_that_can_be_read_are_compared(self):
        rows = [
            ("S1 - Bryan ISD", "$0.9469"),
            ("G1 – Brazos County", "$0.5"),
            ("Total", ""),
            ("", ""),
            ("C1 – College Station", "pending"),
        ]
        self.show_rates(rows)
        unread = "'S1 - Bryan ISD', 'Total', 'C1 – College Station'"
        self.date(self.offered[CAD, YEAR][0], POSTED_AGAIN)

        self.assertEqual(
            self.check().warnings,
            [
                ANOTHER.format(files="certified export", dated="2026-12-20"),
                OTHER_RATES.format(units="G1 (Brazos County)"),
                RATES_NOT_CHECKED.format(reason=f"these rows could not be read: {unread}"),
            ],
        )

        with self.bcad.online():
            self.run_command("import_brazos_tax_rates", download=True)
        operation = ImportOperation.objects.get(intent="tax_rates")
        self.assertIn(f"Skipped 3 source rows: {unread}", operation.warnings)
        self.assertEqual(operation.evidence["rows_skipped"], 3)

    def test_the_rates_come_after_the_files(self):
        self.show_rates(RATES | {"S1 – Bryan ISD": "$0.95", "Total": "$1"})
        self.date(self.offered[CAD, YEAR][0], POSTED_AGAIN)
        self.bcad.pages = {GIS_PORTAL_URL: 503}

        warnings = self.check().warnings

        self.assertEqual(
            [warning.split(" could not")[0].split(",")[0] for warning in warnings],
            [
                "BCAD has posted another 2026 certified export",
                "BCAD's 2026 tax rates differ from the stored ones for: S1 (Bryan ISD). Load them "
                "with: python manage.py import_brazos_tax_rates.",
                "BCAD's GIS page",
                "BCAD's tax-rate page",
            ],
        )

    def test_a_newer_year_to_load_comes_first(self):
        TaxUnitRate.objects.all().delete()
        self.offer(CAD, YEAR + 1, certified_archive(YEAR + 1, NEWER_VALUE))
        self.offer(GIS, YEAR + 1, self.parcels(newer=True))

        self.assertEqual(self.check().warnings, [NEWER_YEAR])
        self.assertNotIn(("GET", BCAD_RATES_URL), self.bcad.requests)


class NewerYearTests(SourceCheckTestCase):
    def setUp(self):
        super().setUp()
        self.publish_offered()
        self.offer(CAD, YEAR + 1, certified_archive(YEAR + 1, NEWER_VALUE))

    def test_following_the_warning_loads_the_newer_year_and_ends_it(self):
        self.offer(GIS, YEAR + 1, self.parcels(newer=True))
        (warning,) = self.check().warnings
        self.assertEqual(warning, NEWER_YEAR)

        self.follow(warning)

        self.assertEqual(BrazosPropertySnapshot.objects.get(is_active=True).tax_year, YEAR + 1)
        self.assertEqual(self.longitude(YEAR + 1), NEWER_LONGITUDE)
        self.assertEqual(self.check().warnings, [])

    def end_with_a_space(self, *pages: str) -> None:
        """Put a space after the address of each 2027 link on these pages."""
        for page in pages:
            self.bcad.links[page] = [
                (text, f"{address} " if str(YEAR + 1) in text else address)
                for text, address in self.bcad.links[page]
            ]

    def test_a_space_after_an_address_hides_no_newer_year(self):
        self.offer(GIS, YEAR + 1, self.parcels(newer=True))
        links = {page: list(listed) for page, listed in self.bcad.links.items()}
        for pages in ((BCAD_PORTAL_URL,), (GIS_PORTAL_URL,), (BCAD_PORTAL_URL, GIS_PORTAL_URL)):
            with self.subTest(pages):
                self.bcad.links = {page: list(listed) for page, listed in links.items()}
                self.end_with_a_space(*pages)

                self.assertEqual(self.check().warnings, [NEWER_YEAR])

    def test_an_import_without_a_year_loads_the_newest_one_with_a_space_after_it(self):
        self.offer(GIS, YEAR + 1, self.parcels(newer=True))
        self.end_with_a_space(BCAD_PORTAL_URL, GIS_PORTAL_URL)

        with self.bcad.online():
            self.run_command("refresh_brazos_annual", "--force", download=True)

        self.assertEqual(BrazosPropertySnapshot.objects.get(is_active=True).tax_year, YEAR + 1)
        self.assertEqual(
            self.bcad.downloaded, [*self.offered[CAD, YEAR + 1], *self.offered[GIS, YEAR + 1]]
        )

    def test_the_named_command_replaces_an_export_that_a_history_import_kept(self):
        years = ("--start-year", str(YEAR + 1), "--end-year", str(YEAR + 1))
        self.offer(CAD, YEAR + 1, certified_archive(YEAR + 1, OLDER_VALUE) + b"older")
        with self.bcad.online():
            self.run_command("import_brazos_assessment_history", *years, download=True)
        self.assertTrue(self.bcad.downloaded)
        self.offer(CAD, YEAR + 1, certified_archive(YEAR + 1, NEWER_VALUE), posted=POSTED_AGAIN)
        self.offer(GIS, YEAR + 1, self.parcels(newer=True))

        self.follow(self.check().warnings[0])

        account = PropertyAccount.objects.get(prop_id=PROP_ID, tax_year=YEAR + 1)
        self.assertEqual(account.assessed_value, NEWER_VALUE)
        self.assertEqual(self.check().warnings, [])

    def test_a_newer_year_between_the_published_one_and_the_newest_gis_archive(self):
        self.offer(GIS, YEAR + 2, self.parcels(newer=True))

        self.assertEqual(self.check().warnings, [YEARS_APART])

        for year, reason in (
            (YEAR + 1, "no GIS archive for 2027"),
            (YEAR + 2, "certified archive for 2028"),
        ):
            with self.bcad.online(), self.assertRaisesMessage(CommandError, reason):
                self.run_command("refresh_brazos_annual", "--year", str(year), download=True)

    def test_a_gis_archive_of_a_still_newer_year_hides_no_complete_year(self):
        self.offer(GIS, YEAR + 1, self.parcels(newer=True))
        self.offer(GIS, YEAR + 2, self.parcels())
        (warning,) = self.check().warnings
        self.assertEqual(warning, NEWER_YEAR)

        self.follow(warning)

        self.assertEqual(BrazosPropertySnapshot.objects.get(is_active=True).tax_year, YEAR + 1)
        self.assertEqual(self.longitude(YEAR + 1), NEWER_LONGITUDE)

    def test_a_newer_year_with_two_gis_archives_cannot_be_loaded(self):
        urls = [f"https://brazoscad.org/{name}.zip" for name in ("one", "two")]
        self.list_links(GIS, YEAR + 1, urls)

        self.assertEqual(
            self.check().warnings,
            [
                "BCAD's GIS page could not be checked: BCAD lists more than one GIS archive for "
                f"2027: {urls[0]} and {urls[1]}"
            ],
        )

    def test_a_newer_year_leaves_out_another_file_for_the_published_one(self):
        self.offer(GIS, YEAR + 1, self.parcels(newer=True))
        self.date(self.offered[CAD, YEAR][0], POSTED_AGAIN)

        self.assertEqual(self.check().warnings, [NEWER_YEAR])

    def test_the_export_alone_means_waiting(self):
        self.assertEqual(self.check().warnings, [HALF_A_YEAR])

        self.date(self.offered[CAD, YEAR][0], POSTED_AGAIN)
        self.assertEqual(
            self.check().warnings,
            [ANOTHER.format(files="certified export", dated="2026-12-20"), HALF_A_YEAR],
        )

        with self.bcad.online(), self.assertRaisesMessage(CommandError, "no GIS archive for 2027"):
            self.run_command("refresh_brazos_annual", "--year", str(YEAR + 1), download=True)

    def test_the_export_alone_while_the_gis_page_cannot_be_read(self):
        self.bcad.pages = {GIS_PORTAL_URL: 503}

        (warning,) = self.check().warnings

        self.assertTrue(warning.startswith("BCAD's GIS page could not be checked: "), warning)


class PartialDatasetTests(SourceCheckTestCase):
    """A dataset that load_brazos_cad published has no GIS archive."""

    def setUp(self):
        super().setUp()
        self.publish_offered("load_brazos_cad")

    def test_the_rates_are_compared(self):
        self.show_rates(RATES | {"S1 – Bryan ISD": "$0.95"})

        self.assertEqual(self.check().warnings, [OTHER_RATES.format(units="S1 (Bryan ISD)")])

    def test_the_missing_gis_archive_is_not_compared(self):
        self.date(self.offered[GIS, YEAR][0], POSTED_AGAIN)

        self.assertEqual(self.check().warnings, [])

    def test_another_export_is_reported(self):
        self.date(self.offered[CAD, YEAR][0], POSTED_AGAIN)

        self.assertEqual(
            self.check().warnings, [ANOTHER.format(files="certified export", dated="2026-12-20")]
        )

        self.list_links(GIS, YEAR, [])
        self.offer(GIS, YEAR - 1, self.parcels())
        self.assertEqual(self.check().warnings, [ANOTHER_BLOCKED.format(gis_year=2025)])


class OpenQuestionTests(SourceCheckTestCase):
    """What the check cannot find out is a warning, and does not stop the other questions."""

    def setUp(self):
        super().setUp()
        self.publish_offered()
        (self.cad_url,), (self.gis_url,) = self.offered[CAD, YEAR], self.offered[GIS, YEAR]

    def candidate(self) -> ImportCandidate:
        return ImportCandidate.objects.get(county="brazos", state="published")

    def kept(self, stage: str) -> Path:
        (path,) = [
            Path(source["path"])
            for source in self.candidate().sources
            if source["stage"] == stage and source["path"].endswith(".zip")
        ]
        return path

    def assert_one_warning(self, start: str, *parts: str) -> None:
        (warning,) = self.check().warnings
        self.assertTrue(warning.startswith(start), warning)
        for part in parts:
            self.assertIn(part, warning)

    def test_an_answer_that_says_nothing_about_a_file(self):
        dated = {"Content-Length": "5", "Last-Modified": format_datetime(POSTED, usegmt=True)}
        for url, file in (
            (self.cad_url, "2026 certified export"),
            (self.gis_url, "2026 GIS archive"),
        ):
            for answer, reason in (
                (requests.ReadTimeout("Read timed out"), "Read timed out"),
                (requests.ConnectionError("Connection refused"), "Connection refused"),
                ((500, dated), "500"),
                ((404, dated), "404"),
                ((200, {"Last-Modified": dated["Last-Modified"]}), "Content-Length"),
                ((200, {**dated, "Content-Length": "0"}), "Content-Length"),
                ((200, {**dated, "Content-Length": "many"}), "Content-Length"),
                ((200, {"Content-Length": "5"}), "Last-Modified"),
                ((200, {**dated, "Last-Modified": "yesterday"}), "Last-Modified"),
            ):
                with self.subTest(file=file, answer=answer):
                    self.bcad.heads[url] = answer

                    self.assert_one_warning(f"BCAD's {file} could not be checked: ", reason)

            self.date(url, POSTED)

    def test_a_page_that_cannot_be_read_leaves_the_answers_of_the_other(self):
        for page, name, url, files in (
            (BCAD_PORTAL_URL, "certified data page", self.gis_url, "GIS archive"),
            (GIS_PORTAL_URL, "GIS page", self.cad_url, "certified export"),
        ):
            for answer, reason in (
                (requests.ReadTimeout("Read timed out"), "Read timed out"),
                (503, "503"),
                ([("Export layout", "/layout.zip")], "The portal layout may have changed."),
            ):
                with self.subTest(page=name, answer=answer):
                    links = self.bcad.links[page]
                    self.bcad.pages = {page: answer} if not isinstance(answer, list) else {}
                    self.bcad.links[page] = answer if isinstance(answer, list) else links
                    self.assert_one_warning(f"BCAD's {name} could not be checked: ", reason)

                    # The refresh reads both pages, so its command is not named.
                    self.date(url, POSTED_AGAIN)
                    found, unchecked = self.check().warnings
                    self.assertEqual(
                        found, f"BCAD has posted another 2026 {files}, dated 2026-12-20."
                    )
                    self.assertTrue(unchecked.startswith(f"BCAD's {name} could not be checked: "))

                    self.date(url, POSTED)
                    self.bcad.pages, self.bcad.links[page] = {}, links

    def test_both_pages_failing_are_two_warnings(self):
        self.bcad.pages = {BCAD_PORTAL_URL: 500, GIS_PORTAL_URL: 502}

        first, second = self.check().warnings

        self.assertIn("certified data page could not be checked: ", first)
        self.assertIn("GIS page could not be checked: ", second)

    def test_no_command_is_named_while_the_other_file_is_unknown(self):
        self.date(self.gis_url, POSTED_AGAIN)
        self.bcad.heads[self.cad_url] = (500, {})

        found, unchecked = self.check().warnings

        self.assertEqual(found, "BCAD has posted another 2026 GIS archive, dated 2026-12-20.")
        self.assertIn("2026 certified export could not be checked: ", unchecked)

    def test_the_published_years_export_is_not_listed_or_listed_twice(self):
        self.offer(CAD, YEAR - 1, certified_archive(YEAR - 1, OLDER_VALUE))
        self.list_links(CAD, YEAR, [])
        self.assert_one_warning("BCAD's 2026 certified export could not be checked: ", "lists no")

        second = self.cad_url.replace("file", "second")
        self.list_links(CAD, YEAR, [self.cad_url, second])
        self.assert_one_warning(
            "BCAD's 2026 certified export could not be checked: ", self.cad_url, second
        )

    def test_the_newest_year_has_two_gis_archives(self):
        second = self.gis_url.replace("file", "second")
        for urls in ([self.gis_url, second], [second, self.gis_url]):
            with self.subTest(urls):
                self.list_links(GIS, YEAR, urls)

                self.assertEqual(
                    self.check().warnings,
                    [
                        "BCAD's GIS page could not be checked: BCAD lists more than one GIS "
                        f"archive for 2026: {urls[0]} and {urls[1]}"
                    ],
                )

    def test_a_certified_link_with_an_address_that_cannot_be_parsed(self):
        for page, name, text in (
            (BCAD_PORTAL_URL, "certified data page", "Download {} Certified Data"),
            (GIS_PORTAL_URL, "GIS page", "{} Certified Shapefiles Download"),
        ):
            good = self.bcad.links[page]
            for year in (2019, YEAR, YEAR + 1):
                with self.subTest(page=name, year=year):
                    self.bcad.links[page] = [*good, (text.format(year), "http://[bad/x.zip")]

                    self.assertEqual(
                        self.check().warnings,
                        [
                            f"BCAD's {name} could not be checked: The address of the link "
                            f'"{text.format(year)}" at {page} cannot be read: '
                            "http://[bad/x.zip (Invalid IPv6 URL)"
                        ],
                    )
            self.bcad.links[page] = good

    def test_a_newer_year_with_two_exports_cannot_be_loaded(self):
        self.offer(GIS, YEAR + 1, self.parcels(newer=True))
        urls = [f"https://brazoscad.org/{name}.zip" for name in ("one", "two")]
        self.list_links(CAD, YEAR + 1, urls)

        self.assert_one_warning("BCAD's 2027 certified export could not be checked: ", *urls)

    def test_an_export_without_a_year_is_not_a_newer_one(self):
        self.bcad.links[BCAD_PORTAL_URL].append(("Certified Data", "/certified.zip"))

        self.assertEqual(self.check().warnings, [])

    def test_a_kept_archive_that_cannot_be_compared(self):
        for stage, file in ((CAD, "2026 certified export"), (GIS, "2026 GIS archive")):
            with self.subTest(stage, state="gone from disk"):
                kept = self.kept(stage)
                moved = kept.rename(kept.with_suffix(".moved"))
                self.assert_one_warning(
                    f"BCAD's {file} could not be compared with the published one: ", str(kept)
                )
                self.assertNotIn(("HEAD", self.offered[stage, YEAR][0]), self.bcad.requests)
                moved.rename(kept)

            with self.subTest(stage, state="not recorded"):
                candidate = self.candidate()
                recorded = candidate.sources
                candidate.sources = [
                    source for source in recorded if source["path"] != str(self.kept(stage))
                ]
                candidate.save()
                self.assert_one_warning(
                    f"BCAD's {file} could not be compared with the published one: ", "recorded"
                )
                candidate.sources = recorded
                candidate.save()

    def test_the_first_of_two_kept_archives_is_compared(self):
        candidate = self.candidate()
        inherited = self.downloads / "inherited.zip"
        inherited.write_bytes(b"an older export")
        candidate.sources.append({"path": str(inherited), "stage": CAD, "sha256": "0" * 64})
        candidate.save()
        self.assertEqual(self.check().warnings, [])

        candidate.sources.insert(0, candidate.sources.pop())
        candidate.save()
        self.assertEqual(
            self.check().warnings, [ANOTHER.format(files="certified export", dated="2026-08-11")]
        )


class CheckBesideImportsTests(SourceCheckTestCase):
    def setUp(self):
        super().setUp()
        self.publish_offered()

    def test_a_candidate_that_is_not_published_does_not_end_the_warning(self):
        content = certified_archive(YEAR, NEWER_VALUE)
        self.offer(CAD, YEAR, content, posted=POSTED_AGAIN)
        kept = self.downloads / "held.zip"
        kept.write_bytes(content)
        ImportCandidate.objects.create(
            county="brazos",
            operation=ImportOperation.objects.create(county="brazos", intent="annual"),
            state="awaiting_review",
            storage_schema="held",
            sources=[{"path": str(kept), "stage": CAD, "sha256": "0" * 64}],
        )

        self.assertEqual(
            self.check().warnings, [ANOTHER.format(files="certified export", dated="2026-12-20")]
        )

    def test_a_file_that_bcad_redirects_is_followed(self):
        for stage in (CAD, GIS):
            (url,) = self.offered[stage, YEAR]
            listed = url.replace("file", "listed")
            self.bcad.heads[listed] = (301, {"Location": url})
            self.list_links(stage, YEAR, [listed])

        self.assertEqual(self.check().warnings, [])

    def test_a_slow_answer_does_not_hold_the_county(self):
        sent = []
        request = requests.Session.request

        def watched(session, method, url, **options):
            held = CountyWriter.objects.filter(county="brazos", operation__isnull=False).exists()
            sent.append((options["timeout"] <= 30, held))
            return request(session, method, url, **options)

        with patch.object(requests.Session, "request", watched):
            self.check()

        self.assertEqual(sent, [(True, False)] * 5)

    def test_the_large_evidence_of_the_published_candidate_is_not_read(self):
        with self.bcad.online(), CaptureQueriesContext(connection) as queries:
            check_bcad_sources.apply(throw=True)

        read = " ".join(query["sql"] for query in queries)
        self.assertIn('"data_importcandidate"."sources"', read)
        self.assertNotIn('"data_importcandidate"."evidence"', read)

    def test_a_running_import_refuses_the_check(self):
        running = ImportOperation.objects.create(county="brazos", intent="annual")
        CountyWriter.objects.update_or_create(county="brazos", defaults={"operation": running})
        self.date(self.offered[CAD, YEAR][0], POSTED_AGAIN)
        before = self.untouched()

        with self.bcad.online(), self.assertRaises(WriterConflict):
            check_bcad_sources.apply(throw=True)

        refused = ImportOperation.objects.get(intent="source_check")
        self.assertEqual(refused.status, "failed")
        self.assertIn("competing import rejected", str(refused.errors))
        self.assertEqual(self.untouched(), before)
        running.refresh_from_db()
        self.assertEqual((running.status, running.finished_at), ("running", None))

    def test_the_next_import_starts_from_the_same_files_as_without_the_check(self):
        published = ImportCandidate.objects.get(state="published").operation
        self.check()

        self.publish("refresh_brazos_annual")

        operation = ImportOperation.objects.filter(intent="annual").latest("started_at")
        self.assertNotEqual(operation, published)
        self.assertEqual(set(operation.evidence["reused_from"].values()), {str(published.pk)})


class ScheduleTests(TestCase):
    def test_beat_runs_the_check_every_monday_morning(self):
        from taxprotest.celery import app

        (entry,) = [
            entry
            for entry in app.conf.beat_schedule.values()
            if entry["task"] == "counties.brazos.tasks.check_bcad_sources"
        ]

        self.assertEqual(entry["schedule"], crontab(day_of_week="monday", hour=6, minute=0))
        self.assertEqual(app.conf.timezone, "America/Chicago")
        self.assertGreater(entry["options"]["expires"], 0)
        self.assertEqual(check_bcad_sources.name, entry["task"])
        output = StringIO()
        call_command("check_deployment_readiness", stdout=output)
        self.assertIn("[OK] Celery beat schedule verified", output.getvalue())
