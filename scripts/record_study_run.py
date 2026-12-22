#!/usr/bin/env python3
"""Persist a model patch and measured results in an ACE-Bench study DB."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "src"))

from ace_bench.eval_runs import default_eval_runs_db_path, patch_sha256  # noqa: E402
from ace_bench.eval_v0 import files_from_patch, score_agent_vs_human  # noqa: E402
from ace_bench.metrics import metrics_from_patch  # noqa: E402
from ace_bench.study_store import StudyStore  # noqa: E402


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def text_hash(value: str | None) -> str | None:
    if value is None:
        return None
    return hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()


def nonblank_counts(patch: str) -> tuple[int, int]:
    plus = sum(
        bool(line[1:].strip()) for line in patch.splitlines()
        if line.startswith("+") and not line.startswith("+++")
    )
    minus = sum(
        bool(line[1:].strip()) for line in patch.splitlines()
        if line.startswith("-") and not line.startswith("---")
    )
    return plus, minus


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=default_eval_runs_db_path())
    parser.add_argument("--study-id", required=True)
    parser.add_argument("--instance-id", required=True)
    parser.add_argument("--provider", required=True)
    parser.add_argument("--model", required=True, help="exact requested model ID")
    parser.add_argument("--model-version")
    parser.add_argument("--repetition", type=int, required=True)
    parser.add_argument("--patch", type=Path, required=True)
    parser.add_argument("--agent-files-json", help="changed paths for headerless hunks")
    parser.add_argument("--prompt-file", type=Path)
    parser.add_argument("--prompt-version", default="issue-context-v1")
    parser.add_argument("--context-mode", default="issue-only")
    parser.add_argument("--seed", type=int)
    parser.add_argument("--temperature", type=float)
    parser.add_argument("--provider-response-id")
    parser.add_argument("--system-fingerprint")
    parser.add_argument("--not-blind", action="store_true")
    parser.add_argument("--tests-status", choices=("passed", "failed", "unknown", "not_run"), default="unknown")
    parser.add_argument("--tests-passed", type=int)
    parser.add_argument("--tests-failed", type=int)
    parser.add_argument("--tests-skipped", type=int)
    parser.add_argument("--tests-total", type=int)
    parser.add_argument("--test-command")
    parser.add_argument("--test-exit-code", type=int)
    parser.add_argument("--test-duration-seconds", type=float)
    parser.add_argument("--elapsed-seconds", type=float)
    parser.add_argument("--input-tokens", type=int)
    parser.add_argument("--output-tokens", type=int)
    parser.add_argument("--cost-usd", type=float)
    parser.add_argument("--started-at")
    parser.add_argument("--finished-at")
    parser.add_argument("--notes", default="")
    args = parser.parse_args()
    if args.repetition < 1:
        parser.error("--repetition must be >= 1")

    patch = args.patch.read_text(encoding="utf-8")
    files = files_from_patch(patch)
    if not files and args.agent_files_json:
        files = json.loads(args.agent_files_json)
    if not files:
        parser.error("could not determine changed paths; pass --agent-files-json for headerless patches")
    prompt = args.prompt_file.read_text(encoding="utf-8") if args.prompt_file else None
    agent_metrics = metrics_from_patch(patch, files)
    nonblank_added, nonblank_removed = nonblank_counts(patch)
    added, removed = agent_metrics.added_lines, agent_metrics.removed_lines
    start = args.started_at or utc_now()

    with StudyStore(args.db) as store:
        row = store.conn.execute(
            "SELECT * FROM eval_study_instances WHERE study_id=? AND instance_id=?",
            (args.study_id, args.instance_id),
        ).fetchone()
        if row is None:
            parser.error(f"instance {args.instance_id} is not registered in study {args.study_id}")
        human_files = json.loads(row["human_files_json"] or "[]")
        tests_passed_for_score = args.tests_status != "failed"
        score = score_agent_vs_human(
            repo=row["repo"], pr_number=int(row["pr_number"]),
            human_files=human_files, human_patch=row["human_patch_text"],
            agent_patch=patch, agent_files=files,
            passed_tests=tests_passed_for_score, mode="thorough",
        )
        run_id = store.start_run(
            study_id=args.study_id, instance_id=args.instance_id,
            provider=args.provider, model_name=args.model,
            model_version=args.model_version, repetition=args.repetition,
            metadata={
                "started_at": start,
                "blind_to_human": int(not args.not_blind),
                "prompt_version": args.prompt_version,
                "prompt_sha256": text_hash(prompt),
                "context_mode": args.context_mode,
                "seed": args.seed,
                "temperature": args.temperature,
                "provider_response_id": args.provider_response_id,
                "system_fingerprint": args.system_fingerprint,
            },
        )
        metrics = {
            "ast_proxy": next((n for n in score.notes if "AST" in n or "proxy" in n), None),
            "human_test_status": row["human_tests_status"],
            "test_status": args.tests_status,
            "score_notes": score.notes,
        }
        store.finish_run(
            run_id, values={
                "finished_at": args.finished_at or utc_now(),
                "status": "completed",
                "patch_sha256": patch_sha256(patch),
                "patch_text": patch,
                "files_changed": len(files),
                "files_json": files,
                "added_diff_lines": added,
                "removed_diff_lines": removed,
                "net_diff_lines": added - removed,
                "nonblank_added_lines": nonblank_added,
                "nonblank_removed_lines": nonblank_removed,
                "diff_churn": added + removed,
                "file_drift": int(score.boundary["symmetric_diff_size"]),
                "ace_score": score.ace_score,
                "craft_score": score.craft_score,
                "craft_json": score.craft,
                "tests_status": args.tests_status,
                "tests_passed": args.tests_passed,
                "tests_failed": args.tests_failed,
                "tests_skipped": args.tests_skipped,
                "tests_total": args.tests_total,
                "test_command": args.test_command,
                "test_exit_code": args.test_exit_code,
                "test_duration_seconds": args.test_duration_seconds,
                "elapsed_seconds": args.elapsed_seconds,
                "input_tokens": args.input_tokens,
                "output_tokens": args.output_tokens,
                "cost_usd": args.cost_usd,
                "metrics_json": metrics,
                "notes": args.notes,
            },
        )
    print(json.dumps({
        "run_id": run_id, "study_id": args.study_id,
        "instance_id": args.instance_id, "provider": args.provider,
        "model": args.model, "repetition": args.repetition,
        "files_changed": len(files), "added_diff_lines": added,
        "removed_diff_lines": removed, "net_diff_lines": added - removed,
        "nonblank_added_lines": nonblank_added,
        "nonblank_removed_lines": nonblank_removed,
        "diff_churn": added + removed, "file_drift": score.boundary["symmetric_diff_size"],
        "ace_score": score.ace_score, "craft_score": score.craft_score,
        "tests_status": args.tests_status, "patch_sha256": patch_sha256(patch),
    }, indent=2))


if __name__ == "__main__":
    main()
