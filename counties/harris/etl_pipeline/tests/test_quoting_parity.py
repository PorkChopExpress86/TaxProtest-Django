"""Quote-handling contract for HCAD readers.

The shared reader retains embedded quotes literally via ``QUOTE_NONE``.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from django.test import SimpleTestCase

from counties.harris.etl_pipeline.row_reader import _open_text


class QuotingContractTests(SimpleTestCase):
    """Shared reader must handle embedded quotes without swallowing rows."""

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
            # Another normal row that default-quoting would have swallowed
            "R3\t300\tELM ST\t300 ELM ST\t77003\t450000\tA1",
        ]
        content = header + "\n" + "\n".join(rows) + "\n"
        path = self._write_hcad_file(content)

        shared_reader, shared_fh = _open_text(path)
        shared_rows = list(shared_reader)
        shared_fh.close()

        # The shared reader uses csv.reader (positional, header is row 0)
        # It must see header + 3 data rows with the embedded quote intact
        self.assertEqual(len(shared_rows), 4)
        self.assertEqual(shared_rows[2][0], "R2")
        self.assertEqual(shared_rows[2][2], 'OAK "AVE"')
        self.assertEqual(shared_rows[2][3], '200 OAK "AVE"')
        self.assertEqual(shared_rows[3][0], "R3")
