"""Apply the numbered PostgreSQL migrations explicitly."""

import hashlib
from pathlib import Path
import re

from sqlalchemy import text

from .database import SITE_CODE, SITE_NAME, create_database_engine


MIGRATIONS = Path(__file__).resolve().parents[1] / "db" / "migrations"


def migrate(engine, site_code=SITE_CODE, site_name=SITE_NAME):
    files = sorted(MIGRATIONS.glob("*.sql"))
    versions = [int(path.name.split("_", 1)[0]) for path in files if re.fullmatch(r"\d{3}_.+\.sql", path.name)]
    if versions != list(range(1, len(files) + 1)) or not versions:
        raise RuntimeError("La secuencia de migraciones SQL está incompleta.")

    with engine.begin() as connection:
        connection.exec_driver_sql("SELECT pg_advisory_xact_lock(1338987001)")
        connection.exec_driver_sql("""
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version integer PRIMARY KEY,
                filename text NOT NULL,
                sha256 char(64) NOT NULL,
                applied_at timestamptz NOT NULL DEFAULT now()
            )
        """)
        installed = connection.exec_driver_sql(
            "SELECT version, filename, sha256 FROM schema_migrations ORDER BY version"
        ).all()
        if [row.version for row in installed] != versions[:len(installed)]:
            raise RuntimeError("El historial de migraciones de esta base no coincide con el repositorio.")

        with connection.connection.driver_connection.cursor() as cursor:
            for version, path in zip(versions, files):
                source = path.read_bytes().replace(b"\r\n", b"\n")
                digest = hashlib.sha256(source).hexdigest()
                if version <= len(installed):
                    if tuple(installed[version - 1]) != (version, path.name, digest):
                        raise RuntimeError(f"La migración aplicada cambió: {path.name}")
                    continue
                cursor.execute(source.decode("utf-8"), prepare=False)
                connection.execute(
                    text("INSERT INTO schema_migrations (version, filename, sha256) VALUES (:v, :file, :sha)"),
                    {"v": version, "file": path.name, "sha": digest},
                )
                print(f"Migración aplicada — {path.name}")

        connection.execute(
            text("INSERT INTO sites (code, name) VALUES (:code, :name) ON CONFLICT (code) DO NOTHING"),
            {"code": site_code, "name": site_name},
        )


if __name__ == "__main__":
    engine = create_database_engine()
    try:
        migrate(engine)
    finally:
        engine.dispose()
