from __future__ import annotations

import csv
import tempfile
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import requests
from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.test import TestCase
from django.urls import reverse

from counties.brazoria.models import (
    BrazoriaPropertySnapshot,
    PropertyAccount,
    PropertyBuildingCharacteristic,
    PropertyImprovementDetail,
)
from counties.brazoria.parsers.pacs import IMPROVEMENT_DETAIL_ATTR_DESCRIPTION
from counties.brazoria.portal import PCloudFile, write_archive_provenance
from counties.brazoria.tests.helpers import (
    PROP,
    YEAR,
    write_cad_archive,
    write_parcel_zip,
)
from counties.common.candidate_lifecycle import apply, recover
from counties.common.import_recovery import replay_binding
from counties.common.models import ImportCandidate, ImportOperation

TYPED_PROPS = tuple(f"{number:012d}" for number in range(30001, 30007))
MINERAL, PERSONAL = TYPED_PROPS[1:3]


class BrazoriaCadImportTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.downloads = self.root / "downloads"
        self.extracted = self.root / "extracted"
        self.downloads.mkdir()
        self.extracted.mkdir()
        override = self.settings(
            BRAZORIA_DOWNLOAD_DIR=str(self.downloads),
            BRAZORIA_EXTRACT_DIR=str(self.extracted),
        )
        override.enable()
        self.addCleanup(override.disable)

    def _review_and_apply(self, candidate_id):
        candidate = ImportCandidate.objects.get(pk=candidate_id)
        self.assertEqual(candidate.state, "awaiting_review")
        # A test can review twice, so the reviewer can exist already.
        user, _ = get_user_model().objects.get_or_create(
            username="brazoria-reviewer", defaults={"is_staff": True, "is_superuser": True}
        )
        self.client.force_login(user)
        url = reverse("admin:data_importcandidate_review", args=[candidate.pk])
        binding = self.client.get(url).context["form"]["binding"].value()
        self.assertEqual(
            self.client.post(
                url,
                {"decision": "approved", "reason": "Verified fixture", "binding": binding},
            ).status_code,
            302,
        )
        self.assertEqual(
            self.client.post(
                reverse("admin:data_importcandidate_apply", args=[candidate.pk]),
                {"reason": "Publish verified fixture"},
            ).status_code,
            302,
        )
        candidate.refresh_from_db()
        self.assertEqual(candidate.state, "published")
        return candidate

    def test_annual_refresh_is_held_for_review_then_publishes_completed_snapshot(self):
        write_cad_archive(self.downloads / f"brazoria_certified_{YEAR}.zip", identities=(PROP,))
        write_parcel_zip(
            self.downloads / "brazoria_parcels_w_owner.zip",
            [
                {
                    "prop_id": int(PROP),
                    "longitude": -95.43,
                    "latitude": 29.17,
                    "situs": "100 MAIN ST",
                    "state_cd": "A1",
                }
            ],
        )
        out = StringIO()
        call_command(
            "refresh_brazoria_annual",
            "--year",
            str(YEAR),
            "--skip-download",
            stdout=out,
            stderr=out,
        )
        candidate = ImportCandidate.objects.get(county="brazoria")
        self.assertEqual(candidate.state, "awaiting_review")
        self.assertFalse(BrazoriaPropertySnapshot.objects.exists())
        self._review_and_apply(candidate.pk)
        snapshot = BrazoriaPropertySnapshot.objects.get(is_active=True)
        self.assertEqual(snapshot.tax_year, YEAR)
        self.assertEqual(snapshot.outcome, "completed")
        self.assertEqual(snapshot.cad_source_year, YEAR)
        account = PropertyAccount.objects.get(prop_id=PROP, tax_year=YEAR)
        self.assertEqual(account.owner_name, "TARGET OWNER")
        self.assertEqual(account.situs_address, "100 MAIN ST")
        self.assertEqual(account.situs_city, "ANGLETON")
        self.assertEqual(account.total_value, 300000)
        self.assertEqual(account.assessed_value, 300000)
        self.assertEqual(account.living_area, 2500)
        self.assertEqual(account.year_built, 1980)
        self.assertEqual(account.class_code, "4")
        self.assertEqual(account.state_class, "A1")
        self.assertEqual(str(account.latitude), "29.1700000")
        self.assertEqual(str(account.longitude), "-95.4300000")
        self.assertEqual(account.coordinate_source, "brazoria-cad-parcel")
        self.assertEqual(
            PropertyImprovementDetail.objects.get(prop_id=PROP, detail_seq=1).detail_class_code, "4"
        )
        characteristic = PropertyBuildingCharacteristic.objects.get(prop_id=PROP)
        self.assertEqual(characteristic.exterior_wall, "R1")
        self.assertEqual(characteristic.foundation, "1")
        self.assertIsNone(characteristic.bathrooms)
        # Search finds it by owner and address.
        response = self.client.get(reverse("brazoria_index"), {"owner_name": "TARGET"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "TARGET OWNER")
        self.assertContains(response, "100 MAIN ST")
        self.assertContains(response, "Brazoria County")
        # Shared search export works.
        response = self.client.get(reverse("brazoria_export_csv"), {"owner_name": "TARGET"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("Prop ID", response.content.decode().splitlines()[0])

    def test_cad_recovery_publishes_partial_snapshot_when_parcel_layer_is_absent(self):
        write_cad_archive(self.downloads / f"brazoria_certified_{YEAR}.zip", identities=(PROP,))
        out = StringIO()
        call_command(
            "load_brazoria_cad",
            "--year",
            str(YEAR),
            "--skip-download",
            stdout=out,
            stderr=out,
        )
        candidate = ImportCandidate.objects.get(county="brazoria")
        self.assertEqual(candidate.state, "awaiting_review")
        self._review_and_apply(candidate.pk)
        snapshot = BrazoriaPropertySnapshot.objects.get(is_active=True)
        self.assertEqual(snapshot.outcome, "partial")
        account = PropertyAccount.objects.get(prop_id=PROP, tax_year=YEAR)
        self.assertIsNone(account.latitude)
        self.assertEqual(account.coordinate_source, "")
        # Partial snapshot is searchable but not comparable-ready.
        response = self.client.get(reverse("brazoria_index"), {"owner_name": "TARGET"})
        self.assertContains(response, "TARGET OWNER")
        capabilities = self.client.get(reverse("brazoria_similar_properties", args=[PROP]))
        self.assertEqual(capabilities.status_code, 200)
        self.assertContains(capabilities, "Coordinates with source provenance are unavailable.")

    def test_missing_required_pacs_file_is_refused_before_publication(self):
        write_cad_archive(self.downloads / f"brazoria_certified_{YEAR}.zip", identities=(PROP,))
        # Replace the archive with one missing improvement detail attribute file.
        import zipfile

        archive = self.downloads / f"brazoria_certified_{YEAR}.zip"
        with (
            zipfile.ZipFile(archive) as source,
            zipfile.ZipFile(archive.with_suffix(".bad"), "w") as target,
        ):
            for item in source.infolist():
                if IMPROVEMENT_DETAIL_ATTR_DESCRIPTION.filename in item.filename:
                    continue
                target.writestr(item, source.read(item.filename))
        archive.with_suffix(".bad").replace(archive)
        out = StringIO()
        with self.assertRaisesRegex(Exception, "missing required PACS"):
            call_command(
                "load_brazoria_cad",
                "--year",
                str(YEAR),
                "--skip-download",
                stdout=out,
                stderr=out,
            )
        self.assertFalse(BrazoriaPropertySnapshot.objects.exists())

    def test_dry_run_validates_without_publishing_or_creating_a_candidate(self):
        write_cad_archive(self.downloads / f"brazoria_certified_{YEAR}.zip", identities=(PROP,))
        write_parcel_zip(
            self.downloads / "brazoria_parcels_w_owner.zip",
            [{"prop_id": int(PROP), "longitude": -95.43, "latitude": 29.17}],
        )
        out = StringIO()
        call_command(
            "refresh_brazoria_annual",
            "--year",
            str(YEAR),
            "--skip-download",
            "--dry-run",
            stdout=out,
            stderr=out,
        )
        self.assertFalse(ImportCandidate.objects.filter(county="brazoria").exists())
        self.assertFalse(BrazoriaPropertySnapshot.objects.exists())
        self.assertIn("dry-run", out.getvalue())

    def test_recovery_replays_the_published_sources(self):
        write_cad_archive(self.downloads / f"brazoria_certified_{YEAR}.zip", identities=(PROP,))
        write_parcel_zip(
            self.downloads / "brazoria_parcels_w_owner.zip",
            [{"prop_id": int(PROP), "longitude": -95.43, "latitude": 29.17}],
        )
        out = StringIO()
        call_command(
            "refresh_brazoria_annual",
            "--year",
            str(YEAR),
            "--skip-download",
            stdout=out,
            stderr=out,
        )
        first = ImportCandidate.objects.get(county="brazoria")
        self._review_and_apply(first.pk)
        first.refresh_from_db()
        before = BrazoriaPropertySnapshot.objects.get(is_active=True)
        before_as_of = before.parcel_source_as_of
        before_identity = before.parcel_source_identity
        self._recover_and_publish(first)
        snapshot = BrazoriaPropertySnapshot.objects.get(is_active=True)
        self.assertEqual(snapshot.outcome, "completed")
        self.assertEqual(snapshot.parcel_source_as_of, before_as_of)
        self.assertEqual(snapshot.parcel_source_identity, before_identity)
        self.assertTrue(PropertyAccount.objects.filter(prop_id=PROP, tax_year=YEAR).exists())

    def _recover_and_publish(self, source):
        user = get_user_model().objects.get(username="brazoria-reviewer")
        operation = recover(
            source, user=user, reason="Restore fixture snapshot", binding=replay_binding(source)
        )
        candidate = ImportCandidate.objects.get(operation=operation)
        self.assertIn(candidate.state, {"prepared", "awaiting_review"})
        if candidate.state == "awaiting_review":
            self._review_and_apply(candidate.pk)
        else:
            apply(candidate, user=user, reason="Publish recovery fixture")

    def _refresh(self, *flags):
        out = StringIO()
        call_command("refresh_brazoria_annual", "--year", str(YEAR), *flags, stdout=out, stderr=out)

    def _publish_completed(self):
        write_cad_archive(self.downloads / f"brazoria_certified_{YEAR}.zip", identities=(PROP,))
        write_parcel_zip(
            self.downloads / "brazoria_parcels_w_owner.zip",
            [{"prop_id": int(PROP), "longitude": -95.43, "latitude": 29.17}],
        )
        self._refresh("--skip-download")
        self._review_and_apply(ImportCandidate.objects.get(county="brazoria").pk)

    def _published_state(self):
        return (
            BrazoriaPropertySnapshot.objects.get(is_active=True).pk,
            list(
                PropertyAccount.objects.values_list(
                    "prop_id", "latitude", "longitude", "coordinate_source"
                )
            ),
        )

    def _parcel_layer_failures(self):
        """Yield each way the parcel layer can be unavailable: flags and the stage's error."""
        parcel = self.downloads / "brazoria_parcels_w_owner.zip"
        parcel.unlink(missing_ok=True)
        yield "missing zip", (
            "--skip-download",
        ), "--skip-download set but archive not found: .*brazoria_parcels"
        parcel.write_bytes(b"not a zip")
        yield "corrupt zip", ("--skip-download",), "not a valid zip: .*brazoria_parcels"
        parcel.unlink()
        # A readable layer, which only the stage's validation refuses.
        write_parcel_zip(parcel, [{"prop_id": 0, "longitude": -95.43, "latitude": 29.17}])
        yield "no usable parcel", ("--skip-download",), "no usable parcel coordinates"
        parcel.unlink()
        # The kept roll is reused, so only the parcel layer asks BCAD for its page.
        with patch(
            "counties.brazoria.portal.requests.get", side_effect=requests.Timeout("timed out")
        ):
            yield "failing download page", (), "Failed to fetch BCAD page .*timed out"

    def test_unavailable_parcel_layer_fails_the_refresh_and_keeps_the_published_snapshot(self):
        self._publish_completed()
        published = self._published_state()
        self.assertIsNotNone(published[1][0][1])
        for name, flags, error in self._parcel_layer_failures():
            with self.subTest(name):
                with self.assertRaisesRegex(CommandError, error):
                    self._refresh(*flags)
                operation = ImportOperation.objects.latest("started_at")
                self.assertEqual(operation.status, "failed")
                self.assertEqual(ImportCandidate.objects.get(operation=operation).state, "blocked")
                self.assertEqual(self._published_state(), published)

    def test_unavailable_parcel_layer_fails_the_dry_run_without_a_candidate(self):
        self._publish_completed()
        published = self._published_state()
        candidates = ImportCandidate.objects.count()
        for name, flags, error in self._parcel_layer_failures():
            with self.subTest(name):
                with self.assertRaisesRegex(CommandError, error):
                    self._refresh(*flags, "--dry-run")
                self.assertEqual(ImportOperation.objects.latest("started_at").status, "failed")
                self.assertEqual(ImportCandidate.objects.count(), candidates)
                self.assertEqual(self._published_state(), published)

    def test_first_refresh_without_a_parcel_layer_leaves_nothing_to_review(self):
        write_cad_archive(self.downloads / f"brazoria_certified_{YEAR}.zip", identities=(PROP,))
        with self.assertRaisesRegex(CommandError, "archive not found"):
            self._refresh("--skip-download")
        self.assertEqual(ImportOperation.objects.latest("started_at").status, "failed")
        self.assertEqual(ImportCandidate.objects.get(county="brazoria").state, "blocked")
        self.assertFalse(BrazoriaPropertySnapshot.objects.exists())

    def test_recovery_of_a_partial_snapshot_replays_its_certified_roll(self):
        write_cad_archive(self.downloads / f"brazoria_certified_{YEAR}.zip", identities=(PROP,))
        call_command(
            "load_brazoria_cad",
            "--year",
            str(YEAR),
            "--skip-download",
            stdout=StringIO(),
            stderr=StringIO(),
        )
        first = self._review_and_apply(ImportCandidate.objects.get(county="brazoria").pk)
        self._recover_and_publish(first)
        snapshot = BrazoriaPropertySnapshot.objects.get(is_active=True)
        self.assertEqual(snapshot.outcome, "partial")
        self.assertEqual(PropertyAccount.objects.get(prop_id=PROP, tax_year=YEAR).latitude, None)

    def test_cached_parcel_archive_keeps_its_pcloud_provenance(self):
        write_cad_archive(self.downloads / f"brazoria_certified_{YEAR}.zip", identities=(PROP,))
        parcel = write_parcel_zip(
            self.downloads / "brazoria_parcels_w_owner.zip",
            [{"prop_id": int(PROP), "longitude": -95.43, "latitude": 29.17}],
        )
        write_archive_provenance(
            parcel,
            PCloudFile(
                "PARCELS_W_OWNER.zip",
                1,
                parcel.stat().st_size,
                "Thu, 27 Aug 2026 21:21:10 +0000",
                "(A) PARCEL LAYERS",
                "PARCELS",
            ),
        )
        out = StringIO()
        call_command(
            "refresh_brazoria_annual",
            "--year",
            str(YEAR),
            "--skip-download",
            stdout=out,
            stderr=out,
        )
        candidate = ImportCandidate.objects.get(county="brazoria")
        self._review_and_apply(candidate.pk)
        snapshot = BrazoriaPropertySnapshot.objects.get(is_active=True)
        self.assertEqual(snapshot.parcel_source_as_of.isoformat(), "2026-08-27")
        self.assertEqual(
            snapshot.parcel_source_identity,
            "(A) PARCEL LAYERS/PARCELS_W_OWNER.zip",
        )

    def _import_one_of_each_type(self):
        """Run the annual refresh over one account of each property type, all of one owner."""
        types = dict(zip(TYPED_PROPS, ("R", "MN", "P", "MH", "", "A"), strict=True))
        write_cad_archive(
            self.downloads / f"brazoria_certified_{YEAR}.zip",
            identities=TYPED_PROPS,
            property_types=types,
            shared_owner="SHARED OWNER",
        )
        write_parcel_zip(
            self.downloads / "brazoria_parcels_w_owner.zip",
            # BCAD's parcel layer has no mineral or personal property accounts.
            [{"prop_id": int(prop)} for prop in TYPED_PROPS if types[prop] not in ("MN", "P")],
        )
        out = StringIO()
        call_command(
            "refresh_brazoria_annual",
            "--year",
            str(YEAR),
            "--skip-download",
            stdout=out,
            stderr=out,
        )
        return ImportCandidate.objects.filter(county="brazoria").latest("created_at")

    def test_search_and_its_csv_leave_out_mineral_and_personal_property(self):
        self._review_and_apply(self._import_one_of_each_type().pk)
        listed = [prop for prop in TYPED_PROPS if prop not in (MINERAL, PERSONAL)]
        query = {"owner_name": "SHARED OWNER"}

        page = self.client.get(reverse("brazoria_index"), query)
        self.assertEqual(sorted(row["prop_id"] for row in page.context["results"]), listed)
        self.assertContains(page, "Mineral and personal property accounts are not listed.")

        export = self.client.get(reverse("brazoria_export_csv"), query)
        body = export.content.decode()
        rows = list(csv.DictReader(StringIO(body)))
        self.assertEqual(sorted(row["Prop ID"] for row in rows), listed)

        # The accounts left out of the search are still imported and their pages still open.
        self.assertEqual(
            sorted(PropertyAccount.objects.values_list("prop_id", flat=True)), list(TYPED_PROPS)
        )
        own_page = self.client.get(reverse("brazoria_similar_properties", args=[MINERAL]))
        self.assertContains(own_page, "Coordinates with source provenance are unavailable.")

    def test_search_evidence_names_the_accounts_left_out_and_a_second_import_loses_none(self):
        first = self._review_and_apply(self._import_one_of_each_type().pk)
        reason = ["The search does not list mineral and personal property accounts."]
        search = first.evidence["coverage"]["outcomes"]["search"]
        self.assertEqual(search["total_ready"], 4)
        self.assertEqual(search["exclusion_reasons"], {MINERAL: reason, PERSONAL: reason})

        second = self._import_one_of_each_type()
        self.assertNotEqual(second.pk, first.pk)
        self.assertEqual(second.state, "published")
        search = second.evidence["coverage"]["outcomes"]["search"]
        self.assertEqual((search["prior_ready"], search["unexplained_loss"]), (4, 0))
