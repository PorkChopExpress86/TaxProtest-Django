"""The county-neutral vocabulary the shared views and templates speak.

Two record types (:class:`Subject`, :class:`Comp`) plus a page description
(:class:`CountyProfile`) and the interface a county implements
(:class:`CountyAdapter`).

The records are deliberately flat and display-oriented: they hold what the
report shows, already resolved, so templates never reach back into a county's
ORM. Fields a county has no equivalent for stay ``None``; the templates render
an em dash and the columns a county does not declare are simply never asked for.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal

# --------------------------------------------------------------------------- display specs

#: HCAD-style single-letter quality grades, shared because Harris and any future
#: county using the same CAMA vocabulary should render them identically.
QUALITY_LABELS: Mapping[str, str] = {
    "X": "Superior",
    "A": "Excellent",
    "B": "Good",
    "C": "Average",
    "D": "Low",
    "E": "Very Low",
    "F": "Poor",
}


@dataclass(frozen=True)
class SearchField:
    """One input on a county's property-search form."""

    name: str
    label: str
    placeholder: str = ""
    maxlength: int | None = None
    pattern: str | None = None


@dataclass(frozen=True)
class Column:
    """One column in a results or comparables table.

    ``format`` selects how the cell renders; see
    ``templates/counties/partials/_cell.html`` for the supported values.
    """

    label: str
    key: str
    align: str = "left"
    format: str = "text"
    sort_key: str | None = None
    title: str | None = None
    truncate: bool = False

    @property
    def sortable(self) -> bool:
        return self.sort_key is not None


@dataclass(frozen=True)
class DetailRow:
    """A single labelled value on the subject-property card."""

    label: str
    value: Any
    format: str = "text"


@dataclass(frozen=True)
class ScoreComponent:
    """One weighted factor in a comp's similarity-score breakdown.

    Each county's similarity module scores a candidate factor-by-factor (living
    area, bedrooms, distance, ...) and returns that breakdown as a list of
    these, in the dict shape built by ``component()`` in
    ``counties/common/similarity_math.py``; this is the seam where each adapter's
    ``find_comps`` declares that shared shape explicit rather than leaving it
    an informal key-name agreement. ``similarity`` and ``points`` are ``None``
    when neither property had the data needed to score this factor at all.
    """

    name: str
    label: str
    weight: float
    similarity: float | None
    points: float | None

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> ScoreComponent:
        """Build from the raw dict ``similarity_math.component()`` returns."""
        return cls(
            name=data["name"],
            label=data["label"],
            weight=data["weight"],
            similarity=data.get("similarity"),
            points=data.get("points"),
        )


# --------------------------------------------------------------------------- records


@dataclass
class Subject:
    """The property being analysed, normalised across counties."""

    key: str
    address_line: str
    locality_line: str = ""
    owner_name: str | None = None
    zip_code: str | None = None
    assessed_value: Decimal | float | None = None
    living_area: float | None = None
    land_area: float | None = None
    bedrooms: int | None = None
    bathrooms: float | None = None
    year_built: int | None = None
    quality_code: str | None = None
    features: str = ""
    tax_year: int | None = None
    #: The property's market value, when the county records one beside the taxed value.
    market_value: Decimal | float | None = None
    #: The value the property is taxed on, after any cap and before exemptions.
    taxed_value: Decimal | float | None = None
    #: Extra labelled values for the subject card, in display order.
    detail_rows: list[DetailRow] = field(default_factory=list)

    @property
    def value_per_sqft(self) -> float | None:
        if not self.assessed_value or not self.living_area or self.living_area <= 0:
            return None
        try:
            return float(self.assessed_value) / float(self.living_area)
        except (TypeError, ValueError, ArithmeticError):
            return None


@dataclass
class Comp:
    """One comparable property, normalised across counties."""

    key: str
    address: str
    similarity_score: float
    match_label: str
    zip_code: str | None = None
    owner_name: str | None = None
    assessed_value: Decimal | float | None = None
    living_area: float | None = None
    land_area: float | None = None
    bedrooms: int | None = None
    bathrooms: float | None = None
    year_built: int | None = None
    quality_code: str | None = None
    condition_code: str | None = None
    features: str = ""
    distance: float | None = None
    score_breakdown: list[ScoreComponent] = field(default_factory=list)

    @property
    def value_per_sqft(self) -> float | None:
        if not self.assessed_value or not self.living_area or self.living_area <= 0:
            return None
        try:
            return float(self.assessed_value) / float(self.living_area)
        except (TypeError, ValueError, ArithmeticError):
            return None

    def delta_vs(self, subject_value_per_sqft: float | None) -> float | None:
        own = self.value_per_sqft
        if own is None or subject_value_per_sqft is None:
            return None
        return own - subject_value_per_sqft


# --------------------------------------------------------------------------- county description


class ValueBasis(StrEnum):
    """What a county's assessed value is: market value, or a value already after any cap.

    It is about the assessed value of the property record, of the comparables and of the
    assessment-history rows alike.
    """

    MARKET = "market"
    CAPPED = "capped"

    @property
    def capped_value_field(self) -> Literal["appraised_value", "assessed_value"]:
        """The assessment-history column that holds the value after any cap."""
        return "appraised_value" if self is ValueBasis.MARKET else "assessed_value"


@dataclass(frozen=True)
class CountyProfile:
    """Everything the shared pages need to know about how a county presents itself."""

    slug: str
    #: "Harris County" — used in headings and prose.
    display_name: str
    #: "HCAD" — the appraisal district's abbreviation.
    district_abbr: str
    #: "Harris County Appraisal District" — names the source in full on the comparables page, the
    #: protest report and its PDF.
    district_name: str
    #: What a property is called here: "Account" for Harris, "Property ID" for Brazos.
    key_label: str
    #: URL path this county is mounted at, e.g. "" or "brazos/".
    url_prefix: str
    #: Prefix applied to this county's URL names, e.g. "" or "brazos_".
    url_name_prefix: str

    search_fields: Sequence[SearchField]
    search_columns: Sequence[Column]
    comp_columns: Sequence[Column]

    #: Whether this county's assessed value is market value or already after any cap. Required,
    #: because a wrong guess would misstate caps and savings without an error.
    value_basis: ValueBasis

    #: Columns for the search-results CSV. Defaults to ``search_columns``; declare
    #: this when the export should be wider or more explicitly labelled than the
    #: on-screen table (which merges bed/bath into one cell, for instance).
    export_columns: Sequence[Column] = ()

    search_blurb: str = ""
    #: Optional amber caveat shown above the search form (data-coverage warnings).
    search_notice: str = ""

    #: Search fields that count as "meaningful" for a bulk CSV export.
    export_text_filters: Sequence[str] = ()
    export_zip_filter: str | None = None
    #: Whether this county can export the full search result set to CSV.
    supports_search_export: bool = True
    #: The word before "Value" that says what this county's assessed value is in the assessment
    #: history. "Market" where it is market value.
    history_value_kind: str = "Assessed"
    #: What that kind leaves unsaid, such as "after any cap". Shown in brackets beside it.
    history_value_note: str = ""
    #: Whether comparable/report pages show the search context's dataset notice too.
    dataset_notice_on_property_pages: bool = False

    def url_name(self, view: str) -> str:
        """Reverse-able URL name for one of this county's pages."""
        return f"{self.url_name_prefix}{view}"

    @property
    def csv_columns(self) -> Sequence[Column]:
        return self.export_columns or self.search_columns


# --------------------------------------------------------------------------- capabilities


@dataclass(frozen=True)
class PropertyCapabilities:
    """Declared capabilities and unavailability reasons for one property key."""

    search_ready: bool = True
    comparable_ready: bool = True
    report_ready: bool = True
    tax_impact_ready: bool = True
    reasons: Mapping[str, str] = field(default_factory=dict)
    #: Each tax reason by itself, for a county that can give several. ``reasons`` joins them.
    tax_reasons: tuple[str, ...] = ()

    def reason_for(self, capability: str) -> str | None:
        return self.reasons.get(capability)


# --------------------------------------------------------------------------- adapter


class CountyAdapter(ABC):
    """What a county app implements to get the shared pages.

    Implementations translate between their own models and the neutral records
    above. They do no presentation work beyond that — equity maths, charts,
    recommendations, CSV, and PDF all live in the shared layer so every county
    produces the same analysis from the same inputs.
    """

    #: How this county's pages are labelled and columned.
    profile: CountyProfile

    # -- search ------------------------------------------------------------

    @abstractmethod
    def search_queryset(self, params: Mapping[str, str]):
        """Ordered queryset for the search form's ``params`` (already stripped).

        Always a real queryset, even when there is nothing to search — return
        an empty one (``.none()``) rather than ``None`` so callers can hand it
        straight to ``Paginator``/slicing without a presence check.
        """

    @abstractmethod
    def search_rows(self, records: Sequence[Any]) -> list[dict[str, Any]]:
        """Turn ``search_queryset`` records, a page or a part of an export, into template rows.

        Each row's keys must cover ``profile.search_columns``. Rows may also
        carry ``similar_url`` and ``protest_url``; omit or set to ``None`` when
        a property lacks the data those pages need.
        """

    def search_context(self, params: Mapping[str, str]) -> dict[str, Any]:
        """Extra context for the search page (e.g. the active tax year)."""
        return {}

    # -- subject and comparables -------------------------------------------

    @abstractmethod
    def get_subject(self, key: str) -> Subject | None:
        """The property identified by ``key``.

        ``None`` when the property does not exist or is not eligible: a county may
        hold a record it will not expose to the shared pages.
        """

    @abstractmethod
    def find_comps(
        self,
        key: str,
        *,
        max_distance_miles: float,
        max_results: int,
        min_score: float,
    ) -> list[Comp]:
        """Comparable properties for ``key``, best match first."""

    def find_closest_comps(
        self, key: str, *, max_distance_miles: float, max_results: int
    ) -> list[Comp]:
        """The best matches for ``key`` whatever they score, best match first.

        The comparables page asks for them when ``find_comps`` finds none; a report never does. A
        county whose search leaves homes out before it scores them may let them in here.
        """
        return self.find_comps(
            key, max_distance_miles=max_distance_miles, max_results=max_results, min_score=0.0
        )

    # -- optional enrichment ------------------------------------------------

    def assessment_history(self, key: str, limit: int = 5) -> list[dict[str, Any]]:
        """Per-year assessed values, newest first. Empty when the county has none.

        A county that records why a year has no value sets ``coverage_status`` on each row:
        ``available``, ``unavailable`` or ``not_yet_assessed``.
        """
        return []

    def tax_impact(
        self,
        subject: Subject,
        capabilities: PropertyCapabilities,
        median_assessed_value: Decimal | None,
    ):
        """Estimated tax impact, or ``None`` when the county cannot compute one.

        ``subject`` and ``capabilities`` are of the same home, as ``get_subject`` and
        ``capabilities`` gave them. For a home that is not tax-impact-ready, the county returns an
        unavailable tax impact with its reasons. The dossier reports ``None`` as an unavailable
        tax impact with a reason.
        """
        return None

    # -- capabilities ---------------------------------------------------------

    @abstractmethod
    def capabilities(self, key: str) -> PropertyCapabilities:
        """Declared capabilities and unavailability reasons for one county record.

        The one way shared code asks whether a property can search, compare,
        report or price tax, and why not.
        """
