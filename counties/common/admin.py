from contextvars import ContextVar
from functools import cache
from urllib.parse import urlencode

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db.models import TextField
from django.db.models.functions import Cast
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.loader import render_to_string
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html, format_html_join

from counties.common import tasks
from counties.common.candidate_ports import out_of_date, published_facts
from counties.common.evidence_summary import evidence_summary
from counties.common.import_recovery import has_observed_publication, replay_binding
from counties.common.import_retention import cleanup_sources, source_availability
from counties.common.import_review import (
    ImportReviewRejected,
    captured_binding,
    check_recorded_qualification,
)
from counties.common.import_source_selection import CAN_BE_REJECTED
from counties.common.import_states import CandidateState
from counties.common.import_writers import (
    RecoveryRejected,
    WriterConflict,
    recover_writer,
    writer_status,
)
from counties.common.models import ImportAuditEntry, ImportCandidate, ImportOperation


class WriterRecoveryForm(forms.Form):
    reason = forms.CharField(widget=forms.Textarea, label="Recovery reason", strip=True)


def render_source_availability(sources):
    return (
        format_html_join(
            "",
            "<p>{}: {}. Source year: {}; SHA-256: {}</p>",
            (
                (
                    source["path"],
                    source["availability"],
                    source.get("source_year") or "Not recorded",
                    source.get("sha256") or "Not recorded",
                )
                for source in source_availability(sources)
            ),
        )
        or "No exact retained sources recorded"
    )


def decision_result(entry: ImportAuditEntry) -> str:
    """Word a coverage review entry. A refused decision is stored as ``rejected`` too."""
    refusal = entry.evidence.get("rejection")
    return entry.result if refusal is None else f"refused: {refusal}"


def queued(request, county: str, subject: str):
    """Report a queued lifecycle call and show the operator's Import operations for ``county``.

    The task opens its own Import operation, so this operator's newest row for the county is
    the one to watch; filtering by actor keeps the lifecycle's intent names in the lifecycle.
    """
    messages.success(
        request,
        f"{subject} queued. It appears at the top of this list when a worker starts it; "
        "refresh for its status and errors.",
    )
    query = urlencode({"county__exact": county, "actor__exact": request.user.get_username()})
    return redirect(f"{reverse('admin:data_importoperation_changelist')}?{query}")


class CandidateReviewForm(forms.Form):
    decision = forms.ChoiceField(
        choices=(
            (CandidateState.APPROVED, "Approve coverage exception"),
            (CandidateState.REJECTED, "Reject candidate"),
        )
    )
    reason = forms.CharField(widget=forms.Textarea, label="Review justification", strip=True)
    binding = forms.CharField(widget=forms.HiddenInput)


class CandidateApplyForm(forms.Form):
    reason = forms.CharField(widget=forms.Textarea, label="Application reason", strip=True)


class SourceCleanupForm(forms.Form):
    reason = forms.CharField(widget=forms.Textarea, label="Source cleanup reason", strip=True)


class DatasetRecoveryForm(forms.Form):
    reason = forms.CharField(widget=forms.Textarea, label="Dataset recovery reason", strip=True)
    binding = forms.CharField(widget=forms.HiddenInput)


class ImportAuditInline(admin.TabularInline):
    model = ImportAuditEntry
    readonly_fields = ("kind", "actor", "reason", "created_at", "evidence", "result")
    extra = 0
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_view_permission(self, request, obj=None):
        return request.user.has_perm("data.view_importoperation")


_WRITER_STATUS_CACHE: ContextVar[dict[str, str] | None] = ContextVar(
    "import_operation_writer_status_cache", default=None
)


@admin.register(ImportOperation)
class ImportOperationAdmin(admin.ModelAdmin):
    inlines = (ImportAuditInline,)
    change_form_template = "admin/imports/operation.html"
    list_display = (
        "id",
        "county",
        "intent",
        "requested_year",
        "status",
        "errors",
        "stored_warnings",
        "county_writer",
        "started_at",
    )
    list_filter = ("county", "status", "intent")
    search_fields = ("id", "actor", "origin", "intent")
    readonly_fields = (
        *tuple(field.name for field in ImportOperation._meta.fields),
        "county_writer",
        "qualified_capabilities",
        "retained_sources",
    )
    empty_value_display = "Not recorded"
    actions = None

    def get_urls(self):
        return [
            path(
                "<uuid:operation_id>/recover-dataset/",
                self.admin_site.admin_view(self.recover_dataset_view),
                name="data_importoperation_recover_dataset",
            ),
            path(
                "<uuid:operation_id>/cleanup-sources/",
                self.admin_site.admin_view(self.cleanup_sources_view),
                name="data_importoperation_cleanup_sources",
            ),
            path(
                "<uuid:operation_id>/recover-writer/",
                self.admin_site.admin_view(self.recover_writer_view),
                name="data_importoperation_recover_writer",
            ),
        ] + super().get_urls()

    def change_view(self, request, object_id, form_url="", extra_context=None):
        obj = self.get_object(request, object_id)
        context = dict(extra_context or {})
        if obj and request.user.has_perm("data.recover_import_dataset"):
            context["dataset_recovery_url"] = reverse(
                "admin:data_importoperation_recover_dataset", args=[obj.pk]
            )
        if obj and request.user.has_perm("data.cleanup_import_sources"):
            context["cleanup_url"] = reverse(
                "admin:data_importoperation_cleanup_sources", args=[obj.pk]
            )
        if (
            obj
            and request.user.has_perm("data.recover_county_writer")
            and writer_status(obj.county) == f"Recovery required: {obj.pk}"
        ):
            context["recovery_url"] = reverse(
                "admin:data_importoperation_recover_writer", args=[obj.pk]
            )
        return super().change_view(request, object_id, form_url, context)

    def recover_writer_view(self, request, operation_id):
        if not self.has_view_permission(request) or not request.user.has_perm(
            "data.recover_county_writer"
        ):
            raise PermissionDenied
        operation = get_object_or_404(ImportOperation, pk=operation_id)
        form = WriterRecoveryForm(request.POST if request.method == "POST" else None)
        if request.method == "POST" and form.is_valid():
            try:
                recover_writer(
                    operation, actor=request.user.get_username(), reason=form.cleaned_data["reason"]
                )
            except RecoveryRejected as exc:
                form.add_error(None, str(exc))
            else:
                messages.success(request, "Writer reservation safely released")
                return redirect("admin:data_importoperation_change", operation.pk)
        return TemplateResponse(
            request,
            "admin/imports/recovery.html",
            {
                **self.admin_site.each_context(request),
                "opts": self.model._meta,
                "title": "Recover county writer",
                "operation": operation,
                "writer_status": writer_status(operation.county),
                "form": form,
            },
        )

    def changelist_view(self, request, extra_context=None):
        token = _WRITER_STATUS_CACHE.set({})
        try:
            return super().changelist_view(request, extra_context=extra_context)
        finally:
            _WRITER_STATUS_CACHE.reset(token)

    @admin.display(description="Warnings")
    def stored_warnings(self, obj):
        # A column of sentences otherwise shrinks to its longest word, one word to a line.
        return format_html_join(
            "", '<p style="min-width: 20em">{}</p>', ((text,) for text in obj.warnings)
        )

    @admin.display(description="County writer")
    def county_writer(self, obj):
        cache = _WRITER_STATUS_CACHE.get()
        if cache is not None:
            if obj.county not in cache:
                cache[obj.county] = writer_status(obj.county)
            return cache[obj.county]
        return writer_status(obj.county)

    def cleanup_sources_view(self, request, operation_id):
        if not self.has_view_permission(request) or not request.user.has_perm(
            "data.cleanup_import_sources"
        ):
            raise PermissionDenied
        operation = get_object_or_404(ImportOperation, pk=operation_id)
        form = SourceCleanupForm(request.POST if request.method == "POST" else None)
        if request.method == "POST" and form.is_valid():
            try:
                result = cleanup_sources(
                    operation.county,
                    actor=request.user.get_username(),
                    reason=form.cleaned_data["reason"],
                    origin="admin",
                )
            except WriterConflict as exc:
                form.add_error(None, str(exc))
            else:
                messages.success(request, f"Source cleanup audited: {result.pk}")
                return redirect("admin:data_importoperation_change", result.pk)
        return TemplateResponse(
            request,
            "admin/imports/cleanup.html",
            {
                **self.admin_site.each_context(request),
                "opts": self.model._meta,
                "title": "Clean obsolete import sources",
                "operation": operation,
                "form": form,
            },
        )

    def recover_dataset_view(self, request, operation_id):
        if not self.has_view_permission(request) or not request.user.has_perm(
            "data.recover_import_dataset"
        ):
            raise PermissionDenied
        operation = get_object_or_404(ImportOperation, pk=operation_id)
        candidate = ImportCandidate.objects.filter(
            pk=operation.evidence.get("candidate_id"), county=operation.county
        ).first()
        if candidate and not has_observed_publication(candidate):
            candidate = None
        form = DatasetRecoveryForm(
            request.POST if request.method == "POST" else None,
            initial={"binding": replay_binding(candidate)} if candidate else {},
        )
        if request.method == "POST" and form.is_valid() and candidate:
            tasks.recover_dataset.delay(
                candidate_id=str(candidate.pk),
                user_id=request.user.pk,
                reason=form.cleaned_data["reason"],
                binding=form.cleaned_data["binding"],
            )
            return queued(request, operation.county, f"Recovery of candidate {candidate.pk}")
        return TemplateResponse(
            request,
            "admin/imports/dataset_recovery.html",
            {
                **self.admin_site.each_context(request),
                "opts": self.model._meta,
                "title": "Recover published county data",
                "operation": operation,
                "candidate": candidate,
                "target_year": candidate.operation.requested_year if candidate else None,
                "source_availability": source_availability(candidate.sources) if candidate else [],
                "form": form,
            },
        )

    @admin.display(description="Retained source availability")
    def retained_sources(self, obj):
        return render_source_availability(obj.evidence.get("sources", []))

    @admin.display(description="Property publication qualification")
    def qualified_capabilities(self, obj):
        candidate = ImportCandidate.objects.filter(pk=obj.evidence.get("candidate_id")).first()
        if candidate is None:
            return "No property candidate qualification recorded"
        return format_html_join(
            "",
            "<p>{}: {} ready; supported: {}. {}</p>",
            (
                (
                    name,
                    outcome["total_ready"],
                    outcome["supported"],
                    outcome.get("unavailable_reason") or "",
                )
                for name, outcome in candidate.evidence.get("coverage", {})
                .get("outcomes", {})
                .items()
            ),
        )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


# What an operator does next about a held candidate: the page that does it, and the link's text.
_NEXT_STEP = {
    CandidateState.AWAITING_REVIEW: ("review", "Review and approve"),
    CandidateState.APPROVED: ("apply", "Apply (publish)"),
    CandidateState.PREPARED: ("apply", "Apply (publish)"),
}


def next_step_link(candidate, facts=published_facts) -> str:
    """A link to the page where a waiting ``candidate`` is reviewed or applied, or a note that it
    is out of date. Nothing for a candidate in any other state."""
    step = _NEXT_STEP.get(candidate.state)
    if step is None:
        return ""
    if out_of_date(candidate, facts):
        return "Out of date: cannot be published"
    page, label = step
    url = reverse(f"admin:data_importcandidate_{page}", args=[candidate.pk])
    return format_html('<a href="{}">{}</a>', url, label)


@admin.register(ImportCandidate)
class ImportCandidateAdmin(admin.ModelAdmin):
    change_form_template = "admin/imports/candidate.html"
    list_display = ("id", "county", "state", "created_at")
    list_filter = ("county", "state")
    exclude = ("evidence",)  # ``recorded_evidence`` shows it shortened.
    readonly_fields = (
        *tuple(field.name for field in ImportCandidate._meta.fields if field.name != "evidence"),
        "recorded_evidence",
        "review_history",
        "retained_sources",
    )
    actions = None

    def get_queryset(self, request):
        # The list shows no evidence, and reading every candidate's takes hundreds of megabytes.
        return super().get_queryset(request).defer("evidence")

    def get_list_display(self, request):
        if not request.user.has_perm("data.approve_import_coverage"):
            return self.list_display
        facts = cache(published_facts)  # For this request: one read per county, not per row.

        @admin.display(description="Next step")
        def next_step(candidate):
            return next_step_link(candidate, facts)

        return (*self.list_display, next_step)

    @admin.display(description="Qualification and coverage evidence")
    def recorded_evidence(self, obj):
        return render_to_string(
            "admin/imports/evidence.html",
            {"candidate": obj, "summary": evidence_summary(obj.evidence)},
        )

    def evidence_view(self, request, candidate_id):
        """Download the evidence exactly as stored, without parsing it."""
        if not self.has_view_permission(request):
            raise PermissionDenied
        candidate = get_object_or_404(
            ImportCandidate.objects.defer("evidence").annotate(
                evidence_text=Cast("evidence", TextField())
            ),
            pk=candidate_id,
        )
        return HttpResponse(
            candidate.evidence_text,
            content_type="application/json",
            headers={
                "Content-Disposition": f'attachment; filename="candidate-{candidate.pk}.json"'
            },
        )

    @admin.display(description="Retained source availability")
    def retained_sources(self, obj):
        return render_source_availability(obj.sources)

    def get_urls(self):
        return [
            path(
                "<uuid:candidate_id>/apply/",
                self.admin_site.admin_view(self.apply_view),
                name="data_importcandidate_apply",
            ),
            path(
                "<uuid:candidate_id>/review/",
                self.admin_site.admin_view(self.review_view),
                name="data_importcandidate_review",
            ),
            path(
                "<uuid:candidate_id>/evidence/",
                self.admin_site.admin_view(self.evidence_view),
                name="data_importcandidate_evidence",
            ),
        ] + super().get_urls()

    def change_view(self, request, object_id, form_url="", extra_context=None):
        context = dict(extra_context or {})
        if request.user.has_perm("data.approve_import_coverage"):
            context["review_url"] = reverse("admin:data_importcandidate_review", args=[object_id])
            context["apply_url"] = reverse("admin:data_importcandidate_apply", args=[object_id])
            candidate = self.get_object(request, object_id)
            context["next_step"] = next_step_link(candidate) if candidate else ""
        return super().change_view(request, object_id, form_url, context)

    @admin.display(description="Coverage review history — Approval does not publish")
    def review_history(self, obj):
        return (
            format_html_join(
                "",
                "<p>{} — {} — {} — {}</p>",
                (
                    (entry.created_at, entry.actor, decision_result(entry), entry.reason)
                    for entry in obj.operation.audit_entries.filter(
                        kind="coverage_review"
                    ).order_by("created_at")
                ),
            )
            or "No review decisions recorded. Approval does not publish."
        )

    def review_view(self, request, candidate_id):
        if not self.has_view_permission(request) or not request.user.has_perm(
            "data.approve_import_coverage"
        ):
            raise PermissionDenied
        candidate = get_object_or_404(ImportCandidate, pk=candidate_id)
        is_approved = candidate.state == CandidateState.APPROVED
        if request.method == "POST":
            form = CandidateReviewForm(request.POST)
            if form.is_valid():
                tasks.review_candidate.delay(
                    candidate_id=str(candidate.pk),
                    user_id=request.user.pk,
                    reason=form.cleaned_data["reason"],
                    decision=form.cleaned_data["decision"],
                    expected_binding=form.cleaned_data["binding"],
                )
                return queued(
                    request, candidate.county, f"Review decision for candidate {candidate.pk}"
                )
        else:
            initial = {"binding": captured_binding(candidate)}
            if is_approved:
                initial["decision"] = CandidateState.REJECTED
            form = CandidateReviewForm(initial=initial)
        review_error = None
        try:
            check_recorded_qualification(candidate)
        except ImportReviewRejected as exc:
            review_error = str(exc)
        return TemplateResponse(
            request,
            "admin/imports/review.html",
            {
                **self.admin_site.each_context(request),
                "opts": self.model._meta,
                "title": "Review exact import candidate",
                "candidate": candidate,
                "summary": evidence_summary(candidate.evidence),
                "form": form,
                "review_error": review_error,
                "is_approved": is_approved,
                "can_be_rejected": candidate.state in CAN_BE_REJECTED,
            },
        )

    def apply_view(self, request, candidate_id):
        if not self.has_view_permission(request) or not request.user.has_perm(
            "data.approve_import_coverage"
        ):
            raise PermissionDenied
        candidate = get_object_or_404(ImportCandidate, pk=candidate_id)
        form = CandidateApplyForm(request.POST if request.method == "POST" else None)
        if request.method == "POST" and form.is_valid():
            tasks.apply_candidate.delay(
                candidate_id=str(candidate.pk),
                user_id=request.user.pk,
                reason=form.cleaned_data["reason"],
            )
            return queued(request, candidate.county, f"Apply of candidate {candidate.pk}")
        return TemplateResponse(
            request,
            "admin/imports/apply.html",
            {
                **self.admin_site.each_context(request),
                "opts": self.model._meta,
                "title": "Apply exact qualified candidate",
                "candidate": candidate,
                "summary": evidence_summary(candidate.evidence),
                "form": form,
            },
        )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
