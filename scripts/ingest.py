import argparse
from collections.abc import Iterable, Sequence
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import typing

import httpx

from scripts.bugzilla import BugzillaBug, BugzillaClient, DEFAULT_PAGE_SIZE

CORPUS_PATH = Path("data/corpus.jsonl")
DEFAULT_LIMIT = 10_000
DEFAULT_DUPLICATE_COUNT = 500


def write_jsonl(path: Path, bugs: Iterable[BugzillaBug]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as directory:
        temporary_path = Path(directory) / path.name
        with temporary_path.open("w", encoding="utf-8") as file:
            for bug in bugs:
                _ = file.write(json.dumps(bug, ensure_ascii=False) + "\n")
        _ = temporary_path.replace(path)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Extract a Firefox Bugzilla corpus for embedding."
    )
    _ = parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        help="target number of usable bugs (default: %(default)s)",
    )
    _ = parser.add_argument(
        "--page-size",
        type=int,
        default=DEFAULT_PAGE_SIZE,
        help="maximum number of rows to request per page (default: %(default)s)",
    )
    _ = parser.add_argument(
        "--duplicate-count",
        type=int,
        default=DEFAULT_DUPLICATE_COUNT,
        help="minimum number of linked duplicate reports to aim for (default: %(default)s)",
    )
    args = parser.parse_args(argv)
    if typing.cast(int, args.limit) <= 0:
        parser.error("--limit must be positive")
    if typing.cast(int, args.page_size) <= 0:
        parser.error("--page-size must be positive")
    if typing.cast(int, args.duplicate_count) < 0:
        parser.error("--duplicate-count must be nonnegative")
    return args


def main(argv: Sequence[str] | None = None) -> None:
    args = parse_args(argv)
    limit = typing.cast(int, args.limit)
    page_size = typing.cast(int, args.page_size)
    duplicate_target = typing.cast(int, args.duplicate_count)

    # build bugs_by_id with limit bugs and duplicate_target dupes
    client = BugzillaClient()
    try:
        bugs = client.search(product="Firefox", limit=limit,
                             page_size=page_size)
        bugs_by_id = {bug["id"]: bug for bug in bugs}
        duplicate_count = sum("dupe_of" in bug for bug in bugs)
        if duplicate_count < duplicate_target:
            duplicates = client.search(
                product="Firefox",
                limit=duplicate_target,
                page_size=page_size,
                duplicates_only=True,
            )
            for bug in duplicates:
                existing = bugs_by_id.get(bug["id"])
                if existing is not None and "dupe_of" in existing:
                    continue
                bugs_by_id[bug["id"]] = bug
                duplicate_count += 1
                if duplicate_count == duplicate_target:
                    break
    except httpx.HTTPError as error:
        raise SystemExit(f"Bugzilla extraction failed: {error}") from error
    finally:
        client.close()

    write_jsonl(CORPUS_PATH, (bugs_by_id[bug_id] for bug_id in sorted(bugs_by_id)))
    counts = f"{len(bugs_by_id):,} total, {duplicate_count:,} marked duplicate"
    print(f"Saved corpus to {CORPUS_PATH} ({counts}).")
    if len(bugs) < limit:
        print(f"The general search ran out after {len(bugs):,} of {limit:,} requested bugs.")
    if duplicate_count < duplicate_target:
        print(f"Bugzilla supplied {duplicate_count:,} of {duplicate_target:,} requested duplicates.")


if __name__ == "__main__":
    main()
