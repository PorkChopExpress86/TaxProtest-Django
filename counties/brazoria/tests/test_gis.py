from __future__ import annotations

import pandas as pd
from django.test import SimpleTestCase

from counties.brazoria.gis_coordinates import interpret_gis_coordinates, normalize_prop_id


class GisCoordinateTests(SimpleTestCase):
    def test_normalize_prop_id_zero_pads_and_rejects_bad_values(self):
        self.assertEqual(normalize_prop_id(647864), "000000647864")
        self.assertIsNone(normalize_prop_id(0))
        self.assertIsNone(normalize_prop_id(None))
        self.assertIsNone(normalize_prop_id(1.5))

    def test_duplicate_conflicting_ids_are_excluded_from_unambiguous_coordinates(self):
        frame = pd.DataFrame(
            {
                "prop_id": [10013, 10013, 10014, 0, None, 10015],
                "X_COORD": [-95.43, -95.44, -95.43, -95.43, -95.43, 200.0],
                "Y_COORD": [29.17, 29.18, 29.17, 29.17, 29.17, 29.17],
            }
        )
        evidence = interpret_gis_coordinates(frame)
        self.assertEqual(evidence.repeated_source_ids, ("000000010013",))
        self.assertNotIn("000000010013", evidence.unambiguous_coordinates)
        self.assertIn("000000010014", evidence.unambiguous_coordinates)
        self.assertEqual(evidence.zero_id_records, 2)
        self.assertEqual(evidence.invalid_coordinate_records, 1)
