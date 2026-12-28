#!/usr/bin/env python3
"""Tabulate PAI collection coverage or released scores (--release).

Computes collection summaries from the on-disk per-block files (DONE.json / FAILED.json and each
block's data_wide.parquet), which are the authoritative current state, not from the
append-only manifest, which can carry duplicate multi-run rows.

Outputs (also printed as GitHub-flavored Markdown):
    <out>/pai_summary.csv           one row per year (totals + on-disk sizes)
    <out>/pai_summary_by_state.csv  collection by year and state
    <out>/pai_release_by_state.csv  release hierarchy with --release

Usage:
    uv run scripts/data_summary.py [--data-dir data] [--out docs] [--years 2022-2023 2023-2024]
"""

import argparse
import os
import sys
from collections import defaultdict
from pathlib import Path

import pyarrow.parquet as pq

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pai_common import (  # noqa: E402
    BLOCK_TABLES,
    CANONICAL_THEME_SLUGS,
    DONE_JSON,
    FAILED_JSON,
    MANIFEST_FAILED,
    OVERALL_COL,
    STATUS_EMPTY,
    STATUS_NO_DATA,
    STATUS_WITH_DATA,
    YEARS,
    write_csv_rows,
)
from pai_stores import BlockStore  # noqa: E402


def human_mb(num_bytes: int) -> float:
    return round(num_bytes / 1_048_576, 1)


def _new_state() -> dict[str, float]:
    return {
        "with_data": 0,
        "no_data": 0,
        "empty": 0,
        "failed": 0,
        "gp_count": 0,
        "score_rows": 0,
        "overall_sum": 0.0,
        "overall_n": 0,
    }


def sum_overall(rows: list[dict[str, object]]) -> tuple[float, int]:
    """Return (sum, n) of the overall PAI score column of a per-block wide table."""
    total, n = 0.0, 0
    for row in rows:
        v = row.get(OVERALL_COL)
        if v is not None:
            total += float(v)  # type: ignore[arg-type]
            n += 1
    return total, n


def walk_year(store: BlockStore, year: str) -> tuple[dict[str, dict], set, int, int]:
    """Per-state coverage + GP/score counts + overall-score stats + uncompressed bytes.

    Byte totals come from the store, which reads them from the compaction manifest
    once a year is archived — so the reported sizes stay the sizes of the data, not
    of whatever container currently holds it.
    """
    per_state: dict[str, dict] = defaultdict(_new_state)
    districts: set[tuple[str, str]] = set()
    data_bytes, html_bytes = store.sizes(year)

    wide_table = BLOCK_TABLES["wide"]
    for blk in store.iter_blocks(year, names={DONE_JSON, FAILED_JSON, wide_table}):
        d = None
        for name in (DONE_JSON, FAILED_JSON):
            if blk.exists(name):
                try:
                    d = blk.json(name)
                except ValueError:
                    d = {"status": "done_unreadable_json"}
                break
        if d is None:
            continue
        state = d.get("state") or "(unknown)"
        status = d.get("status", "?")
        ps = per_state[state]
        if status in STATUS_WITH_DATA:
            ps["with_data"] += 1
            ps["gp_count"] += int(d.get("gp_rows", 0) or 0)
            ps["score_rows"] += int(d.get("score_rows", 0) or 0)
            s, n = sum_overall(blk.rows(wide_table))
            ps["overall_sum"] += s
            ps["overall_n"] += n
        elif status in STATUS_NO_DATA:
            ps["no_data"] += 1
        elif status in STATUS_EMPTY:
            ps["empty"] += 1
        elif status in MANIFEST_FAILED:
            ps["failed"] += 1
        if d.get("district"):
            districts.add((state, d["district"]))

    return per_state, districts, data_bytes, html_bytes


def build(data_dir: Path, years: list[str]) -> tuple[list[dict], list[dict]]:
    year_rows: list[dict] = []
    state_rows: list[dict] = []

    store = BlockStore(data_dir)
    for year in years:
        if store.mode(year) == "missing":
            continue
        per_state, districts, data_bytes, html_bytes = walk_year(store, year)

        states = sorted(s for s in per_state if s != "(unknown)")
        tot = _new_state()
        states_with_data = 0
        for state in states:
            ps = per_state[state]
            mean_overall = round(ps["overall_sum"] / ps["overall_n"], 2) if ps["overall_n"] else ""
            state_rows.append(
                {
                    "year": year,
                    "state": state,
                    "blocks_with_data": ps["with_data"],
                    "blocks_no_data": ps["no_data"] + ps["empty"],
                    "gp_count": ps["gp_count"],
                    "score_rows": ps["score_rows"],
                    "mean_overall_pai": mean_overall,
                }
            )
            for k in ("with_data", "no_data", "empty", "failed", "gp_count", "score_rows"):
                tot[k] += ps[k]
            if ps["with_data"] > 0:
                states_with_data += 1

        year_rows.append(
            {
                "year": year,
                "states_total": len(states),
                "states_with_data": states_with_data,
                "districts": len(districts),
                "blocks_with_data": tot["with_data"],
                "blocks_no_data": tot["no_data"] + tot["empty"],
                "blocks_failed": tot["failed"],
                "gp_count": tot["gp_count"],
                "score_rows": tot["score_rows"],
                "data_mb": human_mb(data_bytes),
                "html_mb": human_mb(html_bytes),
            }
        )

    return year_rows, state_rows


def markdown_table(rows: list[dict]) -> str:
    if not rows:
        return "(no data)\n"
    cols = list(rows[0].keys())
    out = [
        "| " + " | ".join(cols) + " |",
        "| " + " | ".join("---" for _ in cols) + " |",
    ]
    for r in rows:
        out.append(
            "| "
            + " | ".join(f"{r[c]:,}" if isinstance(r[c], int) else str(r[c]) for c in cols)
            + " |"
        )
    return "\n".join(out) + "\n"


def release_rows(release: Path) -> list[dict]:
    """Group every hierarchy row, including states without any published scores."""
    table = pq.read_table(
        release / "pai_gp.parquet", columns=["year", "state", "score_available", OVERALL_COL]
    )
    groups = table.group_by(["year", "state"]).aggregate(
        [("score_available", "sum"), (OVERALL_COL, "mean")]
    )
    rows = []
    for group in groups.sort_by([("year", "ascending"), ("state", "ascending")]).to_pylist():
        n = group["score_available_sum"]
        mean = group[f"{OVERALL_COL}_mean"]
        rows.append(
            {
                "year": group["year"],
                "state": group["state"],
                "gp_count": n,
                "score_rows": n * len(CANONICAL_THEME_SLUGS),
                "mean_overall_pai": round(mean, 2) if mean is not None else "",
            }
        )
    return rows


def main() -> int:
    p = argparse.ArgumentParser(description="Tabulate PAI scrape coverage")
    p.add_argument("--data-dir", default="data")
    p.add_argument("--out", default="docs")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--years", nargs="+", default=YEARS)
    mode.add_argument("--release", action="store_true", help="Summarize the release hierarchy only")
    args = p.parse_args()

    data_dir = Path(args.data_dir)
    if not data_dir.exists():
        print(f"Error: data dir not found: {data_dir}", file=sys.stderr)
        return 1

    out = Path(args.out)
    if args.release:
        rows = release_rows(data_dir / "release")
        write_csv_rows(out / "pai_release_by_state.csv", rows)
        print(markdown_table(rows))
        return 0

    year_rows, state_rows = build(data_dir, args.years)
    if not year_rows:
        p.error("No collection blocks found. Use --release for the committed data.")
    write_csv_rows(out / "pai_summary.csv", year_rows)
    write_csv_rows(out / "pai_summary_by_state.csv", state_rows)

    print("## PAI coverage — year totals\n")
    print(markdown_table(year_rows))
    print("\n## PAI coverage — by state and year\n")
    print(markdown_table(state_rows))
    print(f"\nWrote {out / 'pai_summary.csv'} and {out / 'pai_summary_by_state.csv'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
