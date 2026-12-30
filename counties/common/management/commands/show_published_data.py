"""Print what each county has published and its tax rates by year, for an operator or agent.

It takes no lock, stores no operation and changes nothing, so it can run during an import. It
prints no account, owner, address or value.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand
from django.db.models import Count

from counties.common.county_registry import registered_slugs, registration_for
from counties.common.import_states import CandidateState
from counties.common.models import ImportCandidate
from counties.common.tax_models import TaxUnitRate


class Command(BaseCommand):
    help = (
        "Print the tax year, outcome and publication day of the data that each county has "
        "published, and the number of its tax rates for each year. It changes nothing."
    )

    def handle(self, *args, **options):
        for county in registered_slugs():
            self.stdout.write(f"{county}: {published_data(county)}")
            self.stdout.write(f"{county} tax rates: {tax_rates(county)}")


def published_data(county: str) -> str:
    # Counties name their facts differently, and only some have an outcome.
    facts = registration_for(county).port.published()
    if all(value is None for value in facts.values()):
        return "nothing recorded as published"
    year = facts.get("tax_year") or facts.get("property_source_year")
    parts = [f"published {year}" if year else "published, year not recorded"]
    if facts.get("outcome"):
        parts.append(facts["outcome"])
    published_at = (
        ImportCandidate.objects.filter(county=county, state=CandidateState.PUBLISHED)
        .values_list("published_at", flat=True)
        .first()
    )
    if published_at:
        parts.append(f"on {published_at:%Y-%m-%d}")
    return ", ".join(parts)


def tax_rates(county: str) -> str:
    years = (
        TaxUnitRate.objects.filter(county=county)
        .values_list("tax_year")
        .annotate(rates=Count("pk"))
        .order_by("-tax_year")
    )
    return ", ".join(f"{year} ({rates})" for year, rates in years) or "none"
