"""Which fault of a certified roll is named, and what counts as a copy in each of its files."""

from __future__ import annotations

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.management.base import CommandError

from counties.brazos.cad_refresh import CAD_LOAD_ORDER
from counties.brazos.models import (
    PropertyAccount,
    PropertyBuildingCharacteristic,
    PropertyExtraFeature,
    PropertyImprovement,
    PropertyImprovementDetail,
)
from counties.brazos.parsers.pacs import PACS_FILE_DESCRIPTIONS
from counties.brazos.tests.test_bcad_archives import JULY, YEAR
from counties.brazos.tests.test_stored_roll import (
    ATTRIBUTES,
    DETAILS,
    ENTITIES,
    FOURTH,
    HOMES,
    IMPROVEMENTS,
    INFO,
    LAND,
    PROP,
    SECOND,
    THIRD,
    Roll,
    StoredRollTestCase,
    attribute_line,
    detail_line,
    entity_line,
    improvement_line,
    info_line,
    land_line,
    roll,
)
from counties.common.candidate_lifecycle import apply, recover
from counties.common.import_recovery import replay_binding
from counties.common.models import ImportCandidate
from counties.common.tax_models import PropertyJurisdictionExemption

#: The first number that no amount column holds.
TOO_LARGE = "1000000000000"
NUL_TEXT = "A string literal cannot contain NUL (0x00) characters."


def put(line: str, *changes: tuple[int, str]) -> str:
    """``line`` with each text at its position."""
    for start, text in changes:
        line = line[:start] + text + line[start + len(text) :]
    return line


def info(prop_id: str = PROP, **fields: str) -> str:
    """A record of the accounts file, with these fields."""
    places = {
        "owner": (608, 70),
        "zip5": (978, 5),
        "zip4": (983, 4),
        "prefix": (1039, 10),
        "street": (1049, 50),
        "situs_zip": (1139, 10),
        "land_homestead": (1795, 15),
        "land_other": (1810, 15),
        "cap": (1930, 15),
        "total": (4213, 14),
        "number": (4459, 15),
        "breaker": (9067, 15),
    }
    changes = [(places[name][0], text.ljust(places[name][1])) for name, text in fields.items()]
    return put(info_line(prop_id, owner=""), *changes)


def key_or_year(filename: str) -> str:
    return f"CAD preflight failed PACS key/year integrity for {filename}."


def malformed(name: str, filename: str, row: int) -> str:
    return f"Malformed numeric {name} in {filename}, row {row}."


def conflict(filename: str, row: int) -> str:
    return f"Conflicting canonical key in {filename}, row {row}."


class RollTestCase(StoredRollTestCase):
    def assert_refused(self, message: str, files: Roll) -> None:
        self.stage(files)
        with self.assertRaises(CommandError) as refusal:
            self.load()
        self.assertEqual(str(refusal.exception), message)
        self.assertNotIn("cad_inspection", self.latest_operation().evidence)
        self.assert_nothing_stored(message)


class FileOrderTests(RollTestCase):
    def test_the_first_bad_file_in_the_order_of_the_checks_is_named(self):
        """Whatever its fault is. This order is not that of the load."""
        faults: dict[str, tuple[str, str]] = {
            INFO: (info(total="BAD"), malformed("total_value", INFO, 1)),
            LAND: (put(land_line(PROP), (12, "    ")), key_or_year(LAND)),
            IMPROVEMENTS: (
                improvement_line("10013"),
                f"Invalid canonical property key in {IMPROVEMENTS}, row 1.",
            ),
            DETAILS: (detail_line(PROP, year="2E3"), malformed("year_built", DETAILS, 1)),
            ATTRIBUTES: (
                attribute_line(PROP, "Plumbing", "100"),
                malformed("attribute_value", ATTRIBUTES, 1),
            ),
            ENTITIES: (put(entity_line(PROP), (12, "02025")), key_or_year(ENTITIES)),
        }
        order = [description.filename for description in PACS_FILE_DESCRIPTIONS]
        self.assertNotEqual(order, [description.filename for description in CAD_LOAD_ORDER])

        for number, filename in enumerate(order):
            with self.subTest(filename):
                self.assert_refused(
                    faults[filename][1], {name: [faults[name][0]] for name in order[number:]}
                )

    def test_every_record_of_a_file_comes_before_the_next_file(self):
        self.assert_refused(
            conflict(INFO, 4),
            {
                INFO: [*(info(prop_id) for prop_id in HOMES[:3]), info(PROP, owner="ANOTHER")],
                LAND: [land_line("")],
            },
        )

    def test_an_empty_file_is_named_in_its_turn(self):
        for filename in (IMPROVEMENTS, DETAILS, ATTRIBUTES, ENTITIES):
            with self.subTest(filename):
                self.assert_refused(key_or_year(filename), {filename: []})


class RecordOrderTests(RollTestCase):
    """A check that is a rule of this county takes its turn among those of the format."""

    def assert_first_wins(self, filename: str, *faults: tuple[str, str]) -> None:
        """Of two faults in rows 2 and 3, that of row 2. ``{}`` in a message is the row."""
        good = {
            INFO: info(FOURTH),
            ENTITIES: entity_line(FOURTH),
            ATTRIBUTES: attribute_line(FOURTH, "Plumbing", "2"),
        }[filename]
        for first, second in (faults, faults[::-1]):
            with self.subTest(filename, first=first[1]):
                self.assert_refused(
                    first[1].replace("{}", "2"), {filename: [good, first[0], second[0]]}
                )

    def test_the_sum_of_two_components(self):
        own = (
            info(land_homestead=TOO_LARGE, land_other="1"),
            f"Malformed numeric land_value in {INFO}, row {{}}.",
        )
        for other in (
            (put(info(SECOND), (17, "02025")), key_or_year(INFO)),
            (
                info(SECOND, cap="BAD"),
                f"Malformed numeric homestead_cap_amount in {INFO}, row {{}}.",
            ),
            (info(SECOND, total=TOO_LARGE), f"Malformed numeric total_value in {INFO}, row {{}}."),
            (info(FOURTH, owner="ANOTHER"), f"Conflicting canonical key in {INFO}, row {{}}."),
        ):
            self.assert_first_wins(INFO, own, other)

    def test_a_taxable_value_beside_an_exemption(self):
        own = (
            entity_line(PROP, taxable=TOO_LARGE, hs="1"),
            f"Malformed numeric taxable_value in {ENTITIES}, row {{}}.",
        )
        for other in (
            (entity_line(""), key_or_year(ENTITIES)),
            (entity_line(SECOND, dp="BAD"), f"Malformed numeric dp_amt in {ENTITIES}, row {{}}."),
            (
                entity_line(FOURTH, assessed="1"),
                f"Conflicting canonical key in {ENTITIES}, row {{}}.",
            ),
        ):
            self.assert_first_wins(ENTITIES, own, other)

    def test_the_first_readable_count_of_an_improvement(self):
        own = (
            attribute_line(PROP, "Number of Rooms", "9999999999"),
            f"Malformed numeric attribute_value in {ATTRIBUTES}, row {{}}.",
        )
        for other in (
            (attribute_line(SECOND, "Fireplace", "1", imp_id=""), key_or_year(ATTRIBUTES)),
            (
                put(attribute_line(SECOND, "Fireplace", "1"), (28, "7.0".ljust(12))),
                f"Malformed numeric detail_seq in {ATTRIBUTES}, row {{}}.",
            ),
        ):
            self.assert_first_wins(ATTRIBUTES, own, other)

    def test_of_two_faults_of_one_record_the_first_check_is_named(self):
        sum_too_large = {"land_homestead": TOO_LARGE, "land_other": "1"}
        both_large = entity_line(SECOND, hs="1", taxable=TOO_LARGE)
        for name, filename, lines, field in (
            ("number, then sum", INFO, [info(breaker="BAD", **sum_too_large)], "circuit"),
            ("column, then sum", INFO, [info(breaker=TOO_LARGE, **sum_too_large)], "circuit"),
            ("sum, then conflict", INFO, [info(), info(**sum_too_large)], "land_value"),
            (
                "exemption, then taxable value",
                ENTITIES,
                [put(both_large, (328, TOO_LARGE))],
                "dp_amt",
            ),
            (
                "assessed value, then exemption",
                ENTITIES,
                [entity_line(SECOND, assessed=TOO_LARGE, hs=TOO_LARGE)],
                "assessed_value",
            ),
            (
                "taxable value, then conflict",
                ENTITIES,
                [entity_line(SECOND), both_large],
                "taxable_value",
            ),
            (
                "digits, then count",
                ATTRIBUTES,
                [put(attribute_line(SECOND, "Plumbing", "100"), (28, "+7".ljust(12)))],
                "detail_seq",
            ),
        ):
            with self.subTest(name):
                name_in_full = "circuit_breaker_cap_amount" if field == "circuit" else field
                self.assert_refused(
                    malformed(name_in_full, filename, len(lines)), {filename: lines}
                )

    def test_a_record_that_ends_before_a_field_is_named_by_its_file(self):
        for filename, line, length in (
            (INFO, info(), 9075),
            (DETAILS, detail_line(PROP), 600),
            (ENTITIES, entity_line(PROP), 410),
        ):
            with self.subTest(filename):
                self.assert_refused(key_or_year(filename), {filename: [line[:length]]})

    def test_an_export_from_before_the_circuit_breaker_is_named_after_the_length(self):
        older = info(PROP)[:9067]
        predates = (
            "This certified export predates the circuit-breaker cap field: the records in "
            f"{INFO} have 9,067 characters and end before it. Property data can be loaded only "
            "from the 2024 export or a later one."
        )
        self.assert_refused(predates, {INFO: [put(older, (12, " " * 10)), older]})
        # One record of that length in a later export is only cut off.
        self.assert_refused(
            f"CAD preflight failed PACS record length for {INFO}, line 1: 9,067 characters, but "
            "the file's records have 9,247.",
            {INFO: [older, info(SECOND), info(THIRD)]},
        )


class CopyTests(RollTestCase):
    """Two rows are copies when the import would read the same from both."""

    def test_accounts_are_compared_after_the_rules_of_their_fields(self):
        """A ZIP of zeros, half a ZIP and a part of an address leave no trace of their own."""
        written = (
            {"situs_zip": "00000", "number": "7", "street": "ELM ST"},
            {"situs_zip": "0", "number": "7 ELM", "street": "ST"},
            {"situs_zip": "TX", "prefix": "7", "street": "ELM  ST"},
            {"zip4": "1234", "street": "7 ELM ST"},
            {"situs_zip": "00000", "number": "7", "street": "ELM ST"},
        )
        self.publish_roll({INFO: [info(**fields) for fields in written] + [info(SECOND)]})

        account = PropertyAccount.objects.get(prop_id=PROP)
        self.assertEqual(
            (account.situs_address, account.situs_zip, account.mailing_zip), ("7 ELM ST", "", "")
        )
        operation = self.latest_operation()
        inspected = operation.evidence["cad_inspection"]
        self.assertEqual(inspected["records_by_file"][INFO], 6)
        self.assertEqual(inspected["duplicates_by_file"][INFO], 4)
        self.assertIn(f"{JULY}{INFO}: dropped 4 exact duplicate source rows", operation.warnings)
        self.assertEqual(operation.candidate.evidence["cad"][INFO], 2)

    def test_accounts_that_still_differ_are_in_conflict(self):
        for first, second in (
            ({"situs_zip": "77845"}, {"situs_zip": "00000"}),
            # The sum is the same number, written differently.
            (
                {"land_homestead": "1", "land_other": "1"},
                {"land_homestead": "2.0", "land_other": "0"},
            ),
            ({"total": ""}, {"total": "0"}),
        ):
            with self.subTest(first=first, second=second):
                self.assert_refused(conflict(INFO, 2), {INFO: [info(**first), info(**second)]})

    def test_components_that_add_up_to_the_same_text_make_copies(self):
        self.publish_roll(
            {
                INFO: [
                    info(land_homestead="10", land_other="20"),
                    info(land_homestead="30", land_other="0"),
                    info(SECOND, owner="OWNER"),
                ]
            }
        )
        stored = PropertyAccount.objects.get(prop_id=PROP)
        self.assertEqual(stored.land_value, Decimal(30))

    def test_a_field_that_is_read_and_not_stored_still_makes_two_rows(self):
        """Year built of a detail, and the values of a unit that only the history uses."""
        for filename, lines in (
            (DETAILS, [detail_line(PROP, year="1990"), detail_line(PROP, year="1991")]),
            (ENTITIES, [entity_line(PROP), put(entity_line(PROP), (388, "5"))]),
            (ENTITIES, [entity_line(PROP), put(entity_line(PROP), (41, "5"))]),
        ):
            with self.subTest(filename):
                self.assert_refused(conflict(filename, 2), {filename: lines})

    def test_an_attribute_is_told_apart_by_its_value(self):
        self.publish_roll(
            {
                ATTRIBUTES: [
                    attribute_line(PROP, "Fireplace", value) for value in ("1", "2", " 1", "1")
                ]
            }
        )
        self.assertEqual(
            list(PropertyExtraFeature.objects.order_by("pk").values_list("feature_value")),
            [("1",), ("2",)],
        )
        inspected = self.latest_operation().evidence["cad_inspection"]
        self.assertEqual(inspected["duplicates_by_file"][ATTRIBUTES], 2)


class NulTests(RollTestCase):
    def test_a_nul_character_in_any_text_that_is_stored_stops_the_import(self):
        for name, files in (
            ("address", {INFO: [info(street="A\0B")]}),
            ("improvement type", {IMPROVEMENTS: [put(improvement_line(PROP), (28, "\0"))]}),
            ("unit text", {DETAILS: [put(detail_line(PROP), (122, "A\0B"))]}),
            ("unit name", {ENTITIES: [put(entity_line(PROP), (63, "\0"))]}),
            ("feature", {ATTRIBUTES: [attribute_line(PROP, "Fire\0", "1")]}),
            ("wall", {ATTRIBUTES: [attribute_line(PROP, "Exterior Wall", "\0")]}),
        ):
            with self.subTest(name):
                self.stage(files)
                with self.assertRaises(ValueError) as refusal:
                    self.load()
                self.assertEqual(str(refusal.exception), NUL_TEXT)
                self.assert_nothing_stored(NUL_TEXT)

    def test_a_nul_character_that_is_not_stored_does_no_harm(self):
        """In a ZIP that is not known, in the entity's own number, and in a second value."""
        self.publish_roll(
            {
                INFO: [info(situs_zip="7784\0"), info(SECOND, owner="OWNER")],
                ENTITIES: [put(entity_line(PROP), (41, "\0"))],
                ATTRIBUTES: [
                    attribute_line(PROP, "Foundation", "SLAB", seq=1),
                    attribute_line(PROP, "Foundation", "A\0B", seq=2),
                    attribute_line(PROP, "Plumbing", "\0", seq=3),
                ],
            }
        )
        self.assertEqual(PropertyAccount.objects.get(prop_id=PROP).situs_zip, "")
        self.assertEqual(PropertyBuildingCharacteristic.objects.get().foundation, "SLAB")


class SplitRecordTests(RollTestCase):
    def test_a_line_break_in_a_field_of_each_file(self):
        self.publish_roll(
            {
                INFO: [info(owner="ONE\nTWO"), info(SECOND, total="5")],
                DETAILS: [
                    put(detail_line(PROP, value="5"), (122, "R30\r\nU60")),
                    detail_line(SECOND),
                ],
                ENTITIES: [put(entity_line(PROP), (63, "UNIT\rA")), entity_line(SECOND)],
                ATTRIBUTES: [
                    attribute_line(PROP, "Fire\nplace", "1"),
                    attribute_line(SECOND, "Fireplace", "1"),
                ],
            }
        )
        self.assertEqual(
            list(PropertyAccount.objects.order_by("pk").values_list("owner_name", "total_value")),
            [("ONE TWO", None), ("", Decimal(5))],
        )
        self.assertEqual(
            list(PropertyImprovementDetail.objects.order_by("pk").values_list("detail_unit")),
            [("R30 U60",), ("",)],
        )
        units = PropertyJurisdictionExemption.objects.order_by("pk").values_list("tax_unit_name")
        self.assertEqual(list(units), [("UNIT AAD",), ("Unit CAD",)])
        self.assertEqual(
            list(PropertyExtraFeature.objects.order_by("pk").values_list("feature_type")),
            [("Fire place",), ("Fireplace",)],
        )


class RecoveryTests(RollTestCase):
    def test_an_older_roll_with_shorter_records_and_odd_rows_is_restored(self):
        """Its records have the lengths of an earlier export, which the import accepts."""
        older = {
            **{
                filename: [line.ljust(length)[:length] for line in lines]
                for (filename, lines), length in zip(
                    roll(assessed="310", taxable="300", hs="10").items(),
                    (9082, 184, 49, 622, 418, 87),
                    strict=True,
                )
            },
            DETAILS: [
                detail_line(PROP, seq=1, value="5", year="1990"),
                detail_line(PROP, seq=2, value="7.50", year="1991"),
                detail_line(PROP, seq=1, value="5", year="1990"),
            ],
            ATTRIBUTES: [
                attribute_line(PROP, "Plumbing", "2 1/2", seq=1),
                attribute_line(PROP, "Plumbing", "3", seq=2),
                attribute_line(PROP, "Carport", "2", seq=3),
            ],
        }
        older[INFO][1] = info(FOURTH, owner="ONE\r\nTWO")[:9082]
        self.publish_roll(older)
        first = self.latest_operation()
        before = self.rows()
        self.publish_roll({INFO: [info_line(PROP)]})
        self.assertNotEqual(self.rows(), before)

        operator = get_user_model().objects.create_superuser("recovers", password="test")
        candidate = ImportCandidate.objects.get(operation=first)
        recovery = recover(
            candidate, user=operator, reason="Restore", binding=replay_binding(candidate)
        )
        restored = ImportCandidate.objects.get(operation=recovery)
        if restored.state == "awaiting_review":
            self._approve_and_apply(restored)
        else:
            apply(restored, user=operator, reason="Restore")

        self.assertEqual(self.rows(), before)
        self.assertEqual(recovery.warnings, first.warnings)
        self.assertEqual(
            recovery.evidence["cad_inspection"]["duplicates_by_file"],
            first.evidence["cad_inspection"]["duplicates_by_file"],
        )

    def rows(self) -> list[object]:
        """Something of every table."""
        accounts = PropertyAccount.objects.order_by("pk")
        characteristics = PropertyBuildingCharacteristic.objects.order_by("pk")
        units = PropertyJurisdictionExemption.objects.filter(tax_year=YEAR).order_by("pk")
        return [
            list(accounts.values_list("prop_id", "owner_name", "assessed_value")),
            list(PropertyImprovement.objects.order_by("pk").values_list("prop_id", "year_built")),
            list(characteristics.values_list("prop_id", "imp_id", "bathrooms", "half_baths")),
            list(PropertyExtraFeature.objects.values_list("feature_type", "feature_value")),
            list(units.values_list("account_number", "exemption_code", "exemption_amount")),
        ]
