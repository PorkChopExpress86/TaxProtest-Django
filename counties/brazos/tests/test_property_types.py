"""The Brazos search leaves out mineral and personal property accounts (#626)."""

from __future__ import annotations

import csv
import tempfile
import zipfile
from io import StringIO
from pathlib import Path

from django.urls import reverse

from counties.brazos.models import PropertyAccount
from counties.brazos.portal import certified_archive_name
from counties.brazos.readiness import BrazosActiveSnapshotReadiness
from counties.brazos.tests.test_older_coordinates import YEAR, LayerTestCase
from counties.brazos.tests.test_property_coverage import write_pacs
from counties.common.models import ImportCandidate

TYPES = {
    "000000020001": "R",
    "000000020002": "MN",
    "000000020003": "P",
    "000000020004": "MH",
    "000000020005": "",
    "000000020006": "A",
}
MINERAL, PERSONAL = "000000020002", "000000020003"
LISTED = [prop_id for prop_id in TYPES if prop_id not in (MINERAL, PERSONAL)]
REASON = "The search does not list mineral and personal property accounts."
OWNER = "Candidate owner"


class PropertyTypeTests(LayerTestCase):
    def import_roll(self) -> ImportCandidate:
        """Run the refresh over one account of each type, and return its candidate as it is left."""
        with (
            tempfile.TemporaryDirectory() as tmp,
            zipfile.ZipFile(self.downloads / certified_archive_name(YEAR), "w") as archive,
        ):
            write_pacs(Path(tmp), list(TYPES), acreage=True)
            for source in (Path(tmp) / "extracted" / str(YEAR)).iterdir():
                text = source.read_text()
                if source.name == "APPRAISAL_INFO.TXT":
                    text = "".join(
                        line[:12] + TYPES[line[:12]].ljust(5) + line[17:] + "\n"
                        for line in text.splitlines()
                    )
                archive.writestr(source.name, text)
        self.stage_layer(YEAR, [int(prop_id) for prop_id in LISTED])
        self.run_command("refresh_brazos_annual", "--year", str(YEAR))
        return ImportCandidate.objects.filter(county="brazos").latest("created_at")

    def approve(self, candidate: ImportCandidate) -> ImportCandidate:
        """Publish a held candidate. A first import has published its own already."""
        if candidate.state != "published":
            self.assertEqual(candidate.state, "awaiting_review")
            self._approve_and_apply(candidate)
            candidate.refresh_from_db()
        self.assertEqual(candidate.state, "published")
        return candidate

    def listed(self) -> tuple[list[str], list[str]]:
        """The accounts of the owner on the search page, and those in its CSV."""
        query = {"owner_name": OWNER}
        page = self.client.get(reverse("brazos_index"), query)
        body = self.client.get(reverse("brazos_export_csv"), query).content.decode()
        return (
            sorted(row["prop_id"] for row in page.context["results"]),
            sorted(row["Prop ID"] for row in csv.DictReader(StringIO(body))),
        )

    def search_evidence(self, candidate: ImportCandidate) -> dict:
        return candidate.evidence["coverage"]["outcomes"]["search"]

    def test_the_search_and_its_csv_leave_out_mineral_and_personal_property(self):
        candidate = self.approve(self.import_roll())

        self.assertEqual(
            dict(PropertyAccount.objects.values_list("prop_id", "property_type")), TYPES
        )
        self.assertEqual(self.listed(), (LISTED, LISTED))
        search = self.search_evidence(candidate)
        self.assertEqual(search["total_ready"], 4)
        self.assertEqual(search["exclusion_reasons"], {MINERAL: [REASON], PERSONAL: [REASON]})
        self.assertContains(
            self.client.get(reverse("brazos_index")),
            "Mineral and personal property accounts are not listed.",
        )
        own_page = self.client.get(reverse("brazos_similar_properties", args=[MINERAL]))
        self.assertContains(own_page, "Coordinates with source provenance are unavailable.")

    def test_the_first_import_after_the_release_is_held_and_the_next_is_not(self):
        self.approve(self.import_roll())
        # What was published before the release has no types, so the search lists every account.
        PropertyAccount.objects.update(property_type="")
        self.assertEqual(self.listed(), (list(TYPES), list(TYPES)))

        first = self.import_roll()
        self.assertEqual(first.state, "awaiting_review")
        self.assertIn(
            "search: unexplained loss exceeds 1%", first.evidence["coverage"]["review_reasons"]
        )
        self.assertEqual(self.search_evidence(first)["unexplained_loss"], 2)
        self.approve(first)

        second = self.import_roll()
        self.assertEqual(second.state, "published")
        self.assertEqual(self.search_evidence(second)["unexplained_loss"], 0)

    def test_an_account_without_owner_and_address_keeps_its_reason(self):
        self.approve(self.import_roll())
        PropertyAccount.objects.filter(prop_id=LISTED[0]).update(owner_name="")
        reader = BrazosActiveSnapshotReadiness()

        projections = reader.survey(snapshot=reader.active_snapshot())

        self.assertEqual(
            projections[LISTED[0]].reason_for("search"),
            "The active property record has no owner or address.",
        )
        self.assertEqual(projections[MINERAL].reason_for("search"), REASON)
