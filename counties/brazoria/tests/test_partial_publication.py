"""What the Brazoria import commands print: the advice after a Partial snapshot (#630) and the
homes that are ready for each outcome (#691)."""

from __future__ import annotations

from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.test import TestCase
from django.urls import reverse

from counties.brazoria.models import BrazoriaPropertySnapshot, PropertyAccount
from counties.brazoria.tests import test_cad_import as cad
from counties.brazoria.tests.helpers import (
    COMP_PROPS,
    PROP,
    YEAR,
    write_cad_archive,
    write_parcel_zip,
)
from counties.common.models import ImportCandidate

HOMES = (PROP, *COMP_PROPS)


class PartialPublicationTests(TestCase):
    setUp = cad.BrazoriaCadImportTests.setUp
    _review_and_apply = cad.BrazoriaCadImportTests._review_and_apply

    def printed_by(self, command: str, *flags: str) -> list[str]:
        out = StringIO()
        call_command(command, "--year", str(YEAR), "--skip-download", *flags, stdout=out)
        return out.getvalue().splitlines()

    def run_import(self, command: str) -> str:
        return self.printed_by(command)[-1]

    def ready_homes_printed_by(self, command: str, *flags: str) -> list[str]:
        return [line for line in self.printed_by(command, *flags) if "Homes ready" in line]

    def write_sources(self) -> None:
        write_cad_archive(self.downloads / f"brazoria_certified_{YEAR}.zip", identities=HOMES)
        write_parcel_zip(
            self.downloads / "brazoria_parcels_w_owner.zip",
            [
                {"prop_id": int(prop), "state_cd": "A1", "latitude": 29.17 + index / 10000}
                for index, prop in enumerate(HOMES)
            ],
        )

    def apply_newest(self) -> None:
        candidate = ImportCandidate.objects.latest("operation__started_at")
        self.assertEqual(candidate.state, "awaiting_review")
        self._review_and_apply(candidate.pk)

    def published(self) -> tuple[str, bool, str, bool]:
        """The outcome, and what the home has: a position, its state code and comparables."""
        home = PropertyAccount.objects.get(prop_id=PROP, tax_year=YEAR)
        page = self.client.get(reverse("brazoria_similar_properties", args=[PROP]))
        return (
            BrazoriaPropertySnapshot.objects.get(is_active=True).outcome,
            home.latitude is not None,
            home.state_class,
            "OWNER 1" in page.content.decode(),
        )

    def test_the_line_says_what_is_lost_and_its_advice_brings_it_back(self):
        self.write_sources()
        self.run_import("refresh_brazoria_annual")
        get_user_model().objects.create_superuser("brazoria-reviewer")
        self.assertEqual(self.published(), ("completed", True, "A1", True))

        line = self.run_import("load_brazoria_cad")

        self.assertEqual(
            line,
            f"Brazoria CAD recovery published a Partial property snapshot for tax_year={YEAR} "
            "without the parcel layer. It has no coordinates and no state codes, so no "
            "comparables, protest reports or tax estimates. To get them back once BCAD offers the "
            f"parcel layer, run load_brazoria_gis --year {YEAR}, then approve and apply in Django "
            "admin the candidate that it prepares.",
        )
        self.assertEqual(self.published(), ("partial", False, "", False))

        self.run_import("load_brazoria_gis")
        self.apply_newest()
        self.assertEqual(self.published(), ("completed", True, "A1", True))

    def test_each_command_prints_the_homes_that_are_ready(self):
        self.write_sources()
        homes = len(HOMES)
        complete = (
            f"Homes ready in this import: {homes} for search, {homes} for comparables, "
            f"{homes} for reports."
        )
        roll_only = (
            f"Homes ready in this import: {homes} for search, comparables not supported, "
            "reports not supported."
        )
        for command, state, expected in (
            ("refresh_brazoria_annual", "published", complete),
            ("load_brazoria_cad", "published", roll_only),
            ("load_brazoria_gis", "awaiting_review", complete),
        ):
            with self.subTest(command=command):
                self.assertEqual(self.ready_homes_printed_by(command, "--dry-run"), [])
                self.assertEqual(self.ready_homes_printed_by(command), [expected])

                candidate = ImportCandidate.objects.latest("operation__started_at")
                self.assertEqual(candidate.state, state)

    def test_a_failed_import_prints_no_ready_homes(self):
        self.write_sources()
        (self.downloads / "brazoria_parcels_w_owner.zip").write_bytes(b"not a zip")

        with self.assertRaises(CommandError):
            call_command(
                *("refresh_brazoria_annual", "--year", str(YEAR), "--skip-download"),
                stdout=(out := StringIO()),
            )

        self.assertNotIn("Homes ready", out.getvalue())
