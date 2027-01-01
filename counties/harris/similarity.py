"""
Similarity search algorithm for finding comparable properties.
Uses location (lat/long), size, age, and features to find similar properties.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

from django.db.models import Q

from counties.common.similarity_math import (
    AGE_CURVE,
    BATHROOMS_CURVE,
    BEDROOMS_CURVE,
    LAND_SIZE_CURVE,
    LIVING_AREA_CURVE,
    STORIES_CURVE,
    categorical_similarity,
    component,
    difference_similarity,
    distance_similarity,
    nearby_properties,
    normalized_code,
    percentage_similarity,
    ranked_code_similarity,
    score_from_components,
)

from .models import BuildingDetail, ExtraFeature, PropertyRecord

QUALITY_RANK = {"X": 7, "A": 6, "B": 5, "C": 4, "D": 3, "E": 2, "F": 1}

# HCAD's words for the physical condition of a building.
CONDITION_RANK = {
    "EXCELLENT": 8,
    "VERY GOOD": 7,
    "GOOD": 6,
    "AVERAGE": 5,
    "FAIR": 4,
    "POOR": 3,
    "VERY POOR": 2,
    "UNSOUND": 1,
}

RESIDENTIAL_WEIGHTS = {
    "living_area": 24.0,
    "land_size": 10.0,
    "bedrooms": 14.0,
    "bathrooms": 12.0,
    "quality": 10.0,
    "condition": 6.0,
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

#: The living-area window: a candidate's area as a share of the subject's, both ends included.
MIN_AREA_SHARE = Decimal("0.5")
MAX_AREA_SHARE = Decimal("1.5")

COMPONENT_LABELS = {
    "living_area": "Living Area",
    "land_size": "Land Size",
    "bedrooms": "Bedrooms",
    "bathrooms": "Bathrooms",
    "quality": "Quality",
    "condition": "Condition",
    "age": "Age",
    "stories": "Stories",
    "building_character": "Building Type",
    "features": "Features",
    "distance": "Distance",
}


def home_area(prop: PropertyRecord, building: BuildingDetail | None) -> Decimal | None:
    """The area of all the home's buildings, because HCAD's value covers all of them.

    ``building`` is the first active one. Its heated area stands in when HCAD has no total.
    """
    return prop.building_area or (building.heat_area if building else None) or None


def _condition_similarity(target_code: object, candidate_code: object) -> float | None:
    # Two equal codes are identical to the shared function, ranked or not.
    if normalized_code(target_code) not in CONDITION_RANK:
        return None
    return ranked_code_similarity(target_code, candidate_code, CONDITION_RANK)


def _building_character_similarity(
    target_building: "BuildingDetail",
    candidate_building: "BuildingDetail",
) -> float | None:
    for attr_name in ("building_style", "building_type", "building_class"):
        similarity = categorical_similarity(
            getattr(target_building, attr_name, None),
            getattr(candidate_building, attr_name, None),
        )
        if similarity is not None:
            return similarity

    return None


def _effective_year(building: Optional["BuildingDetail"]) -> int | None:
    if building is None:
        return None

    for attr_name in ("effective_year", "year_remodeled", "year_built"):
        value = getattr(building, attr_name, None)
        if value:
            return int(value)

    return None


def _feature_similarity(
    target_features: list[ExtraFeature] | None,
    candidate_features: list[ExtraFeature] | None,
) -> float | None:
    if target_features is None or candidate_features is None:
        return None

    target_codes = {f.feature_code for f in target_features if f.feature_code}
    candidate_codes = {f.feature_code for f in candidate_features if f.feature_code}

    if not target_codes and not candidate_codes:
        return None

    union = len(target_codes | candidate_codes)
    if union == 0:
        return None

    intersection = len(target_codes & candidate_codes)
    return intersection / union


def calculate_similarity_details(
    target_prop: PropertyRecord,
    candidate_prop: PropertyRecord,
    target_building: BuildingDetail | None = None,
    candidate_building: BuildingDetail | None = None,
    target_features: list[ExtraFeature] | None = None,
    candidate_features: list[ExtraFeature] | None = None,
    distance: float = 0.0,
    max_distance_miles: float = 10.0,
) -> dict[str, object]:
    """Calculate an explainable similarity score and component breakdown."""
    components: list[dict[str, object]] = []
    is_land_only = target_building is None and candidate_building is None

    if not is_land_only and target_building and candidate_building:
        components.extend(
            [
                component(
                    "living_area",
                    RESIDENTIAL_WEIGHTS["living_area"],
                    percentage_similarity(
                        home_area(target_prop, target_building),
                        home_area(candidate_prop, candidate_building),
                        LIVING_AREA_CURVE,
                    ),
                    labels=COMPONENT_LABELS,
                ),
                component(
                    "bedrooms",
                    RESIDENTIAL_WEIGHTS["bedrooms"],
                    difference_similarity(
                        target_building.bedrooms,
                        candidate_building.bedrooms,
                        BEDROOMS_CURVE,
                    ),
                    labels=COMPONENT_LABELS,
                ),
                component(
                    "bathrooms",
                    RESIDENTIAL_WEIGHTS["bathrooms"],
                    difference_similarity(
                        target_building.bathrooms,
                        candidate_building.bathrooms,
                        BATHROOMS_CURVE,
                    ),
                    labels=COMPONENT_LABELS,
                ),
                component(
                    "quality",
                    RESIDENTIAL_WEIGHTS["quality"],
                    ranked_code_similarity(
                        target_building.quality_code,
                        candidate_building.quality_code,
                        QUALITY_RANK,
                    ),
                    labels=COMPONENT_LABELS,
                ),
                component(
                    "condition",
                    RESIDENTIAL_WEIGHTS["condition"],
                    _condition_similarity(
                        target_building.condition_code,
                        candidate_building.condition_code,
                    ),
                    labels=COMPONENT_LABELS,
                ),
                component(
                    "age",
                    RESIDENTIAL_WEIGHTS["age"],
                    difference_similarity(
                        _effective_year(target_building),
                        _effective_year(candidate_building),
                        AGE_CURVE,
                    ),
                    labels=COMPONENT_LABELS,
                ),
                component(
                    "stories",
                    RESIDENTIAL_WEIGHTS["stories"],
                    difference_similarity(
                        target_building.stories,
                        candidate_building.stories,
                        STORIES_CURVE,
                    ),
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

    land_weight = (
        LAND_ONLY_WEIGHTS["land_size"] if is_land_only else RESIDENTIAL_WEIGHTS["land_size"]
    )
    feature_weight = (
        LAND_ONLY_WEIGHTS["features"] if is_land_only else RESIDENTIAL_WEIGHTS["features"]
    )
    distance_weight = (
        LAND_ONLY_WEIGHTS["distance"] if is_land_only else RESIDENTIAL_WEIGHTS["distance"]
    )

    components.extend(
        [
            component(
                "land_size",
                land_weight,
                percentage_similarity(
                    target_prop.land_area,
                    candidate_prop.land_area,
                    LAND_SIZE_CURVE,
                ),
                labels=COMPONENT_LABELS,
            ),
            component(
                "features",
                feature_weight,
                _feature_similarity(target_features, candidate_features),
                labels=COMPONENT_LABELS,
            ),
            component(
                "distance",
                distance_weight,
                distance_similarity(distance, max_distance_miles),
                labels=COMPONENT_LABELS,
            ),
        ]
    )

    return score_from_components(components, is_land_only=is_land_only)


@dataclass(frozen=True)
class _Target:
    """The home that the search starts from, with the facts it is compared by."""

    record: PropertyRecord
    building: BuildingDetail | None
    features: list[ExtraFeature]
    #: ``None`` also without an active building. Then there is no window, and any home is scored.
    area: Decimal | None

    @property
    def window(self) -> tuple[Decimal, Decimal] | None:
        if self.area is None:
            return None
        return self.area * MIN_AREA_SHARE, self.area * MAX_AREA_SHARE


def _load_target(account_number: str) -> _Target | None:
    """The home to search around, or ``None`` when it is unknown or has no coordinates."""
    record = PropertyRecord.objects.queryable().filter(account_number=account_number).first()
    if not record or not record.latitude or not record.longitude:
        return None

    building = record.buildings.filter(is_active=True).first()  # type: ignore[attr-defined]
    features = list(record.extra_features.filter(is_active=True))  # type: ignore[attr-defined]
    area = home_area(record, building) if building else None
    return _Target(record, building, features, area)


def find_similar_properties(
    account_number: str,
    max_distance_miles: float = 10.0,
    max_results: int = 50,
    min_score: float = 30.0,
) -> list[dict]:
    """
    Find properties similar to the given account number.
    Optimized to perform distance calculation in the database.
    """
    target = _load_target(account_number)
    if target is None:
        return []
    return _ranked_matches(target, target.window, max_distance_miles, min_score)[:max_results]


def find_closest_properties(
    account_number: str, max_distance_miles: float = 10.0, max_results: int = 50
) -> list[dict]:
    """The best matches whatever they score, for when ``find_similar_properties`` finds none.

    Homes outside the living-area window come in only when the window holds no home at all. The
    report must not use this: a home of twice the size can score above its minimum (#558).
    """
    target = _load_target(account_number)
    if target is None:
        return []
    matches = _ranked_matches(target, target.window, max_distance_miles, 0.0)
    if not matches and target.window:
        matches = _ranked_matches(target, None, max_distance_miles, 0.0)
    return matches[:max_results]


def _ranked_matches(
    target: _Target,
    window: tuple[Decimal, Decimal] | None,
    max_distance_miles: float,
    min_score: float,
) -> list[dict]:
    """Every home in the radius and the area window that reaches ``min_score``, best first."""
    # Harris pre-filters; the shared search adds the radius, order and cap.
    candidates = PropertyRecord.objects.queryable().exclude(
        account_number=target.record.account_number
    )
    if window:
        # A candidate without a total stays in here: the loop below judges it by its first
        # building. Reading the building table in this query made some searches slow (#558).
        candidates = candidates.filter(
            Q(building_area__range=window) | Q(building_area__isnull=True) | Q(building_area=0)
        )

    candidate_list = nearby_properties(
        candidates,
        latitude=float(target.record.latitude),
        longitude=float(target.record.longitude),
        max_distance_miles=max_distance_miles,
    )

    if not candidate_list:
        return []

    # Process candidates
    results = []

    # Fetch related data efficiently
    candidate_accts = [c.account_number for c in candidate_list]

    buildings_map: dict[str, BuildingDetail] = {}
    for b in BuildingDetail.objects.filter(
        account_number__in=candidate_accts, is_active=True
    ).order_by("id"):
        buildings_map.setdefault(b.account_number, b)

    # Bulk fetch features
    from collections import defaultdict

    features_map = defaultdict(list)
    for f in ExtraFeature.objects.filter(account_number__in=candidate_accts, is_active=True):
        features_map[f.account_number].append(f)

    # Calculate scores
    for candidate in candidate_list:
        dist = getattr(candidate, "distance", 0.0)

        c_building = buildings_map.get(candidate.account_number)
        c_features = features_map.get(candidate.account_number, [])

        c_area = home_area(candidate, c_building)
        if target.area is not None and (c_building is None or c_area is None):
            continue
        if window and c_area is not None and not window[0] <= c_area <= window[1]:
            continue

        details = calculate_similarity_details(
            target.record,
            candidate,
            target.building,
            c_building,
            target.features,
            c_features,
            dist,
            max_distance_miles=max_distance_miles,
        )
        score = float(details["score"])

        if score >= min_score:
            results.append(
                {
                    "property": candidate,
                    "building": c_building,
                    "features": c_features,
                    "distance": round(dist, 2),
                    "similarity_score": score,
                    "score_breakdown": details["components"],
                }
            )

    # Rank by score (then distance) before truncating to max_results, so the
    # candidates that get cut are the weakest matches, not just the farthest
    # ones the bounding-box query happened to enumerate first. This ordering
    # is for *selecting* the top N, not for how they're displayed — the
    # shared web layer's ``sort_comps_for_display`` owns final page order.
    results.sort(
        key=lambda x: (
            -x["similarity_score"],
            x["distance"],
            x["property"].account_number,
        )
    )
    return results


def format_feature_list(features: list[ExtraFeature], max_features: int = 10) -> str:
    """
    Format a list of features into a readable string using feature descriptions.

    Returns:
        Comma-separated list like "Reinforced Concrete Pool, Frame Detached Garage". When there
        are more kinds than ``max_features``, it ends with how many are left out: "+2 more".
    """
    # Group features by description and count them
    feature_counts = {}
    for feature in features:
        desc = feature.feature_description or feature.feature_code or "Unknown"
        feature_counts[desc] = feature_counts.get(desc, 0) + 1

    # Format as readable list
    items = []
    shown = sorted(feature_counts.items())[:max_features]
    for desc, count in shown:
        if count > 1:
            items.append(f"{desc} ({count})")
        else:
            items.append(desc)
    omitted = len(feature_counts) - len(shown)
    if omitted:
        items.append(f"+{omitted} more")

    return ", ".join(items) if items else "None"
