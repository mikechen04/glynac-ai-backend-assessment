from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from scans.models import ExtractedRecord, ExtractionJob, JobStatus
from scans.utils import hash_token


class Command(BaseCommand):
    help = "Seed deterministic jobs (pending, completed with 0/few/many records, cancelled, failed)."

    def add_arguments(self, parser):
        parser.add_argument("--clear", action="store_true", help="Delete all existing jobs first.")

    def handle(self, *args, **opts):
        if opts["clear"]:
            ExtractionJob.objects.all().delete()
        now = timezone.now()
        plan = [
            ("seed-pending", JobStatus.PENDING, 0, None),
            ("seed-completed-0", JobStatus.COMPLETED, 0, 2),
            ("seed-completed-5", JobStatus.COMPLETED, 5, 4),
            ("seed-completed-250", JobStatus.COMPLETED, 250, 6),
            ("seed-cancelled", JobStatus.CANCELLED, 0, 1),
            ("seed-failed", JobStatus.FAILED, 0, 1),
        ]
        for token, status, n, secs in plan:
            job = ExtractionJob.objects.create(
                source="mock", token_hash=hash_token(token), status=status, record_count=n,
                error_message="Source API returned HTTP 503." if status == JobStatus.FAILED else "",
            )
            if secs is not None:
                start = now - timedelta(minutes=5)
                ExtractionJob.objects.filter(pk=job.pk).update(
                    start_time=start, end_time=start + timedelta(seconds=secs)
                )
            ExtractedRecord.objects.bulk_create(
                ExtractedRecord(job=job, id_from_service=f"svc-{i}", email=f"user{i}@example.com",
                                first_name=f"First{i}", last_name=f"Last{i}")
                for i in range(n)
            )
        self.stdout.write(self.style.SUCCESS(f"Seeded {len(plan)} jobs."))
