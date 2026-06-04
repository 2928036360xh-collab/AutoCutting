#!/usr/bin/env python3
"""Backfill the review/ tier for existing fuzz runs.

Scans <run>/noise/flaky/*.json and moves payloads with replay_vote
``2 <= passes < required`` to <run>/review/. Run flaky candidates whose
replay produced only one vote stay in noise/flaky/.

Usage:
    python scripts/backfill_review.py fuzz_runs/*/  [--dry-run]
"""
from __future__ import annotations
import argparse, json, shutil, sys
from pathlib import Path


def backfill_run(run_dir: Path, dry_run: bool) -> tuple[int, int]:
    flaky_dir = run_dir / "noise" / "flaky"
    if not flaky_dir.is_dir():
        return (0, 0)
    review_dir = run_dir / "review"
    moved = 0
    kept = 0
    for src in sorted(flaky_dir.glob("*.json")):
        try:
            payload = json.loads(src.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"[skip] {src}: {e}", file=sys.stderr)
            continue
        rv = payload.get("replay_vote") or {}
        passes = rv.get("passes")
        required = rv.get("required")
        if isinstance(passes, int) and isinstance(required, int) and 2 <= passes < required:
            if not dry_run:
                review_dir.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(review_dir / src.name))
            moved += 1
        else:
            kept += 1
    return (moved, kept)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("runs", nargs="+", type=Path, help="Run directories (each contains noise/flaky/).")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    total_moved = total_kept = 0
    for run in args.runs:
        if not run.is_dir():
            continue
        m, k = backfill_run(run, args.dry_run)
        if m or k:
            print(f"{run}: moved={m} kept_flaky={k}")
        total_moved += m
        total_kept += k
    print(f"TOTAL moved={total_moved} kept_flaky={total_kept}{' (dry-run)' if args.dry_run else ''}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
