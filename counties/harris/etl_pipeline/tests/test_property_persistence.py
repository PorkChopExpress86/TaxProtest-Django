"""Behavioral contract tests for Property through the Harris persistence seam."""

from __future__ import annotations

from pathlib import Path

from django.db import transaction
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from counties.harris.etl_pipeline.persistence import (
    CopyStreamSource,
    InvalidPersistenceRequest,
    PersistenceDataset,
    PersistenceRequest,
    PersistenceResult,
    PersistenceWriteMode,
    UnsafeReplacementError,
)
from counties.harris.etl_pipeline.tests.copy_streams import (
    check_stored_rows,
    persist_files,
    source_file,
)
from counties.harris.models import BuildingDetail, ExtraFeature, PropertyRecord


class PropertyPersistenceContractTests(TestCase):
    def _persist(
        self, *rows: str, write_mode: PersistenceWriteMode = PersistenceWriteMode.REPLACE
    ) -> PersistenceResult:
        return persist_files(PersistenceDataset.PROPERTY, self._file(*rows), write_mode=write_mode)

    def _file(self, *rows: str) -> Path:
        return source_file(self, "acct\tsite_addr_1\tstate_class\n" + "".join(rows))

    def _store_home(self, account_number: str) -> None:
        home = PropertyRecord.objects.create(
            account_number=account_number,
            address="1 STORED ST",
            city="Houston",
            zipcode="77001",
            state_class="A1",
            is_residential=True,
        )
        BuildingDetail.objects.create(
            property=home, account_number=account_number, building_number=1
        )
        ExtraFeature.objects.create(
            property=home, account_number=account_number, feature_code="POOL", feature_number=1
        )
        check_stored_rows()

    def _accounts(self) -> list[str]:
        return list(
            PropertyRecord.objects.order_by("account_number").values_list(
                "account_number", flat=True
            )
        )

    def test_replace_persists_property_and_declares_dependents_invalidated(self) -> None:
        self._store_home("OLD001")
        before = timezone.now()

        result = self._persist("NEW001\t100 TEST ST\tA1\n")

        self.assertIs(result.dataset, PersistenceDataset.PROPERTY)
        self.assertIs(result.write_mode, PersistenceWriteMode.REPLACE)
        self.assertEqual((result.loaded, result.invalid, result.skipped), (1, 0, 0))
        self.assertRegex(result.batch_id, r"^[0-9a-f]{32}$")
        self.assertEqual(
            result.invalidated_datasets,
            frozenset({PersistenceDataset.BUILDING, PersistenceDataset.EXTRA_FEATURE}),
        )
        self.assertEqual(self._accounts(), ["NEW001"])
        self.assertEqual(BuildingDetail.objects.count(), 0)
        self.assertEqual(ExtraFeature.objects.count(), 0)
        home = PropertyRecord.objects.get()
        self.assertEqual(home.created_at, home.updated_at)
        self.assertTrue(before <= home.created_at <= timezone.now())

    def test_a_second_file_is_added_within_one_transaction(self) -> None:
        # A candidate loads all of its files in one transaction.
        with transaction.atomic():
            first = self._persist("BOTH001\t1 FIRST ST\tA1\n", "FIRST001\t2 FIRST ST\tA1\n")
            second = self._persist(
                "BOTH001\t1 SECOND ST\tA1\n",
                "SECOND001\t2 SECOND ST\tA1\n",
                write_mode=PersistenceWriteMode.ADD_MISSING,
            )

        self.assertEqual((first.loaded, first.skipped), (2, 0))
        self.assertEqual((second.loaded, second.skipped), (1, 1))
        self.assertNotEqual(first.batch_id, second.batch_id)
        self.assertEqual(self._accounts(), ["BOTH001", "FIRST001", "SECOND001"])
        self.assertEqual(PropertyRecord.objects.get(account_number="BOTH001").address, "1 FIRST ST")

    def test_add_missing_keeps_stored_properties_and_counts_duplicates_as_skipped(self) -> None:
        self._store_home("STORED001")

        result = self._persist(
            "STORED001\t99 SHOULD NOT UPDATE ST\tA1\n",
            "NEW001\t100 TEST ST\tA1\n",
            "NEW001\t100 TEST ST\tA1\n",
            write_mode=PersistenceWriteMode.ADD_MISSING,
        )

        self.assertEqual((result.loaded, result.invalid, result.skipped), (1, 0, 2))
        self.assertFalse(result.invalidated_datasets)
        self.assertEqual(self._accounts(), ["NEW001", "STORED001"])
        self.assertEqual(
            PropertyRecord.objects.get(account_number="STORED001").address, "1 STORED ST"
        )
        self.assertEqual(BuildingDetail.objects.count(), 1)

    def test_add_missing_without_a_loadable_row_adds_nothing(self) -> None:
        self._store_home("KEEP001")

        result = self._persist("TOO\tSHORT\n", write_mode=PersistenceWriteMode.ADD_MISSING)

        self.assertEqual((result.loaded, result.invalid, result.skipped), (0, 1, 0))
        self.assertEqual(self._accounts(), ["KEEP001"])

    def test_a_replacement_without_a_loadable_row_rolls_back_with_its_counts(self) -> None:
        self._store_home("KEEP001")
        cases: tuple[tuple[str, tuple[str, ...], int, int], ...] = (
            ("empty", (), 0, 0),
            ("invalid", ("TOO\tSHORT\n",), 1, 0),
            ("skipped and invalid", ("C1\t1 MAIN ST\tF1\n", "TOO\tSHORT\n"), 1, 1),
        )
        for name, rows, invalid, skipped in cases:
            with self.subTest(name):
                with self.assertRaises(UnsafeReplacementError) as raised:
                    self._persist(*rows)

                self.assertIs(raised.exception.dataset, PersistenceDataset.PROPERTY)
                self.assertEqual(
                    (raised.exception.invalid, raised.exception.skipped), (invalid, skipped)
                )
                self.assertEqual(self._accounts(), ["KEEP001"])
                self.assertEqual(BuildingDetail.objects.count(), 1)
                self.assertEqual(ExtraFeature.objects.count(), 1)


class PersistenceRequestTests(SimpleTestCase):
    def test_a_request_needs_a_known_dataset_and_write_mode(self) -> None:
        source = CopyStreamSource(open_stream=lambda metadata: self.fail("opened"))
        with self.assertRaisesMessage(InvalidPersistenceRequest, "dataset must be"):
            PersistenceRequest(
                dataset="property",  # type: ignore[arg-type]
                rows=source,
                write_mode=PersistenceWriteMode.REPLACE,
            )
        with self.assertRaisesMessage(InvalidPersistenceRequest, "write_mode must be"):
            PersistenceRequest(
                dataset=PersistenceDataset.PROPERTY,
                rows=source,
                write_mode="replace",  # type: ignore[arg-type]
            )
