"""The synthetic HCAD sources land where the source catalog looks for them."""

from __future__ import annotations

import tempfile
from pathlib import Path

from django.test import SimpleTestCase

from counties.harris.tests.synthetic_sources import write_synthetic_real_acct


class SyntheticRealAcctTests(SimpleTestCase):
    def test_the_fixture_is_the_property_member_of_the_real_account_owner_extract(self):
        with tempfile.TemporaryDirectory() as root:
            source = write_synthetic_real_acct(root, 2)

            self.assertEqual(
                source.relative_to(root), Path("extracted/Real_acct_owner/real_acct.txt")
            )
            self.assertEqual(len(source.read_text(encoding="latin-1").splitlines()), 3)
