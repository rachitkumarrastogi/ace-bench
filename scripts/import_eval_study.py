#!/usr/bin/env python3
"""Import a prepared ACE-Bench study into the persistent eval-runs database.

The source database is read-only. Existing eval_runs rows are preserved, and
re-importing a study is idempotent by study/PR/model/repetition identifiers.
"""

from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

from ace_bench.eval_runs import default_eval_runs_db_path
from ace_bench.study_store import StudyStore


def import_study(source_path: Path, target_path: Path) -> dict[str, int]:
    source = sqlite3.connect(f"file:{source_path}?mode=ro", uri=True)
    source.row_factory = sqlite3.Row
    counts = {"studies": 0, "instances": 0, "runs": 0}
    try:
        with StudyStore(target_path) as target:
            for study in source.execute("SELECT * FROM studies"):
                exists = target.conn.execute(
                    "SELECT 1 FROM eval_studies WHERE study_id=?",
                    (study["study_id"],),
                ).fetchone()
                if not exists:
                    target.conn.execute(
                        """INSERT INTO eval_studies(
                          study_id,name,created_at,source_description,target_pr_count,
                          selection_seed,repeats_per_model,status,config_json,notes)
                          VALUES(?,?,?,?,?,?,?,?,?,?)""",
                        tuple(study[k] for k in (
                            "study_id","name","created_at","source_description",
                            "target_pr_count","selection_seed","repeats_per_model",
                            "status","selection_rules_json","notes")),
                    )
                    counts["studies"] += 1

            for instance in source.execute("SELECT * FROM instances"):
                values = dict(instance)
                study_id = values.pop("study_id")
                instance_id = values.pop("instance_id")
                before = target.conn.execute(
                    "SELECT 1 FROM eval_study_instances WHERE study_id=? AND instance_id=?",
                    (study_id, instance_id),
                ).fetchone()
                target.upsert_instance(
                    study_id=study_id, instance_id=instance_id, values=values
                )
                counts["instances"] += int(before is None)

            target_columns = {
                r[1] for r in target.conn.execute(
                    "PRAGMA table_info(eval_study_runs)"
                ).fetchall()
            }
            source_columns = {
                r[1] for r in source.execute("PRAGMA table_info(model_runs)").fetchall()
            }
            common = sorted(target_columns & source_columns)
            for run in source.execute("SELECT * FROM model_runs"):
                cols = [c for c in common if c in run.keys()]
                placeholders = ",".join("?" for _ in cols)
                cur = target.conn.execute(
                    f"INSERT OR IGNORE INTO eval_study_runs({','.join(cols)}) "
                    f"VALUES({placeholders})",
                    [run[c] for c in cols],
                )
                counts["runs"] += cur.rowcount
            target.conn.commit()
    finally:
        source.close()
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True,
                        help="prepared study SQLite database (read-only)")
    parser.add_argument("--target", type=Path, default=default_eval_runs_db_path(),
                        help="persistent eval_runs SQLite database")
    args = parser.parse_args()
    if args.source.resolve() == args.target.resolve():
        parser.error("source and target must be different databases")
    print(import_study(args.source, args.target))


if __name__ == "__main__":
    main()
