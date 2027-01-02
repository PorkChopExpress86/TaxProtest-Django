"""Bind a county adapter to the shared views and produce its URL patterns."""

from __future__ import annotations

from functools import partial

from django.urls import path

from counties.common import views
from counties.common.contracts import CountyAdapter
from counties.common.views import consistent_published_read, refuse_null_characters
from taxprotest.request_limits import limit_requests

#: (view function, path suffix, URL-name suffix). ``<str:key>`` is the county's
#: own property identifier — an HCAD account number, a BCAD prop_id, and so on.
_ROUTES = (
    (views.index, "", "index"),
    (views.export_csv, "export/", "export_csv"),
    (views.similar_properties, "similar/<str:key>/", "similar_properties"),
    (views.protest_analysis, "protest/<str:key>/", "protest_analysis"),
    (views.protest_analysis_export, "protest/<str:key>/export/", "protest_analysis_export"),
    (views.protest_analysis_pdf, "protest/<str:key>/pdf/", "protest_analysis_pdf"),
)

#: The kind of each page, by its URL-name suffix: a visitor has one limit for each kind, for all
#: counties together. The report's files cost what the report does, so they count with it.
_LIMIT_KINDS = {
    "index": "search",
    "export_csv": "export",
    "similar_properties": "report",
    "protest_analysis": "report",
    "protest_analysis_export": "report",
    "protest_analysis_pdf": "report",
}


def county_urlpatterns(adapter: CountyAdapter) -> list:
    """Every shared page for one county, named with that county's prefix.

    Harris mounts at the site root with unprefixed names (``index``,
    ``protest_analysis``); Brazos mounts under ``brazos/`` with ``brazos_``
    names. Both get the identical route set.
    """
    patterns = []
    for view, suffix, name in _ROUTES:
        if name == "export_csv" and not adapter.profile.supports_search_export:
            continue
        # The refusals are the outer ones: they answer before the publication lock is taken.
        served = refuse_null_characters(consistent_published_read(view))
        served = limit_requests(_LIMIT_KINDS[name])(served)
        patterns.append(
            path(
                suffix,
                partial(served, adapter=adapter),
                name=adapter.profile.url_name(name),
            )
        )
    return patterns
