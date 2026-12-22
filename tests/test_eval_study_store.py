"""Persistence and variance tests for multi-PR model studies."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ace_bench.eval_runs import EvalRunStore
from ace_bench.study_store import StudyStore


class StudyStoreTests(unittest.TestCase):
    def test_stores_human_baseline_and_repeated_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "eval.sqlite"
            with StudyStore(db) as store:
                store.create_study(
                    study_id="s1", name="100 PR pilot",
                    source_description="read-only shard", target_pr_count=1,
                    repeats_per_model=2, selection_seed=7,
                )
                store.upsert_instance(
                    study_id="s1", instance_id="owner/repo#3",
                    values={
                        "repo": "owner/repo", "pr_number": 3,
                        "pr_url": "https://github.com/owner/repo/pull/3",
                        "source_shard": "shard-001.sqlite",
                        "base_sha": "abc", "merge_sha": "def",
                        "human_files_json": ["src/a.py"],
                        "human_files_changed": 1,
                        "human_added_diff_lines": 4,
                        "human_removed_diff_lines": 1,
                        "human_net_diff_lines": 3,
                        "human_nonblank_added_lines": 3,
                        "human_nonblank_removed_lines": 1,
                        "human_diff_churn": 5,
                    },
                )
                for repetition, added in ((1, 5), (2, 7)):
                    run_id = store.start_run(
                        study_id="s1", instance_id="owner/repo#3",
                        provider="test", model_name="model-x", repetition=repetition,
                        model_version="v1", metadata={"blind_to_human": 1},
                    )
                    store.finish_run(
                        run_id, values={
                            "files_changed": 1, "added_diff_lines": added,
                            "removed_diff_lines": 1, "diff_churn": added + 1,
                            "ace_score": 0.5, "craft_score": 0.6,
                            "tests_status": "passed", "tests_passed": 4,
                            "tests_total": 4,
                        },
                    )
                conn = sqlite3.connect(db)
                baseline = conn.execute(
                    "SELECT pr_url,human_added_diff_lines,human_nonblank_added_lines "
                    "FROM eval_study_instances WHERE study_id='s1'"
                ).fetchone()
                variance = conn.execute(
                    "SELECT n,variance_ace_population,variance_diff_churn_population "
                    "FROM eval_study_run_variance WHERE study_id='s1'"
                ).fetchone()
                conn.close()
                self.assertEqual(baseline, (
                    "https://github.com/owner/repo/pull/3", 4, 3
                ))
                self.assertEqual(variance[0], 2)
                self.assertAlmostEqual(variance[1], 0.0)
                self.assertAlmostEqual(variance[2], 1.0)

    def test_additive_schema_preserves_existing_eval_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "eval.sqlite"
            with EvalRunStore(db) as runs:
                run_id = runs.start_run(
                    instance_id="owner/repo#1", model_name="old-run",
                    agent_name="stub",
                )
                runs.finish_run(run_id, ace_score=0.75)
            with StudyStore(db) as study:
                study.create_study(
                    study_id="s1", name="additive", source_description="test",
                    target_pr_count=0,
                )
            conn = sqlite3.connect(db)
            old_count = conn.execute("SELECT COUNT(*) FROM eval_runs").fetchone()[0]
            new_tables = conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
                "AND name IN ('eval_studies','eval_study_instances','eval_study_runs')"
            ).fetchone()[0]
            conn.close()
            self.assertEqual(old_count, 1)
            self.assertEqual(new_tables, 3)


if __name__ == "__main__":
    unittest.main()
