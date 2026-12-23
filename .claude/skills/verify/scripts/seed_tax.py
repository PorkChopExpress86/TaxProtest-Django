# Opt-in tax inputs for the seeded Harris subject, run inside `manage.py shell` by
# `verify.sh seed-tax [<market> <taxed> <unit value>...]`. The default seed leaves them out, so
# that the "unavailable" tax notice has a clean start. Each run replaces the last one's rows.
import os
from decimal import Decimal

from counties.common.tax_models import PropertyJurisdictionExemption, TaxUnitRate
from counties.harris.models import PropertyRecord
from counties.harris.readiness import published_year
from counties.harris.tests.test_readiness import publish_year

ACCOUNT = "HT0000000001"
YEAR = 2025  # The latest year seed-history gives this subject.
RATE = Decimal("0.01")

market, taxed, *units = (Decimal(value) for value in os.environ["VERIFY_TAX_VALUES"].split())

if published_year() is None:
    publish_year(YEAR)
PropertyRecord.objects.filter(account_number=ACCOUNT).update(assessed_value=market, value=taxed)
rows = {"county": "harris", "tax_year": YEAR}
TaxUnitRate.objects.filter(**rows).delete()
PropertyJurisdictionExemption.objects.filter(**rows, account_number=ACCOUNT).delete()
for number, value in enumerate(units, start=1):
    unit = {"tax_unit_code": f"U{number}", "tax_unit_name": f"Unit {number}"}
    TaxUnitRate.objects.create(**rows, **unit, adopted_rate=RATE)
    PropertyJurisdictionExemption.objects.create(
        **rows, **unit, account_number=ACCOUNT, taxable_value=value
    )

print(
    f"verify-seed-tax: {ACCOUNT} {YEAR}, market {market}, taxed {taxed}, units "
    f"{', '.join(map(str, units))}"
)
