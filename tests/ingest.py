import unittest
import typing
from unittest.mock import patch

import httpx

from scripts.bugzilla import BugzillaBug, BugzillaClient
from scripts.ingest import build_dataset, parse_args, resolve_canonical_targets

def bug(
    bug_id: int,
    *,
    created: str = "2023-01-01T00:00:00Z",
    dupe_of: int | None = None,
    product: str = "Firefox",
    component: str = "General",
    complete: bool = True,
    resolution: str | None = None,
) -> BugzillaBug:
    value: dict[str, object] = {
        "id": bug_id,
        "summary": f"Bug {bug_id}",
        "creation_time": created,
        "product": product,
        "component": component,
    }
    if dupe_of is not None:
        value["dupe_of"] = dupe_of
    value["resolution"] = resolution or ("DUPLICATE" if dupe_of is not None else "")
    if not complete:
        del value["component"]
    return typing.cast(BugzillaBug, typing.cast(object, value))

class FakeBugzillaClient(BugzillaClient):
    def __init__(
        self,
        duplicate_bugs: list[BugzillaBug],
        distractors: list[BugzillaBug],
        target_bugs: list[BugzillaBug],
        descriptions: dict[int, str],
    ) -> None:
        super().__init__(max_retries=0)
        self.duplicate_bugs: list[BugzillaBug] = duplicate_bugs
        self.distractors: list[BugzillaBug] = distractors
        self.bugs_by_id: dict[int, BugzillaBug] = {
            item["id"]: item
            for item in duplicate_bugs + distractors + target_bugs
            if "id" in item
        }
        self.descriptions: dict[int, str] = descriptions
        self.requested_descriptions: list[list[int]] = []
        self.partial_response_count: int = 0

    @typing.override
    def search(self, *, page_size: int = 500, **params: str | int) -> list[BugzillaBug]:
        _ = page_size
        if params.get("resolution") == "DUPLICATE":
            return self.duplicate_bugs[: int(params.get("limit", len(self.duplicate_bugs)))]
        return self.distractors[: int(params.get("limit", len(self.distractors)))]

    @typing.override
    def get_bugs(self, ids: list[int]) -> list[BugzillaBug]:
        return [self.bugs_by_id[bug_id] for bug_id in ids if bug_id in self.bugs_by_id]

    @typing.override
    def get_descriptions(self, ids: list[int]) -> dict[int, str]:
        self.requested_descriptions.append(ids.copy())
        return {bug_id: self.descriptions[bug_id] for bug_id in ids if bug_id in self.descriptions}

class BugzillaClientTests(unittest.TestCase):
    def test_search_paginates_and_respects_total_limit(self) -> None:
        requested_offsets: list[str | None] = []
        payloads: list[dict[str, list[dict[str, object]]]] = [
            {"bugs": [{"id": 1}, {"id": 2}]},
            {"bugs": [{"id": 3}]},
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            offset: object = typing.cast(object, request.url.params.get("offset"))
            requested_offsets.append(offset if isinstance(offset, str) else None)
            return httpx.Response(200, json=payloads.pop(0))

        client: BugzillaClient = BugzillaClient(
            transport=httpx.MockTransport(handler),
            max_retries=0,
        )
        try:
            results: list[BugzillaBug] = client.search(limit=3, page_size=2)
        finally:
            client.close()

        self.assertEqual([1, 2, 3], [item.get("id") for item in results])
        self.assertEqual(["0", "2"], requested_offsets)

    def test_retries_rate_limit_and_tolerates_missing_comment_entries(self) -> None:
        attempts: list[int] = []

        def handler(_request: httpx.Request) -> httpx.Response:
            attempts.append(1)
            if len(attempts) == 1:
                return httpx.Response(429, headers={"Retry-After": "0"})
            if len(attempts) == 2:
                return httpx.Response(503, headers={"Retry-After": "0"})
            return httpx.Response(
                200,
                json={
                    "bugs": {
                        "1": {"comments": [{"count": 0, "text": "first report"}]},
                        "2": {"comments": []},
                    }
                },
            )

        client: BugzillaClient = BugzillaClient(
            transport=httpx.MockTransport(handler),
            max_retries=2,
        )
        try:
            with patch("scripts.bugzilla.sleep"):
                descriptions: dict[int, str] = client.get_descriptions([1, 2, 3])
        finally:
            client.close()

        self.assertEqual(3, len(attempts))
        self.assertEqual({1: "first report", 2: "", 3: ""}, descriptions)

    def test_duplicate_target_with_missing_link_is_not_treated_as_canonical(self) -> None:
        query: BugzillaBug = bug(1, dupe_of=2)
        incomplete_target: BugzillaBug = bug(2, resolution="DUPLICATE")
        client: FakeBugzillaClient = FakeBugzillaClient(
            [query],
            [],
            [incomplete_target],
            {},
        )
        self.addCleanup(client.close)

        resolutions = resolve_canonical_targets(
            [query],
            {1: query},
            client,
            batch_size=2,
        )

        self.assertEqual("partial_bug_response", resolutions[1].reason)
        self.assertIsNone(resolutions[1].target_id)

class IngestionTests(unittest.TestCase):
    def test_resolves_chains_and_excludes_invalid_or_unusable_records(self) -> None:
        queries: list[BugzillaBug] = [
            bug(100, created="2024-02-01T00:00:00Z", dupe_of=200),
            bug(101, created="2024-02-02T00:00:00Z", dupe_of=102),
            bug(103, created="2024-02-03T00:00:00Z", dupe_of=999),
            bug(104, created="2024-02-04T00:00:00Z", dupe_of=105),
            bug(106, created="2024-02-05T00:00:00Z", dupe_of=107),
            bug(108, created="2024-02-06T00:00:00Z", dupe_of=110, complete=False),
            bug(109, created="2024-02-07T00:00:00Z", dupe_of=111),
        ]
        distractors: list[BugzillaBug] = [bug(500), bug(100)]
        targets: list[BugzillaBug] = [
            bug(102, dupe_of=101),
            bug(105, created="2025-01-01T00:00:00Z", product="Core", component="DOM"),
            bug(107, product="Toolkit", component="Places"),
            bug(110, product="Core", component="Networking"),
            bug(111, product="Toolkit", component="General"),
            bug(200, dupe_of=300),
            bug(300, created="2020-01-01T00:00:00Z", product="Core", component="DOM"),
        ]
        descriptions: dict[int, str] = {
            bug_id: f"Description {bug_id}"
            for bug_id in [100, 101, 103, 104, 106, 108, 105, 110, 111, 300, 500]
        }
        client: FakeBugzillaClient = FakeBugzillaClient(
            queries,
            distractors,
            targets,
            descriptions,
        )
        self.addCleanup(client.close)

        result = build_dataset(
            client,
            query_count=7,
            distractor_count=2,
            batch_size=3,
        )

        self.assertEqual([(100, 300)], [(label.query_id, label.target_id) for label in result.labels])
        corpus_ids: set[int] = {report.id for report in result.corpus}
        query_ids: set[int] = {report.id for report in result.queries}
        self.assertTrue({300, 500, 105, 110, 111}.issubset(corpus_ids))
        self.assertEqual({100}, query_ids)
        self.assertTrue(query_ids.isdisjoint(corpus_ids))
        self.assertEqual(
            {
                "duplicate_cycle": 1,
                "inaccessible_target": 1,
                "missing_description": 2,
                "partial_bug_response": 1,
                "target_created_after_query": 1,
            },
            result.exclusions,
        )
        self.assertTrue(all(len(batch) <= 3 for batch in client.requested_descriptions))

    def test_cli_counts_are_configurable(self) -> None:
        args = parse_args(
            ["--query-count", "12", "--distractor-count", "34", "--batch-size", "7"]
        )
        parsed_counts: tuple[int, int, int] = (
            typing.cast(int, args.query_count),
            typing.cast(int, args.distractor_count),
            typing.cast(int, args.batch_size),
        )
        self.assertEqual((12, 34, 7), parsed_counts)

if __name__ == "__main__":
    _ = unittest.main()
