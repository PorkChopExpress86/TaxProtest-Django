"""Ticket #315: the PDF keeps every tax warning inside the page.

``simple_pdf`` does not wrap, so the renderer breaks the warnings itself, as it does its
other notices. The checks are the stream assertions ADR-0017 asks for. Expected lines are
literals; their widths were measured with poppler's ``pdftotext -bbox`` for the ticket.
"""

from __future__ import annotations

from dataclasses import replace

from django.test import SimpleTestCase

from counties.common.exports import render_protest_pdf
from counties.common.tax_impact import taxing_units, unavailable_tax_impact
from counties.common.tests.test_dossier_comparable_rows import PROFILE
from counties.common.tests.test_pdf_comparable_cap import hand_built_dossier, pdf_pages, texts

SENTENCES = (
    "Median assessed value is missing; median tax scenario was not computed.",
    "One or more jurisdiction rates are missing for this tax year.",
    "Tax impact is partial because one or more required inputs were missing.",
)


class PdfWarningWrapTests(SimpleTestCase):
    def pages(self, *warnings: str) -> list[list[tuple[str, int]]]:
        tax_impact = unavailable_tax_impact(2026, *warnings)
        dossier = replace(hand_built_dossier(12), tax_impact=tax_impact)
        return pdf_pages(render_protest_pdf(PROFILE, dossier).payload)

    def warning_lines(self, *warnings: str) -> list[str]:
        lines = [line for page in self.pages(*warnings) for line in texts(page)]
        (start,) = [index for index, line in enumerate(lines) if line.startswith("Warnings:")]
        return lines[start:]

    def test_several_warnings_break_over_lines_and_keep_their_words(self):
        self.assertEqual(
            self.warning_lines(*SENTENCES),
            [
                "Warnings: Median assessed value is missing; median tax scenario was not",
                "computed. | One or more jurisdiction rates are missing for this tax year. | Tax",
                "impact is partial because one or more required inputs were missing.",
            ],
        )

    def test_a_short_warning_stays_on_one_line(self):
        self.assertEqual(self.warning_lines("W one.", "W two."), ["Warnings: W one. | W two."])

    def test_taxing_unit_names_in_capitals_break_sooner(self):
        """80 of these characters are up to 523 points wide, on a page with room for 468."""
        units = {
            "040": "HARRIS COUNTY",
            "041": "HARRIS CO FLOOD CNTRL",
            "042": "PORT OF HOUSTON AUTHY",
            "043": "HARRIS CO HOSP DIST",
            "044": "HARRIS CO EDUC DEPT",
        }

        self.assertEqual(
            self.warning_lines(f"Adopted 2026 rate unavailable for {taxing_units(units)}"),
            [
                "Warnings: Adopted 2026 rate unavailable for taxing units 040 (HARRIS",
                "COUNTY), 041 (HARRIS CO FLOOD CNTRL), 042 (PORT OF HOUSTON AUTHY),",
                "043 (HARRIS CO HOSP DIST), 044 (HARRIS CO EDUC DEPT)",
            ],
        )

    def test_a_warning_without_spaces_still_breaks(self):
        lines = self.warning_lines("W" * 200)

        self.assertEqual("".join(lines), "Warnings: " + "W" * 200)
        # A W is 11.3 points wide at 12 points, so 41 of them fill the 468.
        self.assertEqual(max(line.count("W") for line in lines), 41)

    def test_a_character_without_a_known_width_counts_as_the_widest(self):
        lines = self.warning_lines("\u00c9" * 200)

        # The widest is 12.18 points, so 38 of them fill the 468.
        self.assertEqual(max(line.count("\u00c9") for line in lines), 38)

    def test_many_warnings_run_onto_a_second_page_within_the_line_budget(self):
        pages = self.pages(*SENTENCES * 6)

        self.assertEqual(len(pages), 2)
        for page in pages:
            self.assertLessEqual(len(page), 38)
