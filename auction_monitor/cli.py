from __future__ import annotations

import argparse
import json
import logging
import sys
import threading
import time
from datetime import date
from getpass import getpass

from auction_monitor.api import ApiServer
from auction_monitor.ai_analysis import check_gemini_model
from auction_monitor.accounts import Accounts, email_address, ensure_pilot
from auction_monitor.analysis_jobs import AnalysisJobs
from auction_monitor.config import load_settings
from auction_monitor.database import Database, utc_timestamp
from auction_monitor.fipe import FipeClient
from auction_monitor.operations import backup_database, import_sqlite, logger
from auction_monitor.scheduler import Scheduler
from auction_monitor.service import MonitorService


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Monitoramento de leiloes online")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init-db", help="Cria ou atualiza o banco")
    sub.add_parser("run-once", help="Executa uma coleta")
    sub.add_parser("serve", help="Inicia API, painel e agendador")
    sub.add_parser("worker", help="Processa a fila de análises")
    sub.add_parser("collector", help="Executa a coleta periódica")
    sub.add_parser("check-gemini", help="Valida a chave e o modelo sem gerar conteúdo")
    backup = sub.add_parser("backup", help="Gera backup do banco em um diretório")
    backup.add_argument("directory")
    migrate = sub.add_parser("import-sqlite", help="Importa SQLite para um PostgreSQL vazio")
    migrate.add_argument("file")
    pilot = sub.add_parser("add-pilot", help="Provisiona uma conta piloto verificada")
    pilot.add_argument("email")
    add_filter = sub.add_parser("add-filter", help="Cria filtro a partir de JSON")
    add_filter.add_argument("json_payload")
    fipe_test = sub.add_parser("fipe-test", help="Consulta uma versao na API FIPE sem alterar os lotes")
    fipe_test.add_argument("brand")
    fipe_test.add_argument("model")
    fipe_test.add_argument("year")

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = load_settings()
    db = Database(settings.database_path, settings.database_url)
    service = MonitorService(settings, db)

    if args.command == "check-gemini":
        if not settings.gemini_api_key:
            parser.error("Configure GEMINI_API_KEY")
        try:
            print(check_gemini_model(settings.gemini_model, settings.gemini_api_key))
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        return 0

    if args.command == "fipe-test":
        try:
            result = FipeClient(settings.fipe_api_token).vehicle(args.brand, args.model, args.year)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "init-db":
        db.migrate()
        print(f"Banco pronto em {settings.database_path}")
        return 0
    if args.command == "run-once":
        stats = service.run_once()
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0
    if args.command == "add-filter":
        db.migrate()
        payload = json.loads(args.json_payload)
        filter_id = db.create_filter(
            payload["name"],
            payload.get("criteria") or {},
            payload.get("channels") or ["telegram"],
            bool(payload.get("active", True)),
        )
        print(filter_id)
        return 0
    if args.command in {"backup", "import-sqlite", "add-pilot"}:
        if args.command == "backup":
            print(backup_database(db, args.directory))
        elif args.command == "import-sqlite":
            print(json.dumps(import_sqlite(db, args.file), indent=2))
        else:
            db.migrate()
            identifier = Accounts(db).create(email_address(args.email), getpass("Senha inicial para o piloto: "), "pilot", verified=True)
            if not identifier:
                parser.error("Já existe uma conta com esse e-mail")
            print(f"Conta piloto criada: {identifier}")
        return 0
    if args.command == "worker":
        db.migrate()
        run_worker(settings, db, threading.Event())
        return 0
    if args.command == "collector":
        db.migrate()
        scheduler = Scheduler(service, settings.scrape_interval_seconds)
        scheduler.start()
        try:
            threading.Event().wait()
        finally:
            scheduler.stop()
        return 0
    if args.command == "serve":
        db.migrate()
        try:
            ensure_pilot(settings, Accounts(db))
        except ValueError as exc:
            parser.error(str(exc))
        scheduler = Scheduler(service, settings.scrape_interval_seconds)
        stop = threading.Event()
        if not settings.separate_workers:
            scheduler.start()
            threading.Thread(target=run_worker, args=(settings, db, stop), name="analysis-worker", daemon=True).start()
        try:
            ApiServer(settings, db, service).serve()
        finally:
            stop.set()
            scheduler.stop()
        return 0
    return 1


def run_worker(settings, db, stop: threading.Event) -> None:
    jobs = AnalysisJobs(settings, db)
    last_backup = None
    next_heartbeat = 0.0
    while not stop.is_set():
        try:
            if time.monotonic() >= next_heartbeat:
                db.set_json_setting("analysis_worker", {"last_seen_at": utc_timestamp()})
                next_heartbeat = time.monotonic() + 30
            today = date.today()
            if settings.backup_directory and last_backup != today:
                last_backup = today
                backup_database(db, settings.backup_directory)
            worked = jobs.run_next()
        except Exception:
            logger.exception("Falha no worker")
            stop.wait(10)
            continue
        if not worked:
            stop.wait(2)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
