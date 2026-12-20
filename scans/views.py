from django.db import IntegrityError, connection, transaction
from django.db.models import Avg, Count, ExpressionWrapper, F, DurationField
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from rest_framework import serializers, status
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import ACTIVE_STATUSES, ExtractionJob, JobStatus
from .serializers import (
    ActionResponseSerializer, DetailSerializer, HealthSerializer, JobSerializer,
    RecordSerializer, StartResponseSerializer, StartScanSerializer, StatisticsSerializer,
)
from .services import runner
from .services.source import SourceAuthError, SourceError, get_source
from .utils import hash_token


class StandardPagination(LimitOffsetPagination):
    default_limit = 50
    max_limit = 1000


def _msg(job, text, **extra):
    return {"job_id": job.id, "status": job.status, "message": text, **extra}


def _conflict(text, status_code=status.HTTP_409_CONFLICT):
    return Response({"detail": text}, status=status_code)


class ScanStartView(APIView):
    @extend_schema(
        tags=["scan"], summary="Start an extraction job",
        request=StartScanSerializer,
        responses={
            202: StartResponseSerializer, 400: DetailSerializer, 401: DetailSerializer,
            409: inline_serializer("DuplicateJob", {"detail": serializers.CharField(),
                                                    "job_id": serializers.UUIDField()}),
        },
    )
    def post(self, request):
        data = request.data
        header_token = request.headers.get("X-Source-Token")
        if isinstance(data, dict):
            data = {k: data[k] for k in ("api_token", "source") if k in data}
            if header_token and not data.get("api_token"):
                data["api_token"] = header_token
        ser = StartScanSerializer(data=data)
        ser.is_valid(raise_exception=True)
        token, source_name = ser.validated_data["api_token"], ser.validated_data["source"]

        try:
            get_source(source_name).validate_token(token)
        except SourceAuthError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_401_UNAUTHORIZED)
        except SourceError:
            pass  # source temporarily down: let the job run and surface the failure there

        token_hash = hash_token(token)
        try:
            with transaction.atomic():
                job = ExtractionJob.objects.create(source=source_name, token_hash=token_hash)
        except IntegrityError:
            existing = ExtractionJob.objects.filter(
                token_hash=token_hash, source=source_name, status__in=ACTIVE_STATUSES
            ).first()
            return Response(
                {"detail": "An extraction for this token is already running.",
                 "job_id": existing.id if existing else None},
                status=status.HTTP_409_CONFLICT,
            )
        runner.launch(job.id, token)  # row is already committed (no ATOMIC_REQUESTS)
        job.refresh_from_db()
        return Response(_msg(job, "Extraction job accepted."), status=status.HTTP_202_ACCEPTED)


class _JobView(APIView):
    def get_job(self, job_id):
        return get_object_or_404(ExtractionJob, pk=job_id)


class ScanStatusView(_JobView):
    @extend_schema(tags=["scan"], summary="Job status and progress",
                   responses={200: JobSerializer, 404: DetailSerializer})
    def get(self, request, job_id):
        return Response(JobSerializer(self.get_job(job_id)).data)


class ScanResultView(_JobView):
    @extend_schema(
        tags=["scan"], summary="Extracted records of a completed job (paginated)",
        parameters=[OpenApiParameter("limit", int), OpenApiParameter("offset", int)],
        responses={200: RecordSerializer(many=True), 404: DetailSerializer, 409: DetailSerializer},
    )
    def get(self, request, job_id):
        job = self.get_job(job_id)
        if job.status != JobStatus.COMPLETED:
            hint = ("Job is not finished yet; poll /scan/status until it is completed."
                    if job.is_active else f"Job is {job.status}; no results are available.")
            return _conflict(hint)
        paginator = StandardPagination()
        page = paginator.paginate_queryset(job.records.all(), request, view=self)
        return paginator.get_paginated_response(RecordSerializer(page, many=True).data)


class ScanCancelView(_JobView):
    @extend_schema(tags=["scan"], summary="Cancel a pending or in-progress job", request=None,
                   responses={200: ActionResponseSerializer, 404: DetailSerializer,
                              409: DetailSerializer})
    def post(self, request, job_id):
        job = self.get_job(job_id)
        changed = ExtractionJob.objects.filter(pk=job.pk, status__in=ACTIVE_STATUSES).update(
            status=JobStatus.CANCELLED, end_time=timezone.now()
        )
        job.refresh_from_db()
        if not changed:
            return _conflict(f"Job cannot be cancelled in its current state ({job.status}).")
        return Response(_msg(job, "Job cancelled."))


class ScanRemoveView(_JobView):
    @extend_schema(tags=["scan"], summary="Delete a finished job and its data", request=None,
                   responses={200: ActionResponseSerializer, 404: DetailSerializer,
                              409: DetailSerializer})
    def delete(self, request, job_id):
        job = self.get_job(job_id)
        if job.is_active:
            return _conflict("Job is still running; cancel it before removing.")
        job.delete()
        return Response({"job_id": job_id, "message": "Job and its extracted data were removed."})


class JobListView(APIView):
    @extend_schema(
        tags=["jobs"], summary="List jobs (paginated, filterable)",
        parameters=[
            OpenApiParameter("status", str, enum=[c for c, _ in JobStatus.choices]),
            OpenApiParameter("source", str),
            OpenApiParameter("limit", int), OpenApiParameter("offset", int),
        ],
        responses={200: JobSerializer(many=True), 400: DetailSerializer},
    )
    def get(self, request):
        qs = ExtractionJob.objects.all()
        status_filter = request.query_params.get("status")
        if status_filter:
            if status_filter not in JobStatus.values:
                return Response(
                    {"detail": f"Invalid status '{status_filter}'. Valid: {', '.join(JobStatus.values)}."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            qs = qs.filter(status=status_filter)
        if request.query_params.get("source"):
            qs = qs.filter(source=request.query_params["source"])
        paginator = StandardPagination()
        page = paginator.paginate_queryset(qs, request, view=self)
        return paginator.get_paginated_response(JobSerializer(page, many=True).data)


class JobStatisticsView(APIView):
    @extend_schema(tags=["jobs"], summary="Aggregated job statistics",
                   responses={200: StatisticsSerializer})
    def get(self, request):
        by_status = {s: 0 for s in JobStatus.values}
        by_status.update(
            {r["status"]: r["n"] for r in ExtractionJob.objects.values("status").annotate(n=Count("id"))}
        )
        completed = ExtractionJob.objects.filter(
            status=JobStatus.COMPLETED, start_time__isnull=False, end_time__isnull=False
        )
        avg = completed.aggregate(
            avg=Avg(ExpressionWrapper(F("end_time") - F("start_time"), output_field=DurationField()))
        )["avg"]
        records = ExtractionJob.objects.filter(status=JobStatus.COMPLETED)
        return Response({
            "total_jobs": sum(by_status.values()),
            "completed_jobs": by_status[JobStatus.COMPLETED],
            "by_status": by_status,
            "total_records": sum(records.values_list("record_count", flat=True)),
            "average_extraction_seconds": avg.total_seconds() if avg is not None else None,
        })


class HealthView(APIView):
    @extend_schema(tags=["health"], summary="Service health", responses={200: HealthSerializer,
                                                                          503: HealthSerializer})
    def get(self, request):
        try:
            with connection.cursor() as cur:
                cur.execute("SELECT 1")
            db, code, overall = "ok", 200, "ok"
        except Exception:  # noqa: BLE001
            db, code, overall = "unavailable", 503, "error"
        return Response({"status": overall, "database": db, "timestamp": timezone.now()}, status=code)
