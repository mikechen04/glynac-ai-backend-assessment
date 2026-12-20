"""Executes extraction jobs. State changes are conditional UPDATEs so cancel/complete never race."""
import logging
import threading

from django.conf import settings
from django.db import close_old_connections
from django.utils import timezone

from ..models import ExtractedRecord, ExtractionJob, JobStatus
from .source import SourceError, get_source

logger = logging.getLogger(__name__)


def launch(job_id, token):
    """Run the job in a background thread (or inline when EXTRACTION_ASYNC is False).

    The token only ever lives in memory for the duration of the run.
    """
    if settings.EXTRACTION_ASYNC:
        threading.Thread(target=_thread_entry, args=(job_id, token), daemon=True).start()
    else:
        run_job(job_id, token)


def _thread_entry(job_id, token):
    try:
        run_job(job_id, token)
    finally:
        close_old_connections()


def _fail(job_id, message):
    ExtractionJob.objects.filter(pk=job_id, status=JobStatus.IN_PROGRESS).update(
        status=JobStatus.FAILED, end_time=timezone.now(), error_message=message
    )


def run_job(job_id, token):
    started = ExtractionJob.objects.filter(pk=job_id, status=JobStatus.PENDING).update(
        status=JobStatus.IN_PROGRESS, start_time=timezone.now()
    )
    if not started:  # cancelled or removed before it began
        return
    source_name = ExtractionJob.objects.values_list("source", flat=True).get(pk=job_id)
    count = 0
    try:
        for page in get_source(source_name).fetch_pages(token):
            if not ExtractionJob.objects.filter(pk=job_id, status=JobStatus.IN_PROGRESS).exists():
                return  # cancelled (or removed) mid-run
            ExtractedRecord.objects.bulk_create(
                [
                    ExtractedRecord(
                        job_id=job_id,
                        id_from_service=str(r["id"]),
                        email=r["email"] or "",
                        first_name=r["first_name"] or "",
                        last_name=r["last_name"] or "",
                    )
                    for r in page
                ]
            )
            count += len(page)
            ExtractionJob.objects.filter(pk=job_id, status=JobStatus.IN_PROGRESS).update(
                record_count=count
            )
        ExtractionJob.objects.filter(pk=job_id, status=JobStatus.IN_PROGRESS).update(
            status=JobStatus.COMPLETED, end_time=timezone.now(), record_count=count
        )
    except SourceError as exc:
        logger.warning("Job %s failed: %s", job_id, exc)
        _fail(job_id, str(exc))
    except Exception:  # noqa: BLE001 - never leave a job stuck in_progress
        logger.exception("Job %s crashed", job_id)
        _fail(job_id, "Unexpected internal error while extracting data.")
