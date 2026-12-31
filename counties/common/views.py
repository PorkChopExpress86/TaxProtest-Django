"""The three property pages, rendered identically for every county.

Each view takes a :class:`~counties.common.contracts.CountyAdapter`, asks it for
neutral records, and does all analysis and presentation here.
``county_urlpatterns`` in :mod:`counties.common.urls` binds an adapter to these.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import nullcontext
from functools import wraps
from typing import Any

from django.core.paginator import Paginator
from django.db import connection, transaction
from django.http import Http404, HttpResponse, HttpResponseBadRequest
from django.shortcuts import render
from django.urls import reverse

from counties.common.analysis import (
    PROTEST_MAX_MIN_SCORE,
    PROTEST_MIN_MIN_SCORE,
    SIMILAR_FORM_DISTANCES,
    SIMILAR_FORM_MAX_RESULTS,
    SIMILAR_FORM_MIN_SCORES,
    ComparablesDossierOutcome,
    DossierStatus,
    ProtestDossierOutcome,
    ProtestEvidenceDossier,
    build_comparables_dossier,
    build_protest_dossier,
    clamped_float,
)
from counties.common.contracts import Comp, CountyAdapter, Subject
from counties.common.exports import (
    EXPORT_CSV_MAX_ROWS,
    EXPORT_CSV_PART_ROWS,
    EXPORT_MIN_TEXT_FILTER_LENGTH,
    ExportDocument,
    has_meaningful_export_filter,
    render_protest_csv,
    render_protest_pdf,
    render_search_csv,
)
from counties.common.publication_lock import published_read, snapshot_read_cache
from counties.common.templatetags.countyfmt import exact_number


def consistent_published_read(view):
    """Keep all county queries in a shared response on one database snapshot."""

    @wraps(view)
    def wrapped(*args, **kwargs):
        outer = not connection.in_atomic_block
        # Publication exchanges whole tables, which a snapshot alone does not isolate.
        with (
            published_read() if outer else nullcontext(),
            transaction.atomic(),
            snapshot_read_cache(),
        ):
            if outer and connection.vendor == "postgresql":
                with connection.cursor() as cursor:
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            response = view(*args, **kwargs)
            if hasattr(response, "render"):
                response.render()
            return response

    return wrapped


def refuse_null_characters(view):
    """Answer 400 to a NUL character in the path or in a query or form value.

    PostgreSQL's driver raises on text that holds one. This answers before anything reads the
    database, and checks a value also where no query uses it. Of a repeated parameter it checks
    the last value only, the one the views read.
    """

    @wraps(view)
    def wrapped(request, *args, **kwargs):
        sent = (request.path_info, *request.GET.values(), *request.POST.values())
        if any("\0" in text for text in sent):
            return HttpResponseBadRequest("The request contains a NUL character (%00).")
        return view(request, *args, **kwargs)

    return wrapped


RESULTS_PER_PAGE = 200


def _form_params(adapter: CountyAdapter, source: Mapping[str, str]) -> dict[str, str]:
    params = {
        field.name: str(source.get(field.name, "")).strip()
        for field in adapter.profile.search_fields
    }
    params["sort"] = source.get("sort", _default_sort(adapter))
    params["dir"] = source.get("dir", "asc")
    return params


def _default_sort(adapter: CountyAdapter) -> str:
    for column in adapter.profile.search_columns:
        if column.sort_key:
            return column.sort_key
    return ""


def _county_url(adapter: CountyAdapter, view: str, *args) -> str:
    return reverse(adapter.profile.url_name(view), args=args)


# --------------------------------------------------------------------------- dossier outcomes
# Where a dossier outcome becomes an HTTP status, so a status-code change is made once:
# not found is a 404 on every route; unavailable is a normal page for the two pages (rendered
# by each page view, as each has its own template) and a 400 with the reason for the downloads.


def _raise_if_not_found(outcome: ComparablesDossierOutcome | ProtestDossierOutcome) -> None:
    if outcome.status == DossierStatus.NOT_FOUND:
        raise Http404("Property not found")


def _download(
    outcome: ProtestDossierOutcome,
    render_document: Callable[[ProtestEvidenceDossier], ExportDocument],
) -> HttpResponse:
    """A CSV or PDF response for a protest outcome: 404 when not found, 400 when unavailable."""
    _raise_if_not_found(outcome)
    if not outcome.is_ready:
        return HttpResponseBadRequest(outcome.error)
    dossier = outcome.dossier
    assert dossier is not None
    return render_document(dossier).to_response()


# --------------------------------------------------------------------------- search


def index(request, *, adapter: CountyAdapter):
    """Property search: the county's own form fields over its own records."""
    profile = adapter.profile
    # From the address whatever the method is, because the page's links are built from it.
    params = _form_params(adapter, request.GET)

    filters_applied = any(params[field.name] for field in profile.search_fields)

    results: list[dict[str, Any]] = []
    page_obj = None
    if filters_applied:
        queryset = adapter.search_queryset(params)
        page_obj = Paginator(queryset, RESULTS_PER_PAGE).get_page(request.GET.get("page", "1"))
        results = adapter.search_rows(list(page_obj.object_list))

    page_query = request.GET.copy()
    page_query.pop("page", None)
    sort_query_params = page_query.copy()
    sort_query_params.pop("sort", None)
    sort_query_params.pop("dir", None)

    export_is_accepted = has_meaningful_export_filter(profile, params)
    context = {
        "county": profile,
        "results": results,
        "columns": profile.search_columns,
        "page_obj": page_obj,
        "export_is_accepted": export_is_accepted,
        "export_min_text_length": EXPORT_MIN_TEXT_FILTER_LENGTH,
        "export_limit": EXPORT_CSV_MAX_ROWS,
        # A search that the export refuses gets no file at all, so nothing is said about a cut one.
        "export_is_cut": page_obj is not None
        and page_obj.paginator.count > EXPORT_CSV_MAX_ROWS
        and export_is_accepted,
        "base_query": page_query.urlencode(),
        "sort_query": sort_query_params.urlencode(),
        "form_values": params,
        "filters_applied": filters_applied,
        "sort": params["sort"],
        "dir": params["dir"],
        "export_url": (
            _county_url(adapter, "export_csv") if profile.supports_search_export else None
        ),
    }
    context.update(adapter.search_context(params))
    return render(request, "counties/index.html", context)


def _export_rows(adapter: CountyAdapter, params: Mapping[str, str]) -> Iterator[dict[str, Any]]:
    """The first ``EXPORT_CSV_MAX_ROWS`` search rows in the page's order, read in parts.

    All records with their buildings and features at once take hundreds of megabytes. One query
    fixes the keys and their order: a query per part could repeat or skip records that sort alike.
    """
    queryset = adapter.search_queryset(params)
    keys = list(queryset.values_list("pk", flat=True)[:EXPORT_CSV_MAX_ROWS])
    for start in range(0, len(keys), EXPORT_CSV_PART_ROWS):
        part = keys[start : start + EXPORT_CSV_PART_ROWS]
        records = queryset.order_by().in_bulk(part)
        yield from adapter.search_rows([records[key] for key in part])


def export_csv(request, *, adapter: CountyAdapter):
    """Bulk CSV of the search results, gated behind a meaningful filter."""
    profile = adapter.profile
    if not profile.supports_search_export:
        raise Http404("This county does not support search exports.")

    params = _form_params(adapter, request.GET)
    if not has_meaningful_export_filter(profile, params):
        return HttpResponseBadRequest(
            "Export requires meaningful search criteria: a 5-digit ZIP code or at least "
            f"{EXPORT_MIN_TEXT_FILTER_LENGTH} non-space characters in a text filter."
        )

    return render_search_csv(profile.csv_columns, _export_rows(adapter, params)).to_response()


# --------------------------------------------------------------------------- comparables


def _setting_options(
    presets: Sequence[float], current: float, unit: str
) -> list[dict[str, str | bool]]:
    """The options of one search setting: its presets, and the page's own value if it is another."""
    return [
        {
            "value": exact_number(number),
            "label": f"{number:g}{unit.removesuffix('s') if number == 1 else unit}",
            "selected": number == current,
        }
        for number in sorted({*presets, current})
    ]


def similar_properties(request, key, *, adapter: CountyAdapter):
    """Comparables ranked by similarity, with a protest recommendation."""
    profile = adapter.profile
    outcome = build_comparables_dossier(
        adapter,
        key,
        max_distance=request.GET.get("max_distance"),
        max_results=request.GET.get("max_results"),
        min_score=request.GET.get("min_score"),
    )
    _raise_if_not_found(outcome)
    dataset_notice = (
        adapter.search_context({}).get("dataset_notice", "")
        if profile.dataset_notice_on_property_pages
        else ""
    )
    if not outcome.is_ready:
        return render(
            request,
            "counties/similar_properties.html",
            {
                "county": profile,
                "subject": outcome.subject,
                "error": outcome.error,
                "subject_key": key,
                "dataset_notice": dataset_notice,
            },
        )
    dossier = outcome.dossier
    assert dossier is not None

    context = {
        "county": profile,
        "subject": dossier.subject,
        "comps": dossier.comps,
        "closest_matches_notice": dossier.closest_matches_notice,
        "columns": profile.comp_columns,
        "subject_percentile": dossier.subject_percentile,
        "assessment_history": dossier.history,
        "history_notice": dossier.history_notice,
        "assessment_history_chart": dossier.assessment_history_chart,
        "recommendation": dossier.recommendation,
        "max_distance": dossier.max_distance,
        "max_results": dossier.max_results,
        "min_score": dossier.min_score,
        "distance_options": _setting_options(
            SIMILAR_FORM_DISTANCES, dossier.max_distance, " miles"
        ),
        "score_options": _setting_options(SIMILAR_FORM_MIN_SCORES, dossier.min_score, "+"),
        "result_options": _setting_options(
            SIMILAR_FORM_MAX_RESULTS, dossier.max_results, " results"
        ),
        "can_widen_radius": dossier.can_widen_radius,
        "can_lower_score": dossier.can_lower_score,
        "search_url": _county_url(adapter, "index"),
        "protest_url": _county_url(adapter, "protest_analysis", dossier.subject.key),
        "dataset_notice": dataset_notice,
    }
    return render(request, "counties/similar_properties.html", context)


# --------------------------------------------------------------------------- protest report


def protest_analysis(request, key, *, adapter: CountyAdapter):
    """ARB evidence report: equity comparison, tax impact, comparable table."""
    profile = adapter.profile
    outcome = build_protest_dossier(adapter, key, min_score=request.GET.get("min_score"))
    _raise_if_not_found(outcome)
    dataset_notice = (
        adapter.search_context({}).get("dataset_notice", "")
        if profile.dataset_notice_on_property_pages
        else ""
    )
    if not outcome.is_ready:
        return render(
            request,
            "counties/protest_analysis.html",
            {
                "county": profile,
                "subject": outcome.subject,
                "error": outcome.error,
                "subject_key": key,
                "dataset_notice": dataset_notice,
            },
        )
    dossier = outcome.dossier
    assert dossier is not None

    context = {
        "county": profile,
        "subject": dossier.subject,
        "comps": dossier.comps,
        "comp_rows": dossier.comp_rows,
        "comparable_count": dossier.comparable_count,
        "columns": profile.comp_columns,
        "equity": dossier.equity,
        "assessment_history": dossier.history,
        "history_notice": dossier.history_notice,
        "assessment_history_chart": dossier.assessment_history_chart,
        "ppsf_distribution_chart": dossier.ppsf_distribution_chart,
        "tax_impact": dossier.tax_impact,
        "tax_totals_notice": dossier.tax_totals_notice,
        "cap_explanation": dossier.cap_explanation,
        "comparable_shortfall": dossier.comparable_shortfall,
        "min_score": dossier.min_score,
        "can_lower_score": dossier.can_lower_score,
        "min_score_floor": int(PROTEST_MIN_MIN_SCORE),
        "min_score_ceiling": int(PROTEST_MAX_MIN_SCORE),
        "back_url": _county_url(adapter, "similar_properties", dossier.subject.key),
        "back_label": "Back to Similar Properties",
        "export_url": _county_url(adapter, "protest_analysis_export", dossier.subject.key),
        "pdf_url": _county_url(adapter, "protest_analysis_pdf", dossier.subject.key),
        "dataset_notice": dataset_notice,
    }
    return render(request, "counties/protest_analysis.html", context)


def protest_analysis_export(request, key, *, adapter: CountyAdapter):
    """CSV of the report's comparable table plus its tax-impact totals."""
    outcome = build_protest_dossier(adapter, key, min_score=request.GET.get("min_score"))
    return _download(outcome, render_protest_csv)


def protest_analysis_pdf(request, key, *, adapter: CountyAdapter):
    """Printable evidence report."""
    outcome = build_protest_dossier(adapter, key, min_score=request.GET.get("min_score"))
    return _download(outcome, lambda dossier: render_protest_pdf(adapter.profile, dossier))


__all__ = [
    "Comp",
    "Subject",
    "clamped_float",
    "consistent_published_read",
    "export_csv",
    "index",
    "protest_analysis",
    "protest_analysis_export",
    "protest_analysis_pdf",
    "refuse_null_characters",
    "similar_properties",
]
