"""Brazoria Central Appraisal District (BCAD) PACS-format models.

Maps to the real BCAD certified-data files (verified against a real 2025
export; see ``counties/brazoria/parsers/pacs.py`` for the fixed-width field layout):
  - APPRAISAL_INFO.TXT               -> PropertyAccount (owner_name, mailing_*,
    situs_address, situs_city, situs_zip, certified market/land/improvement values and
    cap amounts)
  - APPRAISAL_LAND_DETAIL.TXT        -> PropertyLand
  - APPRAISAL_IMPROVEMENT_INFO.TXT   -> PropertyImprovement
  - APPRAISAL_IMPROVEMENT_DETAIL.TXT -> PropertyImprovementDetail
  - APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT -> PropertyBuildingCharacteristic
    (bedrooms/bathrooms/room count/material codes, aggregated wide) and
    PropertyExtraFeature (fireplaces/patios/carports/pools/etc, one row per
    feature) — see both models' docstrings for why the split
  - APPRAISAL_ENTITY_INFO.TXT        -> counties.common.tax_models.PropertyJurisdictionExemption
    (NOT a brazoria_cad model — shared with Harris, see wayfinder ticket #9);
    also rolls up PropertyAccount.assessed_value (see below)

PropertyAccount.latitude/longitude/state_class come from BCAD's current parcel
layer (``load_brazoria_gis``), which is a monthly layer rather than a certified
year archive; its provenance is recorded on the snapshot. Living area, year
built and class code come from the certified roll's improvement details.

PropertyAccount.assessed_value is rolled up in ``load_brazoria_cad``'s
entity-info step from APPRAISAL_ENTITY_INFO.TXT, which is tax-year-accurate,
using the row that covers the whole property (``tax_units.whole_property_rank``).
total_value/land_value/improvement_value and the two cap amounts are certified
values from APPRAISAL_INFO.TXT. None of these are taken from the parcel layer.

``is_residential`` is derived from ``state_class`` at GIS-ingest time only
once that mapping has been verified for Brazoria's own code vocabulary — not
yet done, so it remains at its default (False) for now.
"""

from __future__ import annotations

from enum import StrEnum

from django.db import models
from django.db.models.functions import Now


class SnapshotOutcome(models.TextChoices):
    """A successfully published detailed Brazoria snapshot's source coverage."""

    COMPLETED = "completed", "Completed"
    PARTIAL = "partial", "Partial"


class BrazoriaPropertySnapshot(models.Model):
    """One immutable publication of detailed Brazoria property data.

    A snapshot records the verified source years that produced it.  Only one
    row is active at a time; publication switches that row in the same
    transaction as its property-stage writes.
    """

    tax_year = models.PositiveIntegerField(db_index=True)
    outcome = models.CharField(max_length=16, choices=SnapshotOutcome.choices)
    cad_source_year = models.PositiveIntegerField()
    gis_source_year = models.PositiveIntegerField(null=True, blank=True)
    # BCAD's parcel layer is a monthly current layer, not a tax-year-certified
    # archive. Its retrieval date and source identity are stored separately.
    parcel_source_as_of = models.DateField(null=True, blank=True)
    parcel_source_identity = models.CharField(max_length=255, blank=True, db_default="")
    is_active = models.BooleanField(default=True, db_index=True)
    published_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["is_active"],
                condition=models.Q(is_active=True),
                name="brazoriacad_one_active_snapshot",
            ),
        ]
        indexes = [models.Index(fields=["tax_year", "is_active"])]
        verbose_name = "BCAD Property Snapshot"
        verbose_name_plural = "BCAD Property Snapshots"

    def __str__(self) -> str:
        return f"Brazoria snapshot {self.tax_year} ({self.outcome})"


class HistoricalCoverageStatus(models.TextChoices):
    AVAILABLE = "available", "Available"
    UNAVAILABLE = "unavailable", "Unavailable"


class HistoricalCoverageFailure(StrEnum):
    """Why a history year is unavailable, as ``BrazoriaHistoricalCoverage.failure_category``.

    Operator vocabulary: the values are stored in coverage rows and in the import
    operation's warnings and evidence, so they never change (ADR-0024). Users read the
    year's coverage reason instead (``counties.brazoria.readiness``). The field takes no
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


class BrazoriaHistoricalCoverage(models.Model):
    """County-owned availability record for one certified history source year."""

    tax_year = models.PositiveIntegerField(unique=True)
    status = models.CharField(max_length=16, choices=HistoricalCoverageStatus.choices)
    failure_category = models.CharField(max_length=64, blank=True)
    recorded_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "BCAD Historical Coverage"
        verbose_name_plural = "BCAD Historical Coverage"

    def __str__(self) -> str:
        return f"Brazoria history {self.tax_year} ({self.status})"


class PropertyAccount(models.Model):
    """Maps to BCAD APPRAISAL_INFO.TXT — one row per (account, tax_year)."""

    prop_id = models.CharField(max_length=32, db_index=True)
    tax_year = models.PositiveIntegerField(db_index=True)
    property_type = models.CharField(max_length=8, blank=True, db_default="")

    # True physical (situs) location. situs_address, situs_city and situs_zip come from
    # the property's own address in APPRAISAL_INFO.TXT, via load_brazoria_cad. Where that
    # file has no street address, the GIS stage fills situs_address from the parcel
    # shapefile's situs_num/situs_stre/situs_st_1/situs_st_2/situs_unit fields. That stage
    # also sets situs_state, which is empty until it has run for this tax_year.
    situs_address = models.CharField(max_length=255, blank=True)
    situs_city = models.CharField(max_length=100, blank=True)
    situs_state = models.CharField(max_length=2, blank=True)
    situs_zip = models.CharField(max_length=10, blank=True)

    # The owner's mailing address, sourced from APPRAISAL_INFO.TXT's owner address
    # block via load_brazoria_cad -- confirmed NOT the property's physical
    # location (cross-checked against the shapefile's separate mailing-address
    # fields, wayfinder ticket #4).
    mailing_address = models.CharField(max_length=255, blank=True)
    mailing_city = models.CharField(max_length=100, blank=True)
    mailing_state = models.CharField(max_length=2, blank=True)
    mailing_zip = models.CharField(max_length=10, blank=True)

    owner_name = models.CharField(max_length=255, blank=True, db_index=True)

    # Certified values from APPRAISAL_INFO.TXT, loaded by load_brazoria_cad (see
    # docs/research/brazoria-values.md). Do not fill them from the GIS shapefile:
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
    # Rolled up in load_brazoria_cad's entity-info step from
    # APPRAISAL_ENTITY_INFO.TXT's assessed_val (genuinely tax_year-accurate)
    # -- NOT from the GIS shapefile. See module docstring.
    assessed_value = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)

    # state_class ("state_cd" in the shapefile) is sourced but is_residential
    # is deliberately NOT derived from it yet -- doing so needs the same kind
    # of code-vocabulary verification data/residential.py did for HCAD's own
    # codes, not yet done for Brazoria's. See module docstring.
    state_class = models.CharField(max_length=10, blank=True, db_index=True)
    is_residential = models.BooleanField(default=False, db_index=True, db_default=False)

    # Coordinates (reprojected from the shapefile's native EPSG:2277 to
    # WGS84) and basic building characteristics, also GIS-sourced -- no
    # bedroom/bathroom equivalent exists in the shapefile (see
    # docs/research/brazoria-building-characteristics.md).
    latitude = models.DecimalField(max_digits=10, decimal_places=7, null=True, blank=True)
    longitude = models.DecimalField(max_digits=10, decimal_places=7, null=True, blank=True)
    # A coordinate-only fallback may use an earlier certified GIS release for
    # a later CAD year. Keep that provenance separate from source_file, which
    # identifies the certified CAD file that created this account row.
    coordinate_source = models.CharField(max_length=64, blank=True, db_default="")
    coordinate_source_year = models.PositiveIntegerField(null=True, blank=True)
    living_area = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    year_built = models.IntegerField(null=True, blank=True)
    class_code = models.CharField(max_length=16, blank=True)

    # Source/audit metadata, populated by the loader alongside the parsed fields.
    source_file = models.CharField(max_length=255, blank=True, db_default="")
    ingested_at = models.DateTimeField(auto_now_add=True, db_default=Now())

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["prop_id", "tax_year"], name="brazoriacad_account_unique"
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
                name="brazoriacad_land_unique",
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
    # Not populated by load_brazoria_cad; loading it is separate work. The value is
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
                fields=["prop_id", "imp_id", "tax_year"], name="brazoriacad_improvement_unique"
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
    detail_class_code = models.CharField(max_length=16, blank=True, db_default="")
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
                name="brazoriacad_improvement_detail_unique",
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
    (see counties/brazoria/parsers/pacs.py) into one row per improvement -- wide/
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
                name="brazoriacad_building_characteristic_unique",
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
    carports, outdoor kitchens, pools, built-ins, and free-text "Other
    Feature" entries. feature_value is genuinely limited to 10 characters on
    the real export -- "Other Feature" values are truncated there by BCAD
    itself (e.g. "STORAGE BU", not "STORAGE BUILDING"), not by this model.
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
