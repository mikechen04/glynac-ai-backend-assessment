import uuid

from django.db import models
from django.db.models import Q


class JobStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    IN_PROGRESS = "in_progress", "In progress"
    COMPLETED = "completed", "Completed"
    CANCELLED = "cancelled", "Cancelled"
    FAILED = "failed", "Failed"


ACTIVE_STATUSES = (JobStatus.PENDING, JobStatus.IN_PROGRESS)


class ExtractionJob(models.Model):
    """One extraction run against a source API. The raw token is never stored."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    source = models.CharField(max_length=32)
    token_hash = models.CharField(max_length=64, db_index=True)
    status = models.CharField(
        max_length=16, choices=JobStatus.choices, default=JobStatus.PENDING, db_index=True
    )
    record_count = models.PositiveIntegerField(default=0)
    error_message = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    start_time = models.DateTimeField(null=True, blank=True)
    end_time = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            # Duplicate prevention: one active job per (token, source), enforced by the DB
            # so concurrent identical start requests cannot both succeed.
            models.UniqueConstraint(
                fields=["token_hash", "source"],
                condition=Q(status__in=["pending", "in_progress"]),
                name="unique_active_job_per_token_source",
            )
        ]

    def __str__(self):
        return f"{self.id} [{self.status}]"

    @property
    def is_active(self):
        return self.status in ACTIVE_STATUSES

    @property
    def duration_seconds(self):
        if self.start_time and self.end_time:
            return (self.end_time - self.start_time).total_seconds()
        return None


class ExtractedRecord(models.Model):
    job = models.ForeignKey(ExtractionJob, on_delete=models.CASCADE, related_name="records")
    id_from_service = models.CharField(max_length=128)
    email = models.EmailField(blank=True)
    first_name = models.CharField(max_length=128, blank=True)
    last_name = models.CharField(max_length=128, blank=True)

    class Meta:
        ordering = ["id"]
        indexes = [models.Index(fields=["job", "id"])]

    def __str__(self):
        return f"{self.id_from_service} ({self.email})"
