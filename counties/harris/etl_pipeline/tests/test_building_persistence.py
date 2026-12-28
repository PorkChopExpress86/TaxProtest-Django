"""Behavioral contract tests for Building through the Harris persistence seam."""

from __future__ import annotations

from django.db import transaction
from django.test import TestCase
from django.utils import timezone

from counties.harris.etl_pipeline.persistence import (
    PersistenceDataset,
    PersistenceResult,
    PersistenceWriteMode,
    UnsafeReplacementError,
)
from counties.harris.etl_pipeline.tests.copy_streams import (
    check_stored_rows,
    persist_files,
    source_file,
)
from counties.harris.models import BuildingDetail, PropertyRecord


class BuildingPersistenceContractTests(TestCase):
    def setUp(self) -> None:
        self.property_record = PropertyRecord.objects.create(
            account_number="PROP001",
            address="1 TEST ST",
            city="Houston",
            zipcode="77001",
            state_class="A1",
            is_residential=True,
        )

    def _persist(
        self, *rows: str, write_mode: PersistenceWriteMode = PersistenceWriteMode.REPLACE
    ) -> PersistenceResult:
        path = source_file(self, "acct\tbld_num\timpr_tp\n" + "".join(rows))
        return persist_files(
            PersistenceDataset.BUILDING,
            path,
            account_map={"PROP001": self.property_record.pk},
            write_mode=write_mode,
        )

    def _store_building(self) -> None:
        BuildingDetail.objects.create(
            property=self.property_record,
            account_number="PROP001",
            building_number=1,
            building_type="STORED",
            import_batch_id="stored-batch",
        )
        check_stored_rows()

    def _buildings(self) -> list[tuple[int, str, str]]:
        return list(
            BuildingDetail.objects.order_by("building_number").values_list(
                "building_number", "building_type", "import_batch_id"
            )
        )

    def test_replace_persists_building_with_call_metadata(self) -> None:
        self._store_building()
        before = timezone.now()

        result = self._persist("PROP001\t2\tNEW\n")

        self.assertIs(result.dataset, PersistenceDataset.BUILDING)
        self.assertIs(result.write_mode, PersistenceWriteMode.REPLACE)
        self.assertEqual((result.loaded, result.invalid, result.skipped), (1, 0, 0))
        self.assertFalse(result.invalidated_datasets)
        self.assertEqual(self._buildings(), [(2, "NEW", result.batch_id)])
        building = BuildingDetail.objects.get()
        self.assertEqual(building.property_id, self.property_record.pk)
        self.assertEqual(building.import_date, building.created_at)
        self.assertEqual(building.created_at, building.updated_at)
        self.assertTrue(before <= building.created_at <= timezone.now())

    def test_a_second_file_is_added_within_one_transaction(self) -> None:
        with transaction.atomic():
            first = self._persist("PROP001\t1\tFIRST\n", "PROP001\t2\tFIRST\n")
            second = self._persist(
                "PROP001\t2\tSECOND\n",
                "PROP001\t3\tSECOND\n",
                write_mode=PersistenceWriteMode.ADD_MISSING,
            )

        self.assertEqual((first.loaded, first.skipped), (2, 0))
        self.assertEqual((second.loaded, second.skipped), (1, 1))
        self.assertEqual(
            self._buildings(),
            [
                (1, "FIRST", first.batch_id),
                (2, "FIRST", first.batch_id),
                (3, "SECOND", second.batch_id),
            ],
        )

    def test_add_missing_keeps_stored_buildings_and_counts_duplicates_as_skipped(self) -> None:
        self._store_building()

        result = self._persist(
            "PROP001\t1\tNOUPDATE\n",
            "PROP001\t2\tNEW\n",
            "PROP001\t2\tNEW\n",
            write_mode=PersistenceWriteMode.ADD_MISSING,
        )

        self.assertEqual((result.loaded, result.invalid, result.skipped), (1, 0, 2))
        self.assertEqual(
            self._buildings(), [(1, "STORED", "stored-batch"), (2, "NEW", result.batch_id)]
        )

    def test_a_replacement_without_a_loadable_row_rolls_back_with_its_counts(self) -> None:
        self._store_building()
        cases: tuple[tuple[str, tuple[str, ...], int, int], ...] = (
            ("empty", (), 0, 0),
            ("invalid", ("UNKNOWN\t1\tA1\n",), 1, 0),
            ("skipped and invalid", ("\t1\tA1\n", "UNKNOWN\t1\tA1\n"), 1, 1),
        )
        for name, rows, invalid, skipped in cases:
            with self.subTest(name):
                with self.assertRaises(UnsafeReplacementError) as raised:
                    self._persist(*rows)

                self.assertIs(raised.exception.dataset, PersistenceDataset.BUILDING)
                self.assertEqual(
                    (raised.exception.invalid, raised.exception.skipped), (invalid, skipped)
                )
                self.assertEqual(self._buildings(), [(1, "STORED", "stored-batch")])
