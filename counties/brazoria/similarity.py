"""Similarity search for comparable Brazoria properties.

The pure similarity math (numeric helpers, tuning curves, per-factor
similarity functions, label bands and score assembly) is shared with Harris
in counties/common/similarity_math.py (ADR-0021). This module owns what is
Brazoria-specific: the factor list and weights, the class-code quality tier,
the number of storeys, primary-improvement selection, candidate
pre-filters, and the pair scorer.

Weighting differs from Harris's RESIDENTIAL_WEIGHTS in one structural way:
Brazoria has no confirmed whole-building *condition* rating separate from
*quality* -- the certified class_code digit is
a quality-tier signal (found monotonic with $/sqft in Brazos's export of the
same format, not checked in Brazoria's) but doesn't split into two independent
axes the way Harris's quality_code/condition_code do.
Their weights (10% + 6%) are combined into one 16% "quality" factor here
rather than faking a second, perfectly-correlated component.

"stories" has no numeric field. BCAD's improvement detail has a row of its own
for each storey's main area: "MAIN AREA", "MAIN AREA 2 STORY" and "MAIN AREA 3
STORY". The number is the highest storey that such a row of the primary
improvement names, because a few homes have a row for the second storey only.
Without such a row it is unknown and left out of the score. A detached living
area is no storey of the home.

A property can have multiple improvements, e.g. a detached garage alongside the
main house. improvement_type='R' ("RESIDENTIAL") selects the main structure(s);
among ties, the first (by imp_id) that has a PropertyBuildingCharacteristic row
wins -- a simple deterministic pick for an edge case, not a semantic ranking.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass

from counties.common.similarity_math import (
    AGE_CURVE,
    BATHROOMS_CURVE,
    BEDROOMS_CURVE,
    LAND_SIZE_CURVE,
    LIVING_AREA_CURVE,
    RANK_DIFFERENCE_CURVE,
    STORIES_CURVE,
    categorical_similarity,
    clamp,
    component,
    difference_similarity,
    distance_similarity,
    interpolate_curve,
    nearby_properties,
    normalized_code,
    percentage_similarity,
    score_from_components,
)

from .models import (
    PropertyAccount,
    PropertyBuildingCharacteristic,
    PropertyExtraFeature,
    PropertyImprovement,
    PropertyImprovementDetail,
    PropertyLand,
)

RESIDENTIAL_WEIGHTS = {
    "living_area": 24.0,
    "land_size": 10.0,
    "bedrooms": 14.0,
    "bathrooms": 12.0,
    "quality": 16.0,  # combined quality+condition -- see module docstring
    "age": 8.0,
    "stories": 4.0,
    "building_character": 4.0,
    "features": 4.0,
    "distance": 4.0,
}

LAND_ONLY_WEIGHTS = {
    "land_size": 80.0,
    "features": 10.0,
    "distance": 10.0,
}

COMPONENT_LABELS = {
    "living_area": "Living Area",
    "land_size": "Land Size",
    "bedrooms": "Bedrooms",
    "bathrooms": "Bathrooms",
    "quality": "Quality",
    "age": "Age",
    "stories": "Stories",
    "building_character": "Building Character",
    "features": "Features",
    "distance": "Distance",
}

#: The storey that each whole ``detail_description`` of a main area names.
MAIN_AREA_STOREYS = {"MAIN AREA": 1.0, "MAIN AREA 2 STORY": 2.0, "MAIN AREA 3 STORY": 3.0}

#: The pool, garage or carport that each whole ``detail_description`` names. Commercial ones stay
#: out. "SWIMMING POOL" is mostly commercial in this county.
AMENITIES = {
    "GUNITE POOL": "Pool",
    "REINFORCED CONC POOL": "Pool",
    "FIBERGLASS POOL": "Pool",
    "PLASTIC LINER POOL": "Pool",
    "PRE-FAB POOL": "Pool",
    "BRICK GARAGE": "Garage",
    "FRAME GARAGE": "Garage",
    "DETACHED FRAME GARAGE": "Garage",
    "DETACHED BRICK GARAGE": "Garage",
    "CARPORT": "Carport",
    "COV PATIO/CARPORT (MH)": "Carport",
}

CLASS_CODE_DIGIT_RE = re.compile(r"(\d)")


# ---------------------------------------------------------------- Brazoria-specific helpers


def _quality_digit(class_code: object) -> int | None:
    match = CLASS_CODE_DIGIT_RE.search(normalized_code(class_code))
    return int(match.group(1)) if match else None


def _quality_similarity(target_class_code: object, candidate_class_code: object) -> float | None:
    target_digit = _quality_digit(target_class_code)
    candidate_digit = _quality_digit(candidate_class_code)
    if target_digit is None or candidate_digit is None:
        return None
    return clamp(interpolate_curve(abs(target_digit - candidate_digit), RANK_DIFFERENCE_CURVE))


def _building_character_similarity(
    target_building: PropertyBuildingCharacteristic | None,
    candidate_building: PropertyBuildingCharacteristic | None,
) -> float | None:
    if target_building is None or candidate_building is None:
        return None
    for attr_name in ("exterior_wall", "construction_style", "foundation"):
        similarity = categorical_similarity(
            getattr(target_building, attr_name, None), getattr(candidate_building, attr_name, None)
        )
        if similarity is not None:
            return similarity
    return None


def _feature_similarity(
    target_features: list[PropertyExtraFeature] | None,
    candidate_features: list[PropertyExtraFeature] | None,
    target_amenities: frozenset[str],
    candidate_amenities: frozenset[str],
) -> float | None:
    if target_features is None or candidate_features is None:
        return None
    target_types = {f.feature_type for f in target_features if f.feature_type} | target_amenities
    candidate_types = {
        f.feature_type for f in candidate_features if f.feature_type
    } | candidate_amenities
    if not target_types and not candidate_types:
        return None
    union = len(target_types | candidate_types)
    if union == 0:
        return None
    intersection = len(target_types & candidate_types)
    return intersection / union


def _select_primary_improvement(
    improvements: list[PropertyImprovement],
    characteristics_by_imp: dict[str, PropertyBuildingCharacteristic],
) -> tuple[PropertyImprovement | None, PropertyBuildingCharacteristic | None]:
    """Scoring's primary-improvement rule over one property's 'R' improvements
    (ordered by imp_id) and that property's characteristics rows by imp_id."""
    for improvement in improvements:
        characteristic = characteristics_by_imp.get(improvement.imp_id)
        if characteristic is not None:
            return improvement, characteristic
    return (improvements[0] if improvements else None), None


def primary_improvement(
    prop_id: str, tax_year: int
) -> tuple[PropertyImprovement | None, PropertyBuildingCharacteristic | None]:
    """Pick the residential improvement + its characteristics row that scoring
    uses to represent this property. See module docstring for why 'R'/first-match
    is the tiebreak for properties with multiple improvements.
    Readiness keeps its own primary-improvement rule (ADR-0020)."""
    improvements = list(
        PropertyImprovement.objects.filter(
            prop_id=prop_id, tax_year=tax_year, improvement_type="R"
        ).order_by("imp_id")
    )
    if not improvements:
        return None, None

    characteristics_by_imp = {
        c.imp_id: c
        for c in PropertyBuildingCharacteristic.objects.filter(
            prop_id=prop_id, tax_year=tax_year, imp_id__in=[i.imp_id for i in improvements]
        )
    }
    return _select_primary_improvement(improvements, characteristics_by_imp)


def _effective_year(
    improvement: PropertyImprovement | None, account: PropertyAccount
) -> int | None:
    if improvement is not None and improvement.year_built:
        return int(improvement.year_built)
    if account.year_built:
        return int(account.year_built)
    return None


# ---------------------------------------------------------------- scoring


@dataclass(frozen=True)
class ScoringFacts:
    """Everything pair scoring reads about one property, loaded in bulk."""

    account: PropertyAccount
    improvement: PropertyImprovement | None
    building: PropertyBuildingCharacteristic | None
    features: list[PropertyExtraFeature]
    acreage: float | None
    stories: float | None
    amenities: frozenset[str] = frozenset()


def load_amenities(prop_ids: list[str], tax_year: int) -> dict[str, frozenset[str]]:
    """The amenities of each property that has one, on any of its improvements, in one query."""
    found: dict[str, set[str]] = defaultdict(set)
    for prop_id, description in PropertyImprovementDetail.objects.filter(
        prop_id__in=prop_ids, tax_year=tax_year, detail_description__in=AMENITIES
    ).values_list("prop_id", "detail_description"):
        found[prop_id].add(AMENITIES[description])
    return {prop_id: frozenset(amenities) for prop_id, amenities in found.items()}


def load_scoring_facts(accounts: list[PropertyAccount], tax_year: int) -> dict[str, ScoringFacts]:
    """Load scoring facts for many properties with a fixed number of queries.

    Improvement facts are keyed by (prop_id, imp_id), as PropertyImprovement is."""
    prop_ids = [account.prop_id for account in accounts]

    improvements_by_prop: dict[str, list[PropertyImprovement]] = defaultdict(list)
    for imp in PropertyImprovement.objects.filter(
        prop_id__in=prop_ids, tax_year=tax_year, improvement_type="R"
    ).order_by("imp_id"):
        improvements_by_prop[imp.prop_id].append(imp)

    characteristics_by_prop: dict[str, dict[str, PropertyBuildingCharacteristic]] = defaultdict(
        dict
    )
    for c in PropertyBuildingCharacteristic.objects.filter(prop_id__in=prop_ids, tax_year=tax_year):
        characteristics_by_prop[c.prop_id][c.imp_id] = c

    features_by_prop: dict[str, list[PropertyExtraFeature]] = defaultdict(list)
    for f in PropertyExtraFeature.objects.filter(prop_id__in=prop_ids, tax_year=tax_year):
        features_by_prop[f.prop_id].append(f)

    acreage_by_prop: dict[str, float] = {}
    for land_prop_id, acreage in PropertyLand.objects.filter(
        prop_id__in=prop_ids, tax_year=tax_year
    ).values_list("prop_id", "acreage"):
        if acreage is not None:
            acreage_by_prop[land_prop_id] = acreage_by_prop.get(land_prop_id, 0.0) + float(acreage)

    storeys: dict[tuple[str, str], float] = {}
    for detail_prop_id, imp_id, description in PropertyImprovementDetail.objects.filter(
        prop_id__in=prop_ids, tax_year=tax_year, detail_description__in=MAIN_AREA_STOREYS
    ).values_list("prop_id", "imp_id", "detail_description"):
        key = (detail_prop_id, imp_id)
        storeys[key] = max(storeys.get(key, 0.0), MAIN_AREA_STOREYS[description])

    amenities_by_prop = load_amenities(prop_ids, tax_year)

    facts = {}
    for account in accounts:
        improvement, building = _select_primary_improvement(
            improvements_by_prop.get(account.prop_id, []),
            characteristics_by_prop.get(account.prop_id, {}),
        )
        facts[account.prop_id] = ScoringFacts(
            account=account,
            improvement=improvement,
            building=building,
            amenities=amenities_by_prop.get(account.prop_id, frozenset()),
            features=features_by_prop.get(account.prop_id, []),
            acreage=acreage_by_prop.get(account.prop_id),
            stories=storeys.get((account.prop_id, improvement.imp_id)) if improvement else None,
        )
    return facts


def _has_comparable_facts(facts: ScoringFacts) -> bool:
    """Whether this record has two independent comparison facts, matching readiness."""
    count = 0
    if (facts.account.class_code or "").strip():
        count += 1
    if facts.account.year_built or (facts.improvement and facts.improvement.year_built):
        count += 1
    if facts.building is not None and (
        facts.building.bedrooms is not None or facts.building.bathrooms is not None
    ):
        count += 1
    if facts.acreage and facts.acreage > 0:
        count += 1
    if facts.features:
        count += 1
    return count >= 2


def _residential_mode(facts: ScoringFacts) -> bool:
    return bool(facts.account.living_area and facts.account.living_area > 0) and (
        _has_comparable_facts(facts)
    )


def score_pair(
    target: ScoringFacts,
    candidate: ScoringFacts,
    *,
    distance: float,
    max_distance_miles: float,
) -> dict[str, object]:
    """Explainable similarity score and breakdown for one pair; never queries."""
    components: list[dict[str, object]] = []
    is_land_only = not (_residential_mode(target) and _residential_mode(candidate))
    weights = LAND_ONLY_WEIGHTS if is_land_only else RESIDENTIAL_WEIGHTS
    target_building = target.building
    candidate_building = candidate.building

    if not is_land_only:
        components.extend(
            [
                component(
                    "living_area",
                    RESIDENTIAL_WEIGHTS["living_area"],
                    percentage_similarity(
                        target.account.living_area,
                        candidate.account.living_area,
                        LIVING_AREA_CURVE,
                    ),
                    labels=COMPONENT_LABELS,
                ),
                component(
                    "bedrooms",
                    RESIDENTIAL_WEIGHTS["bedrooms"],
                    difference_similarity(
                        target_building.bedrooms if target_building else None,
                        candidate_building.bedrooms if candidate_building else None,
                        BEDROOMS_CURVE,
                    ),
                    labels=COMPONENT_LABELS,
                ),
                component(
                    "bathrooms",
                    RESIDENTIAL_WEIGHTS["bathrooms"],
                    difference_similarity(
                        target_building.bathrooms if target_building else None,
                        candidate_building.bathrooms if candidate_building else None,
                        BATHROOMS_CURVE,
                    ),
                    labels=COMPONENT_LABELS,
                ),
                component(
                    "quality",
                    RESIDENTIAL_WEIGHTS["quality"],
                    _quality_similarity(target.account.class_code, candidate.account.class_code),
                    labels=COMPONENT_LABELS,
                ),
                component(
                    "age",
                    RESIDENTIAL_WEIGHTS["age"],
                    difference_similarity(
                        _effective_year(target.improvement, target.account),
                        _effective_year(candidate.improvement, candidate.account),
                        AGE_CURVE,
                    ),
                    labels=COMPONENT_LABELS,
                ),
                component(
                    "stories",
                    RESIDENTIAL_WEIGHTS["stories"],
                    difference_similarity(target.stories, candidate.stories, STORIES_CURVE),
                    labels=COMPONENT_LABELS,
                ),
                component(
                    "building_character",
                    RESIDENTIAL_WEIGHTS["building_character"],
                    _building_character_similarity(target_building, candidate_building),
                    labels=COMPONENT_LABELS,
                ),
            ]
        )

    components.extend(
        [
            component(
                "land_size",
                weights["land_size"],
                percentage_similarity(target.acreage, candidate.acreage, LAND_SIZE_CURVE),
                labels=COMPONENT_LABELS,
            ),
            component(
                "features",
                weights["features"],
                _feature_similarity(
                    target.features,
                    candidate.features,
                    # In a land-only comparison they would be nearly the only fact.
                    frozenset() if is_land_only else target.amenities,
                    frozenset() if is_land_only else candidate.amenities,
                ),
                labels=COMPONENT_LABELS,
            ),
            component(
                "distance",
                weights["distance"],
                distance_similarity(distance, max_distance_miles),
                labels=COMPONENT_LABELS,
            ),
        ]
    )

    return score_from_components(components, is_land_only=is_land_only)


def find_similar_properties(
    prop_id: str,
    *,
    tax_year: int,
    max_distance_miles: float = 10.0,
    max_results: int | None = 50,
    min_score: float = 30.0,
) -> list[dict]:
    """Find Brazoria properties similar to the given prop_id.

    Candidates come from the shared nearest-properties search, pre-filtered
    here to the same tax year. Facts for the target and every candidate are
    loaded in bulk, so the query count does not grow with the candidates.

    ``max_results=None`` returns every match, for a caller that still drops some of them."""
    target = PropertyAccount.objects.filter(prop_id=prop_id, tax_year=tax_year).first()
    if not target or not target.latitude or not target.longitude:
        return []

    candidate_list = nearby_properties(
        PropertyAccount.objects.filter(tax_year=tax_year).exclude(prop_id=prop_id),
        latitude=float(target.latitude),
        longitude=float(target.longitude),
        max_distance_miles=max_distance_miles,
    )
    if not candidate_list:
        return []

    facts = load_scoring_facts([target, *candidate_list], tax_year)
    target_facts = facts[target.prop_id]

    results = []
    for candidate in candidate_list:
        dist = getattr(candidate, "distance", 0.0)
        candidate_facts = facts[candidate.prop_id]
        details = score_pair(
            target_facts, candidate_facts, distance=dist, max_distance_miles=max_distance_miles
        )
        score = float(details["score"])

        if score >= min_score:
            results.append(
                {
                    "property": candidate,
                    "building": candidate_facts.building,
                    "features": candidate_facts.features,
                    "amenities": candidate_facts.amenities,
                    "acreage": candidate_facts.acreage,
                    "distance": round(dist, 2),
                    "similarity_score": score,
                    "score_breakdown": details["components"],
                }
            )

    # Rank by score (then distance) before truncating to max_results, so the
    # candidates that get cut are the weakest matches, not just the farthest
    # ones enumerated first. This ordering is for *selecting* the top N, not
    # for how they're displayed — the shared web layer's
    # ``sort_comps_for_display`` owns final page order.
    results.sort(key=lambda x: (-x["similarity_score"], x["distance"], x["property"].prop_id))
    return results[:max_results]
