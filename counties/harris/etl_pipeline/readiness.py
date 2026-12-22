"""Recompute PropertyRecord.is_data_ready after a pipeline load stage.

Moved here from ``counties/harris/etl.py`` so the ETL pipeline no longer
reaches across a package boundary for a function that is logically a
post-load pipeline step. The orchestrator calls this once after a
successful load (see the private execution behind ``run_harris_import``).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from django.db import connection

from counties.harris.models import PropertyRecord

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReadinessSummary:
    """What a readiness refresh evaluated and set.

    A dataclass rather than a dict because these field names are a contract:
    ``reconcile_property_data`` prints ``ready_properties_set`` and records the
    whole summary as operation evidence.

    ``ready_properties_set`` is the total number of ready properties after the refresh,
    not the number it wrote. ``ready_properties_cleared`` is the number of properties
    that were ready and no longer qualify.
    """

    properties_evaluated: int
    residential_properties: int
    ready_properties_cleared: int
    ready_properties_set: int


# The readiness rule for one property ``p``. ``p.is_residential`` sits inside the subquery so
# that NOT EXISTS negates the whole rule and PostgreSQL can still plan it as a join.
_QUALIFIES = """EXISTS (
    SELECT 1
    FROM data_buildingdetail b
    WHERE b.property_id = p.id
      AND p.is_residential
      AND b.is_active
      AND b.bedrooms IS NOT NULL
      AND b.bathrooms IS NOT NULL
)"""


def refresh_property_readiness() -> ReadinessSummary:
    """Recompute PropertyRecord.is_data_ready from building and room completeness.

    Writes only the properties whose readiness changes. The tables are unqualified because
    a staged import points the search path at its candidate.

    Coordinates are not required: a house without a parcel polygon stays searchable,
    and only its comparable and report readiness wait for a location.
    """
    properties_evaluated = PropertyRecord.objects.count()
    residential_count = PropertyRecord.objects.filter(is_residential=True).count()

    with connection.cursor() as cursor:
        cursor.execute(f"""
            UPDATE data_propertyrecord p
            SET is_data_ready = false
            WHERE p.is_data_ready AND NOT {_QUALIFIES}
        """)
        cleared = cursor.rowcount

        cursor.execute(f"""
            UPDATE data_propertyrecord p
            SET is_data_ready = true
            WHERE NOT p.is_data_ready AND {_QUALIFIES}
        """)
    ready = PropertyRecord.objects.filter(is_data_ready=True).count()

    summary = ReadinessSummary(
        properties_evaluated=properties_evaluated,
        residential_properties=residential_count,
        ready_properties_cleared=cleared,
        ready_properties_set=ready,
    )
    logger.info(
        "Refreshed property readiness: %s/%s residential properties ready",
        summary.ready_properties_set,
        summary.residential_properties,
    )
    return summary
