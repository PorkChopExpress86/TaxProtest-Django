"""How BCAD's rate pages are found, and what happens when their list is not complete (#624)."""

from __future__ import annotations

from io import StringIO
from unittest.mock import patch

import requests
from django.core.management import CommandError, call_command
from django.test import TestCase

from counties.brazoria.models import BrazoriaPropertySnapshot, SnapshotOutcome
from counties.brazoria.portal import HOME_URL, RATES_HISTORICAL_URL
from counties.brazoria.source_check import run_source_check
from counties.brazoria.tests import test_cad_import as cad
from counties.brazoria.tests.helpers import write_xlsx_bytes
from counties.common.models import ImportOperation
from counties.common.tax_models import TaxUnitRate

SITE = "https://brazoriacad.org"
DOWN = requests.ConnectionError("down")
INCOMPLETE = "BCAD's list of tax-rate workbooks is not complete: "
NO_MENU = "no page that was read links to the current tax rates"


def link(address: str, text: str) -> str:
    return f'<a href="{address}">{text}</a>'


def menu(*years: int) -> str:
    """The menu of BCAD's pages: the historical rates, the current ones, and files."""
    return (
        link("/historical-tax-rates/", "Historical Tax Rates")
        + link("/uploads/2021-Tax-Rates.pdf", "2021 Tax Rates")
        + "".join(link(f"/{year}-tax-rates/", f"{year} Tax Rates") for year in years)
    )


def books(*years: int) -> str:
    return "".join(link(f"/files/{year}-rates.xlsx", f"{year} Tax Rates") for year in years)


def current(year: int) -> str:
    return f"{SITE}/{year}-tax-rates/"


def failed(url: str) -> str:
    return f"Failed to fetch BCAD page {url}: down"


def without_workbooks(url: str) -> str:
    return f"BCAD page {url} lists no tax-rate spreadsheet with a year"


class RatePageTests(TestCase):
    def setUp(self):
        cad.BrazoriaCadImportTests.setUp(self)
        self.pages: dict[str, str | Exception] = {
            HOME_URL: menu(2026),
            RATES_HISTORICAL_URL: menu(2026) + books(2024, 2025),
            current(2026): menu(2026) + books(2026),
        }
        self.head: list[tuple[int, dict[str, str]]] = []
        patcher = patch("requests.get", side_effect=self.get)
        patcher.start()
        self.addCleanup(patcher.stop)

    def get(self, url: str, **options: object) -> requests.Response:
        response = requests.Response()
        response.status_code, response.url = 200, url
        name = url.rsplit("/", 1)[-1]
        if name.endswith("-rates.xlsx"):
            heading = f"{name[:4]} TAX RATE"
            rows: list[list[object]] = [["CODE", "TAX ENTITY", heading], ["GBC", "County", 0.2]]
            response._content = write_xlsx_bytes(rows)
            response.headers["Content-Length"] = str(len(response.content))
            return response
        page = self.pages.get(url, DOWN)
        if isinstance(page, Exception):
            raise page
        response._content = page.encode()
        return response

    def run_import(self, *flags: str) -> ImportOperation:
        call_command("import_brazoria_tax_rates", *flags, stdout=StringIO())
        return ImportOperation.objects.latest("started_at")

    def stored(self) -> list[int]:
        rates = TaxUnitRate.objects.filter(county="brazoria")
        return sorted(rates.values_list("tax_year", flat=True))

    def assert_refused(self, message: str, *flags: str) -> None:
        with self.assertRaises(CommandError) as raised:
            self.run_import(*flags)
        self.assertEqual(str(raised.exception), message)
        self.assertEqual(self.stored(), [])

    def rate_warnings(self) -> list[str]:
        """What the source check says about the rates, with 2026 published."""
        BrazoriaPropertySnapshot.objects.get_or_create(
            tax_year=2026, outcome=SnapshotOutcome.COMPLETED, cad_source_year=2026
        )
        with patch("requests.head", side_effect=self.get):
            warnings = run_source_check(origin="test").warnings
        return [text for text in warnings if "tax-rate" in text and "compared" not in text]

    def test_complete_pages_give_the_newest_workbook_without_a_warning(self):
        operation = self.run_import()
        self.assertEqual((self.stored(), operation.warnings), ([2026], []))
        self.assertEqual(self.rate_warnings(), [])

    def test_without_a_year_an_incomplete_list_stops_the_import(self):
        two = menu(2026, 2027)
        for changes, found, gaps in (
            ({current(2026): DOWN}, "2024, 2025", failed(current(2026))),
            (
                {current(2026): link("/uploads/2026-Tax-Rates.pdf", "2026 Tax Rates")},
                "2024, 2025",
                without_workbooks(current(2026)),
            ),
            ({RATES_HISTORICAL_URL: DOWN}, "2026", failed(RATES_HISTORICAL_URL)),
            (
                {RATES_HISTORICAL_URL: menu(2026)},
                "2026",
                without_workbooks(RATES_HISTORICAL_URL),
            ),
            (
                {HOME_URL: menu(), RATES_HISTORICAL_URL: menu() + books(2024, 2025)},
                "2024, 2025",
                NO_MENU,
            ),
            (
                {HOME_URL: DOWN, RATES_HISTORICAL_URL: menu() + books(2024, 2025)},
                "2024, 2025",
                f"{failed(HOME_URL)}; {NO_MENU}",
            ),
            ({HOME_URL: two}, "2024, 2025, 2026", failed(current(2027))),
        ):
            with self.subTest(gaps, found=found), patch.dict(self.pages, changes):
                self.assert_refused(
                    f"The newest BCAD tax-rate workbook is not known (found: {found}). "
                    f"{INCOMPLETE}{gaps}. Pass --year YYYY, and --url too for a year that was not "
                    "found."
                )
                self.assertEqual(self.rate_warnings(), [INCOMPLETE + gaps])

    def test_with_a_year_an_incomplete_list_is_a_warning(self):
        self.pages[current(2026)] = DOWN
        gaps = INCOMPLETE + failed(current(2026))
        self.assert_refused(
            f"No BCAD tax-rate workbook for 2026 was found (found: 2024, 2025). {gaps}. Pass "
            "--year 2026 and --url to name the workbook.",
            "--year",
            "2026",
        )

        out = StringIO()
        call_command("import_brazoria_tax_rates", "--year", "2025", stdout=out)

        self.assertEqual(self.stored(), [2025])
        self.assertEqual(ImportOperation.objects.latest("started_at").warnings, [gaps])
        self.assertIn(gaps, out.getvalue())

        self.run_import("--year", "2026", "--url", f"{SITE}/files/2026-rates.xlsx")
        self.assertEqual(self.stored(), [2025, 2026])

    def test_the_current_page_is_found_through_the_menu(self):
        """In 2027 the menu leads to a new page, whether the old one is still there or not."""
        old = link("/files/2015-rates.xls", "2015 Tax Rates")
        self.pages[RATES_HISTORICAL_URL] = menu(2027) + old + books(2024, 2025, 2026)
        self.pages[current(2027)] = menu(2027) + books(2027)
        for home in (menu(2027), DOWN, menu()):
            for old_page in (self.pages[current(2026)], DOWN):
                changes = {HOME_URL: home, current(2026): old_page}
                with self.subTest(changes), patch.dict(self.pages, changes):
                    TaxUnitRate.objects.all().delete()
                    operation = self.run_import()
                    self.assertEqual((self.stored(), operation.warnings), ([2027], []))
                    self.assertEqual(
                        self.rate_warnings(),
                        [
                            "BCAD has posted the 2027 tax-rate workbook. The published data is for "
                            "2026. Run import_brazoria_tax_rates --year 2027."
                        ],
                    )

    def test_a_malformed_link_to_something_else_does_no_harm(self):
        malformed = link("http://[site_url]/contact", "Contact")
        self.pages[HOME_URL] = malformed + menu(2026)
        self.pages[RATES_HISTORICAL_URL] = malformed + menu(2026) + books(2025)
        for home in (self.pages[HOME_URL], DOWN):
            with self.subTest(home), patch.dict(self.pages, {HOME_URL: home}):
                TaxUnitRate.objects.all().delete()
                self.assertEqual((self.run_import().warnings, self.stored()), ([], [2026]))
                self.assertEqual(self.rate_warnings(), [])

    def test_no_workbook_at_all_keeps_its_message(self):
        self.pages.clear()
        gaps = "; ".join([failed(RATES_HISTORICAL_URL), failed(HOME_URL), NO_MENU])
        message = f"No BCAD tax-rate spreadsheets could be read: {gaps}"
        for flags in ((), ("--year", "2026")):
            with self.subTest(flags):
                self.assert_refused(message, *flags)
        self.assertEqual(
            self.rate_warnings(), [f"BCAD's tax-rate workbooks could not be checked: {message}"]
        )

    def test_two_addresses_for_a_year_are_still_refused(self):
        self.pages[RATES_HISTORICAL_URL] = menu(2026) + link("/old/2026-rates.xlsx", "2026")
        self.assert_refused(
            "BCAD lists more than one tax-rate workbook for 2026: "
            f"{SITE}/old/2026-rates.xlsx, {SITE}/files/2026-rates.xlsx"
        )

    # ------------------------------------------------------------------ the size BCAD gives

    def request(self, method: str, url: str, **options: object) -> requests.Response:
        """Only ``requests.head`` gets here. A redirect is followed only when it is asked for."""
        self.assertEqual(method, "head")
        status, headers = self.head[0]
        if status == 302 and options.get("allow_redirects"):
            status, headers = self.head[1]
        response = requests.Response()
        response.status_code, response.url = status, url
        response.headers.update(headers)
        return response

    def size_warnings(self, *answers: tuple[int, dict[str, str]]) -> list[str]:
        self.head = list(answers)
        with patch("requests.api.request", side_effect=self.request):
            warnings = run_source_check(origin="test").warnings
        return [text for text in warnings if "2026 tax-rate workbook" in text]

    def test_the_size_of_the_file_itself_is_compared(self):
        self.run_import()
        self.rate_warnings()
        workbook = f"{SITE}/files/2026-rates.xlsx"
        same = {"Content-Length": str(len(self.get(workbook).content))}
        unusable = (
            "BCAD's 2026 tax-rate workbook could not be checked: the answer for "
            f"{workbook} has no usable Content-Length"
        )
        another = (
            "BCAD has posted another 2026 tax-rate workbook (2026-rates.xlsx). Run "
            "import_brazoria_tax_rates --year 2026."
        )
        for answers, warnings in (
            (((200, same),), []),
            (((200, {"Content-Length": "99"}),), [another]),
            (((200, {}),), [unusable]),
            (((200, {"Content-Length": "0"}),), [unusable]),
            (((200, {"Content-Length": "abc"}),), [unusable]),
            (((302, {"Content-Length": "5"}), (200, same)), []),
            (((302, {}), (200, {"Content-Length": "99"})), [another]),
        ):
            with self.subTest(answers):
                self.assertEqual(self.size_warnings(*answers), warnings)
