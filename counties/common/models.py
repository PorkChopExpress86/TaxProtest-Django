"""Durable operator evidence; source interpretation remains county-owned."""

import uuid
from pathlib import Path
from typing import TYPE_CHECKING

from django.db import models

from counties.common.tax_models import COUNTY_CHOICES

if TYPE_CHECKING:
    from counties.common.import_source_selection import SourceSelection


class ImportOperation(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    county = models.CharField(max_length=16, choices=COUNTY_CHOICES, db_index=True)
    intent = models.CharField(max_length=80)
    requested_year = models.IntegerField(null=True)
    origin = models.CharField(max_length=80, default="operator")
    actor = models.CharField(max_length=150, blank=True)
    status = models.CharField(max_length=32, default="running", db_index=True)
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True)
    # Set once the operation holds its county writer, so a dead holder is recognizable.
    writer_held_at = models.DateTimeField(null=True)
    publication_before = models.JSONField(null=True)
    publication_after = models.JSONField(null=True)
    evidence = models.JSONField(default=dict)
    warnings = models.JSONField(default=list)
    errors = models.JSONField(default=list)

    # In memory only, never persisted (ADR-0024): the candidate this operation prepared or
    # applied, published or not, the failure a committed publication suppressed, and what it
    # selected for each folder it reads its sources from.
    touched_candidate: "ImportCandidate | None" = None
    post_publication_failure: str | None = None
    source_selections: "dict[Path, SourceSelection] | None" = None

    class Meta:
        app_label = "data"
        verbose_name = "import operation"
        verbose_name_plural = "Imports"
        ordering = ("-started_at",)
        default_permissions = ("view",)
        permissions = (
            ("recover_county_writer", "Can recover a county writer"),
            ("approve_import_coverage", "Can review import coverage exceptions"),
            ("cleanup_import_sources", "Can clean obsolete import sources"),
            ("recover_import_dataset", "Can request retained-source dataset recovery"),
        )

    def __str__(self):
        return f"{self.get_county_display()} {self.intent}: {self.id}"


class CountyWriter(models.Model):
    county = models.CharField(max_length=16, choices=COUNTY_CHOICES, primary_key=True)
    operation = models.ForeignKey(ImportOperation, null=True, on_delete=models.PROTECT)
    backend_pid = models.IntegerField(null=True)

    class Meta:
        app_label = "data"
        default_permissions = ()


class ImportAuditEntry(models.Model):
    operation = models.ForeignKey(
        ImportOperation, on_delete=models.PROTECT, related_name="audit_entries"
    )
    kind = models.CharField(max_length=32)
    actor = models.CharField(max_length=150)
    reason = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    evidence = models.JSONField(default=dict)
    result = models.CharField(max_length=32)

    class Meta:
        app_label = "data"
        default_permissions = ("view",)


class ImportCandidate(models.Model):
    """Durable identity and evidence; candidate interpretation is county-owned."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    operation = models.OneToOneField(
        ImportOperation, on_delete=models.PROTECT, related_name="candidate"
    )
    county = models.CharField(max_length=16, choices=COUNTY_CHOICES, db_index=True)
    state = models.CharField(max_length=32, default="preparing", db_index=True)
    storage_schema = models.CharField(max_length=63, unique=True)
    baseline = models.JSONField(default=dict)
    sources = models.JSONField(default=list)
    request = models.JSONField(default=dict)
    evidence = models.JSONField(default=dict)
    property_source_year = models.IntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    published_at = models.DateTimeField(null=True)
    superseded_at = models.DateTimeField(null=True)
    rejected_at = models.DateTimeField(null=True)

    class Meta:
        app_label = "data"
        default_permissions = ("view",)
        ordering = ("-created_at",)

    def __str__(self):
        return f"{self.get_county_display()} {self.state}: {self.id}"


class FirstLoad(models.Model):
    """How far the first load of one county is (ADR-0030).

    ``counties.common.first_load`` writes it, and has the vocabulary of ``origin`` and ``parts``.
    """

    county = models.CharField(max_length=16, choices=COUNTY_CHOICES, primary_key=True)
    # Whether the county had published homes when its first load began.
    origin = models.CharField(max_length=16)
    started_at = models.DateTimeField(auto_now_add=True)
    # A first load is unfinished until this is set. Afterwards nothing touches the county.
    finished_at = models.DateTimeField(null=True)
    # A list, because its order is the order of loading. Each part has its state, the reason in
    # plain words, the number of tries and the time of the next one, which is empty until #697.
    parts = models.JSONField(default=list)
    # Set just before a step starts, and cleared when it ends by itself. A mark that is still there
    # while no process runs the step shows that the step was cut off.
    running_step = models.CharField(max_length=32, blank=True)
    # How many times in a row a step was cut off, and which one. Kept when the county is cleared.
    # Written from #696 and #697 on. Until then both keep their defaults, also after a cut-off.
    cut_off_step = models.CharField(max_length=32, blank=True)
    cut_offs = models.PositiveIntegerField(default=0)

    class Meta:
        app_label = "data"
        default_permissions = ()

    def __str__(self):
        return f"{self.get_county_display()} first load"
