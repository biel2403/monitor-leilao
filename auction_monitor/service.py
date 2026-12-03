from __future__ import annotations

import logging
import threading
import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

from auction_monitor.config import Settings
from auction_monitor.accounts import send_account_email
from auction_monitor.database import Database, utc_timestamp
from auction_monitor.fipe import normalized
from auction_monitor.models import RawLot
from auction_monitor.notifications import build_notifiers, dispatch_notifications, format_opportunity_message
from auction_monitor.opportunities import analyze_lot
from auction_monitor.scrapers import AuctionScraper, FixtureScraper
from auction_monitor.scrapers.freitas import FreitasScraper

logger = logging.getLogger(__name__)


SOURCES = {
    "freitas": {"name": "Freitas Leiloeiro", "url": "https://www.freitasleiloeiro.com.br", "sample": False},
    "sample": {"name": "Dados de exemplo", "url": None, "sample": True},
}


def build_scrapers(settings: Settings, source: str) -> list[AuctionScraper]:
    if source == "freitas":
        return [FreitasScraper()]
    if source == "sample":
        return [FixtureScraper(settings.scraper_fixture_path)]
    raise ValueError(f"Fonte desconhecida: {source}")


class MonitorService:
    def __init__(self, settings: Settings, db: Database, scrapers: list[AuctionScraper] | None = None):
        self.settings = settings
        self.db = db
        self.scrapers = scrapers
        self.notifiers = build_notifiers(settings)
        self._collection_lock = threading.Lock()

    def run_once(self) -> dict:
        self.db.migrate()
        if not self._collection_lock.acquire(blocking=False):
            return {"running": True}
        try:
            source = self.db.selected_source()
            key = f"collection:{source}"
            lease = self.db.acquire_lease(key, 7200)
            if not lease:
                return {"running": True}
            try:
                previous = self.db.get_json_setting(key) or {}
                started_at = utc_timestamp()
                self.db.set_json_setting(key, {**previous, "running": True, "started_at": started_at})
                stats = self._collect(source)
                self.db.set_json_setting(key, {
                    **stats, "running": False, "started_at": started_at, "finished_at": utc_timestamp(),
                    "last_success_started_at": previous.get("last_success_started_at") if stats["errors"] else started_at,
                    "last_success_at": previous.get("last_success_at") if stats["errors"] else utc_timestamp(),
                })
                if stats["errors"] and not previous.get("errors"):
                    self._operational_alert(f"Falha na coleta de {source}. A última coleta disponível foi mantida.")
                if not stats["errors"] and stats["lots_seen"] == 0 and previous.get("lots_seen", 0) > 0:
                    self._operational_alert(f"A listagem de {source} passou a retornar zero lotes.")
                return stats
            except Exception:
                self.db.set_json_setting(key, {**previous, "running": False, "errors": 1, "finished_at": utc_timestamp()})
                raise
            finally:
                self.db.release_lease(key, lease)
        finally:
            self._collection_lock.release()

    def _collect(self, source: str) -> dict:
        stats = {
            "scrapers": 0,
            "lots_seen": 0,
            "new_lots": 0,
            "updated_lots": 0,
            "opportunities": 0,
            "notifications": 0,
            "errors": 0,
            "source_errors": [],
            "details_checked": 0,
            "detail_errors": 0,
            "customer_alerts": 0,
        }
        active_filters = self.db.list_filters(active_only=True)
        for scraper in self.scrapers if self.scrapers is not None else build_scrapers(self.settings, source):
            stats["scrapers"] += 1
            try:
                raw_lots = list(scraper.fetch_lots())
                logger.info("Scraper %s retornou %s lotes", scraper.source_name, len(raw_lots))
            except Exception as exc:
                stats["errors"] += 1
                stats["source_errors"].append(f"{scraper.source_name}: {exc}")
                logger.exception("Erro no scraper %s: %s", scraper.source_name, exc)
                continue
            staged_lots: list[tuple[RawLot, int]] = []
            new_ids: set[int] = set()
            for raw in raw_lots:
                stats["lots_seen"] += 1
                lot_id, created, changes = self.db.upsert_lot(raw)
                if created:
                    stats["new_lots"] += 1
                    new_ids.add(lot_id)
                elif changes:
                    stats["updated_lots"] += 1
                staged_lots.append((raw, lot_id))

            # The list page has the basic lot data, but the final cost and condition live
            # on each detail page. Fetch those pages concurrently so a fresh catalog does
            # not spend several minutes enriching one announcement at a time.
            details = self.db.list_lot_details() if scraper.source_name == "Freitas Leiloeiro" else {}
            refresh_before = utc_timestamp(datetime.now(timezone.utc) - timedelta(days=1))
            detail_queue = [
                (raw, lot_id)
                for raw, lot_id in staged_lots
                if scraper.source_name == "Freitas Leiloeiro"
                and details.get(lot_id, {}).get("checked_at", "") < refresh_before
            ]
            if detail_queue:
                worker_count = min(8, len(detail_queue))
                with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="lot-detail") as executor:
                    futures = {executor.submit(scraper.fetch_detail, raw.url): (raw, lot_id) for raw, lot_id in detail_queue}
                    for future in as_completed(futures):
                        raw, lot_id = futures[future]
                        try:
                            info = future.result()
                            self.db.save_lot_detail(
                                lot_id,
                                str(info["classification"] or ""),
                                float(info["commission_percent"] or 0),
                                float(info["fixed_fees"] or 0),
                                str(info["condition_text"] or ""),
                                list(info["image_urls"] or []),
                                info["notice_url"],
                                info["fees_confirmed"],
                            )
                            stats["details_checked"] += 1
                        except Exception as exc:
                            stats["detail_errors"] += 1
                            logger.warning("Nao foi possivel consultar detalhes do lote %s: %s", lot_id, exc)

            for _, lot_id in staged_lots if active_filters else ():
                opportunities, notifications = self._analyze_lot(lot_id, active_filters)
                stats["opportunities"] += opportunities
                stats["notifications"] += notifications
            if stats["detail_errors"]:
                logger.warning("Coleta %s: %s lotes sem atualizacao de detalhes", source, stats["detail_errors"])
            if scraper.source_name == FreitasScraper.source_name and new_ids:
                stats["customer_alerts"] += self._alert_customers(new_ids)
        return stats

    def _operational_alert(self, message: str) -> None:
        for notifier in self.notifiers.values():
            notifier.send(message)

    def _alert_customers(self, new_ids: set[int]) -> int:
        customers = self.db._list("SELECT id, email, catalog_filter FROM customers WHERE verified = 1 AND catalog_filter IS NOT NULL")
        filters = [(customer, json.loads(customer["catalog_filter"])) for customer in customers]
        filters = [(customer, criteria) for customer, criteria in filters if criteria.get("alerts")]
        if not filters:
            return 0
        details = self.db.list_lot_details()
        lots = [lot for lot in self.db.list_lots() if lot["id"] in new_ids]
        inserted = 0
        for customer, criteria in filters:
            matches = []
            with self.db.session() as conn:
                for lot in lots:
                    classification = normalized(details.get(lot["id"], {}).get("classification") or "")
                    mapping = {"small_damage": "PEQUENA MONTA", "medium_damage": "MEDIA MONTA", "financial": "FINANCEIRA"}
                    target = mapping.get(criteria.get("classification"))
                    if target and target not in classification:
                        continue
                    haystack = normalized(" ".join(str(lot.get(key) or "") for key in ("title", "city", "state")))
                    if normalized(criteria.get("query") or "") not in haystack:
                        continue
                    brand = re.sub(r"^(?:I|IMP)/", "", lot["title"]).strip()
                    brand = re.split(r"[\s,/]", brand, maxsplit=1)[0].upper()
                    if criteria.get("brand") and criteria["brand"] != brand:
                        continue
                    if criteria.get("result") == "cost" and not details.get(lot["id"], {}).get("fees_confirmed"):
                        continue
                    result = conn.execute("INSERT INTO customer_alerts (customer_id, lot_id) VALUES (?, ?) ON CONFLICT DO NOTHING", (customer["id"], lot["id"]))
                    if result.rowcount:
                        matches.append(lot)
            inserted += len(matches)
            if matches and self.settings.smtp_host and self.settings.smtp_from:
                lines = [f"{len(matches)} novos lotes correspondem ao seu filtro.", ""]
                lines.extend(f"{lot['title']}\n{lot['url']}\n" for lot in matches[:15])
                if self.settings.public_url:
                    lines.append(f"Consulte os demais alertas no painel: {self.settings.public_url}")
                try:
                    send_account_email(self.settings, customer["email"], "Novos lotes do seu filtro", "\n".join(lines))
                except (OSError, ValueError):
                    logger.warning("Falha no envio de alerta ao cliente %s", customer["id"])
        return inserted

    def _analyze_lot(self, lot_id: int, filters: list[dict]) -> tuple[int, int]:
        lot = self.db.get_lot(lot_id)
        if lot is None:
            return 0, 0
        count = 0
        notifications = 0
        for filter_row in filters:
            opportunity = analyze_lot(lot, filter_row)
            if opportunity is None:
                continue
            opportunity_id, created = self.db.record_opportunity(
                opportunity["lot_id"],
                opportunity["filter_id"],
                opportunity["matched_criteria"],
                opportunity["discount_percent"],
            )
            if not created:
                continue
            count += 1
            message = format_opportunity_message(opportunity, lot, filter_row["name"])
            notifications += dispatch_notifications(self.db, opportunity_id, filter_row.get("channels") or [], message, self.notifiers)
        return count, notifications
