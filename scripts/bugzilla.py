from collections.abc import Mapping
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from time import sleep
import typing

import httpx

FIELDS = "id,summary,description,dupe_of"
DEFAULT_PAGE_SIZE = 500
MAX_RETRY_DELAY = 30.0
RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})


class BugzillaBug(typing.TypedDict):
    id: int
    summary: str
    description: str
    dupe_of: typing.NotRequired[int]


class BugzillaClient:
    def __init__(
        self,
        *,
        max_retries: int = 3,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.client: httpx.Client = httpx.Client(
            base_url="https://bugzilla.mozilla.org/rest/",
            timeout=60,
            transport=transport,
        )
        self.max_retries: int = max(0, max_retries)

    def _get(self, path: str, *, params: Mapping[str, str | int]) -> httpx.Response:
        attempt = 0
        while True:
            try:
                response = self.client.get(path, params=params)
            except httpx.TransportError:
                if attempt >= self.max_retries:
                    raise
                delay = self._retry_delay(None, attempt)
            else:
                if (
                    attempt >= self.max_retries
                    or response.status_code not in RETRYABLE_STATUS_CODES
                ):
                    return response.raise_for_status()

                retry_after = typing.cast(str | None, response.headers.get("Retry-After"))
                delay = self._retry_delay(retry_after, attempt)
                if delay > MAX_RETRY_DELAY:
                    return response.raise_for_status()

            sleep(delay)
            attempt += 1

    @staticmethod
    def _retry_delay(retry_after: str | None, attempt: int) -> float:
        backoff = min(2.0 ** min(attempt, 5), MAX_RETRY_DELAY)
        if retry_after is None:
            return backoff
        if retry_after.isascii() and retry_after.isdecimal():
            return float(retry_after)
        try:
            retry_at = parsedate_to_datetime(retry_after)
        except (TypeError, ValueError, OverflowError):
            return backoff
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())

    def search(
        self,
        *,
        limit: int,
        page_size: int = DEFAULT_PAGE_SIZE,
        duplicates_only: bool = False,
        **filters: str | int,
    ) -> list[BugzillaBug]:
        """Fetch up to limit complete, unique bugs in ascending ID order."""
        if limit <= 0:
            raise ValueError("limit must be positive")
        if page_size <= 0:
            raise ValueError("page_size must be positive")
        if duplicates_only:
            filters["resolution"] = "DUPLICATE"

        results: list[BugzillaBug] = []
        seen_ids: set[int] = set()
        offset = 0
        while len(results) < limit:
            response = self._get(
                "bug",
                params={
                    **filters,
                    "include_fields": FIELDS,
                    "order": "bug_id ASC",
                    "limit": min(page_size, limit - len(results)),
                    "offset": offset,
                },
            )
            try:
                payload = typing.cast(object, response.json())
            except ValueError as error:
                raise httpx.DecodingError(
                    f"Invalid Bugzilla JSON at offset {offset}", request=response.request
                ) from error
            envelope = _as_mapping(payload)
            page = envelope.get("bugs") if envelope is not None else None
            if not isinstance(page, list):
                raise httpx.DecodingError(
                    f"Expected a Bugzilla bugs array at offset {offset}",
                    request=response.request,
                )
            if not page:
                break

            rows = typing.cast(list[object], page)
            offset += len(rows)
            for row in rows:
                bug = _parse_bug(row)
                if bug is None or bug["id"] in seen_ids:
                    continue
                if duplicates_only and "dupe_of" not in bug:
                    continue
                seen_ids.add(bug["id"])
                results.append(bug)
                if len(results) == limit:
                    return results

        return results

    def close(self) -> None:
        self.client.close()


def _as_mapping(value: object) -> Mapping[str, object] | None:
    if isinstance(value, dict):
        return typing.cast(Mapping[str, object], value)
    return None


def _parse_bug(value: object) -> BugzillaBug | None:
    row = _as_mapping(value)
    if row is None:
        return None

    bug_id = row.get("id")
    summary = row.get("summary")
    description = row.get("description")
    if (
        not isinstance(bug_id, int)
        or isinstance(bug_id, bool)
        or bug_id <= 0
        or not isinstance(summary, str)
        or not summary.strip()
        or not isinstance(description, str)
        or not description.strip()
    ):
        return None
    bug: BugzillaBug = {"id": bug_id, "summary": summary, "description": description}
    target = row.get("dupe_of")
    if (
        isinstance(target, int)
        and not isinstance(target, bool)
        and target > 0
        and target != bug_id
    ):
        bug["dupe_of"] = target
    return bug
