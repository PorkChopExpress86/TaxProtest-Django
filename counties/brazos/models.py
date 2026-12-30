"""Brazos Central Appraisal District (BCAD) PACS-format models.

Maps to the real BCAD certified-data files (verified against a real 2025
export; see ``counties/brazos/parsers/pacs.py`` for the fixed-width field layout):
  - APPRAISAL_INFO.TXT               -> PropertyAccount (property_type, owner_name,
    mailing_*, situs_address, situs_city, situs_zip, certified market/land/improvement values
    and cap amounts)
  - APPRAISAL_LAND_DETAIL.TXT        -> PropertyLand
  - APPRAISAL_IMPROVEMENT_INFO.TXT   -> PropertyImprovement
  - APPRAISAL_IMPROVEMENT_DETAIL.TXT -> PropertyImprovementDetail
  - APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT -> PropertyBuildingCharacteristic
    (bedrooms/bathrooms/room count/material codes, aggregated wide) and
    PropertyExtraFeature (fireplaces/patios/some carports/etc, one row per
    feature) — see both models' docstrings for why the split
  - APPRAISAL_ENTITY.TXT             -> PropertyEntity (id/code lookup only,
    NOT currently ingested — this file has no entity_name/type/rate columns,
    see PropertyEntity's docstring)
  - APPRAISAL_ENTITY_INFO.TXT        -> counties.common.tax_models.PropertyJurisdictionExemption
    (NOT a brazos_cad model — shared with Harris, see wayfinder ticket #9);
    also rolls up PropertyAccount.assessed_value (see below)

PropertyAccount.state_class/latitude/longitude/living_area/year_built/
class_code/situs_state are NOT sourced from APPRAISAL_INFO.TXT
(wayfinder ticket #5), although that file does hold state codes (see INFO_LAYOUT
in parsers/pacs.py). They're populated separately by ``load_brazos_gis`` from
BCAD's GIS parcel shapefile (see docs/research/brazos-gis-parcel-shapefile.md,
wayfinder tickets #4-#7). situs_state is the exception: the GIS stage sets it to TX
on every property it matches and reads it from no file. The same stage fills
situs_address from the shapefile only where APPRAISAL_INFO.TXT has none. That
shapefile has no city or ZIP for the property, only the owner's *mailing* ones.
``enrich_brazos_address_points`` gives coordinates to homes that the shapefile leaves out, and the
living area that their rows in APPRAISAL_IMPROVEMENT_DETAIL.TXT add up to.

PropertyAccount.assessed_value is NOT sourced from the GIS shapefile either
(despite carrying a plausible-looking "market" field) -- verified against
BCAD's own live property search that the shapefile is a rolling current/
preliminary snapshot, not a frozen certified-year archive, so its dollar
values don't actually match the target tax_year. assessed_value is instead
rolled up in ``load_brazos_cad``'s entity-info step from
APPRAISAL_ENTITY_INFO.TXT, which is genuinely tax_year-accurate, using the row
that covers the whole property (``tax_units.whole_property_rank``).
total_value/land_value/improvement_value and the two cap amounts are certified
values from APPRAISAL_INFO.TXT (see docs/research/brazos-values.md). Like
assessed_value, they must not be taken from the GIS shapefile.

``is_residential`` is derived from ``state_class`` at GIS-ingest time only
once that mapping has been verified for Brazos's own code vocabulary — not
yet done, so it remains at its default (False) for now.
"""

from __future__ import annotations

from enum import StrEnum

from django.db import models
from django.db.models.functions import Now


class CoordinateSource(StrEnum):
    """Where a property's coordinates came from, as ``PropertyAccount.coordinate_source``.

    ``coordinate_source_year`` is the year of the source's data, where the source names one.
    Published rows and import evidence hold the values, so they never change (ADR-0024). The field
    takes no ``choices``, so a new source needs no migration.
    """

    #: A point inside the property's parcel in BCAD's certified layer: its
    #: centre, where that is inside.
    PARCEL_LAYER = "bcad-certified-gis"
    #: The site point of the property's address in Brazos County's 911 data.
    ADDRESS_POINT = "brazos-911-address-point"
    #: A place on the street, which the US Census geocoder works out from the house number. It has
    #: no year of its own, so its source year is the tax year in which the home was placed. A later
    #: import can keep the position, and then that year is earlier than the property's tax year.
    STREET_GEOCODE = "us-census-geocoder"


class SnapshotOutcome(models.TextChoices):
    """A successfully published detailed Brazos snapshot's source coverage."""

    COMPLETED = "completed", "Completed"
    PARTIAL = "partial", "Partial"


class BrazosPropertySnapshot(models.Model):
    """One immutable publication of detailed Brazos property data.

    A snapshot records the verified source years that produced it.  Only one
    row is active at a time; publication switches that row in the same
    transaction as its property-stage writes.
    """

    tax_year = models.PositiveIntegerField(db_index=True)
    outcome = models.CharField(max_length=16, choices=SnapshotOutcome.choices)
    cad_source_year = models.PositiveIntegerField()
    gis_source_year = models.PositiveIntegerField(null=True, blank=True)
    is_active = models.BooleanField(default=True, db_index=True)
    published_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["is_active"],
                condition=models.Q(is_active=True),
                name="brazoscad_one_active_snapshot",
            ),
        ]
        indexes = [models.Index(fields=["tax_year", "is_active"])]
        verbose_name = "BCAD Property Snapshot"
        verbose_name_plural = "BCAD Property Snapshots"

    def __str__(self) -> str:
        return f"Brazos snapshot {self.tax_year} ({self.outcome})"


class CoordinateEnrichmentOutcome(models.TextChoices):
    """The result that a coordinate-enrichment audit row stores.

    Only an applied enrichment writes a row, always as ``APPLIED``. An analysis or a rejection
    leaves its evidence on the import operation. The other values stay because removing them needs a
    migration.
    """

    ANALYZED = "analyzed", "Analyzed"
    APPLIED = "applied", "Applied"
    NOOP = "noop", "No-op"
    REJECTED = "rejected", "Rejected"


class CoordinateCleanupState(models.TextChoices):
    """Whether post-success coordinate source cleanup completed."""

    RETAINED = "retained", "Retained"
    CLEANED = "cleaned", "Cleaned"
    FAILED = "cleanup_failed", "Cleanup failed"


class CoordinateEnrichmentAudit(models.Model):
    """Safe, append-only evidence for one applied coordinate enrichment.

    An analysis or a rejection writes no row: its evidence is on the import operation.
    """

    snapshot = models.ForeignKey(
        BrazosPropertySnapshot,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="coordinate_enrichment_audits",
    )
    source_year = models.PositiveIntegerField()
    target_year = models.PositiveIntegerField(db_index=True)
    outcome = models.CharField(max_length=16, choices=CoordinateEnrichmentOutcome.choices)
    minimum_match_rate = models.DecimalField(max_digits=6, decimal_places=5, null=True, blank=True)
    evidence = models.JSONField(default=dict)
    updated_count = models.PositiveIntegerField(default=0)
    reason = models.CharField(max_length=255, blank=True)
    cleanup_state = models.CharField(
        max_length=16,
        choices=CoordinateCleanupState.choices,
        default=CoordinateCleanupState.RETAINED,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["target_year", "created_at"])]
        verbose_name = "BCAD Coordinate Enrichment Audit"
        verbose_name_plural = "BCAD Coordinate Enrichment Audits"

    def __str__(self) -> str:
        return f"Brazos coordinate enrichment {self.target_year} ({self.outcome})"


class AddressPointEnrichmentOutcome(models.TextChoices):
    """The result that an address-point enrichment audit row stores.

    An analysis or a rejection writes no row, so it has no value here.
    """

    APPLIED = "applied", "Applied"


class AddressPointEnrichmentAudit(models.Model):
    """Safe, append-only evidence for one applied address-point enrichment.

    An analysis or a rejection writes no row: its evidence is on the import operation. The year of
    the points is in ``evidence``.
    """

    snapshot = models.ForeignKey(
        BrazosPropertySnapshot,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="address_point_enrichment_audits",
    )
    target_year = models.PositiveIntegerField(db_index=True)
    outcome = models.CharField(max_length=16, choices=AddressPointEnrichmentOutcome.choices)
    #: The share of the eligible properties that the operator required to be placed.
    minimum_match_rate = models.DecimalField(max_digits=6, decimal_places=5)
    evidence = models.JSONField(default=dict)
    updated_count = models.PositiveIntegerField()
    reason = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["target_year", "created_at"])]
        verbose_name = "BCAD Address-Point Enrichment Audit"
        verbose_name_plural = "BCAD Address-Point Enrichment Audits"

    def __str__(self) -> str:
        return f"Brazos address-point enrichment {self.target_year} ({self.outcome})"


class HistoricalCoverageStatus(models.TextChoices):
    AVAILABLE = "available", "Available"
    UNAVAILABLE = "unavailable", "Unavailable"


class HistoricalCoverageFailure(StrEnum):
    """Why a history year is unavailable, as ``BrazosHistoricalCoverage.failure_category``.

    Operator vocabulary: the values are stored in coverage rows and in the import
    operation's warnings and evidence, so they never change (ADR-0024). Users read the
    year's coverage reason instead (``counties.brazos.readiness``). The field takes no
    ``choices``, so a row written under another category still reads (#228).
    """

    SOURCE_LISTING_FAILED = "source_listing_failed"
    SOURCE_UNAVAILABLE = "source_unavailable"
    SOURCE_DOWNLOAD_FAILED = "source_download_failed"
    SOURCE_EXTRACT_FAILED = "source_extract_failed"
    ENTITY_INFO_MISSING = "entity_info_missing"
    ENTITY_INFO_YEAR_MISMATCH = "entity_info_year_mismatch"
    ENTITY_INFO_TRUNCATED = "entity_info_truncated"
    ENTITY_INFO_READ_FAILED = "entity_info_read_failed"
    ENTITY_INFO_PREFLIGHT_FAILED = "entity_info_preflight_failed"


class BrazosHistoricalCoverage(models.Model):
    """County-owned availability record for one certified history source year."""

    tax_year = models.PositiveIntegerField(unique=True)
    status = models.CharField(max_length=16, choices=HistoricalCoverageStatus.choices)
    failure_category = models.CharField(max_length=64, blank=True)
    recorded_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "BCAD Historical Coverage"
        verbose_name_plural = "BCAD Historical Coverage"

    def __str__(self) -> str:
        return f"Brazos history {self.tax_year} ({self.status})"


class PropertyAccount(models.Model):
    """Maps to BCAD APPRAISAL_INFO.TXT — one row per (account, tax_year)."""

    prop_id = models.CharField(max_length=32, db_index=True)
    tax_year = models.PositiveIntegerField(db_index=True)

    # True physical (situs) location. situs_address, situs_city and situs_zip come from
    # the property's own address in APPRAISAL_INFO.TXT, via load_brazos_cad. Where that
    # file has no street address, the GIS stage fills situs_address from the parcel
    # shapefile's situs_num/situs_stre/situs_st_1/situs_st_2/situs_unit fields. That stage
    # also sets situs_state, which is empty until it has run for this tax_year.
    situs_address = models.CharField(max_length=255, blank=True)
    situs_city = models.CharField(max_length=100, blank=True)
    situs_state = models.CharField(max_length=2, blank=True)
    situs_zip = models.CharField(max_length=10, blank=True)

    # The owner's mailing address, sourced from APPRAISAL_INFO.TXT's owner address
    # block via load_brazos_cad -- confirmed NOT the property's physical
    # location (cross-checked against the shapefile's separate mailing-address
    # fields, wayfinder ticket #4).
    mailing_address = models.CharField(max_length=255, blank=True)
    mailing_city = models.CharField(max_length=100, blank=True)
    mailing_state = models.CharField(max_length=2, blank=True)
    mailing_zip = models.CharField(max_length=10, blank=True)

    owner_name = models.CharField(max_length=255, blank=True, db_index=True)

    # BCAD's prop_type_cd: R real, MH mobile home, MN mineral, P personal property. Empty in rows
    # that were imported before the column existed (#626).
    property_type = models.CharField(max_length=8, blank=True, db_default="")

    # Certified values from APPRAISAL_INFO.TXT, loaded by load_brazos_cad (see
    # docs/research/brazos-values.md). Do not fill them from the GIS shapefile:
    # its market/Land_Val/Imprv_Val fields are current/preliminary, not
    # certified-year -- see module docstring.
    # total_value is market value, before the agricultural deduction. land_value
    # leaves out land valued for agriculture or timber, so on those properties
    # land_value + improvement_value is less than total_value.
    total_value = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    land_value = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    improvement_value = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    # How much each cap took off this tax year's value, from the same file. Zero
    # means that cap did not hold the value down.
    homestead_cap_amount = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True
    )
    circuit_breaker_cap_amount = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True
    )
    # Rolled up in load_brazos_cad's entity-info step from
    # APPRAISAL_ENTITY_INFO.TXT's assessed_val (genuinely tax_year-accurate)
    # -- NOT from the GIS shapefile. See module docstring.
    assessed_value = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)

    # state_class ("state_cd" in the shapefile) is sourced but is_residential
    # is deliberately NOT derived from it yet -- doing so needs the same kind
    # of code-vocabulary verification data/residential.py did for HCAD's own
    # codes, not yet done for Brazos's. See module docstring.
    state_class = models.CharField(max_length=10, blank=True, db_index=True)
    is_residential = models.BooleanField(default=False, db_index=True, db_default=False)

    # Coordinates (reprojected from the shapefile's native EPSG:2277 to
    # WGS84) and basic building characteristics, also GIS-sourced -- no
    # bedroom/bathroom equivalent exists in the shapefile (see
    # docs/research/brazos-building-characteristics.md).
    latitude = models.DecimalField(max_digits=10, decimal_places=7, null=True, blank=True)
    longitude = models.DecimalField(max_digits=10, decimal_places=7, null=True, blank=True)
    # Not always BCAD's parcel layer of this year: an enrichment can take them from
    # an earlier year's layer, from the county's address points or from the US Census
    # geocoder. The source is a CoordinateSource, which also says what the year means.
    # Keep that provenance separate from source_file, which identifies the certified CAD
    # file that created this account row.
    coordinate_source = models.CharField(max_length=64, blank=True, db_default="")
    coordinate_source_year = models.PositiveIntegerField(null=True, blank=True)
    # From BCAD's parcel layer where it has the property. For a home without a living area that
    # enrich_brazos_address_points places, it is the main area and second floor of all its
    # residential buildings and mobile homes in the certified export (docs/guides/GIS.md). No
    # column says which of the two a row holds.
    living_area = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    year_built = models.IntegerField(null=True, blank=True)
    class_code = models.CharField(max_length=16, blank=True)

    # Source/audit metadata, populated by the loader alongside the parsed fields.
    source_file = models.CharField(max_length=255, blank=True, db_default="")
    ingested_at = models.DateTimeField(auto_now_add=True, db_default=Now())

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["prop_id", "tax_year"], name="brazoscad_account_unique"
            ),
        ]
        indexes = [
            models.Index(fields=["tax_year", "prop_id"]),
        ]
        verbose_name = "BCAD Property Account"
        verbose_name_plural = "BCAD Property Accounts"

    def __str__(self) -> str:
        return f"PropertyAccount(prop_id={self.prop_id}, year={self.tax_year})"


class PropertyLand(models.Model):
    """Maps to BCAD APPRAISAL_LAND_DETAIL.TXT — land parcels per account."""

    prop_id = models.CharField(max_length=32, db_index=True)
    tax_year = models.PositiveIntegerField(db_index=True)

    # land_seq is a global sequence across the whole file, not per-property —
    # uniqueness is only guaranteed by (prop_id, tax_year, land_seq) together.
    land_seq = models.IntegerField(default=0, db_index=True)
    land_use_code = models.CharField(max_length=16, blank=True, db_index=True)
    land_use_description = models.CharField(max_length=128, blank=True)
    acreage = models.DecimalField(max_digits=12, decimal_places=4, null=True, blank=True)
    land_value = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)

    source_file = models.CharField(max_length=255, blank=True, db_default="")
    ingested_at = models.DateTimeField(auto_now_add=True, db_default=Now())

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["prop_id", "tax_year", "land_seq"],
                name="brazoscad_land_unique",
            ),
        ]
        indexes = [
            models.Index(fields=["tax_year", "prop_id"]),
        ]
        verbose_name = "BCAD Property Land"
        verbose_name_plural = "BCAD Property Lands"

    def __str__(self) -> str:
        return f"PropertyLand(prop_id={self.prop_id}, year={self.tax_year}, seq={self.land_seq})"


class PropertyImprovement(models.Model):
    """Maps to BCAD APPRAISAL_IMPROVEMENT_INFO.TXT — improvement summary per account."""

    # imp_id is NOT globally unique on its own — a handful of real records
    # reuse the same imp_id across different prop_ids. (prop_id, imp_id,
    # tax_year) is confirmed unique against the real export.
    prop_id = models.CharField(max_length=32, db_index=True)
    imp_id = models.CharField(max_length=32, db_index=True)
    tax_year = models.PositiveIntegerField(db_index=True)

    improvement_type = models.CharField(max_length=16, blank=True, db_index=True)
    improvement_description = models.CharField(max_length=128, blank=True)
    # Not populated by load_brazos_cad; loading it is separate work. The value is
    # in APPRAISAL_IMPROVEMENT_INFO.TXT at positions 70-83 (1-based, inclusive),
    # with a literal decimal point, and is above zero on nearly every row. The
    # field that is always zero is the omitted-improvement value at 100-114.
    improvement_value = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    # Not present in APPRAISAL_IMPROVEMENT_INFO.TXT — populated via a
    # post-ingest rollup from PropertyImprovementDetail.year_built (the detail
    # row with the largest detail_value per (prop_id, imp_id)), not sourced directly.
    year_built = models.PositiveIntegerField(null=True, blank=True, db_index=True)
    # Not populated. Positions 84-98 of APPRAISAL_IMPROVEMENT_INFO.TXT, once
    # suspected to hold this, are the homesite percentage, not square feet.
    square_feet = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)

    source_file = models.CharField(max_length=255, blank=True, db_default="")
    ingested_at = models.DateTimeField(auto_now_add=True, db_default=Now())

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["prop_id", "imp_id", "tax_year"], name="brazoscad_improvement_unique"
            ),
        ]
        indexes = [
            models.Index(fields=["tax_year", "prop_id"]),
        ]
        verbose_name = "BCAD Property Improvement"
        verbose_name_plural = "BCAD Property Improvements"

    def __str__(self) -> str:
        return f"PropertyImprovement(imp_id={self.imp_id}, year={self.tax_year})"


class PropertyImprovementDetail(models.Model):
    """Maps to BCAD APPRAISAL_IMPROVEMENT_DETAIL.TXT — line items per improvement."""

    # (imp_id, detail_seq) alone is NOT unique — a real handful of rows collide
    # across different prop_ids. (prop_id, imp_id, tax_year, detail_seq) is
    # confirmed unique against the real export.
    prop_id = models.CharField(max_length=32, db_index=True)
    imp_id = models.CharField(max_length=32, db_index=True)
    tax_year = models.PositiveIntegerField(db_index=True)
    detail_seq = models.IntegerField(default=0, db_index=True)

    detail_description = models.CharField(max_length=255, blank=True)
    detail_value = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    detail_quantity = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    # Free-text tail field, not a short unit code — real content runs up to
    # ~500 chars (construction/perimeter codes like "R30,U60,L30,D60").
    detail_unit = models.TextField(blank=True)

    source_file = models.CharField(max_length=255, blank=True, db_default="")
    ingested_at = models.DateTimeField(auto_now_add=True, db_default=Now())

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["prop_id", "imp_id", "tax_year", "detail_seq"],
                name="brazoscad_improvement_detail_unique",
            ),
        ]
        indexes = [
            models.Index(fields=["tax_year", "imp_id"]),
        ]
        verbose_name = "BCAD Property Improvement Detail"
        verbose_name_plural = "BCAD Property Improvement Details"

    def __str__(self) -> str:
        return (
            f"PropertyImprovementDetail(imp_id={self.imp_id}, year={self.tax_year}, "
            f"seq={self.detail_seq})"
        )


class PropertyBuildingCharacteristic(models.Model):
    """Aggregated per-improvement building characteristics, pre-aggregated
    from APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT's attribute-type/value pairs
    (see counties/brazos/parsers/pacs.py) into one row per improvement -- wide/
    column-shaped, matching Harris's counties.harris.models.BuildingDetail, since the
    source file is attribute-pair shaped (long) but comps-similarity
    scoring needs columns to compare (wayfinder ticket #9).

    When multiple detail rows within one improvement carry the same
    attribute type -- rare, ~500/94,291 improvements, excluding the
    genuinely-multivalued types that live in PropertyExtraFeature instead
    -- the first value encountered in file order wins. This is a
    deterministic tiebreak for rare data noise, not a semantic rollup like
    year_built's highest-detail_value pick on PropertyImprovement.

    No bedroom/bathroom-adjacent "quality" or "condition" rating exists
    here -- see PropertyAccount.class_code (GIS-sourced) as the closest
    available proxy, and docs/guides/SIMILARITY.md for how Harris's own
    quality_code/condition_code are used.
    """

    prop_id = models.CharField(max_length=32, db_index=True)
    imp_id = models.CharField(max_length=32, db_index=True)
    tax_year = models.PositiveIntegerField(db_index=True)

    bedrooms = models.IntegerField(null=True, blank=True)
    # "Plumbing" attribute values are messy free text (e.g. "2", "2/1",
    # "2.5", "2 1/2", "3-1/2", "2,1/2") -- parsed by the loader into full +
    # half bath counts; unparseable values leave both null rather than guess.
    bathrooms = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    half_baths = models.IntegerField(null=True, blank=True)
    room_count = models.IntegerField(null=True, blank=True)

    exterior_wall = models.CharField(max_length=64, blank=True)
    foundation = models.CharField(max_length=64, blank=True)
    roof_covering = models.CharField(max_length=64, blank=True)
    heating_cooling = models.CharField(max_length=64, blank=True)
    interior_finish = models.CharField(max_length=64, blank=True)
    construction_style = models.CharField(max_length=64, blank=True)
    flooring = models.CharField(max_length=64, blank=True)

    source_file = models.CharField(max_length=255, blank=True, db_default="")
    ingested_at = models.DateTimeField(auto_now_add=True, db_default=Now())

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["prop_id", "imp_id", "tax_year"],
                name="brazoscad_building_characteristic_unique",
            ),
        ]
        indexes = [
            models.Index(fields=["tax_year", "prop_id"]),
        ]
        verbose_name = "BCAD Property Building Characteristic"
        verbose_name_plural = "BCAD Property Building Characteristics"

    def __str__(self) -> str:
        return f"PropertyBuildingCharacteristic(imp_id={self.imp_id}, year={self.tax_year})"


class PropertyExtraFeature(models.Model):
    """One row per genuinely-multivalued attribute from
    APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT: fireplaces, covered patios/decks,
    carports, outdoor kitchens, built-ins, and free-text "Other Feature"
    entries. Pools, garages and most carports are rows of
    PropertyImprovementDetail (``similarity.AMENITIES``). feature_value is
    genuinely limited to 10 characters on the real export -- "Other Feature"
    values are truncated there by BCAD itself (e.g. "STORAGE BU", not "STORAGE
    BUILDING"), not by this model.
    Unlike PropertyBuildingCharacteristic, these are NOT aggregated to one row per
    improvement -- a single improvement can genuinely have several distinct
    values of the same type (two different "Other Feature" entries is
    common in the real export). No unique constraint: duplicates here are
    real, independent feature entries, not a data-quality collision to
    resolve, mirroring how counties.harris.models.ExtraFeature is Harris's own
    per-feature-row model (pools/garages/patios) alongside its single-row
    BuildingDetail.
    """

    prop_id = models.CharField(max_length=32, db_index=True)
    imp_id = models.CharField(max_length=32, db_index=True)
    tax_year = models.PositiveIntegerField(db_index=True)
    detail_seq = models.IntegerField(default=0, db_index=True)

    feature_type = models.CharField(max_length=64, db_index=True)
    feature_value = models.CharField(max_length=64, blank=True)

    source_file = models.CharField(max_length=255, blank=True, db_default="")
    ingested_at = models.DateTimeField(auto_now_add=True, db_default=Now())

    class Meta:
        indexes = [
            models.Index(fields=["tax_year", "prop_id"]),
            models.Index(fields=["feature_type"]),
        ]
        verbose_name = "BCAD Property Extra Feature"
        verbose_name_plural = "BCAD Property Extra Features"

    def __str__(self) -> str:
        return f"PropertyExtraFeature(imp_id={self.imp_id}, type={self.feature_type})"


class PropertyEntity(models.Model):
    """Maps to BCAD APPRAISAL_ENTITY.TXT — a bare entity_id -> entity_code lookup,
    not an entity master. Trimmed to exactly what that file provides (wayfinder
    ticket #9): tax-unit name/rate data now lives solely in the shared
    TaxUnitRate table (counties/common/tax_models.py, county="brazos") so there's one source of
    truth for rates, not two. NOT currently populated by load_brazos_cad.
    """

    entity_id = models.CharField(max_length=32, db_index=True)
    tax_year = models.PositiveIntegerField(db_index=True)
    entity_code = models.CharField(max_length=16, blank=True, db_index=True)

    source_file = models.CharField(max_length=255, blank=True, db_default="")
    ingested_at = models.DateTimeField(auto_now_add=True, db_default=Now())

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["entity_id", "tax_year"], name="brazoscad_entity_unique"
            ),
        ]
        indexes = [
            models.Index(fields=["tax_year", "entity_id"]),
        ]
        verbose_name = "BCAD Property Entity"
        verbose_name_plural = "BCAD Property Entities"

    def __str__(self) -> str:
        return f"PropertyEntity(entity_id={self.entity_id}, year={self.tax_year})"
