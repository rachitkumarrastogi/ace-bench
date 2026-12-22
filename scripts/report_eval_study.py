#!/usr/bin/env python3
"""Generate a report from persistent ACE-Bench cohort and model-run records."""

from __future__ import annotations

import argparse
import json
import sqlite3
import statistics
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from ace_bench.eval_runs import default_eval_runs_db_path


def median(values: list[float | int]) -> float | None:
    return float(statistics.median(values)) if values else None


def fmt(value: float | None, digits: int = 2) -> str:
    return "n/a" if value is None else f"{value:.{digits}f}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=default_eval_runs_db_path())
    parser.add_argument("--study-id", required=True)
    parser.add_argument("--out", type=Path, default=Path("docs/EVAL_STUDY_REPORT.md"))
    args = parser.parse_args()
    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    study = conn.execute(
        "SELECT * FROM eval_studies WHERE study_id=?", (args.study_id,)
    ).fetchone()
    if study is None:
        parser.error(f"unknown study: {args.study_id}")
    instances = conn.execute(
        "SELECT * FROM eval_study_instances WHERE study_id=? ORDER BY repo,pr_number",
        (args.study_id,),
    ).fetchall()
    runs = conn.execute(
        "SELECT * FROM eval_study_runs WHERE study_id=? ORDER BY provider,model_name,instance_id,repetition",
        (args.study_id,),
    ).fetchall()
    summaries = conn.execute(
        """SELECT provider,model_name,COUNT(*) AS calls,
           SUM(status='completed') AS completed,
           SUM(status='failed') AS failed,
           SUM(patch_shape_status='missing_file_headers') AS missing_headers,
           SUM(tests_status='passed') AS test_passed,
           SUM(tests_status='failed') AS test_failed,
           SUM(tests_status IN ('unknown','not_run') OR tests_status IS NULL) AS tests_unrun,
           AVG(ace_score) AS mean_ace,AVG(diff_churn) AS mean_churn,
           AVG(file_drift) AS mean_file_drift,AVG(craft_score) AS mean_craft
           FROM eval_study_runs WHERE study_id=? GROUP BY provider,model_name
           ORDER BY provider,model_name""",
        (args.study_id,),
    ).fetchall()
    variances = conn.execute(
        "SELECT * FROM eval_study_run_variance WHERE study_id=? ORDER BY provider,model_name,instance_id",
        (args.study_id,),
    ).fetchall()
    conn.close()

    categories = Counter(r["task_type"] or "unclassified" for r in instances)
    languages = Counter(r["language"] or "unknown" for r in instances)
    sizes = Counter(r["size_bucket"] or "unknown" for r in instances)
    lines = [
        "# ACE-Bench evaluation study report", "",
        f"Generated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}",
        "", f"Study: {study['study_id']} — {study['name']}",
        f"Database: {args.db}", "", "## Coverage", "",
        f"- Status: **{study['status']}**",
        f"- PR baselines stored: **{len(instances)} / {study['target_pr_count']}**",
        f"- Unique repositories: **{len({r['repo'] for r in instances})}**",
        f"- Repetitions per model: **{study['repeats_per_model']}**",
        f"- Model attempts stored: **{len(runs)}**",
        "- Test status is reported from actual recorded commands; not-run/unknown is not counted as a pass.",
        "- ACE/craft are patch-shape metrics. They do not establish correctness when tests are not run.",
        "", "### Task-type balance", "", "| Task type | PRs |", "|---|---:|",
    ]
    lines += [f"| {k} | {v} |" for k,v in sorted(categories.items())]
    lines += ["", "### Language balance", "", "| Language family | PRs |", "|---|---:|"]
    lines += [f"| {k} | {v} |" for k,v in sorted(languages.items())]
    lines += ["", "### Human patch-size balance", "", "| Bucket | PRs |", "|---|---:|"]
    lines += [f"| {k} | {v} |" for k,v in sorted(sizes.items())]
    lines += [
        "", "## Model results", "",
        "| Provider | Model | Calls | Completed | Failed | Missing diff headers | Tests passed | Tests failed | Tests unrun | Mean ACE | Mean churn | Mean file drift | Mean craft |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    if not summaries:
        lines.append("| — | No model runs yet | 0 | 0 | 0 | 0 | 0 | 0 | 0 | n/a | n/a | n/a | n/a |")
    for r in summaries:
        lines.append(
            f"| {r['provider']} | {r['model_name']} | {r['calls']} | {r['completed']} | {r['failed']} | "
            f"{r['missing_headers']} | {r['test_passed']} | {r['test_failed']} | {r['tests_unrun']} | "
            f"{fmt(r['mean_ace'],4)} | {fmt(r['mean_churn'],2)} | {fmt(r['mean_file_drift'],2)} | {fmt(r['mean_craft'],4)} |"
        )
    lines += ["", "### Repeat-run variance", ""]
    repeat_rows = [r for r in variances if r["n"] >= 2]
    if not repeat_rows:
        lines.append("No PR/model pair has two completed repetitions yet; variance is not estimable.")
    else:
        lines += [
            "| Provider | Model | PR | Repeats | ACE variance | Added-line variance | File-count variance | Churn variance |",
            "|---|---|---|---:|---:|---:|---:|---:|",
        ]
        for r in repeat_rows:
            lines.append(
                f"| {r['provider']} | {r['model_name']} | {r['instance_id']} | {r['n']} | "
                f"{fmt(r['variance_ace_population'],6)} | {fmt(r['variance_added_lines_population'],3)} | "
                f"{fmt(r['variance_files_changed_population'],3)} | {fmt(r['variance_diff_churn_population'],3)} |"
            )
    lines += [
        "", "## PR baselines and links", "",
        "| PR | Task | Language | Human files | Human added | Human removed | Human nonblank added | Human nonblank removed | Source shard |",
        "|---|---|---|---:|---:|---:|---:|---:|---|",
    ]
    for r in instances:
        url = r["pr_url"] or f"https://github.com/{r['repo']}/pull/{r['pr_number']}"
        lines.append(
            f"| [{r['repo']}#{r['pr_number']}]({url}) | {r['task_type'] or '—'} | {r['language'] or '—'} | "
            f"{r['human_files_changed']} | {r['human_added_diff_lines']} | {r['human_removed_diff_lines']} | "
            f"{r['human_nonblank_added_lines']} | {r['human_nonblank_removed_lines']} | {r['source_shard'] or '—'} |"
        )
    lines += ["", "## Run-level records", ""]
    if runs:
        lines += [
            "| Provider | Model | Version | PR | Repeat | Started UTC | Status | Patch shape | Tests | Added | Removed | Files | Patch hash |",
            "|---|---|---|---|---:|---|---|---|---|---:|---:|---:|---|",
        ]
        for r in runs:
            lines.append(
                f"| {r['provider']} | {r['model_name']} | {r['model_version'] or 'unknown'} | {r['instance_id']} | "
                f"{r['repetition']} | {r['started_at'] or 'unknown'} | {r['status']} | "
                f"{r['patch_shape_status'] or 'unknown'} | {r['tests_status'] or 'unknown'} | "
                f"{r['added_diff_lines'] if r['added_diff_lines'] is not None else '—'} | "
                f"{r['removed_diff_lines'] if r['removed_diff_lines'] is not None else '—'} | "
                f"{r['files_changed'] if r['files_changed'] is not None else '—'} | {r['patch_sha256'] or '—'} |"
            )
    else:
        lines.append("No model-run rows are recorded for this study.")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Wrote {args.out}")


if __name__ == "__main__":
    main()
