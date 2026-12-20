"""Source API clients. `mock` is deterministic and offline; `http` talks to a real API."""
import logging
import time
from typing import Iterator

import requests
from django.conf import settings

logger = logging.getLogger(__name__)


class SourceError(Exception):
    """Generic failure while talking to the source API."""


class SourceAuthError(SourceError):
    """Token rejected by the source."""


class SourceRateLimited(SourceError):
    """Source kept returning 429 after all retries."""


class BaseSource:
    name = ""

    def validate_token(self, token: str) -> None:
        raise NotImplementedError

    def fetch_pages(self, token: str) -> Iterator[list]:
        raise NotImplementedError


class MockSource(BaseSource):
    """Offline source. Behaviour is selected by the token so every path is testable:

    test-empty -> 0 records     test-large -> 2500 records     test-fail -> fails mid-way
    test-ratelimit -> rate limited     test-invalid / anything not "test-*" -> rejected
    any other "test-*" token -> 25 records
    """

    name = "mock"
    page_size = 100

    def validate_token(self, token):
        if not token.startswith("test-") or token == "test-invalid":
            raise SourceAuthError("The source API rejected the provided token.")

    def fetch_pages(self, token):
        if token == "test-ratelimit":
            raise SourceRateLimited("Source API rate limit exceeded; retries exhausted.")
        total = {"test-empty": 0, "test-large": 2500}.get(token, 25 if token != "test-fail" else 250)
        for start in range(0, total, self.page_size):
            if settings.MOCK_SOURCE_DELAY:
                time.sleep(settings.MOCK_SOURCE_DELAY)
            if token == "test-fail" and start >= self.page_size:
                raise SourceError("Source API returned HTTP 503 (service unavailable).")
            yield [
                {
                    "id": f"svc-{n}",
                    "email": f"user{n}@example.com",
                    "first_name": f"First{n}",
                    "last_name": f"Last{n}",
                }
                for n in range(start, min(start + self.page_size, total))
            ]


class HttpSource(BaseSource):
    """Generic paginated JSON source: GET SOURCE_API_URL?limit=&offset= with a Bearer token.

    Accepts either a JSON list or an object with a ``results`` list. Pauses and retries on 429.
    """

    name = "http"

    def _get(self, token, offset, limit):
        if not settings.SOURCE_API_URL:
            raise SourceError("SOURCE_API_URL is not configured.")
        attempts = settings.SOURCE_RATE_LIMIT_RETRIES + 1
        for attempt in range(attempts):
            try:
                resp = requests.get(
                    settings.SOURCE_API_URL,
                    params={"limit": limit, "offset": offset},
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=settings.SOURCE_API_TIMEOUT,
                )
            except requests.RequestException as exc:
                raise SourceError(f"Source API unreachable: {exc.__class__.__name__}") from exc
            if resp.status_code in (401, 403):
                raise SourceAuthError("The source API rejected the provided token.")
            if resp.status_code == 429:
                if attempt == attempts - 1:
                    raise SourceRateLimited("Source API rate limit exceeded; retries exhausted.")
                wait = min(
                    float(resp.headers.get("Retry-After", 2**attempt)),
                    settings.SOURCE_RATE_LIMIT_MAX_WAIT,
                )
                logger.warning("Source rate limited; sleeping %.1fs", wait)
                time.sleep(wait)
                continue
            if resp.status_code >= 400:
                raise SourceError(f"Source API returned HTTP {resp.status_code}.")
            try:
                body = resp.json()
            except ValueError as exc:
                raise SourceError("Source API returned invalid JSON.") from exc
            items = body.get("results") if isinstance(body, dict) else body
            if not isinstance(items, list):
                raise SourceError("Source API returned an unexpected response shape.")
            return items

    def validate_token(self, token):
        self._get(token, 0, 1)

    def fetch_pages(self, token):
        offset, limit = 0, settings.SOURCE_PAGE_SIZE
        while True:
            items = self._get(token, offset, limit)
            if not items:
                return
            yield [
                {
                    "id": i.get("id"),
                    "email": i.get("email", ""),
                    "first_name": i.get("first_name", ""),
                    "last_name": i.get("last_name", ""),
                }
                for i in items
            ]
            if len(items) < limit:
                return
            offset += limit


SOURCES = {"mock": MockSource, "http": HttpSource}


def get_source(name: str) -> BaseSource:
    return SOURCES[name]()
