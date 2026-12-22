#!/usr/bin/env python3
"""Run a provider-backed model over a persisted ACE-Bench cohort.

Default context includes source at the base commit for the human-touched paths;
that is an explicit path-oracle setting, not a blind benchmark. An issue-only
blind mode is also available. Tests are marked not_run until executed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "src"))

from ace_bench.agents import AgentError, build_agent  # noqa: E402
from ace_bench.agents.base import AgentContext, issue_prompt  # noqa: E402
from ace_bench.eval_runs import default_eval_runs_db_path, patch_sha256  # noqa: E402
from ace_bench.eval_v0 import files_from_patch, score_agent_vs_human  # noqa: E402
from ace_bench.metrics import metrics_from_patch  # noqa: E402
from ace_bench.sandbox import (  # noqa: E402
    SandboxError, checkout_at_base_sha, default_work_root,
)
from ace_bench.study_store import StudyStore  # noqa: E402


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def nonblank_counts(patch: str) -> tuple[int, int]:
    added = sum(
        bool(line[1:].strip()) for line in patch.splitlines()
        if line.startswith("+") and not line.startswith("+++")
    )
    removed = sum(
        bool(line[1:].strip()) for line in patch.splitlines()
        if line.startswith("-") and not line.startswith("---")
    )
    return added, removed


def response_usage(meta: dict[str, Any], name: str) -> int | None:
    value = meta.get(name)
    return int(value) if isinstance(value, (int, float)) else None


def source_files(worktree: Path, paths: list[str], max_chars: int) -> dict[str, str]:
    """Load bounded UTF-8 source excerpts only from the checked-out base tree."""
    root = worktree.resolve()
    left = max_chars
    out: dict[str, str] = {}
    for rel in paths:
        if left <= 0:
            break
        path = (root / rel).resolve()
        try:
            path.relative_to(root)
        except ValueError:
            continue
        if not path.is_file():
            continue
        try:
            data = path.read_bytes()
            if b"\\0" in data:
                continue
            content = data.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        content = content[:left]
        out[rel] = content
        left -= len(content)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=default_eval_runs_db_path())
    parser.add_argument("--study-id", required=True)
    parser.add_argument("--provider", choices=("openai", "anthropic"), required=True)
    parser.add_argument("--model", required=True, help="exact provider model ID")
    parser.add_argument("--repeats", type=int, help="default: study repeats_per_model")
    parser.add_argument("--limit", type=int, help="default: all PRs in the study")
    parser.add_argument("--max-calls", type=int, default=300)
    parser.add_argument("--context-mode", choices=("issue+baseline-files", "issue-only-blind"),
                        default="issue+baseline-files")
    parser.add_argument("--max-source-chars", type=int, default=40000)
    parser.add_argument("--work-root", type=Path, default=default_work_root())
    parser.add_argument("--allow-paid", action="store_true",
                        help="required before any provider API calls")
    args = parser.parse_args()
    if not args.allow_paid:
        parser.error("provider-backed runs require --allow-paid")
    if not args.model.strip():
        parser.error("--model must be a non-empty exact model ID")
    key_name = "OPENAI_API_KEY" if args.provider == "openai" else "ANTHROPIC_API_KEY"
    if not os.environ.get(key_name, "").strip():
        parser.error(f"{key_name} is not set; no calls were made")

    with StudyStore(args.db) as store:
        study = store.conn.execute(
            "SELECT * FROM eval_studies WHERE study_id=?", (args.study_id,)
        ).fetchone()
        if study is None:
            parser.error(f"unknown study: {args.study_id}")
        repeats = args.repeats or int(study["repeats_per_model"])
        if repeats < 1:
            parser.error("--repeats must be >= 1")
        instances = store.conn.execute(
            "SELECT * FROM eval_study_instances WHERE study_id=? ORDER BY repo,pr_number",
            (args.study_id,),
        ).fetchall()
        if args.limit is not None:
            if args.limit < 1:
                parser.error("--limit must be >= 1")
            instances = instances[:args.limit]
        if not instances:
            parser.error("study has no registered PR instances")

        tasks: list[tuple[Any, int]] = []
        for row in instances:
            for repetition in range(1, repeats + 1):
                old = store.conn.execute(
                    """SELECT status FROM eval_study_runs WHERE study_id=? AND instance_id=?
                       AND provider=? AND model_name=? AND repetition=?""",
                    (args.study_id,row["instance_id"],args.provider,args.model,repetition),
                ).fetchone()
                if old is None:
                    tasks.append((row,repetition))
        if not tasks:
            print("All requested repetitions are already recorded; no calls made.")
            return 0
        if len(tasks) > args.max_calls:
            parser.error(
                f"would make {len(tasks)} calls, above --max-calls={args.max_calls}"
            )
        print(f"Starting {len(tasks)} {args.provider} calls for {len(instances)} PRs; "
              f"model={args.model}; repeats={repeats}.")

        contexts: dict[str, tuple[Path | None, dict[str, str], list[str]]] = {}
        for index, (row, repetition) in enumerate(tasks, 1):
            instance_id = row["instance_id"]
            try:
                if instance_id not in contexts:
                    if args.context_mode == "issue+baseline-files":
                        checkout = checkout_at_base_sha(
                            repo=row["repo"], base_sha=row["base_sha"],
                            work_root=args.work_root, title=row["title"],
                            body=row["body"], instance_id=instance_id,
                        )
                        human_paths = json.loads(row["human_files_json"] or "[]")
                        code = source_files(checkout.worktree,human_paths,args.max_source_chars)
                        contexts[instance_id] = (checkout.worktree,code,human_paths)
                    else:
                        contexts[instance_id] = (None,{},[])
                worktree, code_context, hinted_files = contexts[instance_id]
            except SandboxError as exc:
                run_id = store.start_run(
                    study_id=args.study_id, instance_id=instance_id,
                    provider=args.provider, model_name=args.model,
                    model_version=None, repetition=repetition,
                    metadata={"started_at":utc_now(),"blind_to_human":int(args.context_mode == "issue-only-blind"),
                              "context_mode":args.context_mode},
                )
                store.finish_run(run_id,status="checkout_failed",values={
                    "finished_at":utc_now(),"error":str(exc),
                    "notes":"base checkout failed before model inference"})
                print(json.dumps({"call":index,"run_id":run_id,"instance":instance_id,
                                  "repetition":repetition,"status":"checkout_failed",
                                  "error":str(exc)}),file=sys.stderr)
                continue
            context = AgentContext(
                instance_id=instance_id, repo=row["repo"],
                pr_number=int(row["pr_number"]), title=row["title"] or "",
                body=row["body"] or "", model_name=args.model,
                worktree=worktree, human_files=hinted_files,
                base_sha=row["base_sha"],source_context=code_context,
            )
            prompt = issue_prompt(context)
            started_at = utc_now()
            run_id = store.start_run(
                study_id=args.study_id, instance_id=row["instance_id"],
                provider=args.provider, model_name=args.model,
                model_version=None, repetition=repetition,
                metadata={
                    "started_at": started_at,
                    "blind_to_human": int(args.context_mode == "issue-only-blind"),
                    "prompt_version": "issue-context-v2",
                    "prompt_sha256": sha256(prompt),
                    "prompt_text": prompt,
                    "context_mode": args.context_mode,
                },
            )
            begun = time.monotonic()
            try:
                agent = build_agent(args.provider, model_name=args.model)
                result = agent.run(context)
                meta = result.meta or {}
                patch = result.patch_text or ""
                files = files_from_patch(patch)
                finished_at = utc_now()
                elapsed = time.monotonic() - begun
                human_files = json.loads(row["human_files_json"] or "[]")
                score = score_agent_vs_human(
                    repo=row["repo"], pr_number=int(row["pr_number"]),
                    human_files=human_files, human_patch=row["human_patch_text"],
                    agent_patch=patch, agent_files=files,
                    passed_tests=True, mode="thorough",
                )
                pm = metrics_from_patch(patch, files)
                nonblank_added, nonblank_removed = nonblank_counts(patch)
                status = "completed"
                patch_shape_status = "diff_headers_present" if files else "missing_file_headers"
                notes = [result.notes, "tests_status=not_run; ACE pass gate assumed for patch-shape scoring"]
                if args.context_mode == "issue+baseline-files":
                    notes.append("human file paths and base source were used as retrieval hints")
                if not files:
                    notes.append("model output had no parseable git diff file headers")
                store.finish_run(
                    run_id, status=status, values={
                        "finished_at": finished_at,
                        "model_version": meta.get("model", args.model),
                        "provider_response_id": meta.get("response_id"),
                        "system_fingerprint": meta.get("system_fingerprint"),
                        "patch_sha256": patch_sha256(patch),
                        "patch_shape_status": patch_shape_status,
                        "patch_text": patch,
                        "files_changed": len(files),
                        "files_json": files,
                        "added_diff_lines": pm.added_lines,
                        "removed_diff_lines": pm.removed_lines,
                        "net_diff_lines": pm.net_lines,
                        "nonblank_added_lines": nonblank_added,
                        "nonblank_removed_lines": nonblank_removed,
                        "diff_churn": pm.added_lines + pm.removed_lines,
                        "file_drift": int(score.boundary["symmetric_diff_size"]),
                        "ace_score": score.ace_score,
                        "craft_score": score.craft_score,
                        "craft_json": score.craft,
                        "tests_status": "not_run",
                        "elapsed_seconds": elapsed,
                        "input_tokens": response_usage(meta, "input_tokens"),
                        "output_tokens": response_usage(meta, "output_tokens"),
                        "metrics_json": {
                            "ast_proxy_notes": score.notes,
                            "context_mode": args.context_mode,
                            "source_context_file_count": len(code_context),
                            "source_context_char_count": sum(map(len,code_context.values())),
                            "test_gate_assumed_for_ACE": True,
                        },
                        "notes": "; ".join(x for x in notes if x),
                    },
                )
                print(json.dumps({
                    "call": index, "run_id": run_id, "instance": row["instance_id"],
                    "repetition": repetition, "status": status,
                    "patch_shape_status": patch_shape_status,
                    "files_changed": len(files), "added": pm.added_lines,
                    "removed": pm.removed_lines, "ace": score.ace_score,
                    "craft": score.craft_score,
                }))
            except AgentError as exc:
                store.finish_run(run_id,status="failed",values={
                    "finished_at":utc_now(),"error":str(exc),
                    "notes":"provider call failed before a usable patch was stored",
                })
                print(json.dumps({
                    "call":index,"run_id":run_id,"instance":row["instance_id"],
                    "repetition":repetition,"status":"failed","error":str(exc),
                }),file=sys.stderr)
            except Exception as exc:
                store.finish_run(run_id,status="failed",values={
                    "finished_at":utc_now(),"error":f"{type(exc).__name__}: {exc}",
                })
                print(json.dumps({
                    "call":index,"run_id":run_id,"instance":row["instance_id"],
                    "repetition":repetition,"status":"failed",
                    "error":f"{type(exc).__name__}: {exc}",
                }),file=sys.stderr)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
