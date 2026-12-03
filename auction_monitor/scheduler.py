from __future__ import annotations

import logging
import threading
import time

from auction_monitor.service import MonitorService

logger = logging.getLogger(__name__)


class Scheduler:
    def __init__(self, service: MonitorService, interval_seconds: int):
        self.service = service
        self.interval_seconds = interval_seconds
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _loop(self) -> None:
        next_run = 0.0
        while not self._stop.is_set():
            try:
                db = self.service.db
                request = db.get_json_setting("collection_requested")
                if time.monotonic() >= next_run or (request and request != db.get_json_setting("collection_completed")):
                    stats = self.service.run_once()
                    if not stats.get("running"):
                        db.set_json_setting("collection_completed", request)
                        logger.info("Ciclo concluído: %s", stats)
                    next_run = time.monotonic() + self.interval_seconds
            except Exception:
                logger.exception("Falha no ciclo agendado")
                next_run = time.monotonic() + self.interval_seconds
            self._stop.wait(5)

