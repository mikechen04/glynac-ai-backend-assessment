from datetime import timedelta
from unittest import mock

from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from scans.models import ExtractedRecord, ExtractionJob, JobStatus
from scans.services import runner
from scans.services.source import HttpSource, SourceAuthError
from scans.utils import hash_token

START = "/api/v1/scan/start"
MISSING = "00000000-0000-0000-0000-000000000000"


def url(kind, job_id):
    return f"/api/v1/scan/{kind}/{job_id}"


def make_job(status, token="t-token-1", count=0, **kw):
    return ExtractionJob.objects.create(
        source="mock", token_hash=hash_token(token), status=status, record_count=count, **kw
    )


class SeededDataTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_jobs", verbosity=0)
        cls.pending = ExtractionJob.objects.get(token_hash=hash_token("seed-pending"))
        cls.big = ExtractionJob.objects.get(token_hash=hash_token("seed-completed-250"))
        cls.few = ExtractionJob.objects.get(token_hash=hash_token("seed-completed-5"))
        cls.cancelled = ExtractionJob.objects.get(token_hash=hash_token("seed-cancelled"))

    def test_health(self):
        r = self.client.get("/api/v1/health")
        self.assertEqual((r.status_code, r.data["status"]), (200, "ok"))

    def test_status_of_completed_job(self):
        r = self.client.get(url("status", self.few.id))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["status"], "completed")
        self.assertEqual(r.data["record_count"], 5)
        self.assertEqual(r.data["duration_seconds"], 4.0)
        self.assertIsNotNone(r.data["start_time"])

    def test_status_of_pending_job_has_no_times(self):
        r = self.client.get(url("status", self.pending.id))
        self.assertEqual(r.data["status"], "pending")
        self.assertIsNone(r.data["end_time"])

    def test_result_content_and_pagination(self):
        r = self.client.get(url("result", self.big.id))
        self.assertEqual(r.data["count"], 250)
        self.assertEqual(len(r.data["results"]), 50)
        self.assertEqual(set(r.data["results"][0]), {"id_from_service", "email", "first_name", "last_name"})
        self.assertIsNotNone(r.data["next"])
        seen = set()
        for off in range(0, 250, 100):
            page = self.client.get(url("result", self.big.id), {"limit": 100, "offset": off}).data
            seen |= {x["id_from_service"] for x in page["results"]}
        self.assertEqual(len(seen), 250)  # no duplicates / gaps across pages

    def test_result_empty_job(self):
        job = ExtractionJob.objects.get(token_hash=hash_token("seed-completed-0"))
        r = self.client.get(url("result", job.id))
        self.assertEqual((r.status_code, r.data["count"], r.data["results"]), (200, 0, []))

    def test_job_list_pagination_and_filter(self):
        r = self.client.get("/api/v1/jobs/jobs", {"limit": 4})
        self.assertEqual((r.data["count"], len(r.data["results"])), (6, 4))
        r = self.client.get("/api/v1/jobs/jobs", {"status": "completed"})
        self.assertEqual(r.data["count"], 3)
        self.assertEqual(self.client.get("/api/v1/jobs/jobs", {"status": "bogus"}).status_code, 400)

    def test_statistics(self):
        r = self.client.get("/api/v1/jobs/statistics")
        self.assertEqual(r.data["total_jobs"], 6)
        self.assertEqual(r.data["completed_jobs"], 3)
        self.assertEqual(r.data["total_records"], 255)
        self.assertEqual(r.data["average_extraction_seconds"], 4.0)  # (2+4+6)/3
        self.assertEqual(r.data["by_status"]["failed"], 1)

    def test_cancel_pending_then_status(self):
        r = self.client.post(url("cancel", self.pending.id))
        self.assertEqual(r.status_code, 200)
        self.assertIn("cancelled", r.data["message"].lower())
        self.assertEqual(self.client.get(url("status", self.pending.id)).data["status"], "cancelled")

    def test_remove_then_404(self):
        r = self.client.delete(url("remove", self.cancelled.id))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.client.get(url("status", self.cancelled.id)).status_code, 404)
        self.assertEqual(self.client.get(url("result", self.cancelled.id)).status_code, 404)

    def test_remove_cascades_records(self):
        self.client.delete(url("remove", self.big.id))
        self.assertFalse(ExtractedRecord.objects.filter(job_id=self.big.id).exists())


@override_settings(EXTRACTION_ASYNC=False)
class ExtractionFlowTests(APITestCase):
    def start(self, token, **kw):
        return self.client.post(START, {"api_token": token}, format="json", **kw)

    def test_full_lifecycle(self):
        r = self.start("test-user-1")
        self.assertEqual(r.status_code, 202)
        job_id = r.data["job_id"]
        status = self.client.get(url("status", job_id)).data
        self.assertEqual((status["status"], status["record_count"]), ("completed", 25))
        res = self.client.get(url("result", job_id)).data
        self.assertEqual(res["count"], 25)
        self.assertEqual(res["results"][0]["email"], "user0@example.com")
        self.assertEqual(self.client.delete(url("remove", job_id)).status_code, 200)
        self.assertEqual(self.client.get(url("status", job_id)).status_code, 404)

    def test_token_via_header(self):
        r = self.client.post(START, {}, format="json", HTTP_X_SOURCE_TOKEN="test-header-1")
        self.assertEqual(r.status_code, 202)

    def test_token_not_stored(self):
        self.start("test-secret-1")
        self.assertFalse(ExtractionJob.objects.filter(token_hash="test-secret-1").exists())

    def test_large_volume_paginates_consistently(self):
        job_id = self.start("test-large").data["job_id"]
        self.assertEqual(self.client.get(url("status", job_id)).data["record_count"], 2500)
        r = self.client.get(url("result", job_id), {"limit": 1000, "offset": 2000}).data
        self.assertEqual((r["count"], len(r["results"]), r["next"]), (2500, 500, None))

    def test_source_failure_marks_job_failed(self):
        job_id = self.start("test-fail").data["job_id"]
        s = self.client.get(url("status", job_id)).data
        self.assertEqual(s["status"], "failed")
        self.assertIn("503", s["error_message"])
        self.assertEqual(self.client.get(url("result", job_id)).status_code, 409)

    def test_rate_limit_failure_is_specific(self):
        job_id = self.start("test-ratelimit").data["job_id"]
        self.assertIn("rate limit", self.client.get(url("status", job_id)).data["error_message"].lower())

    def test_unexpected_error_fails_job_not_stuck(self):
        with mock.patch("scans.services.runner.get_source", side_effect=RuntimeError("boom")):
            job_id = self.start("test-user-2").data["job_id"]
        self.assertEqual(self.client.get(url("status", job_id)).data["status"], "failed")

    def test_duplicate_start_returns_existing_job(self):
        existing = make_job(JobStatus.IN_PROGRESS, token="test-dup-1")
        r = self.start("test-dup-1")
        self.assertEqual(r.status_code, 409)
        self.assertEqual(str(existing.id), str(r.data["job_id"]))
        self.assertEqual(ExtractionJob.objects.count(), 1)

    def test_restart_allowed_after_finish(self):
        self.start("test-again-1")
        self.assertEqual(self.start("test-again-1").status_code, 202)

    def test_run_job_skips_cancelled(self):
        job = make_job(JobStatus.CANCELLED)
        runner.run_job(job.id, "test-x-1234")
        job.refresh_from_db()
        self.assertEqual((job.status, job.record_count), ("cancelled", 0))


class EdgeCaseTests(APITestCase):
    def test_start_validation_errors(self):
        cases = [
            ({}, "required"),
            ({"api_token": ""}, "empty"),
            ({"api_token": "short"}, "too short"),
            ({"api_token": "bad token!!<script>"}, "malformed"),
            ({"api_token": "x" * 600}, None),
            ({"api_token": "test-ok-123", "source": "nope"}, None),
        ]
        for body, word in cases:
            r = self.client.post(START, body, format="json")
            self.assertEqual(r.status_code, 400, body)
            if word:
                self.assertIn(word, str(r.data).lower())

    def test_rejected_token_is_401(self):
        r = self.client.post(START, {"api_token": "wrong-token-1"}, format="json")
        self.assertEqual(r.status_code, 401)
        self.assertEqual(ExtractionJob.objects.count(), 0)

    def test_malformed_json_is_400(self):
        r = self.client.post(START, "{not json", content_type="application/json")
        self.assertEqual(r.status_code, 400)
        r = self.client.post(START, "[1,2]", content_type="application/json")
        self.assertEqual(r.status_code, 400)

    def test_unknown_job_is_404_everywhere(self):
        for method, kind in [("get", "status"), ("get", "result"), ("post", "cancel"), ("delete", "remove")]:
            r = getattr(self.client, method)(url(kind, MISSING))
            self.assertEqual(r.status_code, 404, kind)
            self.assertIn("detail", r.data)

    def test_id_injection_is_404_and_harmless(self):
        make_job(JobStatus.COMPLETED)
        for bad in ["1;DROP TABLE scans_extractionjob", "' OR '1'='1", "a" * 5000, "../../etc/passwd",
                    "%00", "{'$ne':null}"]:
            r = self.client.get(f"/api/v1/scan/status/{bad}")
            self.assertIn(r.status_code, (400, 404), bad)
        self.assertEqual(ExtractionJob.objects.count(), 1)

    def test_result_of_incomplete_job_is_409(self):
        for st in (JobStatus.PENDING, JobStatus.IN_PROGRESS):
            job = make_job(st, token=f"tok-{st}-1")
            r = self.client.get(url("result", job.id))
            self.assertEqual(r.status_code, 409)
            self.assertIn("not finished", r.data["detail"])

    def test_cancel_finished_job_is_409(self):
        for st in (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED):
            job = make_job(st, token=f"tok-{st}-1")
            r = self.client.post(url("cancel", job.id))
            self.assertEqual(r.status_code, 409)
            job.refresh_from_db()
            self.assertEqual(job.status, st)

    def test_remove_active_job_is_409(self):
        job = make_job(JobStatus.IN_PROGRESS)
        self.assertEqual(self.client.delete(url("remove", job.id)).status_code, 409)
        self.assertTrue(ExtractionJob.objects.filter(pk=job.pk).exists())

    def test_cancel_in_progress_stops_run(self):
        job = make_job(JobStatus.IN_PROGRESS)
        self.client.post(url("cancel", job.id))
        job.refresh_from_db()
        self.assertEqual(job.status, "cancelled")
        self.assertIsNotNone(job.end_time)

    def test_wrong_method_is_405(self):
        self.assertEqual(self.client.get(START).status_code, 405)

    def test_empty_statistics(self):
        r = self.client.get("/api/v1/jobs/statistics")
        self.assertEqual((r.data["total_jobs"], r.data["average_extraction_seconds"]), (0, None))

    def test_response_time_is_reasonable(self):
        start = timezone.now()
        self.client.get("/api/v1/health")
        self.assertLess(timezone.now() - start, timedelta(seconds=1))


class HttpSourceTests(APITestCase):
    def resp(self, code, body=None, headers=None):
        m = mock.Mock(status_code=code, headers=headers or {})
        m.json.return_value = body
        return m

    @override_settings(SOURCE_API_URL="http://src", SOURCE_RATE_LIMIT_RETRIES=2)
    def test_retries_on_429_then_succeeds(self):
        calls = [self.resp(429, headers={"Retry-After": "0"}), self.resp(200, [])]
        with mock.patch("scans.services.source.requests.get", side_effect=calls), \
                mock.patch("scans.services.source.time.sleep") as sleep:
            self.assertEqual(list(HttpSource().fetch_pages("tok-12345")), [])
        sleep.assert_called_once()

    @override_settings(SOURCE_API_URL="http://src", SOURCE_RATE_LIMIT_RETRIES=1)
    def test_gives_up_with_rate_limit_message(self):
        with mock.patch("scans.services.source.requests.get", return_value=self.resp(429, headers={"Retry-After": "0"})), \
                mock.patch("scans.services.source.time.sleep"):
            with self.assertRaisesMessage(Exception, "rate limit"):
                list(HttpSource().fetch_pages("tok-12345"))

    @override_settings(SOURCE_API_URL="http://src")
    def test_auth_error_and_pagination(self):
        with mock.patch("scans.services.source.requests.get", return_value=self.resp(401)):
            with self.assertRaises(SourceAuthError):
                HttpSource().validate_token("tok-12345")
        item = {"id": 1, "email": "a@b.co", "first_name": "A", "last_name": "B"}
        with override_settings(SOURCE_PAGE_SIZE=1), mock.patch(
            "scans.services.source.requests.get",
            side_effect=[self.resp(200, {"results": [item]}), self.resp(200, [])],
        ):
            pages = list(HttpSource().fetch_pages("tok-12345"))
        self.assertEqual(pages[0][0]["email"], "a@b.co")


class SchemaTests(APITestCase):
    def test_openapi_schema_and_swagger_ui(self):
        r = self.client.get("/api/schema/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.client.get("/api/docs/").status_code, 200)
