"""Persistent cohort, human-baseline, model-run, and repeat-variance store.

This schema is additive to ``eval_runs`` so existing ACE-Bench run databases
and consumers remain compatible. It keeps one immutable PR baseline per study
instance and every model repetition as its own timestamped row.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS eval_studies (
    study_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    source_description TEXT NOT NULL,
    target_pr_count INTEGER NOT NULL,
    selection_seed INTEGER,
    repeats_per_model INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL,
    config_json TEXT NOT NULL DEFAULT '{}',
    notes TEXT
);

CREATE TABLE IF NOT EXISTS eval_study_instances (
    study_id TEXT NOT NULL,
    instance_id TEXT NOT NULL,
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    pr_url TEXT,
    source_database TEXT,
    source_shard TEXT,
    merged_at TEXT,
    base_sha TEXT,
    merge_sha TEXT,
    title TEXT,
    body TEXT,
    task_type TEXT,
    language TEXT,
    size_bucket TEXT,
    human_patch_sha256 TEXT,
    human_patch_text TEXT,
    human_files_json TEXT NOT NULL DEFAULT '[]',
    human_files_changed INTEGER,
    human_added_diff_lines INTEGER,
    human_removed_diff_lines INTEGER,
    human_net_diff_lines INTEGER,
    human_nonblank_added_lines INTEGER,
    human_nonblank_removed_lines INTEGER,
    human_diff_churn INTEGER,
    human_metrics_json TEXT NOT NULL DEFAULT '{}',
    human_tests_status TEXT,
    human_tests_passed INTEGER,
    human_tests_total INTEGER,
    classification_method TEXT,
    PRIMARY KEY (study_id, instance_id),
    FOREIGN KEY (study_id) REFERENCES eval_studies(study_id)
);

CREATE INDEX IF NOT EXISTS idx_eval_study_instances_repo_pr
    ON eval_study_instances(repo, pr_number);
CREATE INDEX IF NOT EXISTS idx_eval_study_instances_type
    ON eval_study_instances(study_id, task_type, language);

CREATE TABLE IF NOT EXISTS eval_study_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    study_id TEXT NOT NULL,
    instance_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    model_name TEXT NOT NULL,
    model_version TEXT,
    repetition INTEGER NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    recorded_at TEXT NOT NULL,
    status TEXT NOT NULL,
    blind_to_human INTEGER NOT NULL DEFAULT 1,
    prompt_version TEXT,
    prompt_sha256 TEXT,
    prompt_text TEXT,
    context_mode TEXT,
    seed INTEGER,
    temperature REAL,
    provider_response_id TEXT,
    system_fingerprint TEXT,
    patch_sha256 TEXT,
    patch_shape_status TEXT,
    patch_text TEXT,
    files_changed INTEGER,
    files_json TEXT,
    added_diff_lines INTEGER,
    removed_diff_lines INTEGER,
    net_diff_lines INTEGER,
    nonblank_added_lines INTEGER,
    nonblank_removed_lines INTEGER,
    diff_churn INTEGER,
    file_drift INTEGER,
    ace_score REAL,
    craft_score REAL,
    craft_json TEXT,
    tests_status TEXT,
    tests_passed INTEGER,
    tests_failed INTEGER,
    tests_skipped INTEGER,
    tests_total INTEGER,
    test_command TEXT,
    test_exit_code INTEGER,
    test_duration_seconds REAL,
    elapsed_seconds REAL,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cost_usd REAL,
    metrics_json TEXT NOT NULL DEFAULT '{}',
    error TEXT,
    notes TEXT,
    UNIQUE (study_id, instance_id, provider, model_name, repetition),
    FOREIGN KEY (study_id, instance_id)
      REFERENCES eval_study_instances(study_id, instance_id)
);

CREATE INDEX IF NOT EXISTS idx_eval_study_runs_model
    ON eval_study_runs(study_id, provider, model_name, repetition);
CREATE INDEX IF NOT EXISTS idx_eval_study_runs_instance
    ON eval_study_runs(study_id, instance_id);

CREATE VIEW IF NOT EXISTS eval_study_run_variance AS
SELECT study_id, instance_id, provider, model_name, COUNT(*) AS n,
       AVG(ace_score) AS mean_ace,
       AVG(ace_score * ace_score) - AVG(ace_score) * AVG(ace_score) AS variance_ace_population,
       AVG(added_diff_lines) AS mean_added_lines,
       AVG(added_diff_lines * added_diff_lines) - AVG(added_diff_lines) * AVG(added_diff_lines) AS variance_added_lines_population,
       AVG(removed_diff_lines) AS mean_removed_lines,
       AVG(removed_diff_lines * removed_diff_lines) - AVG(removed_diff_lines) * AVG(removed_diff_lines) AS variance_removed_lines_population,
       AVG(files_changed) AS mean_files_changed,
       AVG(files_changed * files_changed) - AVG(files_changed) * AVG(files_changed) AS variance_files_changed_population,
       AVG(file_drift) AS mean_file_drift,
       AVG(file_drift * file_drift) - AVG(file_drift) * AVG(file_drift) AS variance_file_drift_population,
       AVG(diff_churn) AS mean_diff_churn,
       AVG(diff_churn * diff_churn) - AVG(diff_churn) * AVG(diff_churn) AS variance_diff_churn_population,
       AVG(craft_score) AS mean_craft,
       AVG(craft_score * craft_score) - AVG(craft_score) * AVG(craft_score) AS variance_craft_population
FROM eval_study_runs
WHERE status = 'completed'
GROUP BY study_id, instance_id, provider, model_name;
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class StudyStore:
    """SQLite interface for repeatable PR/model studies."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        run_columns = {
            row[1] for row in self.conn.execute(
                "PRAGMA table_info(eval_study_runs)"
            ).fetchall()
        }
        if "patch_shape_status" not in run_columns:
            self.conn.execute(
                "ALTER TABLE eval_study_runs ADD COLUMN patch_shape_status TEXT"
            )
        if "prompt_text" not in run_columns:
            self.conn.execute(
                "ALTER TABLE eval_study_runs ADD COLUMN prompt_text TEXT"
            )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> StudyStore:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def create_study(
        self, *, study_id: str, name: str, source_description: str,
        target_pr_count: int, repeats_per_model: int = 1,
        selection_seed: int | None = None, status: str = "prepared",
        config: dict[str, Any] | None = None, notes: str | None = None,
    ) -> None:
        self.conn.execute(
            """INSERT INTO eval_studies(
              study_id,name,created_at,source_description,target_pr_count,
              selection_seed,repeats_per_model,status,config_json,notes)
              VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (study_id,name,utc_now(),source_description,target_pr_count,
             selection_seed,repeats_per_model,status,
             json.dumps(config or {},sort_keys=True),notes),
        )
        self.conn.commit()

    def upsert_instance(self, *, study_id: str, instance_id: str,
                        values: dict[str, Any]) -> None:
        allowed = {r[1] for r in self.conn.execute(
            "PRAGMA table_info(eval_study_instances)").fetchall()} - {"study_id","instance_id"}
        data = {k:v for k,v in values.items() if k in allowed}
        for key in ("human_files_json","human_metrics_json"):
            if isinstance(data.get(key), (list,dict)):
                data[key] = json.dumps(data[key],sort_keys=True)
        cols = ["study_id","instance_id",*data]
        updates = ",".join(f"{k}=excluded.{k}" for k in data)
        self.conn.execute(
            f"INSERT INTO eval_study_instances({','.join(cols)}) "
            f"VALUES({','.join('?' for _ in cols)}) "
            f"ON CONFLICT(study_id,instance_id) DO UPDATE SET {updates}",
            [study_id,instance_id,*data.values()],
        )
        self.conn.commit()

    def start_run(self, *, study_id: str, instance_id: str, provider: str,
                  model_name: str, repetition: int, model_version: str | None = None,
                  metadata: dict[str, Any] | None = None) -> int:
        if repetition < 1 or not model_name.strip() or not provider.strip():
            raise ValueError("provider/model are required and repetition must be >= 1")
        meta = metadata or {}
        allowed = {r[1] for r in self.conn.execute(
            "PRAGMA table_info(eval_study_runs)").fetchall()} - {
                "id","study_id","instance_id","provider","model_name","model_version",
                "repetition","recorded_at","status"}
        row = {k:v for k,v in meta.items() if k in allowed}
        for key in ("files_json","craft_json","metrics_json"):
            if isinstance(row.get(key),(dict,list)):
                row[key] = json.dumps(row[key],sort_keys=True)
        cols=["study_id","instance_id","provider","model_name","model_version",
              "repetition","recorded_at","status",*row]
        vals=[study_id,instance_id,provider,model_name,model_version,repetition,
              utc_now(),"running",*row.values()]
        cur=self.conn.execute(
            f"INSERT INTO eval_study_runs({','.join(cols)}) "
            f"VALUES({','.join('?' for _ in cols)})",vals)
        self.conn.commit()
        return int(cur.lastrowid)

    def finish_run(self, run_id: int, *, status: str = "completed",
                   values: dict[str, Any] | None = None) -> None:
        allowed={r[1] for r in self.conn.execute(
            "PRAGMA table_info(eval_study_runs)").fetchall()} - {"id"}
        data={k:v for k,v in (values or {}).items() if k in allowed}
        data.setdefault("finished_at",utc_now())
        data.setdefault("status",status)
        for key in ("files_json","craft_json","metrics_json"):
            if isinstance(data.get(key),(dict,list)):
                data[key]=json.dumps(data[key],sort_keys=True)
        updates=",".join(f"{k}=?" for k in data)
        self.conn.execute(f"UPDATE eval_study_runs SET {updates} WHERE id=?",
                          [*data.values(),run_id])
        self.conn.commit()

