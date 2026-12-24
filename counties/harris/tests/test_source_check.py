"""The weekly HCAD source check warns the operator and loads nothing (#333).

Each case runs the scheduled task and reads what it stored. HTTP is faked at the transport, so
every request is seen whichever client sends it. The warnings are written out here as literals
from the ticket.
"""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from email.utils import format_datetime
from html import unescape
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import requests
from celery.schedules import crontab
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.html import strip_tags

from counties.common.candidate_lifecycle import apply
from counties.common.import_writers import WriterConflict
from counties.common.models import CountyWriter, ImportCandidate, ImportOperation
from counties.harris.etl_pipeline.tests.test_harris_import import _runtime_settings
from counties.harris.models import BuildingDetail, PropertyRecord
from counties.harris.tasks_new import check_hcad_sources
from counties.harris.tests.test_assessment_history_years import HcadSite
from counties.harris.tests.test_default_import_year import (
    BUILDINGS,
    OWNERS,
    VALUES,
    DefaultImportYearTestCase,
    owners_zip,
)

POSTED = datetime(2026, 8, 9, 15, tzinfo=UTC)
#: Already 21 December in UTC, but still the 20th in Houston.
POSTED_AGAIN = datetime(2026, 12, 21, 4, tzinfo=UTC)
#: One minute before, and the start of, 1 April 2027 in Houston.
MARCH_31, APRIL_1 = datetime(2027, 4, 1, 4, 59, tzinfo=UTC), datetime(2027, 4, 1, 5, tzinfo=UTC)

NEWER_FILE = (
    "HCAD has posted a newer 2026 property file, dated {dated}. The published property values "
    "come from an older one. Prepare a candidate: python manage.py etl_pipeline run --year 2026 "
    "--prepare-only. Then apply it in Django admin."
)
NEXT_YEAR = (
    "HCAD has posted property values for 2027. The published ones are for 2026. Prepare a "
    "candidate: python manage.py etl_pipeline run --year 2027 --prepare-only. Then review and "
    "apply it in Django admin."
)
NOT_COMPARED = "HCAD's property file could not be compared with the published one: "
NOT_CHECKED = "HCAD's property file could not be checked: "


class DatedHcadSite(HcadSite):
    """The fake HCAD site, which also says when each file was posted.

    ``site`` can hold an exception too, which the request then raises.
    """

    def setUp(self):
        super().setUp()
        self.dated: dict[str, datetime] = {}
        #: Headers a file's answer leaves out.
        self.withheld: set[str] = set()
        self.methods: list[str] = []

    @contextmanager
    def serving(self) -> Iterator[None]:
        def send(_adapter, request, **_options):
            self.requested.append(request.url)
            self.methods.append(request.method)
            posted = self.site.get(request.url, 404)
            if isinstance(posted, Exception):
                raise posted
            response = requests.Response()
            response.request, response.url = request, request.url
            response.status_code = posted if isinstance(posted, int) else 200
            body = b"" if isinstance(posted, int) else posted
            headers = {
                "Content-Length": str(len(body)),
                "Last-Modified": format_datetime(self.dated.get(request.url, POSTED), usegmt=True),
            }
            response.headers.update(
                {name: value for name, value in headers.items() if name not in self.withheld}
            )
            response.raw = BytesIO(body if request.method == "GET" else b"")
            return response

        with (
            patch("requests.adapters.HTTPAdapter.send", send),
            patch("counties.harris.etl_pipeline.download.time.sleep"),
        ):
            yield

    def untouched(self) -> dict[str, object]:
        """Everything the check must leave as it is."""
        downloads = self.root / "downloads"
        return {
            "candidates": list(ImportCandidate.objects.order_by("pk").values()),
            "properties": list(PropertyRecord.objects.order_by("pk").values()),
            "buildings": list(BuildingDetail.objects.order_by("pk").values()),
            "files": {
                str(path): (path.stat().st_size, path.stat().st_mtime)
                for path in sorted(downloads.rglob("*"))
            },
        }

    def check(self, now: datetime = datetime(2026, 12, 28, 12, tzinfo=UTC)) -> ImportOperation:
        """Run the scheduled task at ``now`` and return the operation it recorded."""
        before, operations = self.untouched(), ImportOperation.objects.count()
        self.requested.clear()
        self.methods.clear()
        with self.serving(), patch("django.utils.timezone.now", return_value=now):
            result = check_hcad_sources.apply(throw=True).get()

        self.assertEqual(self.untouched(), before)
        self.assertLessEqual(set(self.methods), {"HEAD"})
        self.assertEqual(ImportOperation.objects.count(), operations + 1)
        operation = ImportOperation.objects.get(pk=result["operation_id"])
        self.assertEqual(
            (operation.county, operation.intent, operation.origin),
            ("harris", "source_check", "celery"),
        )
        self.assertEqual(
            operation.status, "completed_with_warnings" if operation.warnings else "completed"
        )
        self.assertEqual(
            (result["status"], result["warnings"]), (operation.status, operation.warnings)
        )
        self.assertEqual(operation.errors, [])
        return operation


class SourceCheckTests(DatedHcadSite, TestCase):
    """A published 2026 candidate that kept one real-account archive, posted on 9 August."""

    maxDiff = None

    def setUp(self):
        super().setUp()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(override_settings(**_runtime_settings(str(self.root))))
        self.owners, self.next_owners = self.url(2026, OWNERS), self.url(2027, OWNERS)
        self.next_buildings = self.url(2027, BUILDINGS)
        self.site[self.owners] = b"property file"
        self.archive = self.keep("Real_acct_owner.zip", b"property file")
        self.candidate = ImportCandidate.objects.create(
            county="harris",
            operation=ImportOperation.objects.create(
                county="harris", intent="full", status="published"
            ),
            state="published",
            storage_schema=f"harris_candidate_{uuid4().hex}",
            property_source_year=2026,
            sources=[
                self.source("real-building-land", self.keep("Real_building_land.zip", b"other")),
                self.source("real-account-owner", self.archive),
                self.source("real-account-owner", self.archive.with_name("real_acct.txt")),
            ],
        )

    def keep(self, name: str, content: bytes, modified: datetime = POSTED) -> Path:
        """Keep a file in a finished import's working copy."""
        folder = self.root / "downloads" / ".imports" / "published"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        path.write_bytes(content)
        os.utime(path, (modified.timestamp(), modified.timestamp()))
        return path

    @staticmethod
    def source(source_id: str, path: Path) -> dict[str, str]:
        return {"path": str(path), "sha256": "0" * 64, "source_id": source_id}

    def post_next_year(self) -> None:
        self.site[self.next_owners] = self.site[self.next_buildings] = b"next year"

    def assert_one_warning(self, start: str, *parts: str, **options) -> None:
        (warning,) = self.check(**options).warnings
        self.assertTrue(warning.startswith(start), warning)
        for part in parts:
            self.assertIn(part, warning)

    def test_the_published_file_is_still_the_one_posted(self):
        self.assertEqual(self.check().warnings, [])
        self.assertEqual(self.requested, [self.owners])

    def test_a_kept_file_later_than_the_servers_is_not_older(self):
        """An operator who places a zip by hand gives it a later time than HCAD's."""
        self.keep("Real_acct_owner.zip", b"property file", modified=POSTED_AGAIN)

        self.assertEqual(self.check().warnings, [])

    def test_a_second_of_difference_is_not_a_newer_file(self):
        self.dated[self.owners] = POSTED.replace(second=1)
        self.assertEqual(self.check().warnings, [])

        self.dated[self.owners] = POSTED.replace(second=2)
        self.assertEqual(self.check().warnings, [NEWER_FILE.format(dated="2026-08-09")])

    def test_a_later_file_is_reported_in_the_admin_list_and_the_worker_log(self):
        self.dated[self.owners] = POSTED_AGAIN
        expected = NEWER_FILE.format(dated="2026-12-20")

        with self.assertLogs("counties.harris.source_check", level="WARNING") as logs:
            operation = self.check()

        self.assertEqual(operation.warnings, [expected])
        self.assertEqual([record.getMessage() for record in logs.records], [expected])
        self.client.force_login(
            get_user_model().objects.create_superuser("operator", password="test")
        )
        page = self.client.get(reverse("admin:data_importoperation_changelist")).content.decode()
        # The page is sorted by start time, and setUp's import started at the real time.
        listed = re.findall(r'<td class="field-stored_warnings">(.*?)</td>', page)
        self.assertCountEqual(
            [unescape(strip_tags(cell)) for cell in listed], [expected, "Not recorded"]
        )

        self.assertEqual(self.check().warnings, [expected], "It is repeated until it is loaded.")

    def test_a_file_of_another_size_is_newer_whatever_its_date(self):
        self.site[self.owners] = b"a longer property file"
        self.dated[self.owners] = datetime(2026, 7, 1, 15, tzinfo=UTC)

        self.assertEqual(self.check().warnings, [NEWER_FILE.format(dated="2026-07-01")])

    def test_the_first_of_two_archives_is_compared(self):
        inherited = self.keep("inherited.zip", b"an older property file")
        self.candidate.sources.append(self.source("real-account-owner", inherited))
        self.candidate.save()
        self.assertEqual(self.check().warnings, [])

        self.candidate.sources.reverse()
        self.candidate.save()
        self.assertEqual(self.check().warnings, [NEWER_FILE.format(dated="2026-08-09")])

    def test_the_next_years_files_are_asked_for_from_april(self):
        self.post_next_year()

        self.assertEqual(self.check(now=MARCH_31).warnings, [])
        self.assertEqual(self.requested, [self.owners])

        self.assertEqual(self.check(now=APRIL_1).warnings, [NEXT_YEAR])
        self.assertEqual(self.requested, [self.owners, self.next_owners, self.next_buildings])

    def test_one_of_the_next_years_files_alone_is_not_enough(self):
        for missing in (self.next_owners, self.next_buildings):
            with self.subTest(missing):
                self.post_next_year()
                del self.site[missing]

                self.assertEqual(self.check(now=APRIL_1).warnings, [])

    def test_the_next_years_files_leave_out_a_newer_file_of_the_published_year(self):
        self.post_next_year()
        self.dated[self.owners] = POSTED_AGAIN

        self.assertEqual(self.check(now=APRIL_1).warnings, [NEXT_YEAR])

    def test_an_answer_that_says_nothing_about_the_published_years_file(self):
        for answer in (
            requests.ReadTimeout("Read timed out"),
            requests.ConnectionError("Connection refused"),
            500,
            403,
            404,
        ):
            with self.subTest(answer):
                self.site[self.owners] = answer

                self.assert_one_warning(NOT_CHECKED, "2026 Real_acct_owner.zip", str(answer))

                self.assertEqual(self.requested, [self.owners], "It is asked once.")

    def test_an_answer_without_a_usable_size_or_date(self):
        for header in ("Content-Length", "Last-Modified"):
            with self.subTest(header):
                self.withheld = {header}

                self.assert_one_warning(NOT_CHECKED, "2026 Real_acct_owner.zip", header)

    def test_the_next_years_files_need_no_size_or_date(self):
        self.post_next_year()
        self.withheld = {"Content-Length", "Last-Modified"}

        found, unchecked = self.check(now=APRIL_1).warnings

        self.assertEqual(found, NEXT_YEAR)
        self.assertTrue(unchecked.startswith(NOT_CHECKED), unchecked)

    def test_a_next_years_file_that_cannot_be_checked_is_named(self):
        for name, failing in (
            ("Real_acct_owner.zip", self.next_owners),
            ("Real_building_land.zip", self.next_buildings),
        ):
            with self.subTest(name):
                self.post_next_year()
                self.site[failing] = 500

                self.assert_one_warning(NOT_CHECKED, f"2027 {name}", "500", now=APRIL_1)

    def test_a_failed_request_does_not_stop_the_other_check(self):
        self.site[self.next_owners] = 500
        self.dated[self.owners] = POSTED_AGAIN
        found, unchecked = self.check(now=APRIL_1).warnings
        self.assertEqual(found, NEWER_FILE.format(dated="2026-12-20"))
        self.assertIn("2027 Real_acct_owner.zip", unchecked)

        self.site[self.owners] = requests.ReadTimeout("Read timed out")
        first, second = self.check(now=APRIL_1).warnings
        self.assertIn("2026 Real_acct_owner.zip", first)
        self.assertIn("2027 Real_acct_owner.zip", second)

    def test_a_published_archive_that_cannot_be_compared(self):
        with self.subTest("gone from disk"):
            self.archive.unlink()
            self.assert_one_warning(NOT_COMPARED, "2026", str(self.archive))
            self.assertEqual(self.requested, [])

            self.post_next_year()
            found, uncompared = self.check(now=APRIL_1).warnings
            self.assertEqual(found, NEXT_YEAR)
            self.assertTrue(uncompared.startswith(NOT_COMPARED), uncompared)

        with self.subTest("not recorded"):
            self.candidate.sources = [
                source for source in self.candidate.sources if source["path"] != str(self.archive)
            ]
            self.candidate.save()
            self.assert_one_warning(NOT_COMPARED, "2026")
            self.assertEqual(self.requested, [])

        with self.subTest("no source year"):
            self.candidate.property_source_year = None
            self.candidate.save()
            self.assert_one_warning(NOT_COMPARED, "source year", now=APRIL_1)
            self.assertEqual(self.requested, [])

    def test_without_a_published_import_there_is_nothing_to_compare(self):
        ImportCandidate.objects.update(state="superseded")
        ImportCandidate.objects.create(
            county="brazos",
            operation=ImportOperation.objects.create(county="brazos", intent="full"),
            state="published",
            storage_schema="brazos_candidate",
            property_source_year=2026,
        )

        self.assertEqual(self.check(now=APRIL_1).warnings, [])
        self.assertEqual(self.requested, [])

    def test_the_large_evidence_of_the_published_candidate_is_not_read(self):
        with self.serving(), CaptureQueriesContext(connection) as queries:
            check_hcad_sources.apply(throw=True)

        read = " ".join(query["sql"] for query in queries)
        self.assertIn('"data_importcandidate"."sources"', read)
        self.assertNotIn('"data_importcandidate"."evidence"', read)

    def test_a_slow_answer_holds_neither_an_import_nor_the_worker_for_long(self):
        self.post_next_year()
        sent = []
        request = requests.Session.request

        def watched(session, method, url, **options):
            writer_held = CountyWriter.objects.filter(operation__isnull=False).exists()
            sent.append((options.get("timeout"), writer_held))
            return request(session, method, url, **options)

        with patch.object(requests.Session, "request", watched):
            self.check(now=APRIL_1)

        self.assertEqual(sent, [(15, False)] * 3)

    def test_a_running_import_refuses_the_check(self):
        running = ImportOperation.objects.create(county="harris", intent="full")
        CountyWriter.objects.create(county="harris", operation=running)
        self.dated[self.owners] = POSTED_AGAIN
        before = self.untouched()

        with self.serving(), self.assertRaises(WriterConflict):
            check_hcad_sources.apply(throw=True)

        refused = ImportOperation.objects.get(intent="source_check")
        self.assertEqual(refused.status, "failed")
        self.assertIn("competing import rejected", str(refused.errors))
        self.assertEqual(self.untouched(), before)
        running.refresh_from_db()
        self.assertEqual((running.status, running.finished_at), ("running", None))


class CheckBetweenImportsTests(DatedHcadSite, DefaultImportYearTestCase):
    """The check beside real imports: 2026 is published from the files of 9 August."""

    maxDiff = None

    def setUp(self):
        super().setUp()
        self.publish(2026)
        self.published = self.last_operation()

    def last_operation(self) -> ImportOperation:
        """The last import: a check here can carry a later time than the import after it."""
        operation = ImportOperation.objects.exclude(intent="source_check").first()
        assert operation is not None
        return operation

    def test_a_building_import_keeps_the_full_imports_property_file(self):
        self.call("etl_pipeline", "run", "--scope", "building-only")
        self.assertEqual(self.last_operation().status, "published")

        self.assertEqual(self.check().warnings, [])

        self.dated[self.url(2026, OWNERS)] = POSTED_AGAIN
        self.assertEqual(self.check().warnings, [NEWER_FILE.format(dated="2026-12-20")])

    def test_the_next_import_starts_from_the_same_files_as_without_the_check(self):
        # Later than the publication: an import looks through the newest operation first.
        self.check(now=datetime.now(UTC))

        self.call("etl_pipeline", "run", "--scope", "building-only", "--skip-download")

        operation = self.last_operation()
        self.assertEqual(operation.status, "published")
        self.assertEqual(set(operation.evidence["reused_from"].values()), {str(self.published.pk)})

    def follow(self, year: int) -> None:
        """Do what the warning says: prepare a candidate, then apply it."""
        self.call("etl_pipeline", "run", "--year", str(year), "--prepare-only")
        prepared = self.last_operation()
        self.assertEqual(prepared.status, "prepared")
        self.assertEqual(len(self.check(now=APRIL_1).warnings), 1, "Preparing does not stop it.")
        user = get_user_model().objects.create_superuser("operator", password="test")
        apply(prepared.candidate, user=user, reason="Newer values")

    def test_following_the_newer_file_warning_ends_it(self):
        self.dated[self.url(2026, OWNERS)] = POSTED_AGAIN
        self.assertEqual(self.check(now=APRIL_1).warnings, [NEWER_FILE.format(dated="2026-12-20")])

        self.follow(2026)

        self.assertEqual(self.check(now=APRIL_1).warnings, [])

    def test_following_the_next_year_warning_ends_it(self):
        self.post_year(2027)
        # A file of the same size and date would count as the one already downloaded.
        for source_id in (OWNERS, BUILDINGS):
            self.dated[self.url(2027, source_id)] = MARCH_31
        self.assertEqual(self.check(now=APRIL_1).warnings, [NEXT_YEAR])

        self.follow(2027)

        self.assertEqual(PropertyRecord.objects.get().value, VALUES[2027])
        self.assertEqual(self.check(now=APRIL_1).warnings, [])

    def test_the_next_years_property_file_alone_could_not_be_loaded(self):
        """Why the check waits for both files."""
        self.site[self.url(2027, OWNERS)] = owners_zip(2027)
        self.dated[self.url(2027, OWNERS)] = MARCH_31
        self.assertEqual(self.check(now=APRIL_1).warnings, [])

        self.run_import("full", 2027)

        operation = self.last_operation()
        self.assertEqual(operation.status, "failed")
        self.assertIn("these files are for 2026: Real Building Land.", operation.errors[0])


class ScheduleTests(TestCase):
    def test_beat_runs_the_check_every_monday_morning(self):
        from taxprotest.celery import app

        (entry,) = [
            entry
            for entry in app.conf.beat_schedule.values()
            if entry["task"] == "counties.harris.tasks_new.check_hcad_sources"
        ]

        self.assertEqual(entry["schedule"], crontab(day_of_week="monday", hour=6, minute=0))
        self.assertEqual(app.conf.timezone, "America/Chicago")
        self.assertGreater(entry["options"]["expires"], 0)
        self.assertEqual(check_hcad_sources.name, entry["task"])
        output = StringIO()
        call_command("check_deployment_readiness", stdout=output)
        self.assertIn("[OK] Celery beat schedule verified", output.getvalue())
