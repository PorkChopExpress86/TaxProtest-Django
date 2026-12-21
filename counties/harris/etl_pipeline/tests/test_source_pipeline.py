"""Unit tests for the deep Harris source pipeline."""

import pytest

from counties.harris.etl_pipeline.source_pipeline import HarrisSourcePipeline
from counties.harris.etl_pipeline.source_reading import read_hcad_sources


@pytest.mark.django_db
def test_source_pipeline_account_map_caching():
    pipeline = HarrisSourcePipeline(reading=read_hcad_sources([]))

    # First access populates cache
    mapping1 = pipeline.get_account_to_property_map()
    assert isinstance(mapping1, dict)

    # Second access returns cached reference
    mapping2 = pipeline.get_account_to_property_map()
    assert mapping1 is mapping2

    # Invalidate clears cache
    pipeline.invalidate_account_map()
    assert pipeline._account_to_property is None
