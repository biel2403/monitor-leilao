from __future__ import annotations

import logging
import os
import re
import shutil
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

logger = logging.getLogger(__name__)


def backup_database(db, directory: str, retain: int = 7) -> Path:
    target = Path(directory)
    target.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    suffix = ".dump" if db.url else ".sqlite3"
    final = target / f"monitor-{stamp}{suffix}"
    partial = final.with_suffix(".partial")
    try:
        if db.url:
            url = urlsplit(db.url)
            dump = shutil.which("pg_dump")
            if not dump:
                raise RuntimeError("Instale pg_dump para gerar backups PostgreSQL")
            env = {**os.environ, "PGPASSWORD": unquote(url.password or ""), "PGDATABASE": unquote(url.path.lstrip("/")), "PGUSER": unquote(url.username or ""), "PGHOST": url.hostname or "", "PGPORT": str(url.port or 5432)}
            subprocess.run([dump, "--format=custom", "--no-owner", "--no-privileges", "--file", str(partial)], env=env, check=True, timeout=600, capture_output=True)
        else:
            with db.session() as source:
                destination = sqlite3.connect(partial)
                try:
                    source.backup(destination)
                    if destination.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                        raise RuntimeError("Backup SQLite inválido")
                finally:
                    destination.close()
        partial.replace(final)
    finally:
        partial.unlink(missing_ok=True)
    backups = sorted((path for path in target.glob(f"monitor-*{suffix}") if re.fullmatch(r"monitor-\d{8}T\d{12}Z" + re.escape(suffix), path.name)), reverse=True)
    for old in backups[max(1, retain):]:
        old.unlink()
    logger.info("Backup concluído: %s", final.name)
    return final


def import_sqlite(db, source_path: str) -> dict[str, int]:
    if not db.url:
        raise ValueError("Defina DATABASE_URL de um PostgreSQL vazio")
    tables = (
        "lots", "lot_changes", "bid_history", "filters", "opportunities", "notifications", "app_settings",
        "lot_details", "ai_analyses", "ai_requests", "review_criteria", "valuation_references", "market_cache",
        "market_requests", "market_references", "fipe_cache", "customers", "favorites", "customer_analyses",
        "analysis_jobs", "billing_events", "customer_alerts",
    )
    source = sqlite3.connect(Path(source_path).resolve().as_uri() + "?mode=ro", uri=True)
    counts = {}
    try:
        source.execute("BEGIN")
        source_tables = {row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"lots", "filters"}.issubset(source_tables):
            raise ValueError("O arquivo não contém um banco do monitor")
        db.migrate()
        with db.session() as conn:
            db.lock_writes(conn)
            for table in tables:
                if table != "app_settings" and conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                    raise ValueError("A importação exige um PostgreSQL vazio")
            for table in tables:
                if table not in source_tables:
                    continue
                rows = source.execute(f"SELECT * FROM {table}")
                columns = [column[0] for column in rows.description]
                destination_columns = {row["column_name"] for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = ?", (table,),
                )}
                if not set(columns).issubset(destination_columns):
                    raise ValueError(f"Colunas incompatíveis na tabela {table}")
                labels = ", ".join(f'"{name}"' for name in columns)
                placeholders = ", ".join("?" for _ in columns)
                conflict = " ON CONFLICT (key) DO UPDATE SET value=excluded.value" if table == "app_settings" else ""
                count = 0
                with conn.connection.cursor() as cursor:
                    while batch := rows.fetchmany(500):
                        cursor.executemany(f"INSERT INTO {table} ({labels}) VALUES ({placeholders.replace('?', '%s')}){conflict}", batch)
                        count += len(batch)
                if count and "id" in columns:
                    conn.execute(f"SELECT setval(pg_get_serial_sequence(?, 'id')::regclass, (SELECT MAX(id) FROM {table}))", (table,))
                counts[table] = count
    finally:
        source.close()
    return counts
