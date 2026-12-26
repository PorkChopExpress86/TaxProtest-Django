"""Guard: the lifecycle spec was compared with the code as it is now.

TLC checks the TLA+ spec, not the Python. So the skill records a hash of the files that someone last
compared with the spec, and a change to one of them fails here until that is done again.
"""

import hashlib
import re
from pathlib import Path

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[3]
SKILL = ROOT / ".agents" / "skills" / "candidate-lifecycle-verification" / "SKILL.md"


class LifecycleRecordTests(SimpleTestCase):
    def test_the_recorded_hash_is_that_of_the_listed_files(self):
        text = SKILL.read_text()
        paths = re.findall(r"^- `(counties/common/\w+\.py)`:", text, re.MULTILINE)
        recorded = re.findall(r"^Lifecycle hash of .*`(\w+)`$", text, re.MULTILINE)
        self.assertEqual(len(paths), 6, "the files listed under Coverage record")
        self.assertEqual(len(recorded), 1, "the lines with a lifecycle hash")

        digest = hashlib.sha256()
        for path in sorted(paths):
            digest.update(path.encode() + b"\0" + (ROOT / path).read_bytes() + b"\0")
        actual = digest.hexdigest()[:16]

        self.assertEqual(
            recorded[0],
            actual,
            f"A lifecycle file changed. Follow the Coverage record in {SKILL.relative_to(ROOT)}, "
            f"then record {actual} there.",
        )
