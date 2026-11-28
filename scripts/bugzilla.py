from collections.abc import Mapping
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from math import pow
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
                sleep(min(pow(2.0, attempt), 30.0))
                continue

            if response.status_code in RETRYABLE_STATUS_CODES:
                if attempt >= self.max_retries:
                    _ = response.raise_for_status()
                retry_after_value: object = typing.cast(
                    object, response.headers.get("Retry-After")
                )
                retry_after: str | None = (
                    retry_after_value if isinstance(retry_after_value, str) else None
                )
                delay: float = self._retry_delay(retry_after, attempt)
                sleep(min(delay, 30.0))
                continue

            _ = response.raise_for_status()
            return response

        raise RuntimeError("Bugzilla request retry loop ended unexpectedly")

    @staticmethod
    def _retry_delay(retry_after: str | None, attempt: int) -> float:
        if retry_after is None:
            return pow(2.0, attempt)
        try:
            return max(0.0, float(retry_after))
        except ValueError:
            try:
                retry_at: datetime = parsedate_to_datetime(retry_after)
            except (TypeError, ValueError, OverflowError):
                return pow(2.0, attempt)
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
                payload: object = typing.cast(object, response.json())
            except ValueError:
                self.partial_response_count += 1
                break
            page: list[object] = []
            payload_mapping: Mapping[object, object] | None = _as_mapping(payload)
            bugs_value: object = (
                payload_mapping.get("bugs") if payload_mapping is not None else None
            )
            if isinstance(bugs_value, list):
                page = typing.cast(list[object], typing.cast(object, bugs_value))
            else:
                self.partial_response_count += 1

            for bug in page:
                if isinstance(bug, dict):
                    results.append(
                        typing.cast(BugzillaBug, typing.cast(object, bug))
                    )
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
            payload: object = typing.cast(object, response.json())
        except ValueError:
            self.partial_response_count += 1
            return descriptions
        payload_mapping: Mapping[object, object] | None = _as_mapping(payload)
        bugs_value: object = (
            payload_mapping.get("bugs") if payload_mapping is not None else None
        )
        bugs_mapping: Mapping[object, object] | None = _as_mapping(bugs_value)
        if bugs_mapping is None:
            return descriptions

        for raw_bug_id, raw_bug_comments in bugs_mapping.items():
            if not isinstance(raw_bug_id, str):
                continue
            try:
                bug_id: int = int(raw_bug_id)
            except (TypeError, ValueError):
                continue
            if bug_id not in descriptions or not isinstance(raw_bug_comments, dict):
                continue
            bug_comments: Mapping[object, object] = typing.cast(
                Mapping[object, object], raw_bug_comments
            )
            comments: object = bug_comments.get("comments")
            if not isinstance(comments, list):
                continue
            comment_values: list[object] = typing.cast(
                list[object], typing.cast(object, comments)
            )
            for raw_comment in comment_values:
                comment_mapping: Mapping[object, object] | None = _as_mapping(
                    raw_comment
                )
                if comment_mapping is None:
                    continue
                text: object = comment_mapping.get("text")
                if comment_mapping.get("count") == 0 and isinstance(text, str):
                    descriptions[bug_id] = text
                    break

        return descriptions

    def close(self) -> None:
        self.client.close()


def _as_mapping(value: object) -> Mapping[object, object] | None:
    if not isinstance(value, dict):
        return None
    return typing.cast(Mapping[object, object], typing.cast(object, value))
