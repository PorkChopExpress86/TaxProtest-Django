"""The Harris completeness check: is a property dataset complete enough for a Harris import plan?

The check judges whichever tables the database connection points at. During a Harris
import that is the candidate's staged schema; from the ``validate_data`` command it is the
published data. It does not know which.

``check_harris_completeness`` takes a plan and returns an ordered report: every line of the
operator report, each with its level, and the failures as category and message. It never
raises for a completeness failure; callers decide what a failure means. A database error
propagates unchanged.

The failure text is stored on the Import operation and in candidate evidence, so it is a
contract (ADR-0024): change a message only as a release.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from enum import StrEnum

from django.db.models import Count, Q

from counties.harris.models import BuildingDetail, ExtraFeature, PropertyRecord
from counties.harris.source_catalog import HarrisImportStage

from .import_plan import HarrisImportPlan


def _env_float(name: str, default: float) -> float:
    """Read a percentage threshold from the environment, falling back to default."""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


# Completeness tolerances. Real HCAD data never reaches exactly 100% — a small
# fraction of residential accounts legitimately lack a building record, fixture
# data, or a parcel geometry. These thresholds pass on healthy data and only
# hard-fail when a metric falls past the floor, signalling a broken load.
# All are percentages and overridable via environment variables.
MIN_GIS_COVERAGE_PCT = _env_float("VALIDATE_MIN_GIS_COVERAGE_PCT", 99.0)
MAX_MISSING_BUILDING_PCT = _env_float("VALIDATE_MAX_MISSING_BUILDING_PCT", 1.0)
MAX_MISSING_ROOM_PCT = _env_float("VALIDATE_MAX_MISSING_ROOM_PCT", 1.0)
MAX_NOT_READY_PCT = _env_float("VALIDATE_MAX_NOT_READY_PCT", 1.0)

_RULE = "=" * 70


class CompletenessLineLevel(StrEnum):
    """How one report line reads: the operator command styles each level."""

    HEADING = "heading"
    PASS = "pass"
    WARNING = "warning"
    FAILURE = "failure"
    PLAIN = "plain"


@dataclass(frozen=True)
class CompletenessLine:
    """One line of the report, exactly as the operator reads it, without its style."""

    level: CompletenessLineLevel
    text: str


@dataclass(frozen=True)
class CompletenessFailure:
    category: str
    message: str


@dataclass(frozen=True)
class CompletenessReport:
    """What the check found, in the order it found it."""

    lines: tuple[CompletenessLine, ...]
    failures: tuple[CompletenessFailure, ...]

    @property
    def passed(self) -> bool:
        return not self.failures

    @property
    def failure_text(self) -> str:
        """The failure messages joined as the command raises and the import stores them."""
        return "; ".join(failure.message for failure in self.failures)


@dataclass
class _ReportWriter:
    lines: list[CompletenessLine] = field(default_factory=list)
    failures: list[CompletenessFailure] = field(default_factory=list)

    def line(self, level: CompletenessLineLevel, text: str) -> None:
        self.lines.append(CompletenessLine(level, text))

    def plain(self, text: str) -> None:
        self.line(CompletenessLineLevel.PLAIN, text)

    def section(self, title: str) -> None:
        self.plain("")
        self.plain(f"  [{title}]")

    def passing(self, msg: str) -> None:
        self.line(CompletenessLineLevel.PASS, f"    ✓ {msg}")

    def warn(self, msg: str) -> None:
        self.line(CompletenessLineLevel.WARNING, f"    ⚠ {msg}")

    def fail(self, category: str, msg: str) -> None:
        self.line(CompletenessLineLevel.FAILURE, f"    ✗ {msg}")
        self.failures.append(CompletenessFailure(category, msg))

    def check_missing(
        self,
        *,
        category: str,
        missing: int,
        total: int,
        max_pct: float,
        pass_msg: str,
        metric: str,
    ) -> None:
        """Tiered completeness check: pass at 0, warn within tolerance, fail past floor.

        ``missing``/``total`` define the incomplete share; it passes outright when
        nothing is missing, warns when the share stays within ``max_pct`` (healthy
        residual in real HCAD data), and only records a hard failure when the share
        exceeds the floor — the signature of a broken or partial load.
        """
        if missing == 0:
            self.passing(pass_msg)
            return

        pct = (missing / total * 100) if total else 0.0
        detail = f"{missing:,} {metric} ({pct:.2f}%)"
        if pct <= max_pct:
            self.warn(f"{detail} — within tolerance (<= {max_pct:.1f}%)")
        else:
            self.fail(category, f"{detail} — exceeds {max_pct:.1f}% tolerance")

    def fail_without_line(self, category: str, msg: str) -> None:
        """Record a failure that has no report line of its own; it shows only in the summary."""
        self.failures.append(CompletenessFailure(category, msg))

    def report(self) -> CompletenessReport:
        return CompletenessReport(lines=tuple(self.lines), failures=tuple(self.failures))


def check_harris_completeness(
    plan: HarrisImportPlan, *, verbose: bool = False
) -> CompletenessReport:
    """Judge the dataset the connection points at against what ``plan`` selected.

    A plan without the building stage skips the active-building, room-count and
    building-field checks; a plan without the GIS stage skips the coordinate checks.
    ``verbose`` lists duplicated account numbers in the report.
    """
    skip_building_checks = HarrisImportStage.BUILDING not in plan.stages
    skip_gis_checks = HarrisImportStage.GIS not in plan.stages
    out = _ReportWriter()

    out.line(CompletenessLineLevel.HEADING, _RULE)
    out.line(CompletenessLineLevel.HEADING, "  DATABASE INTEGRITY VALIDATION")
    out.line(CompletenessLineLevel.HEADING, _RULE)

    # ------------------------------------------------------------------
    # 1. Table counts
    # ------------------------------------------------------------------
    prop_count = PropertyRecord.objects.count()
    residential_prop_count = PropertyRecord.objects.filter(is_residential=True).count()
    ready_prop_count = PropertyRecord.objects.filter(is_data_ready=True).count()
    building_count = BuildingDetail.objects.filter(is_active=True).count()
    feature_count = ExtraFeature.objects.filter(is_active=True).count()

    out.plain("")
    out.plain(f"  Properties : {prop_count:>10,}")
    out.plain(f"  Residential: {residential_prop_count:>10,}")
    out.plain(f"  Ready      : {ready_prop_count:>10,}")
    out.plain(f"  Buildings  : {building_count:>10,}")
    out.plain(f"  Features   : {feature_count:>10,}")

    if prop_count == 0:
        out.fail_without_line("EMPTY", "PropertyRecord table is empty")
    if building_count == 0 and not skip_building_checks:
        out.fail_without_line("EMPTY", "BuildingDetail table has no active rows")

    # ------------------------------------------------------------------
    # 2. Residential-only readiness contract
    # ------------------------------------------------------------------
    out.section("PropertyRecord residential readiness")

    if prop_count > 0:
        missing_state_class = PropertyRecord.objects.filter(state_class="").count()
        non_residential = PropertyRecord.objects.filter(is_residential=False).count()
        not_ready = PropertyRecord.objects.filter(
            is_residential=True,
            is_data_ready=False,
        ).count()
        residential_without_buildings = (
            PropertyRecord.objects.filter(is_residential=True)
            .exclude(buildings__is_active=True)
            .distinct()
            .count()
        )
        residential_missing_room_data = (
            PropertyRecord.objects.filter(is_residential=True)
            .exclude(
                buildings__is_active=True,
                buildings__bedrooms__isnull=False,
                buildings__bathrooms__isnull=False,
            )
            .distinct()
            .count()
        )
        residential_missing_gis = (
            PropertyRecord.objects.filter(
                is_residential=True,
            )
            .filter(Q(latitude__isnull=True) | Q(longitude__isnull=True))
            .count()
        )

        if missing_state_class == 0:
            out.passing("All properties have an HCAD state class")
        else:
            out.fail(
                "CLASSIFICATION", f"{missing_state_class:,} properties are missing state_class"
            )

        if non_residential == 0:
            out.passing("PropertyRecord contains residential-only rows")
        else:
            out.fail(
                "RESIDENTIAL",
                f"{non_residential:,} non-residential properties remain in PropertyRecord",
            )

        if skip_building_checks:
            out.warn("Skipped active-building and room-count readiness checks")
        else:
            out.check_missing(
                category="BUILDINGS",
                missing=residential_without_buildings,
                total=residential_prop_count,
                max_pct=MAX_MISSING_BUILDING_PCT,
                pass_msg="All residential properties have an active building record",
                metric="residential properties have no active building",
            )
            out.check_missing(
                category="ROOMS",
                missing=residential_missing_room_data,
                total=residential_prop_count,
                max_pct=MAX_MISSING_ROOM_PCT,
                pass_msg="All residential properties have populated bedroom/bathroom counts",
                metric="residential properties are missing bedroom/bathroom data",
            )

        if skip_gis_checks:
            out.warn("Skipped GIS coordinate readiness checks")
        else:
            out.check_missing(
                category="GIS",
                missing=residential_missing_gis,
                total=residential_prop_count,
                max_pct=MAX_MISSING_BUILDING_PCT,  # share the building tolerance
                pass_msg="All residential properties have GIS coordinates",
                metric="residential properties are missing GIS coordinates",
            )

        if skip_building_checks or skip_gis_checks:
            readiness_msg = f"{ready_prop_count:,}/{residential_prop_count:,} residential properties are currently marked data-ready"
            if not_ready == 0:
                out.passing(readiness_msg)
            else:
                out.warn(readiness_msg)
        else:
            out.check_missing(
                category="READINESS",
                missing=not_ready,
                total=residential_prop_count,
                max_pct=MAX_NOT_READY_PCT,
                pass_msg="All residential properties are marked data-ready",
                metric="residential properties are not data-ready",
            )

    # ------------------------------------------------------------------
    # 3. Duplicate PropertyRecords
    # ------------------------------------------------------------------
    out.section("Duplicate PropertyRecords (by account_number)")
    dup_props = (
        PropertyRecord.objects.values("account_number").annotate(cnt=Count("id")).filter(cnt__gt=1)
    )
    dup_count = dup_props.count()
    if dup_count == 0:
        out.passing("No duplicate account_numbers found")
    else:
        out.fail("DUPLICATE", f"{dup_count:,} account_numbers have duplicates")
        if verbose:
            for d in dup_props[:10]:
                out.plain(f"    {d['account_number']}: {d['cnt']} records")

    # ------------------------------------------------------------------
    # 4. Duplicate BuildingDetails
    # ------------------------------------------------------------------
    out.section("Duplicate BuildingDetails (by account + building_number)")
    dup_buildings = (
        BuildingDetail.objects.filter(is_active=True)
        .values("account_number", "building_number")
        .annotate(cnt=Count("id"))
        .filter(cnt__gt=1)
    )
    dup_bld_count = dup_buildings.count()
    if dup_bld_count == 0:
        out.passing("No duplicate buildings found")
    else:
        out.fail("DUPLICATE", f"{dup_bld_count:,} (account, building_number) pairs have duplicates")

    # ------------------------------------------------------------------
    # 5. Duplicate ExtraFeatures
    # ------------------------------------------------------------------
    out.section("Duplicate ExtraFeatures (by account + code + number + source ordinal)")
    dup_feats = (
        ExtraFeature.objects.filter(is_active=True)
        .values("account_number", "feature_code", "feature_number", "source_ordinal")
        .annotate(cnt=Count("id"))
        .filter(cnt__gt=1)
    )
    dup_feat_count = dup_feats.count()
    if dup_feat_count == 0:
        out.passing("No duplicate features found")
    else:
        out.fail("DUPLICATE", f"{dup_feat_count:,} feature combos have duplicates")

    # ------------------------------------------------------------------
    # 6. BuildingDetail completeness
    # ------------------------------------------------------------------
    out.section("BuildingDetail completeness (active records)")

    residential_buildings = BuildingDetail.objects.filter(
        is_active=True,
        property__is_residential=True,
    )
    residential_building_count = residential_buildings.count()

    if skip_building_checks:
        out.warn("Skipped building completeness percentages by request")
    elif residential_building_count > 0:
        missing_beds = residential_buildings.filter(bedrooms__isnull=True).count()
        missing_baths = residential_buildings.filter(bathrooms__isnull=True).count()
        missing_quality = residential_buildings.filter(quality_code="").count()
        missing_heat = residential_buildings.filter(heat_area__isnull=True).count()

        bed_pct = (1 - missing_beds / residential_building_count) * 100
        bath_pct = (1 - missing_baths / residential_building_count) * 100
        quality_pct = (1 - missing_quality / residential_building_count) * 100
        heat_pct = (1 - missing_heat / residential_building_count) * 100

        for label, pct, missing in [
            ("Bedrooms", bed_pct, missing_beds),
            ("Bathrooms", bath_pct, missing_baths),
            ("Quality Code", quality_pct, missing_quality),
            ("Heat Area", heat_pct, missing_heat),
        ]:
            if pct >= 90.0:
                out.passing(f"{label}: {pct:.1f}% populated ({missing:,} missing)")
            elif pct >= 50.0:
                out.warn(f"{label}: {pct:.1f}% populated ({missing:,} missing)")
            else:
                out.fail(
                    "COMPLETENESS", f"{label}: only {pct:.1f}% populated ({missing:,} missing)"
                )

    # ------------------------------------------------------------------
    # 7. Orphaned BuildingDetails (no matching PropertyRecord)
    # ------------------------------------------------------------------
    out.section("Orphaned records (FK integrity)")

    orphan_buildings = BuildingDetail.objects.filter(is_active=True, property__isnull=True).count()

    orphan_features = ExtraFeature.objects.filter(is_active=True, property__isnull=True).count()

    if orphan_buildings == 0:
        out.passing("No orphaned BuildingDetail records")
    else:
        out.warn(f"{orphan_buildings:,} BuildingDetails have no matching PropertyRecord")

    if orphan_features == 0:
        out.passing("No orphaned ExtraFeature records")
    else:
        out.warn(f"{orphan_features:,} ExtraFeatures have no matching PropertyRecord")

    # ------------------------------------------------------------------
    # 8. GIS coverage
    # ------------------------------------------------------------------
    out.section("GIS coordinate coverage")

    if skip_gis_checks:
        out.warn("Skipped GIS coverage check by request")
    elif residential_prop_count > 0:
        with_coords = PropertyRecord.objects.filter(
            is_residential=True, latitude__isnull=False, longitude__isnull=False
        ).count()
        coord_pct = with_coords / residential_prop_count * 100
        coverage_msg = (
            f"{coord_pct:.1f}% of residential properties have coordinates "
            f"({with_coords:,}/{residential_prop_count:,})"
        )

        if coord_pct >= 100.0:
            out.passing(coverage_msg)
        elif coord_pct >= MIN_GIS_COVERAGE_PCT:
            out.warn(f"{coverage_msg} — within tolerance (>= {MIN_GIS_COVERAGE_PCT:.1f}%)")
        else:
            out.fail(
                "GIS",
                f"Only {coord_pct:.1f}% of residential properties have coordinates "
                f"(below {MIN_GIS_COVERAGE_PCT:.1f}% floor)",
            )

    # ------------------------------------------------------------------
    # Summary
    # ------------------------------------------------------------------
    out.plain("")
    out.plain(_RULE)
    if out.failures:
        out.line(
            CompletenessLineLevel.FAILURE, f"  VALIDATION FAILED — {len(out.failures)} issue(s)"
        )
        for failure in out.failures:
            out.line(CompletenessLineLevel.FAILURE, f"    [{failure.category}] {failure.message}")
    else:
        out.line(CompletenessLineLevel.PASS, "  ✅ ALL CHECKS PASSED")
    out.plain(_RULE)

    return out.report()


__all__ = [
    "CompletenessFailure",
    "CompletenessLine",
    "CompletenessLineLevel",
    "CompletenessReport",
    "check_harris_completeness",
]
