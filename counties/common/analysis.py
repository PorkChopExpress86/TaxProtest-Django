"""The equity maths behind every county's protest report.

Two conclusions come out of a subject property and its comparables:

* an **equity summary** — how far the subject's $/sqft sits above the comparable
  median, and what correcting that gap would be worth (§41.43 "equal and
  uniform" is the same statute in every Texas county);
* a **protest recommendation** — a plain-language verdict for the comparables page.

Both are pure functions over :class:`~counties.common.contracts.Comp` records,
so a county gets them for free once its adapter can produce comps.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from enum import StrEnum
from typing import Any

from counties.common.cap_explanation import CapExplanation, explain_cap
from counties.common.charts import (
    assessment_history_chart,
    ppsf_distribution_chart,
    score_breakdown_summary,
)
from counties.common.contracts import Comp, CountyAdapter, Subject, ValueBasis
from counties.common.tax_evaluation import (
    evaluate_assessment_history,
    history_availability_notice,
    history_difference_notice,
)
from counties.common.tax_impact import TaxImpactResult, unavailable_tax_impact

ONE_HUNDRED = Decimal("100")
PERCENT = Decimal("0.01")

#: Why a county whose adapter returns no tax impact has none to show.
NO_TAX_IMPACT_REASON = "No tax impact estimate is available from this county."

#: A recommendation needs at least this many comparables with usable $/sqft.
MIN_COMPS_FOR_RECOMMENDATION = 3

#: A recommendation from comparables with a lower average score than this is weak evidence.
WEAK_EVIDENCE_AVERAGE_SCORE = 50.0

#: What a closest match is labelled in place of its score band, which would call it similar.
CLOSEST_MATCH_LABEL = "Closest match"

# Policy sentences. Each is stated here once and every surface reads it from the dossier
# layer; the shortfall wording is ``ComparableShortfall``, the closest-matches notice is
# ``ComparablesDossier.closest_matches_notice``, the history notice is
# ``history_notice`` on both dossiers, the withheld-totals sentence is
# ``ProtestEvidenceDossier.tax_totals_notice`` and the cap explanation is
# ``ProtestEvidenceDossier.cap_explanation``.

#: What an unavailable outcome says when the county's readiness gave no reason, so an
#: unavailable outcome always carries one. Harris readiness persists an identical sentence
#: into import evidence (``NO_LOCATION`` in ``counties/harris/readiness.py``, ADR-0024); that
#: copy is deliberate and stays, as the shared layer cannot import county modules.
LOCATION_DATA_REQUIRED = "This property does not have location data required for similarity search."

#: Printed in place of the tax totals whenever the tax impact is not complete.
TAX_TOTALS_WITHHELD_NOTICE = (
    "Tax totals unavailable until all applicable matching-year jurisdiction, "
    "exemption, and rate inputs are complete."
)


@dataclass(frozen=True)
class EquitySummary:
    """Where the subject sits relative to its comparables, on a $/sqft basis."""

    subject_value_per_sqft: float | None
    median_comp_value_per_sqft: float | None
    equity_gap_per_sqft: float | None
    estimated_savings: float | None
    comps_below_subject: int
    qualifying_ppsf: list[float] = field(default_factory=list)
    #: What the subject would be assessed at if it matched the comparable median.
    median_assessed_value: Decimal | None = None

    @property
    def qualifying_comp_count(self) -> int:
        return len(self.qualifying_ppsf)


def summarize_equity(subject: Subject, comps: Sequence[Comp]) -> EquitySummary:
    subject_ppsf = subject.value_per_sqft
    qualifying = [c.value_per_sqft for c in comps if c.value_per_sqft is not None]

    if subject_ppsf is None or not qualifying:
        return EquitySummary(
            subject_value_per_sqft=subject_ppsf,
            median_comp_value_per_sqft=None,
            equity_gap_per_sqft=None,
            estimated_savings=None,
            comps_below_subject=0,
            qualifying_ppsf=qualifying,
        )

    median_ppsf = statistics.median(qualifying)
    gap = subject_ppsf - median_ppsf
    area = subject.living_area
    savings = max(0.0, gap * float(area)) if area else None
    median_assessed = Decimal(str(median_ppsf)) * Decimal(str(float(area))) if area else None

    return EquitySummary(
        subject_value_per_sqft=subject_ppsf,
        median_comp_value_per_sqft=median_ppsf,
        equity_gap_per_sqft=gap,
        estimated_savings=savings,
        comps_below_subject=sum(1 for value in qualifying if value < subject_ppsf),
        qualifying_ppsf=qualifying,
        median_assessed_value=median_assessed,
    )


@dataclass(frozen=True)
class ProtestRecommendation:
    """Plain-language verdict shown on the comparables page."""

    level: str  # strong | moderate | neutral | low
    headline: str
    reason: str
    median: float
    average: float
    minimum: float
    maximum: float
    comparable_count: int
    average_score: float

    @property
    def is_weak_evidence(self) -> bool:
        """Whether the comparables behind the verdict are, on average, poor matches."""
        return self.average_score < WEAK_EVIDENCE_AVERAGE_SCORE


def recommend_protest(
    subject_value_per_sqft: float | None, comps: Sequence[Comp]
) -> ProtestRecommendation | None:
    """Compare the subject's $/sqft against the comparable median.

    Returns ``None`` without a subject $/sqft, or with fewer than
    ``MIN_COMPS_FOR_RECOMMENDATION`` comparables that have a $/sqft and a score; in the second case
    the page shows a "not enough data" note. Comparables that score low still give a verdict: see
    ``ProtestRecommendation.is_weak_evidence``.
    """
    if not subject_value_per_sqft:
        return None

    usable = [
        (c.value_per_sqft, c.similarity_score)
        for c in comps
        if c.value_per_sqft is not None and c.similarity_score is not None
    ]
    if len(usable) < MIN_COMPS_FOR_RECOMMENDATION:
        return None

    values = sorted(value for value, _ in usable)
    median = statistics.median(values)
    average_score = statistics.mean(score for _, score in usable)
    over_percentage = ((subject_value_per_sqft - median) / median) * 100.0

    above = (
        f"Your price per sqft (${subject_value_per_sqft:.2f}) is about "
        f"{abs(over_percentage):.0f}% {{direction}} the median (${median:.2f}) of "
        f"{len(values)} similar properties"
    )

    if over_percentage >= 20:
        level, headline = "strong", "Recommend protesting"
        reason = above.format(direction="above") + f" (avg match score {average_score:.0f})."
    elif over_percentage >= 10:
        level, headline = "moderate", "Consider protesting"
        reason = above.format(direction="above") + f" (avg match score {average_score:.0f})."
    elif over_percentage <= -10:
        level, headline = "low", "Protest not recommended"
        reason = above.format(direction="below") + "."
    else:
        level, headline = "neutral", "Borderline – depends on other factors"
        reason = (
            f"Your price per sqft (${subject_value_per_sqft:.2f}) is close to the median "
            f"(${median:.2f}) of {len(values)} similar properties."
        )

    return ProtestRecommendation(
        level=level,
        headline=headline,
        reason=reason,
        median=median,
        average=statistics.mean(values),
        minimum=values[0],
        maximum=values[-1],
        comparable_count=len(values),
        average_score=average_score,
    )


def sort_comps_for_display(comps: Sequence[Comp]) -> list[Comp]:
    """Best match first, then nearest, then cheapest per sqft.

    The one order every comp table uses. Both the Similar Properties page and
    the protest report call this on whatever ``adapter.find_comps()`` returns,
    so a homeowner comparing the two pages for the same property sees comps in
    the same relative order on both — a stable order that reads the way a
    homeowner scans the table. The Similar Properties page also calls it on the
    closest matches, which the report never shows.
    """
    return sorted(
        comps,
        key=lambda comp: (
            -float(comp.similarity_score or 0),
            comp.distance if comp.distance is not None else float("inf"),
            comp.value_per_sqft if comp.value_per_sqft is not None else float("inf"),
            comp.key or "",
        ),
    )


def percentile_of(value: float | None, population: Sequence[float]) -> float | None:
    """Where ``value`` falls within ``population``, as a 0-100 percentile."""
    if value is None or not population:
        return None
    at_or_below = sum(1 for candidate in population if candidate <= value)
    return (at_or_below / len(population)) * 100.0


def assessment_history_rows(
    account_number: str,
    county: str = "harris",
    limit: int = 5,
    *,
    value_basis: ValueBasis,
) -> list[dict[str, Any]]:
    """Per-year assessed and capped values, newest first, with YoY changes and cap status."""
    return evaluate_assessment_history(county, account_number, limit=limit, value_basis=value_basis)


# --------------------------------------------------------------------------- outcome states


class DossierStatus(StrEnum):
    """The three ways a dossier request can end, shared by both dossier builders.

    Only this vocabulary is shared: the comparables and protest dossiers, and their
    outcome types, stay separate.
    """

    #: The dossier was built.
    READY = "ready"
    #: The property is found but cannot be served; the outcome carries the subject and
    #: the source-backed reason.
    UNAVAILABLE = "unavailable"
    #: The county has no such subject: no such key or, for Harris, a record that is not
    #: search-ready (``CountyAdapter.get_subject`` returned ``None``).
    NOT_FOUND = "not_found"


# --------------------------------------------------------------------------- comparables dossier

SIMILAR_DEFAULT_MAX_DISTANCE = 10.0
SIMILAR_MIN_MAX_DISTANCE = 0.1
SIMILAR_MAX_MAX_DISTANCE = 50.0
SIMILAR_DEFAULT_MAX_RESULTS = 20
SIMILAR_MIN_MAX_RESULTS = 1
SIMILAR_MAX_MAX_RESULTS = 100
SIMILAR_DEFAULT_MIN_SCORE = 30.0
SIMILAR_MIN_MIN_SCORE = 0.0
SIMILAR_MAX_MIN_SCORE = 100.0
# The presets in the form of the comparables page.
SIMILAR_FORM_DISTANCES = (5.0, 10.0, 15.0, 20.0, 25.0)
SIMILAR_FORM_MIN_SCORES = (10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0)
SIMILAR_FORM_MAX_RESULTS = (20, 50, 100)
# The last radius and the first minimum score of the presets. The page advises nothing beyond them.
SIMILAR_FORM_MAX_DISTANCE = SIMILAR_FORM_DISTANCES[-1]
SIMILAR_FORM_MIN_SCORE = SIMILAR_FORM_MIN_SCORES[0]


def clamped_int(value: Any, default: int, lower: int, upper: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(lower, min(upper, parsed))


def _history_notice(subject: Subject, history: Sequence[Mapping[str, Any]]) -> str:
    """Everything a surface says about the history as a whole, or ``""`` when there is nothing."""
    gaps = history_availability_notice(history, subject.tax_year)
    difference = history_difference_notice(
        history,
        subject.tax_year,
        market_value=subject.market_value,
        taxed_value=subject.taxed_value,
    )
    return ". ".join(notice for notice in (gaps, difference) if notice)


@dataclass(frozen=True)
class ComparablesDossier:
    """The comparables and similarity package for a subject property."""

    subject: Subject
    comps: Sequence[Comp]
    subject_percentile: float | None
    recommendation: ProtestRecommendation | None
    history: Sequence[Mapping[str, Any]]
    history_notice: str
    assessment_history_chart: Mapping[str, Any] | None
    max_distance: float
    max_results: int
    min_score: float
    #: Says that ``comps`` are only the closest matches, or ``""`` when they are comparables.
    closest_matches_notice: str = ""
    #: Whether a lower minimum score may lead to a recommendation, when there is none yet.
    can_lower_score: bool = False

    @property
    def can_widen_radius(self) -> bool:
        """Whether the presets of the form still offer a larger radius."""
        return self.max_distance < SIMILAR_FORM_MAX_DISTANCE


@dataclass(frozen=True)
class ComparablesDossierOutcome:
    """Polymorphic result of evaluating a comparables request.

    ``READY`` carries the dossier; ``UNAVAILABLE`` carries the subject and the reason in
    ``error``; ``NOT_FOUND`` carries neither.
    """

    status: DossierStatus
    dossier: ComparablesDossier | None = None
    subject: Subject | None = None
    error: str | None = None

    @property
    def is_ready(self) -> bool:
        return self.status == DossierStatus.READY and self.dossier is not None


def build_comparables_dossier(
    adapter: CountyAdapter,
    key: str,
    *,
    max_distance: Any = None,
    max_results: Any = None,
    min_score: Any = None,
) -> ComparablesDossierOutcome:
    subject = adapter.get_subject(key)
    if subject is None:
        return ComparablesDossierOutcome(status=DossierStatus.NOT_FOUND)

    caps = adapter.capabilities(key)
    if not caps.comparable_ready:
        return ComparablesDossierOutcome(
            status=DossierStatus.UNAVAILABLE,
            subject=subject,
            error=caps.reason_for("comparable") or LOCATION_DATA_REQUIRED,
        )

    effective_max_distance = clamped_float(
        max_distance,
        SIMILAR_DEFAULT_MAX_DISTANCE,
        SIMILAR_MIN_MAX_DISTANCE,
        SIMILAR_MAX_MAX_DISTANCE,
    )
    effective_max_results = clamped_int(
        max_results,
        SIMILAR_DEFAULT_MAX_RESULTS,
        SIMILAR_MIN_MAX_RESULTS,
        SIMILAR_MAX_MAX_RESULTS,
    )
    effective_min_score = clamped_float(
        min_score,
        SIMILAR_DEFAULT_MIN_SCORE,
        SIMILAR_MIN_MIN_SCORE,
        SIMILAR_MAX_MIN_SCORE,
    )

    raw_comps = adapter.find_comps(
        key,
        max_distance_miles=effective_max_distance,
        max_results=effective_max_results,
        min_score=effective_min_score,
    )
    closest_matches_notice = ""
    if not raw_comps:
        found = adapter.find_closest_comps(
            key,
            max_distance_miles=effective_max_distance,
            max_results=effective_max_results,
        )
        # Whatever they score: a high score does not bring a home inside the search limits.
        raw_comps = [
            replace(comp, match_label=CLOSEST_MATCH_LABEL)
            for comp in found[:MIN_COMPS_FOR_RECOMMENDATION]
        ]
        if raw_comps:
            closest_matches_notice = (
                "No comparable meets both the search limits and the minimum score of "
                f"{effective_min_score:g}. The closest matches are shown instead."
            )
    comps = sort_comps_for_display(raw_comps)

    subject_ppsf = subject.value_per_sqft
    population = [c.value_per_sqft for c in comps if c.value_per_sqft is not None]
    if closest_matches_notice:
        # They are not comparable enough to rank the subject among them.
        population = []
    # Without a priced comparable the subject would be ranked against itself alone.
    if population and subject_ppsf is not None:
        population.append(subject_ppsf)

    history = adapter.assessment_history(key)
    # Closest matches never support advice to protest.
    recommendation = None if closest_matches_notice else recommend_protest(subject_ppsf, comps)
    can_lower_score = effective_min_score > SIMILAR_FORM_MIN_SCORE
    if can_lower_score and closest_matches_notice:
        # No minimum brings a home inside the search limits, so ask whether enough are there.
        within_limits = adapter.find_comps(
            key,
            max_distance_miles=effective_max_distance,
            max_results=effective_max_results,
            min_score=SIMILAR_FORM_MIN_SCORE,
        )
        can_lower_score = recommend_protest(subject_ppsf, within_limits) is not None

    dossier = ComparablesDossier(
        subject=subject,
        comps=comps,
        subject_percentile=percentile_of(subject_ppsf, population),
        recommendation=recommendation,
        history=history,
        history_notice=_history_notice(subject, history),
        assessment_history_chart=assessment_history_chart(history),
        max_distance=effective_max_distance,
        max_results=effective_max_results,
        min_score=effective_min_score,
        closest_matches_notice=closest_matches_notice,
        can_lower_score=can_lower_score,
    )
    return ComparablesDossierOutcome(status=DossierStatus.READY, dossier=dossier, subject=subject)


# --------------------------------------------------------------------------- protest dossier

PROTEST_DEFAULT_MIN_SCORE = 70.0
PROTEST_MIN_MIN_SCORE = 52.0
PROTEST_MAX_MIN_SCORE = 100.0
PROTEST_MAX_COMPS = 50
PROTEST_MAX_DISTANCE = 10.0


def clamped_float(value: Any, default: float, lower: float, upper: float) -> float:
    """Parse and clamp numeric values to bounds, falling back to default."""
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed):
        return default
    return max(lower, min(upper, parsed))


def can_lower_protest_score(min_score: float) -> bool:
    """Whether the report's slider, which shows ``min_score`` rounded half up, can go lower."""
    return min_score >= PROTEST_MIN_MIN_SCORE + 0.5


@dataclass(frozen=True)
class ProtestCompRow:
    """Formatted comparable property row for evidence tables and exports."""

    comp: Comp
    value_per_sqft: float | None
    delta: float | None
    breakdown_summary: str


def protest_comp_rows(
    comps: Sequence[Comp], subject_value_per_sqft: float | None
) -> list[ProtestCompRow]:
    """The one place a comparable's $/sqft, delta against the subject and breakdown are derived."""
    return [
        ProtestCompRow(
            comp=comp,
            value_per_sqft=comp.value_per_sqft,
            delta=comp.delta_vs(subject_value_per_sqft),
            breakdown_summary=score_breakdown_summary(comp.score_breakdown),
        )
        for comp in comps
    ]


@dataclass(frozen=True)
class ComparableShortfall:
    """A report that found fewer comparables than complete evidence needs.

    The page, the CSV and the PDF all state it with this one wording.
    """

    found: int
    min_score: float

    @property
    def headline(self) -> str:
        score = f"{self.min_score:g}"
        if self.found == 0:
            return f"Comparable shortfall: no comparables meet the minimum score of {score}."
        noun, verb = ("comparable", "meets") if self.found == 1 else ("comparables", "meet")
        return (
            f"Comparable shortfall: only {self.found} {noun} {verb} "
            f"the minimum score of {score}."
        )

    @property
    def guidance(self) -> str:
        if not can_lower_protest_score(self.min_score):
            return "The minimum score is already at its lowest setting; this is thin evidence."
        return (
            f"Lower the minimum score to find at least {MIN_COMPS_FOR_RECOMMENDATION} comparables."
        )

    @property
    def message(self) -> str:
        return f"{self.headline} {self.guidance}"


def comparable_shortfall(comps: Sequence[Comp], min_score: float) -> ComparableShortfall | None:
    """The shortfall for comparables found at ``min_score``, or ``None`` when there are enough."""
    if len(comps) >= MIN_COMPS_FOR_RECOMMENDATION:
        return None
    return ComparableShortfall(found=len(comps), min_score=min_score)


@dataclass(frozen=True)
class ProtestEvidenceDossier:
    """The complete evidence package required for an ARB hearing."""

    subject: Subject
    comps: Sequence[Comp]
    equity: EquitySummary
    history: Sequence[Mapping[str, Any]]
    history_notice: str
    tax_impact: TaxImpactResult
    comp_rows: Sequence[ProtestCompRow]
    min_score: float
    assessment_history_chart: Mapping[str, Any] | None
    ppsf_distribution_chart: Mapping[str, Any] | None
    comparable_shortfall: ComparableShortfall | None = None
    #: The other request parameters the comparables were found with (``min_score`` above).
    max_distance: float = PROTEST_MAX_DISTANCE
    max_results: int = PROTEST_MAX_COMPS
    #: Whether a win at the comparable median would lower this year's taxable value, and why not.
    cap_explanation: CapExplanation | None = None

    @property
    def comparable_count(self) -> int:
        """How many comparables the report found: the one count every surface states."""
        return len(self.comp_rows)

    @property
    def can_lower_score(self) -> bool:
        """Whether the page may advise to lower the minimum score."""
        return can_lower_protest_score(self.min_score)

    @property
    def tax_totals_notice(self) -> str:
        """What a surface prints in place of the tax totals while the tax impact is incomplete."""
        return TAX_TOTALS_WITHHELD_NOTICE


@dataclass(frozen=True)
class ProtestDossierOutcome:
    """Polymorphic result of evaluating a protest evidence dossier request.

    ``READY`` carries the dossier; ``UNAVAILABLE`` carries the subject and the reason in
    ``error``; ``NOT_FOUND`` carries neither.
    """

    status: DossierStatus
    dossier: ProtestEvidenceDossier | None = None
    subject: Subject | None = None
    error: str | None = None

    @property
    def is_ready(self) -> bool:
        return self.status == DossierStatus.READY and self.dossier is not None


def build_protest_dossier(
    adapter: CountyAdapter,
    key: str,
    *,
    min_score: Any = None,
) -> ProtestDossierOutcome:
    """Prepare a full protest evidence dossier across the county adapter seam."""
    subject = adapter.get_subject(key)
    if subject is None:
        return ProtestDossierOutcome(status=DossierStatus.NOT_FOUND)

    caps = adapter.capabilities(key)
    if not caps.report_ready:
        return ProtestDossierOutcome(
            status=DossierStatus.UNAVAILABLE,
            subject=subject,
            error=caps.reason_for("report") or LOCATION_DATA_REQUIRED,
        )

    effective_min_score = clamped_float(
        min_score,
        PROTEST_DEFAULT_MIN_SCORE,
        PROTEST_MIN_MIN_SCORE,
        PROTEST_MAX_MIN_SCORE,
    )
    raw_comps = adapter.find_comps(
        subject.key,
        max_distance_miles=PROTEST_MAX_DISTANCE,
        max_results=PROTEST_MAX_COMPS,
        min_score=effective_min_score,
    )
    comps = sort_comps_for_display(raw_comps)
    equity = summarize_equity(subject, comps)
    history = adapter.assessment_history(subject.key)
    tax_impact = adapter.tax_impact(subject, caps, equity.median_assessed_value)
    if tax_impact is None:
        tax_impact = unavailable_tax_impact(subject.tax_year, NO_TAX_IMPACT_REASON)

    dossier = ProtestEvidenceDossier(
        subject=subject,
        comps=comps,
        equity=equity,
        history=history,
        history_notice=_history_notice(subject, history),
        tax_impact=tax_impact,
        comp_rows=protest_comp_rows(comps, equity.subject_value_per_sqft),
        min_score=effective_min_score,
        assessment_history_chart=assessment_history_chart(history),
        ppsf_distribution_chart=ppsf_distribution_chart(
            equity.qualifying_ppsf, equity.subject_value_per_sqft
        ),
        comparable_shortfall=comparable_shortfall(comps, effective_min_score),
        max_distance=PROTEST_MAX_DISTANCE,
        max_results=PROTEST_MAX_COMPS,
        cap_explanation=explain_cap(
            target=equity.median_assessed_value,
            taxed_value=subject.taxed_value,
            market_value=subject.market_value,
            value_basis=adapter.profile.value_basis,
            tax_year=subject.tax_year,
            history=history,
            tax_impact=tax_impact,
        ),
    )
    return ProtestDossierOutcome(status=DossierStatus.READY, dossier=dossier, subject=subject)
