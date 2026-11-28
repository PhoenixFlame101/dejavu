import argparse
import json
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import TypeGuard, TypedDict
import typing

import httpx

from scripts.bugzilla import BugzillaBug, BugzillaClient
from src.models import BugReport, DuplicateLabel

DATA_DIR: Path = Path("data")
DEFAULT_QUERY_COUNT: int = 100
DEFAULT_DISTRACTOR_COUNT: int = 1000
DEFAULT_BATCH_SIZE: int = 50

class CompleteBug(TypedDict):
    id: int
    summary: str
    creation_time: str
    product: str
    component: str

@dataclass
class CanonicalResolution:
    target_id: int | None
    reason: str | None

@dataclass
class IngestionResult:
    corpus: list[BugReport]
    queries: list[BugReport]
    labels: list[DuplicateLabel]
    exclusions: dict[str, int]

def is_bug_id(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0

def is_complete_bug(bug: BugzillaBug) -> TypeGuard[CompleteBug]:
    return (
        is_bug_id(bug.get("id"))
        and isinstance(bug.get("summary"), str)
        and isinstance(bug.get("creation_time"), str)
        and isinstance(bug.get("product"), str)
        and isinstance(bug.get("component"), str)
    )

def normalize(
    bug: CompleteBug,
    descriptions: Mapping[int, str],
) -> BugReport:
    return BugReport(
        id=bug["id"],
        title=bug["summary"],
        description=descriptions.get(bug["id"], ""),
        product=bug["product"],
        component=bug["component"],
        created_at=datetime.fromisoformat(bug["creation_time"]),
    )

def write_jsonl(
    path: Path,
    records: Iterable[BugReport | DuplicateLabel],
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as file:
        for record in records:
            _ = file.write(
                json.dumps(asdict(record), default=str, ensure_ascii=False) + "\n"
            )

def chunks(items: list[int], size: int = DEFAULT_BATCH_SIZE) -> Iterable[list[int]]:
    if size <= 0:
        raise ValueError("batch size must be positive")
    for index in range(0, len(items), size):
        yield items[index : index + size]

def _bug_id(bug: BugzillaBug) -> int | None:
    value: object = bug.get("id")
    return value if is_bug_id(value) else None

def _is_duplicate(bug: BugzillaBug) -> bool:
    return "dupe_of" in bug and bug.get("dupe_of") is not None

def resolve_canonical_targets(
    duplicate_bugs: Sequence[BugzillaBug],
    bugs_by_id: dict[int, BugzillaBug],
    client: BugzillaClient,
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> dict[int, CanonicalResolution]:
    """Follow duplicate links until a terminal report, a cycle, or a missing bug."""
    if batch_size <= 0:
        raise ValueError("batch size must be positive")

    resolutions: dict[int, CanonicalResolution] = {}
    pending: dict[int, int] = {}
    visited: dict[int, set[int]] = {}

    for bug in duplicate_bugs:
        query_id: int | None = _bug_id(bug)
        if query_id is None:
            continue
        raw_target_id: object = bug.get("dupe_of")
        if not is_bug_id(raw_target_id):
            resolutions[query_id] = CanonicalResolution(
                target_id=None,
                reason=(
                    "partial_bug_response"
                    if raw_target_id is None
                    else "invalid_duplicate_relationship"
                ),
            )
            continue
        pending[query_id] = raw_target_id
        visited[query_id] = {query_id}

    missing_ids: set[int] = set()
    while pending:
        ids_to_fetch: list[int] = sorted(
            {
                target_id
                for target_id in pending.values()
                if target_id not in bugs_by_id and target_id not in missing_ids
            }
        )
        for batch in chunks(ids_to_fetch, batch_size):
            try:
                fetched: list[BugzillaBug] = client.get_bugs(batch)
            except httpx.HTTPError:
                missing_ids.update(batch)
                continue

            returned_ids: set[int] = set()
            for bug in fetched:
                bug_id: int | None = _bug_id(bug)
                if bug_id is not None:
                    bugs_by_id[bug_id] = bug
                    returned_ids.add(bug_id)
            missing_ids.update(set(batch) - returned_ids)

        next_pending: dict[int, int] = {}
        for query_id, target_id in pending.items():
            if target_id in visited[query_id]:
                resolutions[query_id] = CanonicalResolution(
                    target_id=None,
                    reason="duplicate_cycle",
                )
                continue
            visited[query_id].add(target_id)

            target: BugzillaBug | None = bugs_by_id.get(target_id)
            if target is None:
                resolutions[query_id] = CanonicalResolution(
                    target_id=None,
                    reason="inaccessible_target",
                )
                continue

            raw_next_id: object = target.get("dupe_of")
            if raw_next_id is None:
                is_unresolved_duplicate: bool = (
                    "resolution" not in target
                    or target.get("resolution") == "DUPLICATE"
                )
                resolutions[query_id] = CanonicalResolution(
                    target_id=None if is_unresolved_duplicate else target_id,
                    reason=(
                        "partial_bug_response" if is_unresolved_duplicate else None
                    ),
                )
            elif is_bug_id(raw_next_id):
                next_pending[query_id] = raw_next_id
            else:
                resolutions[query_id] = CanonicalResolution(
                    target_id=None,
                    reason="partial_bug_response",
                )
        pending = next_pending

    return resolutions

def build_dataset(
    client: BugzillaClient,
    *,
    query_count: int = DEFAULT_QUERY_COUNT,
    distractor_count: int = DEFAULT_DISTRACTOR_COUNT,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> IngestionResult:
    if query_count < 0:
        raise ValueError("query count must not be negative")
    if distractor_count < 0:
        raise ValueError("distractor count must not be negative")
    if batch_size <= 0:
        raise ValueError("batch size must be positive")

    exclusions: Counter[str] = Counter()
    raw_duplicates: list[BugzillaBug] = client.search(
        product="Firefox",
        resolution="DUPLICATE",
        creation_time="2026-01-01",
        limit=query_count,
    )
    distractors: list[BugzillaBug] = client.search(
        product="Firefox",
        creation_time="2025-01-01",
        limit=distractor_count,
    )

    duplicates_by_id: dict[int, BugzillaBug] = {}
    bugs_by_id: dict[int, BugzillaBug] = {}
    for bug in raw_duplicates + distractors:
        bug_id: int | None = _bug_id(bug)
        if bug_id is None:
            exclusions["partial_bug_response"] += 1
            continue
        bugs_by_id[bug_id] = bug
    for bug in raw_duplicates:
        bug_id = _bug_id(bug)
        if bug_id is not None:
            duplicates_by_id[bug_id] = bug

    duplicate_bugs: list[BugzillaBug] = list(duplicates_by_id.values())
    resolutions: dict[int, CanonicalResolution] = resolve_canonical_targets(
        duplicate_bugs,
        bugs_by_id,
        client,
        batch_size=batch_size,
    )

    duplicate_ids: set[int] = set(duplicates_by_id)
    duplicate_ids.update(
        bug_id for bug_id, bug in bugs_by_id.items() if _is_duplicate(bug)
    )

    canonical_target_ids: set[int] = {
        resolution.target_id
        for resolution in resolutions.values()
        if resolution.target_id is not None
    }
    for resolution in resolutions.values():
        if resolution.reason is not None:
            exclusions[resolution.reason] += 1

    distractor_ids: set[int] = {
        bug_id
        for bug in distractors
        if (bug_id := _bug_id(bug)) is not None and bug_id not in duplicate_ids
    }
    corpus_candidate_ids: set[int] = distractor_ids | canonical_target_ids
    query_ids: set[int] = set(duplicates_by_id)
    report_candidate_ids: list[int] = sorted(corpus_candidate_ids | query_ids)

    descriptions: dict[int, str] = {}
    description_failures: set[int] = set()
    for batch in chunks(report_candidate_ids, batch_size):
        try:
            descriptions.update(client.get_descriptions(batch))
        except httpx.HTTPError:
            description_failures.update(batch)

    reports: dict[int, BugReport] = {}
    report_exclusions: dict[int, str] = {}
    for bug_id in report_candidate_ids:
        bug: BugzillaBug | None = bugs_by_id.get(bug_id)
        if bug is None or not is_complete_bug(bug):
            report_exclusions[bug_id] = "partial_bug_response"
            continue

        try:
            report: BugReport = normalize(bug, descriptions)
        except ValueError:
            report_exclusions[bug_id] = "invalid_creation_time"
            continue

        if bug_id in description_failures:
            report_exclusions[bug_id] = "description_request_failed"
            continue
        if not report.description.strip():
            report_exclusions[bug_id] = "missing_description"
            continue
        reports[bug_id] = report

    exclusions.update(Counter(report_exclusions.values()))

    labels: list[DuplicateLabel] = []
    queries_by_id: dict[int, BugReport] = {}
    for bug in duplicate_bugs:
        query_id: int | None = _bug_id(bug)
        if query_id is None:
            continue
        resolution: CanonicalResolution | None = resolutions.get(query_id)
        if resolution is None or resolution.target_id is None:
            continue

        query: BugReport | None = reports.get(query_id)
        target: BugReport | None = reports.get(resolution.target_id)
        if query is None or target is None:
            continue
        if target.created_at >= query.created_at:
            exclusions["target_created_after_query"] += 1
            continue

        labels.append(DuplicateLabel(query_id=query.id, target_id=target.id))
        queries_by_id[query_id] = query

    evaluation_query_ids: set[int] = {label.query_id for label in labels}
    corpus: list[BugReport] = [
        reports[bug_id]
        for bug_id in sorted(corpus_candidate_ids)
        if bug_id in reports
        and bug_id not in duplicate_ids
        and bug_id not in evaluation_query_ids
    ]
    queries: list[BugReport] = [
        queries_by_id[label.query_id]
        for label in labels
    ]

    # The client records malformed response pages/rows that cannot be tied to a bug ID.
    partial_response_count: object = getattr(client, "partial_response_count", 0)
    if isinstance(partial_response_count, int) and partial_response_count > 0:
        exclusions["partial_api_response"] += partial_response_count

    return IngestionResult(
        corpus=corpus,
        queries=queries,
        labels=labels,
        exclusions=dict(sorted(exclusions.items())),
    )

def _positive_int(value: str) -> int:
    parsed: int = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("value must be a positive integer")
    return parsed

def _non_negative_int(value: str) -> int:
    parsed: int = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("value must not be negative")
    return parsed

def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser: argparse.ArgumentParser = argparse.ArgumentParser(
        description="Build the Bugzilla duplicate retrieval dataset."
    )
    _ = parser.add_argument(
        "--query-count",
        type=_non_negative_int,
        default=DEFAULT_QUERY_COUNT,
        help="maximum duplicate reports to retrieve (default: %(default)s)",
    )
    _ = parser.add_argument(
        "--distractor-count",
        type=_non_negative_int,
        default=DEFAULT_DISTRACTOR_COUNT,
        help="maximum distractor reports to retrieve (default: %(default)s)",
    )
    _ = parser.add_argument(
        "--batch-size",
        type=_positive_int,
        default=DEFAULT_BATCH_SIZE,
        help="number of bug IDs per detail or comment request (default: %(default)s)",
    )
    return parser.parse_args(argv)

def main(argv: Sequence[str] | None = None) -> None:
    args: argparse.Namespace = parse_args(argv)
    query_count: int = typing.cast(int, args.query_count)
    distractor_count: int = typing.cast(int, args.distractor_count)
    batch_size: int = typing.cast(int, args.batch_size)
    client: BugzillaClient = BugzillaClient()
    try:
        result: IngestionResult = build_dataset(
            client,
            query_count=query_count,
            distractor_count=distractor_count,
            batch_size=batch_size,
        )
        write_jsonl(DATA_DIR / "corpus.jsonl", result.corpus)
        write_jsonl(DATA_DIR / "queries.jsonl", result.queries)
        write_jsonl(DATA_DIR / "labels.jsonl", result.labels)

        print(f"Corpus:  {len(result.corpus)}")
        print(f"Queries: {len(result.queries)}")
        print(f"Labels:  {len(result.labels)}")
        print("Exclusions (reports or relationships):")
        if result.exclusions:
            for reason, count in result.exclusions.items():
                print(f"  {reason}: {count}")
        else:
            print("  none")
    finally:
        client.close()

if __name__ == "__main__":
    main()
