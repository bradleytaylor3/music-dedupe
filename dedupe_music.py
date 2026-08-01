#!/usr/bin/env python3
"""Find likely duplicate files by filename and sort them into a review folder.

Dry-run by default: scans, groups, and writes a CSV report without touching
any files. Pass --execute to actually move duplicates.

Usage:
    python dedupe_music.py --source /path/to/music [options]

See config.example.json for the config-file equivalent of the CLI flags.
"""

from __future__ import annotations

import argparse
import csv
import difflib
import json
import re
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_EXTENSION_PRIORITY = [".mp3", ".m4a", ".wav"]
DEFAULT_FUZZY_THRESHOLD = 0.92
DEFAULT_REVIEW_DIRNAME = "_duplicates_review"
DEFAULT_REPORT_NAME = "duplicate_report.csv"

# Patterns stripped from a lowercased, extension-less filename before comparing.
_DUPLICATE_MARKER_PATTERNS = [
    r"\s*\(\d+\)\s*$",       # "song (1)"
    r"[-_]\s*copy\s*\d*\s*$",  # "song - copy", "song_copy2"
    r"\s+copy\s*\d*\s*$",     # "song copy 2"
    r"^\d+[\s._-]+",          # leading track numbers "01 - ", "01. "
]
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


@dataclass
class Config:
    source_dir: Path
    review_dir: Path
    recurse: bool = True
    extension_priority: list[str] = field(
        default_factory=lambda: list(DEFAULT_EXTENSION_PRIORITY)
    )
    fuzzy_threshold: float = DEFAULT_FUZZY_THRESHOLD
    execute: bool = False
    report_path: Path | None = None

    def __post_init__(self) -> None:
        self.source_dir = self.source_dir.resolve()
        self.review_dir = self.review_dir.resolve()
        if self.report_path is None:
            self.report_path = self.review_dir / DEFAULT_REPORT_NAME
        else:
            self.report_path = self.report_path.resolve()
        self.extension_priority = [
            ext if ext.startswith(".") else f".{ext}"
            for ext in (e.lower() for e in self.extension_priority)
        ]


@dataclass
class FileEntry:
    path: Path
    normalized_key: str
    size: int
    match_method: str = "exact"
    match_confidence: float = 1.0


@dataclass
class PlannedMove:
    group_id: int
    decision: str  # "parent" or "duplicate"
    original_path: Path
    destination_path: Path | None
    match_method: str
    match_confidence: float
    extension_tier: int
    file_size: int


def normalize_filename(name: str) -> str:
    stem = Path(name).stem.lower()
    for pattern in _DUPLICATE_MARKER_PATTERNS:
        stem = re.sub(pattern, "", stem)
    stem = _NON_ALNUM_RE.sub(" ", stem).strip()
    return re.sub(r"\s+", " ", stem)


def discover_files(source_dir: Path, review_dir: Path, recurse: bool) -> list[Path]:
    files: list[Path] = []
    if recurse:
        for path in source_dir.rglob("*"):
            if not path.is_file():
                continue
            if review_dir in path.parents or path == review_dir:
                continue
            files.append(path)
    else:
        for path in source_dir.iterdir():
            if path.is_file():
                files.append(path)
    return files


def group_files(files: list[Path], fuzzy_threshold: float) -> dict[int, list[FileEntry]]:
    entries_by_key: dict[str, list[FileEntry]] = {}
    for path in files:
        key = normalize_filename(path.name)
        entry = FileEntry(path=path, normalized_key=key, size=path.stat().st_size)
        entries_by_key.setdefault(key, []).append(entry)

    # Union-find over normalized keys: merge keys that are near-duplicates of
    # each other (e.g. "song live" vs "song  live edit"), not just exact matches.
    keys = list(entries_by_key.keys())
    parent_key: dict[str, str] = {k: k for k in keys}
    merge_ratio: dict[str, float] = {}  # root key -> lowest ratio that formed it

    def find(k: str) -> str:
        while parent_key[k] != k:
            parent_key[k] = parent_key[parent_key[k]]
            k = parent_key[k]
        return k

    def union(a: str, b: str, ratio: float) -> None:
        ra, rb = find(a), find(b)
        if ra == rb:
            return
        parent_key[rb] = ra
        merge_ratio[ra] = min(merge_ratio.get(ra, ratio), merge_ratio.get(rb, ratio), ratio)

    for i in range(len(keys)):
        for j in range(i + 1, len(keys)):
            a, b = keys[i], keys[j]
            if find(a) == find(b):
                continue
            ratio = difflib.SequenceMatcher(None, a, b).ratio()
            if ratio >= fuzzy_threshold:
                union(a, b, ratio)

    groups: dict[str, list[FileEntry]] = {}
    for key, entries in entries_by_key.items():
        root = find(key)
        groups.setdefault(root, []).extend(entries)

    numbered_groups: dict[int, list[FileEntry]] = {}
    group_id = 0
    for root, entries in groups.items():
        if len(entries) < 2:
            continue
        # Groups formed purely from one normalized key are exact matches;
        # groups that merged multiple distinct keys are fuzzy matches.
        distinct_keys = {e.normalized_key for e in entries}
        if len(distinct_keys) > 1:
            ratio = merge_ratio.get(root, fuzzy_threshold)
            for entry in entries:
                entry.match_method = "fuzzy"
                entry.match_confidence = ratio
        numbered_groups[group_id] = entries
        group_id += 1
    return numbered_groups


def extension_tier(path: Path, extension_priority: list[str]) -> int:
    ext = path.suffix.lower()
    try:
        return extension_priority.index(ext)
    except ValueError:
        return len(extension_priority)  # lowest priority: "everything else"


def choose_parent(entries: list[FileEntry], extension_priority: list[str]) -> FileEntry:
    return min(
        entries,
        key=lambda e: (extension_tier(e.path, extension_priority), -e.size),
    )


def unique_destination(dest: Path) -> Path:
    if not dest.exists():
        return dest
    stem, suffix, parent = dest.stem, dest.suffix, dest.parent
    n = 1
    while True:
        candidate = parent / f"{stem}_{n}{suffix}"
        if not candidate.exists():
            return candidate
        n += 1


def plan_moves(
    groups: dict[int, list[FileEntry]], config: Config
) -> list[PlannedMove]:
    planned: list[PlannedMove] = []
    for group_id, entries in groups.items():
        parent = choose_parent(entries, config.extension_priority)
        for entry in entries:
            tier = extension_tier(entry.path, config.extension_priority)
            if entry is parent:
                planned.append(
                    PlannedMove(
                        group_id=group_id,
                        decision="parent",
                        original_path=entry.path,
                        destination_path=None,
                        match_method=entry.match_method,
                        match_confidence=entry.match_confidence,
                        extension_tier=tier,
                        file_size=entry.size,
                    )
                )
                continue
            rel_path = entry.path.relative_to(config.source_dir)
            dest = unique_destination(config.review_dir / rel_path)
            planned.append(
                PlannedMove(
                    group_id=group_id,
                    decision="duplicate",
                    original_path=entry.path,
                    destination_path=dest,
                    match_method=entry.match_method,
                    match_confidence=entry.match_confidence,
                    extension_tier=tier,
                    file_size=entry.size,
                )
            )
    return planned


def execute_moves(planned: list[PlannedMove]) -> None:
    for move in planned:
        if move.decision != "duplicate" or move.destination_path is None:
            continue
        move.destination_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(move.original_path), str(move.destination_path))


def write_report(planned: list[PlannedMove], report_path: Path) -> None:
    report_path.parent.mkdir(parents=True, exist_ok=True)
    with report_path.open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(
            [
                "group_id",
                "decision",
                "original_path",
                "destination_path",
                "match_method",
                "match_confidence",
                "extension_tier",
                "file_size_bytes",
            ]
        )
        for move in sorted(planned, key=lambda m: (m.group_id, m.decision != "parent")):
            writer.writerow(
                [
                    move.group_id,
                    move.decision,
                    move.original_path,
                    move.destination_path or "",
                    move.match_method,
                    f"{move.match_confidence:.3f}",
                    move.extension_tier,
                    move.file_size,
                ]
            )


def print_summary(planned: list[PlannedMove], config: Config) -> None:
    group_ids = {m.group_id for m in planned}
    duplicates = [m for m in planned if m.decision == "duplicate"]
    mode = "EXECUTE" if config.execute else "DRY RUN"
    print(f"[{mode}] source={config.source_dir}")
    print(f"[{mode}] review_dir={config.review_dir}")
    print(f"[{mode}] {len(group_ids)} duplicate group(s), {len(duplicates)} file(s) to move")
    for gid in sorted(group_ids):
        group_moves = [m for m in planned if m.group_id == gid]
        parent = next(m for m in group_moves if m.decision == "parent")
        print(f"  group {gid}: parent -> {parent.original_path}")
        for m in group_moves:
            if m.decision == "duplicate":
                print(
                    f"    duplicate ({m.match_method}, conf={m.match_confidence:.2f}) "
                    f"-> {m.original_path}  =>  {m.destination_path}"
                )
    print(f"[{mode}] report written to {config.report_path}")
    if not config.execute:
        print("[DRY RUN] no files were moved. Re-run with --execute to apply.")


def load_config_file(path: Path) -> dict:
    with path.open() as f:
        return json.load(f)


def build_config(args: argparse.Namespace) -> Config:
    file_data: dict = {}
    if args.config:
        file_data = load_config_file(Path(args.config))

    def pick(cli_value, key, default):
        if cli_value is not None:
            return cli_value
        return file_data.get(key, default)

    source_dir = pick(args.source, "source_dir", None)
    if not source_dir:
        raise SystemExit("A source directory is required (--source or config source_dir).")

    review_dir = pick(args.review_dir, "review_dir", None)
    review_dir = Path(review_dir) if review_dir else Path(source_dir) / DEFAULT_REVIEW_DIRNAME

    recurse = file_data.get("recurse", True)
    if args.no_recurse:
        recurse = False

    extensions = pick(
        args.extensions.split(",") if args.extensions else None,
        "extension_priority",
        list(DEFAULT_EXTENSION_PRIORITY),
    )

    threshold = pick(args.threshold, "fuzzy_threshold", DEFAULT_FUZZY_THRESHOLD)

    report_path = pick(args.report, "report_path", None)
    report_path = Path(report_path) if report_path else None

    execute = args.execute or file_data.get("execute", False)

    return Config(
        source_dir=Path(source_dir),
        review_dir=review_dir,
        recurse=recurse,
        extension_priority=list(extensions),
        fuzzy_threshold=float(threshold),
        execute=execute,
        report_path=report_path,
    )


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", help="Root folder to scan.")
    parser.add_argument("--review-dir", help="Folder to move duplicates into.")
    parser.add_argument("--config", help="Path to a JSON config file.")
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Actually move duplicate files. Without this flag, runs as a dry run.",
    )
    parser.add_argument(
        "--no-recurse",
        action="store_true",
        help="Only scan the top-level of --source, not subfolders.",
    )
    parser.add_argument(
        "--threshold",
        type=float,
        help=f"Fuzzy filename match threshold, 0-1 (default {DEFAULT_FUZZY_THRESHOLD}).",
    )
    parser.add_argument(
        "--extensions",
        help="Comma-separated extension priority order, e.g. .mp3,.m4a,.wav",
    )
    parser.add_argument("--report", help="Path to write the CSV report to.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    config = build_config(args)

    if not config.source_dir.is_dir():
        raise SystemExit(f"Source directory does not exist: {config.source_dir}")

    files = discover_files(config.source_dir, config.review_dir, config.recurse)
    groups = group_files(files, config.fuzzy_threshold)
    planned = plan_moves(groups, config)

    if config.execute:
        execute_moves(planned)

    write_report(planned, config.report_path)
    print_summary(planned, config)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
