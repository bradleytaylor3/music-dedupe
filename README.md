# music-dedupe

Find likely duplicate files by filename and sort them into a review folder,
without touching the "best" copy of each one.

Built for cleaning up a music library that's accumulated duplicates over
time (same song saved multiple times under slightly different filenames or
formats), but the matching/priority logic is data-driven so it can be pointed
at other file types too.

## How it decides

- **Grouping**: normalizes filenames (strips extension, case, common
  duplicate markers like `" (1)"`, `"- copy"`, leading track numbers) and
  groups exact matches; a secondary fuzzy pass (`difflib`) catches near-miss
  names above a similarity threshold.
- **Parent (kept in place)**: within each duplicate group, the file with the
  highest-priority extension wins — default order `.mp3 > .m4a > .wav >
  everything else` — with larger file size as the tiebreaker within the same
  format.
- **Everything else in the group** gets moved into a review folder,
  preserving its original relative path, so nothing collides or loses
  context. Nothing is ever deleted.
- **Dry run by default.** The script only scans and writes a report unless
  you pass `--execute`.

## Requirements

Python 3.10+, standard library only — no dependencies to install.

## Usage

```bash
# Dry run: prints the plan and writes a CSV report, moves nothing
python3 dedupe_music.py --source /path/to/your/music

# Review the report, then actually move duplicates
python3 dedupe_music.py --source /path/to/your/music --execute
```

Report is written to `<review-dir>/duplicate_report.csv` by default, with one
row per file: which group it's in, whether it was kept (`parent`) or moved
(`duplicate`), the match method/confidence, and where it went. Rows marked
`fuzzy` are near-matches rather than exact filename matches — worth a quick
manual look before trusting them.

### Config file

Copy `config.example.json` to `config.json`, fill in your paths, and run:

```bash
python3 dedupe_music.py --config config.json
```

CLI flags override the config file if both are given.

### Options

| Flag | Default | Description |
|---|---|---|
| `--source` | *(required)* | Root folder to scan |
| `--review-dir` | `<source>/_duplicates_review` | Where duplicates get moved |
| `--config` | — | Path to a JSON config file |
| `--execute` | off (dry run) | Actually move files |
| `--no-recurse` | off (recurses) | Only scan the top level of `--source` |
| `--threshold` | `0.92` | Fuzzy filename match threshold, 0–1 |
| `--extensions` | `.mp3,.m4a,.wav` | Extension priority order, comma-separated |
| `--report` | `<review-dir>/duplicate_report.csv` | Where to write the CSV report |

Re-running is idempotent — the review folder is excluded from scanning, so
files already sorted won't be reprocessed.
