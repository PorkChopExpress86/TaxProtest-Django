"""Quote-handling contract of the header-keyed reader, which keeps embedded quotes literally."""

from __future__ import annotations

import tempfile
from pathlib import Path

from django.test import SimpleTestCase

from counties.harris.etl_pipeline.header_keyed_reader import iter_dict_rows


class QuotingContractTests(SimpleTestCase):
    """The reader must handle embedded quotes without swallowing rows."""

    def _write_hcad_file(self, content: str) -> Path:
        tmp = tempfile.NamedTemporaryFile("w", delete=False, encoding="latin-1", suffix=".txt")
        tmp.write(content)
        tmp.close()
        self.addCleanup(lambda: Path(tmp.name).unlink(missing_ok=True))
        return Path(tmp.name)

    def test_embedded_quote_does_not_corrupt_rows(self) -> None:
        """A field containing an unbalanced " must not swallow the next row."""
        header = "acct\tstr_num\tstr\tsite_addr_1\tsite_addr_3\ttot_appr_val\tstate_class"
        rows = [
            # Normal row
            "R1\t100\tMAIN ST\t100 MAIN ST\t77001\t250000\tA1",
            # Row with embedded quote in address (HCAD free-text fields do this)
            'R2\t200\tOAK "AVE"\t200 OAK "AVE"\t77002\t350000\tA2',
            # Row with an unbalanced quote at the start of a field, which opens a quoted field
            'R3\t300\t"ELM ST\t300 ELM ST\t77003\t450000\tA1',
            # Another normal row that default-quoting would have swallowed
            "R4\t400\tPINE ST\t400 PINE ST\t77004\t550000\tA1",
        ]
        content = header + "\n" + "\n".join(rows) + "\n"
        path = self._write_hcad_file(content)

        read = list(iter_dict_rows(path, ("acct",)))

        self.assertEqual([row["acct"] for row in read], ["R1", "R2", "R3", "R4"])
        self.assertEqual(read[1]["str"], 'OAK "AVE"')
        self.assertEqual(read[1]["site_addr_1"], '200 OAK "AVE"')
        self.assertEqual(read[2]["str"], '"ELM ST')
