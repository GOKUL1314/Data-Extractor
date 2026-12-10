"""Versioned SQL schema migration runner for PostgreSQL."""

from __future__ import annotations

from pathlib import Path

from app import config
from app.db.connection import ensure_database_exists, get_connection


def apply_migrations(migrations_dir: Path | None = None) -> list[str]:
    """
    Ensures the target database exists and applies any pending SQL files in `migrations/`.
    Returns a list of migration filenames newly applied during this call.
    """
    ensure_database_exists()
    target_dir = migrations_dir or config.MIGRATIONS_DIR
    if not target_dir.exists():
        return []

    sql_files = sorted(target_dir.glob("*.sql"))
    newly_applied: list[str] = []

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version VARCHAR(255) PRIMARY KEY,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute("SELECT version FROM schema_migrations")
            applied_versions = {row[0] for row in cur.fetchall()}

            for sql_file in sql_files:
                version = sql_file.name
                if version in applied_versions:
                    continue
                sql_script = sql_file.read_text(encoding="utf-8")
                cur.execute(sql_script)
                cur.execute(
                    "INSERT INTO schema_migrations (version) VALUES (%s)",
                    (version,),
                )
                newly_applied.append(version)

            # Ensure `region` column and index exist even if `001` was applied earlier
            cur.execute(
                """
                DO $$
                BEGIN
                    IF to_regclass('events') IS NOT NULL THEN
                        ALTER TABLE events ADD COLUMN IF NOT EXISTS region TEXT;
                        CREATE INDEX IF NOT EXISTS idx_events_region ON events (region);
                    END IF;
                END
                $$;
                """
            )

    return newly_applied


if __name__ == "__main__":
    from app.db.connection import check_connection, close_pool

    applied = apply_migrations()
    info = check_connection()
    print(f"Database '{info['database']}' ready. Applied migrations: {applied or 'up-to-date'}")
    close_pool()
