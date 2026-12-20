from django.conf import settings
from rest_framework import serializers

from .models import ExtractedRecord, ExtractionJob, JobStatus
from .services.source import SOURCES

TOKEN_PATTERN = r"^[A-Za-z0-9._~+/=-]+$"


class StartScanSerializer(serializers.Serializer):
    api_token = serializers.RegexField(
        TOKEN_PATTERN,
        min_length=8,
        max_length=512,
        trim_whitespace=True,
        help_text="Token issued by the source service. May also be sent via the X-Source-Token header.",
        error_messages={
            "invalid": "api_token is malformed: only letters, digits and . _ ~ + / = - are allowed.",
            "min_length": "api_token is too short (minimum 8 characters).",
            "blank": "api_token must not be empty.",
            "required": "api_token is required (body field or X-Source-Token header).",
        },
    )
    source = serializers.ChoiceField(choices=sorted(SOURCES), required=False)

    def validate(self, attrs):
        attrs.setdefault("source", settings.DEFAULT_SOURCE)
        return attrs


class JobSerializer(serializers.ModelSerializer):
    job_id = serializers.UUIDField(source="id", read_only=True)
    duration_seconds = serializers.FloatField(read_only=True, allow_null=True)

    class Meta:
        model = ExtractionJob
        fields = [
            "job_id", "status", "source", "record_count", "error_message",
            "created_at", "start_time", "end_time", "duration_seconds",
        ]


class RecordSerializer(serializers.ModelSerializer):
    class Meta:
        model = ExtractedRecord
        fields = ["id_from_service", "email", "first_name", "last_name"]


# --- documentation-only response shapes -------------------------------------
class StartResponseSerializer(serializers.Serializer):
    job_id = serializers.UUIDField()
    status = serializers.ChoiceField(choices=JobStatus.choices)
    message = serializers.CharField()


class ActionResponseSerializer(serializers.Serializer):
    job_id = serializers.UUIDField()
    status = serializers.CharField(required=False)
    message = serializers.CharField()


class DetailSerializer(serializers.Serializer):
    detail = serializers.CharField()


class StatisticsSerializer(serializers.Serializer):
    total_jobs = serializers.IntegerField()
    completed_jobs = serializers.IntegerField()
    by_status = serializers.DictField(child=serializers.IntegerField())
    total_records = serializers.IntegerField()
    average_extraction_seconds = serializers.FloatField(allow_null=True)


class HealthSerializer(serializers.Serializer):
    status = serializers.CharField()
    database = serializers.CharField()
    timestamp = serializers.DateTimeField()
