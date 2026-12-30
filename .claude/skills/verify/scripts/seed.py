# Verification seed data, run inside `manage.py shell` by compose.verify.yml.
# Reuses the similarity golden-test neighbourhoods and Brazoria's page-test homes, so the
# instance has a subject with ranked comparables in each county. Seeds only an empty database.
from counties.brazoria.tests.test_pages import SUBJECT as BRAZORIA_SUBJECT
from counties.brazoria.tests.test_pages import seed_neighbourhood
from counties.common.tests.similarity_scenarios import (
    build_brazos_residential_scenario,
    build_harris_residential_scenario,
)
from counties.harris.models import PropertyRecord

if PropertyRecord.objects.exists():
    print("verify-seed: database already seeded")
else:
    harris = build_harris_residential_scenario()
    brazos = build_brazos_residential_scenario()
    seed_neighbourhood()
    print(
        f"verify-seed: harris subject {harris}, brazos subject {brazos}, "
        f"brazoria subject {BRAZORIA_SUBJECT}"
    )
