"""Byte-for-byte parity tests for Rust ``hcad_fast`` row translation and COPY emission."""

from __future__ import annotations

import hashlib
import tempfile
from pathlib import Path
from unittest import skipUnless

import hcad_fast
from django.db import connection
from django.test import SimpleTestCase, TestCase

from counties.harris.etl_pipeline.fixtures_aggregator import FixturesAggregator
from counties.harris.etl_pipeline.persistence import (
    CopyPersistenceAdapter,
    CopyStreamSource,
    HarrisPersistence,
    PersistenceDataset,
    PersistenceRequest,
    PersistenceWriteMode,
    UnsafeReplacementError,
)
from counties.harris.etl_pipeline.row_reader import (
    iter_building_rows,
    iter_extra_feature_rows,
    iter_property_rows,
)
from counties.harris.models import PropertyRecord


def _python_copy_bytes(rows, metadata: tuple[str, ...] = ()) -> tuple[bytes, int, int, int]:
    """Reference COPY FORMAT text emitter built from Python row_reader + _copy_value."""
    loaded = invalid = skipped = 0
    copy_value = CopyPersistenceAdapter._copy_value
    chunks: list[str] = []
    for row in rows:
        if row.skip:
            skipped += 1
        elif row.invalid:
            invalid += 1
        else:
            loaded += 1
            chunks.append("\t".join(copy_value(value) for value in (*row.values, *metadata)) + "\n")
    return "".join(chunks).encode("utf-8"), loaded, invalid, skipped


def _python_validate(dataset: str, rows_by_file: list[tuple[str, list]]):
    """Reference duplicate-identity validator matching legacy source_validation.py."""
    seen: dict[tuple, bytes] = {}
    loaded = invalid = skipped = 0
    conflicts: list[tuple[str, tuple]] = []
    account_map: dict[str, int] = {}
    for file_name, rows in rows_by_file:
        for row in rows:
            if row.skip:
                skipped += 1
            elif row.invalid:
                invalid += 1
            else:
                record = row.as_dict()
                if dataset == "real_acct":
                    identity = (record["account_number"],)
                elif dataset == "building_res":
                    identity = (record["account_number"], record["building_number"])
                else:
                    identity = (
                        record["account_number"],
                        record["feature_code"],
                        record["feature_number"],
                        record["source_ordinal"],
                    )
                content = hashlib.sha256(repr(row.values).encode()).digest()
                if identity in seen:
                    if seen[identity] != content:
                        conflicts.append((file_name, identity))
                    skipped += 1
                    continue
                seen[identity] = content
                loaded += 1
                if dataset == "real_acct":
                    account_map[str(record["account_number"])] = loaded
    return loaded, invalid, skipped, conflicts, account_map


class HcadFastRowsParityTests(SimpleTestCase):
    def _write_bytes(self, directory: str, name: str, data: bytes) -> Path:
        path = Path(directory) / name
        path.write_bytes(data)
        return path

    def test_property_edge_cases_match_python_copy_bytes_exactly(self) -> None:
        # Covers: aliases, duplicate header (last wins), unstripped header ignored,
        # embedded quotes, backslashes, latin-1 non-ASCII, special whitespace (\xa0, \x85),
        # $, commas, underscores, nan/inf/-inf/-0.0, scientific notation boundaries,
        # non-residential skip, blank acct skip, blank line skip, misaligned invalid,
        # CRLF/CR/LF endings, missing trailing newline, street_name/address composition,
        # and maxlen truncation (in latin-1 characters!).
        payload = (
            b"mkt_val\tTOT_APPR_VAL\tacct\tACCT\tmailto\tstr_num\tstr\tstr_sfx\t"
            b"site_addr_1\tsite_addr_2\tsite_addr_3\tstate_class\tassessed_val\tbld_ar\tland_ar\r\n"
            b'999\t$250,000\tOLD\t P1 \tJos\xe9 \\ "One" \xa0\t100\tOAK\tST\t\tHouston\t'
            b"12345678901234567890999\t a1 \t$190,000.50\t1_800.0\t-0.0\r\n"
            b"1\t0.0001\tOLD\tP2\t" + b"\xc9" * 260 + b"\t200\t\tAVE\t\t"
            b"City\t77002\tA2\t0.00009\t1e15\t1e16\r"
            b"1\tNaN\tOLD\tP3\tOwner \\N\t300\tELM\t\tCustom Addr\tHouston\t77003\ta4\t"
            b"inf\t-Infinity\t$\n"
            b"1\t100\tOLD\tP4\tFarm\t400\tRURAL\tRD\t\tSpring\t77379\tE1\tPending\t1.5e-5\t0\n"
            b"1\t900000\tOLD\tC1\tCorp\t1\tMAIN\tST\t\tHouston\t77001\tF1\t1\t1\t1\n"
            b"\n"
            b"   \t\t\t\t\t\t\t\t\t\t\t\t\t\t\n"
            b"BAD\tMISALIGNED\tROW\n"
            b"1\t200\tOLD\t\tBlank Acct\t1\tA\tB\t\tC\tD\tA1\t1\t1\t1\n"
            b"1\t300\tOLD\tP5\tNo Newline\t500\tPINE\tLN\t\tHouston\t77004\tA1\t\t\t"
        )
        metadata = ("2026-12-20T12:00:00+00:00",) * 2
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_bytes(directory, "real_acct.txt", payload)
            py_bytes, py_loaded, py_invalid, py_skipped = _python_copy_bytes(
                iter_property_rows(path), metadata
            )
            stream = hcad_fast.open_property_copy_stream([str(path)], metadata=list(metadata))
            rs_bytes = stream.read(-1)

        self.assertEqual(
            (stream.candidates, stream.invalid, stream.skipped), (py_loaded, py_invalid, py_skipped)
        )
        self.assertEqual(py_loaded, 5)
        self.assertEqual(py_invalid, 1)
        self.assertEqual(py_skipped, 4)
        self.assertEqual(rs_bytes, py_bytes)

    def test_property_limit_and_chunked_read_and_readinto_parity(self) -> None:
        payload = (
            b"acct\tsite_addr_1\tsite_addr_3\tstate_class\ttot_appr_val\n"
            b"C1\t1 MAIN\t77001\tF1\t100\n"  # skipped (counts toward limit!)
            b"P1\t2 OAK\t77001\tA1\t200\n"
            b"BAD\tEXTRA\n"  # invalid (counts toward limit!)
            b"P2\t3 ELM\t77001\tA1\t300\n"
            b"P3\t4 PINE\t77001\tA1\t400\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_bytes(directory, "real_acct.txt", payload)
            from itertools import islice

            py_bytes, py_loaded, py_invalid, py_skipped = _python_copy_bytes(
                islice(iter_property_rows(path), 4)
            )
            stream = hcad_fast.open_property_copy_stream([str(path)], limit=4)
            # Read via tiny chunks to exercise buffer compaction & partial line slicing.
            parts = []
            while True:
                chunk = stream.read(7)
                if not chunk:
                    break
                parts.append(chunk)
            rs_bytes = b"".join(parts)

            # Also verify readinto()
            stream2 = hcad_fast.open_property_copy_stream([str(path)], limit=4)
            buf = bytearray(11)
            parts2 = []
            while True:
                n = stream2.readinto(buf)
                if n == 0:
                    break
                parts2.append(bytes(buf[:n]))
            rs_bytes2 = b"".join(parts2)

        self.assertEqual(rs_bytes, py_bytes)
        self.assertEqual(rs_bytes2, py_bytes)
        self.assertEqual(
            (stream.candidates, stream.invalid, stream.skipped), (py_loaded, py_invalid, py_skipped)
        )
        self.assertEqual(
            (stream2.candidates, stream2.invalid, stream2.skipped),
            (py_loaded, py_invalid, py_skipped),
        )

    def test_building_fixtures_conflicts_and_fallback_match_python_exactly(self) -> None:
        fixtures_payload = (
            b"acct\tbld_num\ttype\tunits\n"
            b"P1\t1\tRMB\t3.00\n"
            b"P1\t1\tRMF\t2.00\n"
            b"P1\t1\tRMH\t1.00\n"
            b"P1\t1\tSTY\t1.50\n"
            # P2: conflicting bedrooms (falls back to bed_rm), clean baths (fixtures wins)
            b"P2\t1\tRMB\t3.00\n"
            b"P2\t1\tRMB\t4.00\n"
            b"P2\t1\tRMF\t1.00\n"
            # P2: conflicting stories are unknown; P3: zero stories are unknown
            b"P2\t1\tSTY\t1.00\n"
            b"P2\t1\tSTY\t2.00\n"
            b"P3\t2\tSTY\t0.00\n"
            # P3: conflicting half bath (bathroom_count()=0 -> falls back to full_bath/half_bath,
            # half_baths reset to 0 -> falls back to building_res half_bath!)
            b"P3\t2\tRMF\t2.00\n"
            b"P3\t2\tRMH\t1.00\n"
            b"P3\t2\tRMH\t2.00\n"
            # Non-ASCII account
            b"CAF\xc9\t1\tRMB\t2.00\n"
        )
        # P3: two different conditions are unknown; P4 has no fixtures.
        structural_payload = (
            b"acct\tbld_num\tcode\tadj\ttype\ttype_dscr\tcategory_dscr\tdor_cd\r\n"
            b"P1\t1\t4\t0.93\tCDU \tCond / Desir / Util\tPoor\tA1  \r\n"
            b"P1\t1\t4\t0\tPCR \tPhysical Condition\tVery Good\tA1  \r\n"
            b"P2\t1\t4\t0\tPCR \tPhysical Condition\tSplendid\tA1  \r\n"
            b"P3\t2\t4\t0\tPCR \tPhysical Condition\tGood\tA1  \r\n"
            b"P3\t2\t4\t0\tPCR \tPhysical Condition\tFair\tA1  \r\n"
            b"P4\t1\t4\t0\tPCR \tPhysical Condition\tUnsound\tA1  \r\n"
            b"CAF\xc9\t1\t4\t0\tPCR \tPhysical Condition\tAverage\tA1  \r\n"
        )
        building_payload = (
            b"acct\tbld_num\timpr_tp\tdate_erected\tyr_remodel\teff_yr\t"
            b"heat_ar\tbase_ar\tgross_ar\tsty\tbed_rm\tfull_bath\thalf_bath\tfireplace\n"
            b"P1\t1\t1001\t1995.0\t\t2000\t$1,800\t1600\t2000\t1.5\t9\t9\t9\t1\n"
            b"P2\t1\t1001\t1980\t2010\t1995\t1500\t1500\t1500\t1\t5\t9\t2\t0\n"
            b"P3\t2\t1001\t2020\t\t\t2200\t1800\t2400\t2\t4\t2.5\t1\t2\n"
            # Missing bld_num defaults to 1; missing fixtures falls back cleanly
            b"P4\tbad\t1001\t1970\t\t\t1000\t1000\t1000\t1\t2\t0\t0\t\n"
            b"CAF\xc9\t1\t1001\t2005\t\t\t1200\t\t\t1\t9\t1.5\t1\t0\n"
            b"MISSING\t1\t1001\t2000\t\t\t1000\t\t\t1\t1\t1\t0\t0\n"
            b"\t\t\t\t\t\t\t\t\t\t\t\t\t\n"
            b"SHORT\t1\t2\n"
        )
        # The leftover sty column is not read.
        expected = {
            "P1": ("1001", 1.5, "Very Good"),
            "P2": ("1001", None, ""),
            "P3": ("1001", None, ""),
            "P4": ("1001", None, "Unsound"),
            "CAFÉ": ("1001", None, "Average"),
        }
        account_map = {"P1": 10, "P2": 20, "P3": 30, "P4": 40, "CAFÉ": 50}
        metadata = (
            "2026-12-20T12:00:00+00:00",
            "batch123",
            "2026-12-20T12:00:00+00:00",
            "2026-12-20T12:00:00+00:00",
        )

        with tempfile.TemporaryDirectory() as directory:
            fx_path = self._write_bytes(directory, "fixtures.txt", fixtures_payload)
            bld_path = self._write_bytes(directory, "building_res.txt", building_payload)

            fx = FixturesAggregator()
            fx.load_fixtures_file(
                fx_path, self._write_bytes(directory, "structural_elem1.txt", structural_payload)
            )

            rows = [
                row.as_dict()
                for row in iter_building_rows(bld_path, account_map, fx)
                if row.is_loadable
            ]
            py_bytes, py_loaded, py_invalid, py_skipped = _python_copy_bytes(
                iter_building_rows(bld_path, account_map, fx), metadata
            )
            stream = hcad_fast.open_building_copy_stream(
                [str(bld_path)],
                hcad_fast.AccountMap.from_dict(account_map),
                fx.table,
                metadata=list(metadata),
            )
            rs_bytes = stream.read(-1)

        self.assertEqual(
            (stream.candidates, stream.invalid, stream.skipped), (py_loaded, py_invalid, py_skipped)
        )
        self.assertEqual(
            {
                row["account_number"]: (
                    row["building_type"],
                    row["stories"],
                    row["condition_code"],
                )
                for row in rows
            },
            expected,
        )
        self.assertEqual(py_loaded, 5)
        self.assertEqual(py_invalid, 2)
        self.assertEqual(py_skipped, 1)
        self.assertEqual(rs_bytes, py_bytes)

    def test_extra_features_cross_file_ordinals_match_python_exactly(self) -> None:
        f1_payload = (
            b"acct\tbld_num\tcd\tl_dscr\tdscr\tcount\tlength\twidth\tgrade\tcond_cd\tact_yr\tuts\tasd_val\tarea\n"
            b'P1\t0\tRRS1\tShed \\ "A"\tFallback\t1\t10\t12\t3\tA\t2015\t$1,500\t999\t120\n'
            b"P1\t0\tRRS1\tShed Two\t\t2\t\t\t\t\t\tPending\t999\t\n"
            b"MISSING\t0\tRRS1\tNo acct\t\t1\t\t\t\t\t\t100\t\t\n"
            b"P1\t\tRRS1\tNo num\t\t1\t\t\t\t\t\t100\t\t\n"
            b"P1\t0\t\tNo code\t\t1\t\t\t\t\t\t100\t\t\n"
            b"\n"
            b"BAD\tROW\n"
        )
        f2_payload = (
            b"acct\tbld_num\tcd\tdscr\tasd_val\n"
            b"P1\t0\tRRS1\tShed Three\t2500\n"
            b"CAF\xc9\t1\tPOOL\tPool \xa0\t15000.5\n"
        )
        account_map = {"P1": 7, "CAFÉ": 8}
        metadata = (
            "2026-12-20T12:00:00+00:00",
            "b\\1\t2",
            "2026-12-20T12:00:00+00:00",
            "2026-12-20T12:00:00+00:00",
        )

        with tempfile.TemporaryDirectory() as directory:
            p1 = self._write_bytes(directory, "extra_features_detail1.txt", f1_payload)
            p2 = self._write_bytes(directory, "extra_features_detail2.txt", f2_payload)

            ordinals: dict[tuple[str, str, int], int] = {}
            all_rows = list(iter_extra_feature_rows(p1, account_map, ordinals=ordinals))
            all_rows.extend(iter_extra_feature_rows(p2, account_map, ordinals=ordinals))
            py_bytes, py_loaded, py_invalid, py_skipped = _python_copy_bytes(all_rows, metadata)

            stream = hcad_fast.open_extra_feature_copy_stream(
                [str(p1), str(p2)],
                account_map,
                metadata=list(metadata),
            )
            rs_bytes = stream.read(-1)

        self.assertEqual(
            (stream.candidates, stream.invalid, stream.skipped), (py_loaded, py_invalid, py_skipped)
        )
        self.assertEqual(py_loaded, 4)
        self.assertEqual(py_invalid, 5)
        self.assertEqual(py_skipped, 0)
        self.assertEqual(rs_bytes, py_bytes)

    def test_validate_dataset_matches_python_counts_and_conflicts(self) -> None:
        prop_payload = (
            b"acct\tsite_addr_1\tstate_class\ttot_appr_val\n"
            b"R1\t1 OAK\tA1\t100\n"
            b"R1\t1 OAK\tA1\t100\n"  # identical duplicate -> skipped, no conflict
            b"R2\t2 OAK\tA1\t200\n"
            b"R2\t2 OAK\tA1\t250\n"  # conflicting duplicate -> skipped + conflict
            b"C1\t3 MAIN\tF1\t500\n"
            b"BAD\tROW\n"
        )
        bld_payload = (
            b"acct\tbld_num\theat_ar\n"
            b"R1\t1\t1800\n"
            b"R1\t1\t1900\n"  # conflict
            b"R2\t1\t1500\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            prop_path = self._write_bytes(directory, "real_acct.txt", prop_payload)
            bld_path = self._write_bytes(directory, "building_res.txt", bld_payload)

            py_prop = _python_validate(
                "real_acct", [(prop_path.name, list(iter_property_rows(prop_path)))]
            )
            rs_prop = hcad_fast.validate_dataset("real_acct", [str(prop_path)])
            self.assertEqual(
                (rs_prop.loaded, rs_prop.invalid, rs_prop.skipped, rs_prop.conflicts),
                py_prop[:4],
            )
            assert rs_prop.account_map is not None
            self.assertEqual(len(rs_prop.account_map), len(py_prop[4]))
            for acct, pid in py_prop[4].items():
                self.assertEqual(rs_prop.account_map.get(acct), pid)

            fx = FixturesAggregator()
            py_bld = _python_validate(
                "building_res",
                [(bld_path.name, list(iter_building_rows(bld_path, py_prop[4], fx)))],
            )
            rs_bld = hcad_fast.validate_dataset(
                "building_res",
                [str(bld_path)],
                account_map=rs_prop.account_map,
                fixtures=[fx.table],
            )
            self.assertEqual(
                (rs_bld.loaded, rs_bld.invalid, rs_bld.skipped, rs_bld.conflicts),
                py_bld[:4],
            )

    def test_empty_file_and_header_only_return_zero_counts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            empty = self._write_bytes(directory, "empty.txt", b"")
            hdr_only = self._write_bytes(directory, "hdr.txt", b"acct\tstate_class\n")
            blank_hdr = self._write_bytes(directory, "blank_hdr.txt", b"\nP1\tA1\n")

            for path in (empty, hdr_only, blank_hdr):
                with self.subTest(name=path.name):
                    py_bytes, py_l, py_i, py_s = _python_copy_bytes(iter_property_rows(path))
                    stream = hcad_fast.open_property_copy_stream([str(path)])
                    self.assertEqual(stream.read(-1), py_bytes)
                    self.assertEqual(
                        (stream.candidates, stream.invalid, stream.skipped), (py_l, py_i, py_s)
                    )

    def test_readinto_rejects_non_contiguous_buffer_without_advancing_stream(self) -> None:
        payload = b"acct\tsite_addr_1\tstate_class\nP1\t1 OAK\tA1\n"
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_bytes(directory, "real_acct.txt", payload)
            stream = hcad_fast.open_property_copy_stream([str(path)])
            expected = hcad_fast.open_property_copy_stream([str(path)]).read(-1)

            non_contiguous = memoryview(bytearray(16))[::2]
            with self.assertRaises(ValueError):
                stream.readinto(non_contiguous)

            self.assertEqual(stream.read(-1), expected)

    def test_coerce_int_above_2_pow_53_matches_python_exactly(self) -> None:
        # 9007199254740993 == 2**53 + 1; Python int(float(...)) rounds to 9007199254740992.
        building_payload = b"acct\tbld_num\tfireplace\nP1\t1\t9007199254740993\n"
        account_map = {"P1": 10}
        with tempfile.TemporaryDirectory() as directory:
            bld_path = self._write_bytes(directory, "building_res.txt", building_payload)
            fx = FixturesAggregator()
            py_bytes, py_l, py_i, py_s = _python_copy_bytes(
                iter_building_rows(bld_path, account_map, fx)
            )
            stream = hcad_fast.open_building_copy_stream(
                [str(bld_path)],
                hcad_fast.AccountMap.from_dict(account_map),
                fx.table,
            )
            rs_bytes = stream.read(-1)

        self.assertIn(b"\t9007199254740992\t", py_bytes)
        self.assertEqual(rs_bytes, py_bytes)
        self.assertEqual((stream.candidates, stream.invalid, stream.skipped), (py_l, py_i, py_s))


@skipUnless(connection.vendor == "postgresql", "CopyStreamSource requires PostgreSQL")
class CopyStreamSourcePersistenceTests(TestCase):
    def test_replace_rejects_empty_and_all_invalid_copy_streams(self) -> None:
        PropertyRecord.objects.create(
            account_number="KEEP001",
            address="1 KEEP ST",
            city="Houston",
            zipcode="77001",
            state_class="A1",
            is_residential=True,
        )
        cases = (
            ("empty", b"acct\tsite_addr_1\tstate_class\n", 0, 0),
            ("all_invalid", b"acct\tsite_addr_1\tstate_class\nBAD\tROW\n", 1, 0),
        )
        persistence = HarrisPersistence(CopyPersistenceAdapter())
        with tempfile.TemporaryDirectory() as directory:
            for name, payload, expected_invalid, expected_skipped in cases:
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.txt"
                    path.write_bytes(payload)
                    source = CopyStreamSource(
                        open_stream=lambda meta, p=str(path): hcad_fast.open_property_copy_stream(
                            [p], metadata=list(meta)
                        )
                    )
                    with self.assertRaises(UnsafeReplacementError) as ctx:
                        persistence.persist(
                            PersistenceRequest(
                                dataset=PersistenceDataset.PROPERTY,
                                rows=source,
                                write_mode=PersistenceWriteMode.REPLACE,
                            )
                        )
                    self.assertEqual(ctx.exception.dataset, PersistenceDataset.PROPERTY)
                    self.assertEqual(ctx.exception.invalid, expected_invalid)
                    self.assertEqual(ctx.exception.skipped, expected_skipped)
                    self.assertTrue(
                        PropertyRecord.objects.filter(account_number="KEEP001").exists()
                    )
