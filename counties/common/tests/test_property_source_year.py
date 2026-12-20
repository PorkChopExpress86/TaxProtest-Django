"""Tests for ImportCandidate.property_source_year backfill, transitions, and snapshot memoization."""

from importlib import import_module
from unittest.mock import patch
from uuid import uuid4

from django.apps import apps
from django.db import DatabaseError, connection, transaction
from django.http import HttpResponse
from django.test import RequestFactory, TestCase, TransactionTestCase

from counties.common.candidate_transitions import (
    block_unsaved_preparation,
    end_preparation,
    publish_candidate,
)
from counties.common.import_audit import audited_operation
from counties.common.import_states import CandidateState
from counties.common.models import ImportCandidate, ImportOperation
from counties.common.tests.fake_county import FAKE_COUNTY, registered_fake_county
from counties.common.views import consistent_published_read


class PropertySourceYearBackfillTests(TestCase):
    def _candidate(self, *, state: str, evidence: dict) -> ImportCandidate:
        operation = ImportOperation.objects.create(county=FAKE_COUNTY, intent="full")
        return ImportCandidate.objects.create(
            county=FAKE_COUNTY,
            operation=operation,
            state=state,
            storage_schema=f"{FAKE_COUNTY}_candidate_{uuid4().hex}",
            evidence=evidence,
        )

    def test_backfill_maps_integers_and_leaves_invalid_or_missing_null(self):
        migration = import_module(
            "counties.harris.migrations.0030_importcandidate_property_source_year"
        )
        rows = {
            "int_published": self._candidate(
                state="published", evidence={"property_source_year": 2026}
            ),
            "int_superseded": self._candidate(
                state="superseded", evidence={"property_source_year": 2025}
            ),
            "null_value": self._candidate(
                state="published", evidence={"property_source_year": None}
            ),
            "missing_key": self._candidate(state="blocked", evidence={"error": "boom"}),
            "non_numeric_str": self._candidate(
                state="blocked", evidence={"property_source_year": "not-a-year"}
            ),
            "numeric_str": self._candidate(
                state="superseded", evidence={"property_source_year": "2024"}
            ),
            "float_value": self._candidate(
                state="superseded", evidence={"property_source_year": 2024.5}
            ),
            "bool_value": self._candidate(
                state="superseded", evidence={"property_source_year": True}
            ),
            "overflow_int": self._candidate(
                state="superseded", evidence={"property_source_year": 999999999999}
            ),
            "int32_max": self._candidate(
                state="superseded", evidence={"property_source_year": 2_147_483_647}
            ),
            "int32_min": self._candidate(
                state="superseded", evidence={"property_source_year": -2_147_483_648}
            ),
            "above_int32_max": self._candidate(
                state="superseded", evidence={"property_source_year": 2_147_483_648}
            ),
            "below_int32_min": self._candidate(
                state="superseded", evidence={"property_source_year": -2_147_483_649}
            ),
        }

        with connection.schema_editor() as schema_editor:
            migration.backfill_property_source_year(apps, schema_editor)

        for candidate in rows.values():
            candidate.refresh_from_db()

        self.assertEqual(rows["int_published"].property_source_year, 2026)
        self.assertEqual(rows["int_superseded"].property_source_year, 2025)
        self.assertEqual(rows["int32_max"].property_source_year, 2_147_483_647)
        self.assertEqual(rows["int32_min"].property_source_year, -2_147_483_648)
        for name in (
            "null_value",
            "missing_key",
            "non_numeric_str",
            "numeric_str",
            "float_value",
            "bool_value",
            "overflow_int",
            "above_int32_max",
            "below_int32_min",
        ):
            with self.subTest(case=name):
                self.assertIsNone(rows[name].property_source_year)


class PropertySourceYearTransitionTests(TransactionTestCase):
    def setUp(self):
        self.enterContext(registered_fake_county())

    def _candidate(self, *, state: str = CandidateState.PREPARING, evidence=None, year=None):
        operation = ImportOperation.objects.create(county=FAKE_COUNTY, intent="full")
        return ImportCandidate.objects.create(
            county=FAKE_COUNTY,
            operation=operation,
            state=state,
            storage_schema=f"{FAKE_COUNTY}_candidate_{uuid4().hex}",
            evidence={} if evidence is None else dict(evidence),
            property_source_year=year,
        )

    def test_end_preparation_mirrors_integer_source_year_and_leaves_evidence_intact(self):
        candidate = self._candidate(evidence={"property_source_year": 2026})
        end_preparation(candidate, CandidateState.PREPARED)
        candidate.refresh_from_db()
        self.assertEqual(candidate.property_source_year, 2026)
        self.assertEqual(candidate.evidence, {"property_source_year": 2026})

    def test_end_preparation_stores_none_when_source_year_absent_or_non_integer(self):
        for label, evidence in (
            ("absent", {"other": 1}),
            ("null", {"property_source_year": None}),
            ("string", {"property_source_year": "2026"}),
            ("bool", {"property_source_year": True}),
            ("above_int32_max", {"property_source_year": 2_147_483_648}),
            ("below_int32_min", {"property_source_year": -2_147_483_649}),
        ):
            with self.subTest(case=label):
                candidate = self._candidate(evidence=evidence, year=2025)
                end_preparation(candidate, CandidateState.PREPARED)
                candidate.refresh_from_db()
                self.assertIsNone(candidate.property_source_year)
                self.assertEqual(candidate.evidence, evidence)

    def test_publish_candidate_mirrors_source_year(self):
        with audited_operation(FAKE_COUNTY, "publish", actor="operator") as operation:
            candidate = ImportCandidate.objects.create(
                county=FAKE_COUNTY,
                operation=operation,
                state=CandidateState.APPROVED,
                storage_schema=f"{FAKE_COUNTY}_candidate_{uuid4().hex}",
                evidence={"property_source_year": 2026},
            )
            with transaction.atomic():
                publish_candidate(candidate, operation)
        candidate.refresh_from_db()
        self.assertEqual(candidate.state, CandidateState.PUBLISHED)
        self.assertEqual(candidate.property_source_year, 2026)
        self.assertEqual(candidate.evidence, {"property_source_year": 2026})

    def test_block_unsaved_preparation_clears_source_year(self):
        with audited_operation(FAKE_COUNTY, "prepare", actor="operator") as operation:
            candidate = ImportCandidate.objects.create(
                county=FAKE_COUNTY,
                operation=operation,
                state=CandidateState.PREPARING,
                storage_schema=f"{FAKE_COUNTY}_candidate_{uuid4().hex}",
                evidence={"property_source_year": 2026},
                property_source_year=2026,
            )
            block_unsaved_preparation(candidate, "save failed")
        self.assertIsNone(candidate.property_source_year)
        candidate.refresh_from_db()
        self.assertEqual(candidate.state, CandidateState.BLOCKED)
        self.assertEqual(candidate.evidence, {"error": "save failed"})
        self.assertIsNone(candidate.property_source_year)

    def test_block_unsaved_preparation_swallows_database_error(self):
        candidate = self._candidate(evidence={"property_source_year": 2026}, year=2026)
        with patch.object(
            ImportCandidate.objects, "filter", side_effect=DatabaseError("connection lost")
        ):
            block_unsaved_preparation(candidate, "save failed")
        self.assertEqual(candidate.state, CandidateState.BLOCKED)
        self.assertEqual(candidate.evidence, {"error": "save failed"})
        self.assertIsNone(candidate.property_source_year)


class PublishedYearSnapshotMemoizationTests(TestCase):
    def test_cached_published_year_memoizes_value_and_none_within_snapshot(self):
        from counties.common.publication_lock import cached_published_year

        calls = 0

        def load_year() -> int | None:
            nonlocal calls
            calls += 1
            return 2026

        def load_none() -> int | None:
            nonlocal calls
            calls += 1
            return None

        @consistent_published_read
        def view_value(request):
            self.assertEqual(cached_published_year(FAKE_COUNTY, load_year), 2026)
            self.assertEqual(cached_published_year(FAKE_COUNTY, load_year), 2026)
            return HttpResponse("ok")

        @consistent_published_read
        def view_none(request):
            self.assertIsNone(cached_published_year(FAKE_COUNTY, load_none))
            self.assertIsNone(cached_published_year(FAKE_COUNTY, load_none))
            return HttpResponse("ok")

        request = RequestFactory().get("/")
        view_value(request)
        self.assertEqual(calls, 1)

        # Next request re-queries instead of reusing the prior request's cache.
        view_value(request)
        self.assertEqual(calls, 2)

        view_none(request)
        self.assertEqual(calls, 3)

        view_none(request)
        self.assertEqual(calls, 4)

    def test_snapshot_cache_clears_on_exception_and_does_not_cache_outside(self):
        from counties.common.publication_lock import cached_published_year

        calls = 0

        def load_year() -> int | None:
            nonlocal calls
            calls += 1
            return 2026

        @consistent_published_read
        def failing_view(request):
            self.assertEqual(cached_published_year(FAKE_COUNTY, load_year), 2026)
            raise RuntimeError("boom")

        request = RequestFactory().get("/")
        with self.assertRaises(RuntimeError):
            failing_view(request)
        self.assertEqual(calls, 1)

        # Outside consistent_published_read every call executes the loader.
        self.assertEqual(cached_published_year(FAKE_COUNTY, load_year), 2026)
        self.assertEqual(cached_published_year(FAKE_COUNTY, load_year), 2026)
        self.assertEqual(calls, 3)
