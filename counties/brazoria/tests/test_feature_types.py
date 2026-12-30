"""Which rows of BCAD's attribute file are stored as features of a home (#623)."""

from __future__ import annotations

import zipfile
from collections.abc import Callable
from io import StringIO
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.urls import reverse

from counties.brazoria.adapter import adapter
from counties.brazoria.models import PropertyExtraFeature
from counties.brazoria.parsers.pacs import (
    IMPROVEMENT_DETAIL_ATTR_DESCRIPTION,
    IMPROVEMENT_DETAIL_DESCRIPTION,
    LAND_DETAIL_DESCRIPTION,
)
from counties.brazoria.tests import test_cad_import
from counties.brazoria.tests.helpers import (
    COMP_PROPS,
    PROP,
    YEAR,
    attr_line,
    improvement_detail_line,
    write_cad_files,
    write_parcel_zip,
)
from counties.common.candidate_lifecycle import apply, recover
from counties.common.import_recovery import replay_binding
from counties.common.models import ImportCandidate, ImportOperation

NEIGHBOUR = COMP_PROPS[0]

FEATURE_TYPES = (
    "Fireplace",
    "Generator",
    "Elevator",
    "Elevators Commercial",
    "BALCONY",
    "Dock",
    "Built-ins",
)
KNOWN_OTHER_TYPES = (
    "Factor 1",
    "Factor 2",
    "Factor 3",
    "Shape Factor",
    "GRADING FACTOR",
    "Class",
    "Expected Life",
    "Occupancy Percent",
    "Exterior Walls Commercial",
    "Heating, Cooling, & Venti",
    "Sprinklers Commercial",
    "Sprinkler System",
    "Miscellaneous Commerical",
    "Mezzanines",
    "Ceiling",
    "ENGINEERING",
    "WATER",
    "SEWER",
    "GAS",
    "ELECTRICAL",
    "Electrical",
    "STREET PAVING",
    "PATIOS AND WALKS",
)
UNKNOWN_WARNING = (
    f"Attribute types in {IMPROVEMENT_DETAIL_ATTR_DESCRIPTION.filename} "
    "that this import does not know were not stored: "
)
UNREADABLE = [
    f"1 'Plumbing' values in {IMPROVEMENT_DETAIL_ATTR_DESCRIPTION.filename} were PACS codes or "
    "unparseable and were left null.",
    f"1 numeric building attribute values in {IMPROVEMENT_DETAIL_ATTR_DESCRIPTION.filename} could "
    "not be parsed and were left null.",
]
TOO_LARGE = 99999999999

# (prop_id, attribute type, value)
Row = tuple[str, str, str]


class BrazoriaFeatureTypeTests(TestCase):
    setUp = test_cad_import.BrazoriaCadImportTests.setUp
    _review_and_apply = test_cad_import.BrazoriaCadImportTests._review_and_apply

    def _write_sources(
        self,
        rows: list[Row],
        *,
        identities: tuple[str, ...] = (PROP,),
        detail_seqs: dict[str, int] | None = None,
        rewrite: Callable[[Path], None] | None = None,
    ) -> None:
        extract = self.root / "roll"
        write_cad_files(extract, identities=identities)
        attributes = extract / IMPROVEMENT_DETAIL_ATTR_DESCRIPTION.filename
        with attributes.open("a", encoding="utf-8") as handle:
            for seq, (prop, attribute_type, value) in enumerate(rows, start=10):
                handle.write(
                    attr_line(
                        prop,
                        seq=(detail_seqs or {}).get(attribute_type, seq),
                        attribute_type=attribute_type,
                        attribute_value=value,
                    )
                    + "\n"
                )
        if rewrite:
            rewrite(extract)
        archive_path = self.downloads / f"brazoria_certified_{YEAR}.zip"
        with zipfile.ZipFile(archive_path, "w") as archive:
            for source in sorted(extract.iterdir()):
                archive.write(source, source.name)
        write_parcel_zip(
            self.downloads / "brazoria_parcels_w_owner.zip",
            [{"prop_id": int(prop), "state_cd": "A1"} for prop in identities],
        )

    def _refresh(self) -> ImportCandidate:
        out = StringIO()
        call_command(
            "refresh_brazoria_annual",
            "--year",
            str(YEAR),
            "--skip-download",
            stdout=out,
            stderr=out,
        )
        return ImportCandidate.objects.get(county="brazoria")

    def _publish(self, rows: list[Row], **sources) -> ImportCandidate:
        self._write_sources(rows, **sources)
        return self._review_and_apply(self._refresh().pk)

    def _stored(self, prop_id: str = PROP) -> list[tuple[str, str]]:
        return sorted(
            PropertyExtraFeature.objects.filter(prop_id=prop_id, tax_year=YEAR).values_list(
                "feature_type", "feature_value"
            )
        )

    def _comparables_page(self) -> str:
        response = self.client.get(reverse("brazoria_similar_properties", args=[PROP]))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def _feature_score(self):
        (comp,) = adapter.find_comps(PROP, max_distance_miles=5.0, max_results=10, min_score=0.0)
        (features,) = [part for part in comp.score_breakdown if part.name == "features"]
        return features

    def _unknown_warnings(self, candidate: ImportCandidate) -> list[str]:
        operation = ImportOperation.objects.get(pk=candidate.operation_id)
        return [text for text in operation.warnings if "does not know" in text]

    def test_the_comparables_page_shows_only_real_features(self):
        self._publish(
            [
                (PROP, "Factor 1", "A1"),
                (PROP, "Fireplace", "1P1"),
                (PROP, "Generator", "G2"),
            ]
        )
        page = self._comparables_page()
        self.assertIn("Fireplace (1P1), Generator (G2)", page)
        self.assertNotIn("Factor", page)

    def test_a_shared_factor_row_gives_no_feature_component(self):
        self._publish(
            [(PROP, "Factor 1", "A1"), (NEIGHBOUR, "Factor 1", "A1")],
            identities=(PROP, NEIGHBOUR),
        )
        features = self._feature_score()
        self.assertIsNone(features.similarity)
        self.assertIsNone(features.points)

    def test_a_shared_factor_row_adds_no_points_beside_a_fireplace(self):
        self._publish(
            [
                (PROP, "Factor 1", "A1"),
                (PROP, "Fireplace", "1P1"),
                (NEIGHBOUR, "Factor 1", "A1"),
            ],
            identities=(PROP, NEIGHBOUR),
        )
        self.assertEqual(self._feature_score().points, 0)

    def test_two_fireplaces_give_all_feature_points_despite_different_factor_rows(self):
        self._publish(
            [
                (PROP, "Fireplace", "1P1"),
                (PROP, "Factor 1", "A1"),
                (NEIGHBOUR, "Fireplace", "1P1"),
                (NEIGHBOUR, "Factor 2", "1"),
            ],
            identities=(PROP, NEIGHBOUR),
        )
        features = self._feature_score()
        self.assertEqual((features.points, features.weight), (4.0, 4.0))

    def test_each_feature_type_is_stored(self):
        candidate = self._publish([(PROP, name, "1") for name in FEATURE_TYPES])
        self.assertEqual(self._stored(), sorted((name, "1") for name in FEATURE_TYPES))
        self.assertEqual(self._unknown_warnings(candidate), [])

    def test_a_known_other_type_is_neither_stored_nor_warned_about(self):
        candidate = self._publish([(PROP, name, "1") for name in KNOWN_OTHER_TYPES])
        self.assertEqual(self._stored(), [])
        self.assertEqual(self._unknown_warnings(candidate), [])

    def test_unknown_types_are_not_stored_and_one_warning_names_them(self):
        candidate = self._publish(
            [(PROP, "Solar Panels", "1"), (PROP, "Solar Panels", "2"), (PROP, "", "3")]
        )
        self.assertEqual(self._stored(), [])
        self.assertEqual(
            self._unknown_warnings(candidate),
            [UNKNOWN_WARNING + "(blank) (1), Solar Panels (2)."],
        )
        self.assertEqual(
            set(candidate.evidence["cad"]),
            {
                "APPRAISAL_INFO.TXT",
                "APPRAISAL_LAND_DETAIL.TXT",
                "APPRAISAL_IMPROVEMENT_INFO.TXT",
                "APPRAISAL_IMPROVEMENT_DETAIL.TXT",
                "APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT",
                "APPRAISAL_ENTITY_INFO.TXT",
                "unparseable_bathrooms",
            },
        )

    def test_each_warning_about_unreadable_values_is_stored_and_printed_once(self):
        # The helper's roll has one Plumbing code already.
        self._write_sources([(PROP, "Number of Bedrooms", "many")])
        for command in ("refresh_brazoria_annual", "load_brazoria_cad"):
            for flags, warnings in ((("--dry-run",), []), ((), UNREADABLE)):
                with self.subTest(command, flags=flags):
                    out = StringIO()
                    call_command(
                        command, "--year", str(YEAR), "--skip-download", *flags, stdout=out
                    )
                    operation = ImportOperation.objects.latest("started_at")
                    self.assertEqual(operation.warnings, warnings)
                    printed = [out.getvalue().count(warning) for warning in UNREADABLE]
                    self.assertEqual(printed, [1, 1] if warnings else [0, 0])

    def test_a_detail_seq_too_large_does_not_matter_in_a_row_that_is_not_stored(self):
        self._publish(
            [(PROP, "Factor 1", "A1"), (PROP, "Solar Panels", "1")],
            detail_seqs={"Factor 1": TOO_LARGE, "Solar Panels": TOO_LARGE},
        )
        self.assertEqual(self._stored(), [])

    def test_a_detail_seq_too_large_refuses_the_roll_in_a_feature_row(self):
        self._write_sources([(PROP, "Fireplace", "1P1")], detail_seqs={"Fireplace": TOO_LARGE})
        with self.assertRaisesMessage(CommandError, "Malformed numeric detail_seq"):
            self._refresh()

    def test_a_factor_row_does_not_make_a_home_comparable(self):
        def rewrite(extract: Path) -> None:
            # The first home keeps a living area and a class code, but no land and no year built.
            land = extract / LAND_DETAIL_DESCRIPTION.filename
            lines = land.read_text(encoding="utf-8").splitlines()
            land.write_text(
                "\n".join(line for line in lines if not line.startswith(PROP)) + "\n",
                encoding="utf-8",
            )
            (extract / IMPROVEMENT_DETAIL_DESCRIPTION.filename).write_text(
                "\n".join(
                    improvement_detail_line(prop, year_built=0 if prop == PROP else 1980)
                    for prop in (PROP, NEIGHBOUR)
                )
                + "\n",
                encoding="utf-8",
            )

        self._write_sources(
            [(PROP, "Factor 1", "A1")], identities=(PROP, NEIGHBOUR), rewrite=rewrite
        )
        self._review_and_apply(self._refresh().pk)
        self.assertIn(
            "The active property lacks enough comparable facts.", self._comparables_page()
        )

    def test_a_recovery_gives_the_same_features(self):
        first = self._publish(
            [(PROP, "Fireplace", "1P1"), (PROP, "Factor 1", "A1"), (PROP, "Generator", "G2")]
        )
        before = self._stored()
        PropertyExtraFeature.objects.all().delete()
        user = get_user_model().objects.get(username="brazoria-reviewer")
        operation = recover(
            first, user=user, reason="Restore fixture snapshot", binding=replay_binding(first)
        )
        recovery = ImportCandidate.objects.get(operation=operation)
        if recovery.state == "awaiting_review":
            self._review_and_apply(recovery.pk)
        else:
            apply(recovery, user=user, reason="Publish recovery fixture")
        self.assertEqual(self._stored(), before)
        self.assertEqual(before, [("Fireplace", "1P1"), ("Generator", "G2")])
