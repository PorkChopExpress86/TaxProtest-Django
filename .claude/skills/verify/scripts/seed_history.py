# Opt-in assessment history for the two seeded subjects, run inside `manage.py shell` by
# `verify.sh seed-history`. The default seed leaves history out, so that the "unavailable"
# notices and the Brazos history import recipe have a clean start. Rerunning it restores
# these rows.
from counties.brazos.models import (
    BrazosHistoricalCoverage,
    HistoricalCoverageFailure,
    HistoricalCoverageStatus,
)
from counties.common.tax_models import AssessmentHistory

# The latest year matches each subject's seeded assessed value.
HISTORY = [
    # county, account, year, assessed value, homestead cap flag
    ("harris", "HT0000000001", 2025, 350000, "Y"),  # +16.67%, over the 10% homestead cap
    ("harris", "HT0000000001", 2024, 300000, "N"),  # +7.14%, within the 20% circuit breaker
    ("harris", "HT0000000001", 2023, 280000, "N"),  # no cap in force yet
    ("brazos", "BT0000000001", 2025, 300000, ""),
    ("brazos", "BT0000000001", 2024, 280000, ""),
]
for county, account, year, value, cap_account in HISTORY:
    AssessmentHistory.objects.update_or_create(
        county=county,
        account_number=account,
        tax_year=year,
        defaults={
            "assessed_value": value,
            "appraised_value": value,
            "market_value": 400000,
            "cap_account": cap_account,
        },
    )

# Two unavailable Brazos years, with different reasons. 2021 has no record, so it reads "Not yet assessed".
COVERAGE = [
    (2025, HistoricalCoverageStatus.AVAILABLE, ""),
    (2024, HistoricalCoverageStatus.AVAILABLE, ""),
    (
        2023,
        HistoricalCoverageStatus.UNAVAILABLE,
        HistoricalCoverageFailure.ENTITY_INFO_PREFLIGHT_FAILED,
    ),
    (2022, HistoricalCoverageStatus.UNAVAILABLE, HistoricalCoverageFailure.SOURCE_UNAVAILABLE),
]
for year, status, failure_category in COVERAGE:
    BrazosHistoricalCoverage.objects.update_or_create(
        tax_year=year, defaults={"status": status, "failure_category": failure_category}
    )

print("verify-seed-history: Harris 2023-2025, Brazos 2022-2025")
