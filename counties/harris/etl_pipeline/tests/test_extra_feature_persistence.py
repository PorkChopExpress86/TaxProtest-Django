"""Behavioral contract tests for Extra Feature through the Harris persistence seam."""

from __future__ import annotations

from pathlib import Path

import hcad_fast
from django.db import transaction
from django.test import SimpleTestCase, TestCase, TransactionTestCase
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
from counties.harris.models import ExtraFeature, PropertyRecord

HEADER = "acct\tbld_num\tcd\tdscr\n"


def _store_property() -> PropertyRecord:
    return PropertyRecord.objects.create(
        account_number="PROP001",
        address="1 TEST ST",
        city="Houston",
        zipcode="77001",
        state_class="A1",
        is_residential=True,
    )


def _store_feature(property_record: PropertyRecord) -> None:
    ExtraFeature.objects.create(
        property=property_record,
        account_number="PROP001",
        feature_number=1,
        feature_code="POOL",
        feature_description="Stored pool",
        import_batch_id="stored-batch",
    )
    check_stored_rows()


def _features() -> list[tuple[str, int, int, str, str]]:
    return list(
        ExtraFeature.objects.order_by(
            "feature_code", "feature_number", "source_ordinal"
        ).values_list(
            "feature_code",
            "feature_number",
            "source_ordinal",
            "feature_description",
            "import_batch_id",
        )
    )


class ExtraFeaturePersistenceContractTests(TestCase):
    def setUp(self) -> None:
        self.property_record = _store_property()

    def _file(self, *rows: str) -> Path:
        return source_file(self, HEADER + "".join(rows))

    def _persist(
        self, *files: Path, write_mode: PersistenceWriteMode = PersistenceWriteMode.REPLACE
    ) -> PersistenceResult:
        return persist_files(
            PersistenceDataset.EXTRA_FEATURE,
            *files,
            account_map={"PROP001": self.property_record.pk},
            write_mode=write_mode,
        )

    def test_replace_persists_extra_features_with_call_metadata(self) -> None:
        _store_feature(self.property_record)
        before = timezone.now()

        result = self._persist(self._file("PROP001\t2\tGAR\tGarage\n"))

        self.assertIs(result.dataset, PersistenceDataset.EXTRA_FEATURE)
        self.assertIs(result.write_mode, PersistenceWriteMode.REPLACE)
        self.assertEqual((result.loaded, result.invalid, result.skipped), (1, 0, 0))
        self.assertFalse(result.invalidated_datasets)
        self.assertEqual(_features(), [("GAR", 2, 1, "Garage", result.batch_id)])
        feature = ExtraFeature.objects.get()
        self.assertEqual(feature.property_id, self.property_record.pk)
        self.assertEqual(feature.import_date, feature.created_at)
        self.assertEqual(feature.created_at, feature.updated_at)
        self.assertTrue(before <= feature.created_at <= timezone.now())

    def test_add_missing_keeps_the_stored_feature_and_counts_it_as_skipped(self) -> None:
        _store_feature(self.property_record)

        result = self._persist(
            self._file("PROP001\t1\tPOOL\tUpdated pool\n", "PROP001\t2\tGAR\tGarage\n"),
            write_mode=PersistenceWriteMode.ADD_MISSING,
        )

        self.assertEqual((result.loaded, result.invalid, result.skipped), (1, 0, 1))
        self.assertEqual(
            _features(),
            [
                ("GAR", 2, 1, "Garage", result.batch_id),
                ("POOL", 1, 1, "Stored pool", "stored-batch"),
            ],
        )

    def test_features_that_share_code_and_number_are_all_stored(self) -> None:
        # HCAD has no number per feature, so a repeated row is another feature, not a duplicate.
        result = self._persist(
            self._file("PROP001\t0\tRRS1\tShed\n", "PROP001\t0\tRRS1\tShed\n"),
        )

        self.assertEqual((result.loaded, result.invalid, result.skipped), (2, 0, 0))
        self.assertEqual(
            _features(),
            [("RRS1", 0, 1, "Shed", result.batch_id), ("RRS1", 0, 2, "Shed", result.batch_id)],
        )

    def test_the_files_of_one_stream_are_one_logical_replacement(self) -> None:
        result = self._persist(
            self._file("PROP001\t0\tRRS1\tFirst shed\n"),
            self._file("PROP001\t0\tRRS1\tSecond shed\n", "PROP001\t2\tGAR\tGarage\n"),
        )

        self.assertEqual((result.loaded, result.invalid, result.skipped), (3, 0, 0))
        self.assertEqual(
            _features(),
            [
                ("GAR", 2, 1, "Garage", result.batch_id),
                ("RRS1", 0, 1, "First shed", result.batch_id),
                ("RRS1", 0, 2, "Second shed", result.batch_id),
            ],
        )

    def test_a_second_stream_is_added_within_one_transaction(self) -> None:
        with transaction.atomic():
            first = self._persist(self._file("PROP001\t1\tPOOL\tFirst pool\n"))
            second = self._persist(
                self._file("PROP001\t1\tPOOL\tSecond pool\n", "PROP001\t2\tGAR\tGarage\n"),
                write_mode=PersistenceWriteMode.ADD_MISSING,
            )

        self.assertEqual((first.loaded, first.skipped), (1, 0))
        self.assertEqual((second.loaded, second.skipped), (1, 1))
        self.assertEqual(
            _features(),
            [
                ("GAR", 2, 1, "Garage", second.batch_id),
                ("POOL", 1, 1, "First pool", first.batch_id),
            ],
        )


class ExtraFeatureTranslationTests(SimpleTestCase):
    def test_translation_marks_every_missing_identity_part_invalid(self) -> None:
        path = source_file(
            self,
            "acct\tbld_num\tcd\n"
            "\t1\tPOOL\n"
            "PROP001\t\tPOOL\n"
            "PROP001\t1\t\n"
            "PROP001\t1\tPOOL\n"
            "UNKNOWN\t1\tPOOL\n",
        )
        stream = hcad_fast.open_extra_feature_copy_stream([str(path)], {"PROP001": 1})
        stream.read(-1)

        self.assertEqual((stream.candidates, stream.invalid, stream.skipped), (1, 4, 0))


class ExtraFeatureReplacementSafetyTests(TransactionTestCase):
    def test_a_replacement_without_a_loadable_row_rolls_back_the_truncate(self) -> None:
        property_record = _store_property()
        _store_feature(property_record)
        cases: tuple[tuple[str, str, int], ...] = (
            ("empty", "", 0),
            ("invalid", "UNKNOWN\t1\tPOOL\tPool\nPROP001\t\tPOOL\tPool\n", 2),
        )
        for name, rows, invalid in cases:
            with self.subTest(name):
                with self.assertRaises(UnsafeReplacementError) as raised:
                    persist_files(
                        PersistenceDataset.EXTRA_FEATURE,
                        source_file(self, HEADER + rows),
                        account_map={"PROP001": property_record.pk},
                    )

                self.assertIs(raised.exception.dataset, PersistenceDataset.EXTRA_FEATURE)
                # No extra feature row is skipped: one without an account is invalid.
                self.assertEqual((raised.exception.invalid, raised.exception.skipped), (invalid, 0))
                self.assertEqual(_features(), [("POOL", 1, 1, "Stored pool", "stored-batch")])
