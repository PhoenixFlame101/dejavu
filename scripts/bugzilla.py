from collections.abc import Mapping
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from time import sleep
from typing import NotRequired, TypedDict
import typing

import httpx

FIELDS: str = ",".join(
    [
        "id",
        "summary",
        "dupe_of",
        "creation_time",
        "product",
        "component",
        "resolution",
    ]
)
RETRYABLE_STATUS_CODES: frozenset[int] = frozenset(
    {408, 429, 500, 502, 503, 504}
)

class BugzillaBug(TypedDict):
    id: NotRequired[int]
    summary: NotRequired[str]
    dupe_of: NotRequired[int]
    creation_time: NotRequired[str]
    product: NotRequired[str]
    component: NotRequired[str]
    resolution: NotRequired[str]

class BugComment(TypedDict, total=False):
    text: str
    count: int

class BugComments(TypedDict, total=False):
    comments: list[BugComment]

class BugzillaCommentsResponse(TypedDict, total=False):
    bugs: dict[str, BugComments]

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
            transport=transport or httpx.HTTPTransport(retries=0),
        )
        self.max_retries: int = max(0, max_retries)
        self.partial_response_count: int = 0

    def _get(
        self,
        path: str,
        *,
        params: Mapping[str, str | int] | None = None,
    ) -> httpx.Response:
        for attempt in range(self.max_retries + 1):
            try:
                response: httpx.Response = self.client.get(path, params=params)
            except httpx.TransportError:
                if attempt >= self.max_retries:
                    raise
                sleep(float(min(2**attempt, 30)))
                continue

            if response.status_code in RETRYABLE_STATUS_CODES:
                if attempt >= self.max_retries:
                    response.raise_for_status()
                retry_after: str | None = response.headers.get("Retry-After")
                delay: float = self._retry_delay(retry_after, attempt)
                sleep(min(delay, 30.0))
                continue

            response.raise_for_status()
            return response

        raise RuntimeError("Bugzilla request retry loop ended unexpectedly")

    @staticmethod
    def _retry_delay(retry_after: str | None, attempt: int) -> float:
        if retry_after is None:
            return float(2**attempt)
        try:
            return max(0.0, float(retry_after))
        except ValueError:
            try:
                retry_at: datetime = parsedate_to_datetime(retry_after)
            except (TypeError, ValueError, OverflowError):
                return float(2**attempt)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())

    def search(
        self,
        *,
        page_size: int = 500,
        **params: str | int,
    ) -> list[BugzillaBug]:
        """Retrieve a complete search result using Bugzilla's limit/offset API."""
        if page_size <= 0:
            raise ValueError("page_size must be positive")

        raw_limit: str | int | None = params.pop("limit", None)
        raw_offset: str | int = params.pop("offset", 0)
        total_limit: int | None = int(raw_limit) if raw_limit is not None else None
        offset: int = int(raw_offset)
        if total_limit is not None and total_limit <= 0:
            return []

        results: list[BugzillaBug] = []
        fetched_count: int = 0

        while total_limit is None or fetched_count < total_limit:
            current_page_size: int = page_size
            if total_limit is not None:
                current_page_size = min(page_size, total_limit - fetched_count)

            response: httpx.Response = self._get(
                "bug",
                params={
                    **params,
                    "include_fields": FIELDS,
                    "limit": current_page_size,
                    "offset": offset,
                },
            )
            try:
                payload: object = response.json()
            except ValueError:
                self.partial_response_count += 1
                break
            page: list[object] = []
            if isinstance(payload, dict) and isinstance(payload.get("bugs"), list):
                page = typing.cast(list[object], payload["bugs"])
            else:
                self.partial_response_count += 1

            for bug in page:
                if isinstance(bug, dict):
                    results.append(typing.cast(BugzillaBug, bug))
                else:
                    self.partial_response_count += 1
            raw_page_count: int = len(page)
            fetched_count += raw_page_count
            offset += raw_page_count

            if raw_page_count < current_page_size:
                break

        return results

    def get_bugs(self, ids: list[int]) -> list[BugzillaBug]:
        if not ids:
            return []
        return self.search(id=",".join(map(str, ids)), limit=len(ids), page_size=len(ids))

    def get_descriptions(self, ids: list[int]) -> dict[int, str]:
        if not ids:
            return {}

        response: httpx.Response = self._get(
            f"bug/{ids[0]}/comment",
            params={"ids": ",".join(map(str, ids[1:]))},
        )
        descriptions: dict[int, str] = {bug_id: "" for bug_id in ids}
        try:
            payload: object = response.json()
        except ValueError:
            self.partial_response_count += 1
            return descriptions
        if not isinstance(payload, dict) or not isinstance(payload.get("bugs"), dict):
            return descriptions

        bugs: dict[object, object] = typing.cast(dict[object, object], payload["bugs"])
        for raw_bug_id, raw_bug_comments in bugs.items():
            try:
                bug_id: int = int(raw_bug_id)
            except (TypeError, ValueError):
                continue
            if bug_id not in descriptions or not isinstance(raw_bug_comments, dict):
                continue
            comments: object = raw_bug_comments.get("comments")
            if not isinstance(comments, list):
                continue
            for comment in comments:
                if (
                    isinstance(comment, dict)
                    and comment.get("count") == 0
                    and isinstance(comment.get("text"), str)
                ):
                    descriptions[bug_id] = typing.cast(str, comment["text"])
                    break

        return descriptions

    def close(self) -> None:
        self.client.close()
