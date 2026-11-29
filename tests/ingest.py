from collections.abc import Callable
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import typing
import unittest
from unittest.mock import patch

import httpx

from scripts.bugzilla import BugzillaBug, BugzillaClient
from scripts.ingest import main, parse_args


def bug(bug_id: int) -> BugzillaBug:
    return {
        "id": bug_id,
        "summary": f"Bug {bug_id}",
        "description": f"Description {bug_id}",
    }


class BugzillaClientTests(unittest.TestCase):
    def client(
        self, handler: Callable[[httpx.Request], httpx.Response], *, max_retries: int = 0
    ) -> BugzillaClient:
        client = BugzillaClient(
            transport=httpx.MockTransport(handler), max_retries=max_retries
        )
        self.addCleanup(client.close)
        return client

    def test_search_counts_usable_unique_bugs_and_advances_by_raw_rows(self) -> None:
        pages: list[list[object]] = [
            [bug(1), {"id": True, "summary": "Summary", "description": "Description"}],
            [bug(1), {**bug(2), "description": " "}],
            [bug(4), {"id": 3}],
            [bug(5)],
        ]
        requests: list[httpx.QueryParams] = []

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual("/rest/bug", request.url.path)
            requests.append(request.url.params)
            return httpx.Response(200, json={"bugs": pages.pop(0)})

        results = self.client(handler).search(product="Firefox", limit=3, page_size=3)

        self.assertEqual([bug(1), bug(4), bug(5)], results)
        self.assertEqual(["0", "2", "4", "6"], [params["offset"] for params in requests])
        self.assertEqual(["3", "2", "2", "1"], [params["limit"] for params in requests])
        for params in requests:
            self.assertEqual("Firefox", params["product"])
            self.assertEqual("bug_id ASC", params["order"])
            self.assertEqual("id,summary,description,dupe_of", params["include_fields"])

    def test_malformed_page_fails_instead_of_returning_partial_results(self) -> None:
        for invalid_body in (b"<html>", b'{"bugs": {}}'):
            with self.subTest(invalid_body=invalid_body):
                responses = [
                    httpx.Response(200, json={"bugs": [bug(1)]}),
                    httpx.Response(200, content=invalid_body),
                ]

                def handler(_request: httpx.Request) -> httpx.Response:
                    return responses.pop(0)

                with self.assertRaisesRegex(httpx.DecodingError, "offset 1"):
                    _ = self.client(handler).search(limit=2)

    def test_retries_transient_http_errors(self) -> None:
        responses = [
            httpx.Response(429, headers={"Retry-After": "0"}),
            httpx.Response(503, headers={"Retry-After": "0"}),
            httpx.Response(200, json={"bugs": [bug(1)]}),
        ]

        def handler(_request: httpx.Request) -> httpx.Response:
            return responses.pop(0)

        with patch("scripts.bugzilla.sleep") as wait:
            results = self.client(handler, max_retries=2).search(limit=1)

        self.assertEqual([bug(1)], results)
        self.assertEqual(2, wait.call_count)

    def test_retry_after_beyond_budget_surfaces_http_error(self) -> None:
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, headers={"Retry-After": "60"})

        with patch("scripts.bugzilla.sleep") as wait:
            with self.assertRaises(httpx.HTTPStatusError):
                _ = self.client(handler, max_retries=2).search(limit=1)
        wait.assert_not_called()


class IngestionTests(unittest.TestCase):
    def test_cli_counts_are_configurable(self) -> None:
        defaults = parse_args([])
        self.assertEqual(10_000, typing.cast(int, defaults.limit))
        self.assertEqual(500, typing.cast(int, defaults.duplicate_count))
        args = parse_args(
            ["--limit", "12000", "--page-size", "100", "--duplicate-count", "0"]
        )
        self.assertEqual(12_000, typing.cast(int, args.limit))
        self.assertEqual(100, typing.cast(int, args.page_size))
        self.assertEqual(0, typing.cast(int, args.duplicate_count))

    def test_cli_writes_corpus_and_reports_exhaustion(self) -> None:
        offsets: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            offsets.append(request.url.params["offset"])
            return httpx.Response(200, json={"bugs": [bug(1)] if len(offsets) == 1 else []})

        client = BugzillaClient(transport=httpx.MockTransport(handler))
        self.addCleanup(client.close)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "data" / "corpus.jsonl"
            stdout = StringIO()
            with (
                patch("scripts.ingest.CORPUS_PATH", path),
                patch("scripts.ingest.BugzillaClient", return_value=client),
                redirect_stdout(stdout),
            ):
                main(["--limit", "2", "--duplicate-count", "0"])

            output = [
                typing.cast(object, json.loads(line))
                for line in path.read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual([bug(1)], output)
            self.assertEqual(["0", "1"], offsets)
            self.assertIn("1 total, 0 marked duplicate", stdout.getvalue())
            self.assertIn("ran out after 1 of 2 requested bugs", stdout.getvalue())
            self.assertEqual([path], list(path.parent.iterdir()))

    def test_cli_tops_up_duplicate_count_with_unique_linked_bugs(self) -> None:
        original_duplicate: BugzillaBug = {**bug(2), "dupe_of": 1}
        added_duplicate: BugzillaBug = {**bug(4), "dupe_of": 1}
        general_rows = [bug(1), original_duplicate]
        duplicate_rows: list[object] = [original_duplicate, bug(3), added_duplicate]
        duplicate_offsets: list[int] = []

        def handler(request: httpx.Request) -> httpx.Response:
            params = request.url.params
            if "resolution" not in params:
                return httpx.Response(200, json={"bugs": general_rows})
            self.assertEqual("DUPLICATE", params["resolution"])
            offset = int(params["offset"])
            duplicate_offsets.append(offset)
            return httpx.Response(
                200, json={"bugs": duplicate_rows[offset : offset + int(params["limit"])]}
            )

        client = BugzillaClient(transport=httpx.MockTransport(handler))
        self.addCleanup(client.close)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "corpus.jsonl"
            stdout = StringIO()
            with (
                patch("scripts.ingest.CORPUS_PATH", path),
                patch("scripts.ingest.BugzillaClient", return_value=client),
                redirect_stdout(stdout),
            ):
                main(["--limit", "2", "--duplicate-count", "2"])

            output = [
                typing.cast(object, json.loads(line))
                for line in path.read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual([bug(1), original_duplicate, added_duplicate], output)
            self.assertEqual([0, 2], duplicate_offsets)
            self.assertIn("3 total, 2 marked duplicate", stdout.getvalue())


if __name__ == "__main__":
    _ = unittest.main()
