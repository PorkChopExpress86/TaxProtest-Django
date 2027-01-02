"""How BCAD's rate pages are found, and what happens when their list is not complete (#624)."""

from __future__ import annotations

from io import StringIO
from unittest.mock import patch

import requests
from django.core.management import CommandError, call_command
from django.test import TestCase

from counties.brazoria.models import BrazoriaPropertySnapshot, SnapshotOutcome
from counties.brazoria.portal import HOME_URL, RATES_HISTORICAL_URL, RatesNotShown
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


def unreadable(address: str, text: str, url: str) -> str:
    """What is said of a link on the page ``url`` whose address is ``http://[site_url]...``."""
    return (
        f'The address of the link "{text}" at {url} cannot be read: {address} '
        "('site_url' does not appear to be an IPv4 or IPv6 address)"
    )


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

    def test_a_year_that_no_page_lists_is_told_from_a_failed_download(self):
        with self.assertRaises(RatesNotShown) as raised:
            self.run_import("--year", "2027")
        self.assertEqual(
            str(raised.exception),
            "BCAD has no tax-rate workbook for 2027 (offered: 2024, 2025, 2026).",
        )

        for changes in (
            {current(2026): DOWN},  # A gap: the workbook can be on the page that failed.
            dict.fromkeys(self.pages, DOWN),
        ):
            with (
                self.subTest(changes),
                patch.dict(self.pages, changes),
                self.assertRaises(CommandError) as raised,
            ):
                self.run_import("--year", "2027")
            self.assertNotIsInstance(raised.exception, RatesNotShown)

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

    # ------------------------------------------------------------------ malformed links (#667)

    def assert_newest_not_known(self, found: str, gaps: str) -> None:
        self.assert_refused(
            f"The newest BCAD tax-rate workbook is not known (found: {found}). {INCOMPLETE}{gaps}. "
            "Pass --year YYYY, and --url too for a year that was not found."
        )

    def assert_imported(self, year: int, *warnings: str) -> None:
        """This year is stored, and the import both prints and stores these warnings."""
        TaxUnitRate.objects.all().delete()
        out = StringIO()
        call_command("import_brazoria_tax_rates", "--year", str(year), stdout=out)
        self.assertEqual(self.stored(), [year])
        self.assertEqual(ImportOperation.objects.latest("started_at").warnings, list(warnings))
        for warning in warnings:
            self.assertEqual(out.getvalue().count(warning), 1)
        TaxUnitRate.objects.all().delete()

    def test_a_malformed_workbook_link_leaves_the_good_ones_of_its_page(self):
        address = "http://[site_url]/files/2019-Rates.xlsx"
        bad = link(address, "2019 Tax Rates")
        self.pages[RATES_HISTORICAL_URL] = menu(2026) + books(2024) + bad + bad + books(2025)
        gap = unreadable(address, "2019 Tax Rates", RATES_HISTORICAL_URL)

        self.assert_newest_not_known("2024, 2025, 2026", gap)
        for year in (2024, 2025, 2026):
            self.assert_imported(year, INCOMPLETE + gap)
        self.assertEqual(self.rate_warnings(), [INCOMPLETE + gap])

    def test_a_malformed_link_to_the_only_workbook_of_a_page_is_named(self):
        address = "http://[site_url]/files/2026-rates.xlsx"
        self.pages[current(2026)] = menu(2026) + link(address, "2026 Tax Rates")
        gap = unreadable(address, "2026 Tax Rates", current(2026))

        self.assert_refused(
            f"No BCAD tax-rate workbook for 2026 was found (found: 2024, 2025). {INCOMPLETE}{gap}. "
            "Pass --year 2026 and --url to name the workbook.",
            "--year",
            "2026",
        )
        self.assert_imported(2025, INCOMPLETE + gap)

    def test_a_malformed_link_to_a_current_page_leaves_the_good_one(self):
        address = "http://[site_url]/2027-tax-rates/"
        bad = link(address, "2027 Tax Rates")
        self.pages[HOME_URL] = bad + menu(2026) + bad
        gap = unreadable(address, "2027 Tax Rates", HOME_URL)

        self.assert_newest_not_known("2024, 2025, 2026", gap)
        self.assert_imported(2026, INCOMPLETE + gap)
        self.assertEqual(self.rate_warnings(), [INCOMPLETE + gap])

    def test_the_other_menu_is_tried_when_the_home_page_has_only_a_malformed_link(self):
        address = "http://[site_url]/2026-Tax-Rates/"
        self.pages[HOME_URL] = menu() + link(address, "This year")

        self.assert_imported(2026, INCOMPLETE + unreadable(address, "This year", HOME_URL))

    def test_a_home_page_that_failed_is_named_beside_a_malformed_link(self):
        address = "http://[site_url]/2026-tax-rates/"
        self.pages[HOME_URL] = DOWN
        menu_link = link(address, "2026 Tax Rates")
        self.pages[RATES_HISTORICAL_URL] = menu() + menu_link + books(2024, 2025)
        bad = unreadable(address, "2026 Tax Rates", RATES_HISTORICAL_URL)

        self.assert_newest_not_known("2024, 2025", f"{failed(HOME_URL)}; {bad}")

    def test_rate_links_that_are_all_malformed_are_named(self):
        book, page = "http://[site_url]/2025-rates.xls", "http://[site_url]/2026-tax-rates/"
        self.pages[RATES_HISTORICAL_URL] = menu() + link(book, "2025")
        self.pages[HOME_URL] = menu() + link(page, "2026 Tax Rates")
        gaps = "; ".join(
            [
                unreadable(book, "2025", RATES_HISTORICAL_URL),
                unreadable(page, "2026 Tax Rates", HOME_URL),
            ]
        )
        message = f"No BCAD tax-rate spreadsheets could be read: {gaps}"
        for flags in ((), ("--year", "2026")):
            with self.subTest(flags):
                self.assert_refused(message, *flags)
        self.assertEqual(
            self.rate_warnings(), [f"BCAD's tax-rate workbooks could not be checked: {message}"]
        )

    def test_a_good_link_to_a_file_is_judged_by_the_address_it_leads_to(self):
        """A browser drops a line break or tab, and what follows ``;`` is not in the path."""
        for end in ("\n", "\t", ";v=1", "?v=1"):
            for name in ("2021-tax-rates.pdf", "2021-tax-rates.xlsx"):
                file = link(f"/files/{name}{end}", "2021 Tax Rates")
                with self.subTest(file), patch.dict(self.pages, {HOME_URL: menu(2026) + file}):
                    TaxUnitRate.objects.all().delete()
                    self.assertEqual((self.run_import().warnings, self.stored()), ([], [2026]))
                    self.assertEqual(self.rate_warnings(), [])

    def test_a_link_to_a_file_with_spaces_around_its_address_is_passed_over(self):
        """A browser ignores those spaces, so the link leads to the file (#739)."""
        for name in ("2021-tax-rates.pdf", "2015-tax-rates.xls", "2021-tax-rates.xlsx"):
            for address in (f"/files/{name} ", f" /files/{name}", f"  {SITE}/files/{name}  "):
                file = link(address, "2021 Tax Rates")
                with self.subTest(file), patch.dict(self.pages, {HOME_URL: menu(2026) + file}):
                    TaxUnitRate.objects.all().delete()
                    self.assertEqual((self.run_import().warnings, self.stored()), ([], [2026]))
                    self.assertEqual(self.rate_warnings(), [])

    def test_a_current_page_with_spaces_around_its_address_is_read(self):
        # Without its menu, the historical page cannot stand in for a link that was dropped.
        self.pages[RATES_HISTORICAL_URL] = books(2024, 2025)
        for address in (" /2026-tax-rates/ ", "/2026-tax-rates/ ", f" {current(2026)}"):
            home = menu() + link(address, "2026 Tax Rates")
            with self.subTest(address), patch.dict(self.pages, {HOME_URL: home}):
                TaxUnitRate.objects.all().delete()
                self.assertEqual((self.run_import().warnings, self.stored()), ([], [2026]))
                self.assertEqual(self.rate_warnings(), [])

    def test_a_malformed_current_page_with_spaces_around_its_address_is_named(self):
        address = "http://[site_url]/2027-tax-rates/"
        self.pages[HOME_URL] = link(f" {address} ", "2027 Tax Rates") + menu(2026)
        self.assert_newest_not_known(
            "2024, 2025, 2026", unreadable(address, "2027 Tax Rates", HOME_URL)
        )

    def test_a_workbook_with_spaces_around_its_address_is_found(self):
        """On either rates page, whether the home page works or not (#772)."""
        for url in (current(2026), RATES_HISTORICAL_URL):
            for address in ("/files/2027-rates.xlsx ", f"  {SITE}/files/2027-rates.xlsx  "):
                page = self.pages[url] + link(address, "2027 Tax Rates")
                for home in (menu(2026), DOWN, menu()):
                    changes = {url: page, HOME_URL: home}
                    with self.subTest(changes), patch.dict(self.pages, changes):
                        TaxUnitRate.objects.all().delete()
                        operation = self.run_import()
                        self.assertEqual((self.stored(), operation.warnings), ([2027], []))
                        self.assertEqual(
                            self.rate_warnings(),
                            [
                                "BCAD has posted the 2027 tax-rate workbook. The published data is "
                                "for 2026. Run import_brazoria_tax_rates --year 2027."
                            ],
                        )

    def test_a_malformed_link_that_is_no_current_page_does_no_harm(self):
        self.pages[HOME_URL] = menu(2026) + "".join(
            link(f"http://[site_url]/{path}", "Tax Rates")
            for path in (
                "historical-tax-rates/",
                "2021-Tax-Rates.PDF",
                "2021-tax-rates.pdf?download=1#page=2",
                "2015-rates.xls",
                "2025-rates.xlsx#top",
            )
        )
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
