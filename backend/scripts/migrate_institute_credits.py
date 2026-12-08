"""Reversible schema migration script for Manual Test Credit & Usage Limit columns.

Usage (from project root or backend/):
    python backend/scripts/migrate_institute_credits.py --upgrade
    python backend/scripts/migrate_institute_credits.py --downgrade
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from sqlalchemy import inspect

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.db.session import _ensure_credit_management_columns, engine  # noqa: E402


def _downgrade_credit_columns(sync_conn) -> None:
    """Safely removes credit columns on rollback without dropping institutes/sessions rows."""
    inspector = inspect(sync_conn)
    is_sqlite = sync_conn.dialect.name == "sqlite"

    if "exam_sessions" in inspector.get_table_names():
        sess_cols = {col["name"] for col in inspector.get_columns("exam_sessions")}
        sess_idxs = {idx["name"] for idx in inspector.get_indexes("exam_sessions")}
        if "ix_exam_sessions_contest_id" in sess_idxs:
            sync_conn.exec_driver_sql("DROP INDEX IF EXISTS ix_exam_sessions_contest_id")
        if "credit_consumed" in sess_cols:
            sync_conn.exec_driver_sql("ALTER TABLE exam_sessions DROP COLUMN credit_consumed")
        if "contest_id" in sess_cols:
            if is_sqlite:
                # SQLite cannot DROP COLUMN referenced by a FOREIGN KEY constraint directly; rebuild safely preserving all rows.
                fks = inspector.get_foreign_keys("exam_sessions")
                has_contest_fk = any("contest_id" in fk.get("constrained_columns", []) for fk in fks)
                if has_contest_fk:
                    keep_cols = [c["name"] for c in inspector.get_columns("exam_sessions") if c["name"] not in {"contest_id", "credit_consumed"}]
                    col_list = ", ".join(keep_cols)
                    sync_conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
                    sync_conn.exec_driver_sql("CREATE TABLE _exam_sessions_backup AS SELECT " + col_list + " FROM exam_sessions")
                    sync_conn.exec_driver_sql("DROP TABLE exam_sessions")
                    sync_conn.exec_driver_sql(
                        """
                        CREATE TABLE exam_sessions (
                            id INTEGER NOT NULL PRIMARY KEY,
                            institute_id INTEGER REFERENCES institutes(id) ON DELETE SET NULL,
                            exam_id INTEGER REFERENCES exams(id) ON DELETE SET NULL,
                            student_id INTEGER NOT NULL REFERENCES students(id) ON DELETE CASCADE,
                            ip_address VARCHAR(80) NOT NULL,
                            location VARCHAR(255),
                            network_isp VARCHAR(255),
                            status VARCHAR(30) NOT NULL DEFAULT 'IN_PROGRESS',
                            trust_score FLOAT NOT NULL DEFAULT 100.0,
                            is_frozen BOOLEAN NOT NULL DEFAULT 0,
                            freeze_reason VARCHAR(255),
                            consent_accepted_at DATETIME,
                            start_time DATETIME NOT NULL,
                            end_time DATETIME
                        )
                        """
                    )
                    sync_conn.exec_driver_sql(f"INSERT INTO exam_sessions ({col_list}) SELECT {col_list} FROM _exam_sessions_backup")
                    sync_conn.exec_driver_sql("DROP TABLE _exam_sessions_backup")
                    sync_conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_exam_sessions_institute_id ON exam_sessions (institute_id)")
                    sync_conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_exam_sessions_exam_id ON exam_sessions (exam_id)")
                    sync_conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_exam_sessions_student_id ON exam_sessions (student_id)")
                    sync_conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_exam_sessions_ip_address ON exam_sessions (ip_address)")
                    sync_conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_exam_sessions_start_time ON exam_sessions (start_time)")
                    sync_conn.exec_driver_sql("PRAGMA foreign_keys=ON")
                else:
                    sync_conn.exec_driver_sql("ALTER TABLE exam_sessions DROP COLUMN contest_id")
            else:
                sync_conn.exec_driver_sql("ALTER TABLE exam_sessions DROP COLUMN contest_id")

    if "institutes" in inspector.get_table_names():
        inst_cols = {col["name"] for col in inspector.get_columns("institutes")}
        credit_cols = {"plan_expiry", "tests_used", "test_limit"}
        if inst_cols & credit_cols:
            if is_sqlite:
                keep_cols = [c["name"] for c in inspector.get_columns("institutes") if c["name"] not in credit_cols]
                col_list = ", ".join(keep_cols)
                sync_conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
                sync_conn.exec_driver_sql(f"CREATE TABLE _institutes_backup AS SELECT {col_list} FROM institutes")
                sync_conn.exec_driver_sql("DROP TABLE institutes")
                sync_conn.exec_driver_sql(
                    """
                    CREATE TABLE institutes (
                        id INTEGER NOT NULL PRIMARY KEY,
                        uuid VARCHAR(36),
                        name VARCHAR(180) NOT NULL,
                        code VARCHAR(60) NOT NULL,
                        username VARCHAR(100) NOT NULL,
                        password_hash VARCHAR(255) NOT NULL,
                        contact_person VARCHAR(120),
                        phone VARCHAR(30),
                        email VARCHAR(255),
                        address TEXT,
                        website VARCHAR(255),
                        status VARCHAR(20) NOT NULL DEFAULT 'ACTIVE',
                        is_active BOOLEAN NOT NULL DEFAULT 1,
                        max_students INTEGER NOT NULL DEFAULT 500,
                        max_teachers INTEGER NOT NULL DEFAULT 25,
                        max_exams INTEGER NOT NULL DEFAULT 100,
                        deleted_at DATETIME,
                        created_at DATETIME NOT NULL,
                        updated_at DATETIME
                    )
                    """
                )
                sync_conn.exec_driver_sql(f"INSERT INTO institutes ({col_list}) SELECT {col_list} FROM _institutes_backup")
                sync_conn.exec_driver_sql("DROP TABLE _institutes_backup")
                sync_conn.exec_driver_sql("CREATE UNIQUE INDEX IF NOT EXISTS ix_institutes_uuid ON institutes (uuid)")
                sync_conn.exec_driver_sql("CREATE UNIQUE INDEX IF NOT EXISTS ix_institutes_name ON institutes (name)")
                sync_conn.exec_driver_sql("CREATE UNIQUE INDEX IF NOT EXISTS ix_institutes_code ON institutes (code)")
                sync_conn.exec_driver_sql("CREATE UNIQUE INDEX IF NOT EXISTS ix_institutes_username ON institutes (username)")
                sync_conn.exec_driver_sql("PRAGMA foreign_keys=ON")
            else:
                for col_name in ("plan_expiry", "tests_used", "test_limit"):
                    if col_name in inst_cols:
                        sync_conn.exec_driver_sql(f"ALTER TABLE institutes DROP COLUMN {col_name}")


async def run_migration(action: str) -> None:
    async with engine.begin() as conn:
        if action == "upgrade":
            await conn.run_sync(_ensure_credit_management_columns)
            print("Credit management migration upgraded successfully.")
        else:
            await conn.run_sync(_downgrade_credit_columns)
            print("Credit management migration rolled back cleanly.")
    await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="Migrate institute test credit columns.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--upgrade", action="store_true", help="Apply test credit schema columns")
    group.add_argument("--downgrade", action="store_true", help="Rollback test credit schema columns")
    args = parser.parse_args()
    asyncio.run(run_migration("upgrade" if args.upgrade else "downgrade"))


if __name__ == "__main__":
    main()
