from __future__ import annotations

import hmac
import json
import logging
import mimetypes
import re
import threading
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from auction_monitor.account_http import auth_route, get_customer_route, post_customer_route, registration_available
from auction_monitor.accounts import Accounts, usage_windows
from auction_monitor.ai_analysis import evidence_payload, fingerprint
from auction_monitor.analysis_jobs import AnalysisJobs, DEFAULT_CRITERIA, lot_open
from auction_monitor.billing import Billing, BillingUnavailable
from auction_monitor.config import Settings
from auction_monitor.database import Database, utc_timestamp
from auction_monitor.financial import assess_resale, is_car
from auction_monitor.fipe import FipeClient
from auction_monitor.market import MarketClient, market_query, query_key, summarize_market
from auction_monitor.service import MonitorService, SOURCES

logger = logging.getLogger(__name__)



class ApiServer:
    def __init__(self, settings: Settings, db: Database, service: MonitorService):
        self.settings = settings
        self.db = db
        self.service = service

    def serve(self) -> None:
        handler = self._build_handler()
        server = ThreadingHTTPServer((self.settings.host, self.settings.port), handler)
        logger.info("Servidor iniciado em http://%s:%s", self.settings.host, self.settings.port)
        server.serve_forever()

    def _build_handler(self):
        settings = self.settings
        db = self.db
        service = self.service
        accounts = Accounts(db)
        jobs = AnalysisJobs(settings, db)
        billing = Billing(settings, db)
        market_lock = threading.Lock()
        market_client = MarketClient(settings.reef_api_key)
        fipe_client = FipeClient(settings.fipe_api_token)
        cached_fipe = db.cached_fipe

        def review_item(lot, details, references, analyses, market, criteria, collection, favorites):
            lot_id = lot["id"]
            detail = details.get(lot_id)
            reference = references.get(lot_id)
            analysis = analyses.get(lot_id)
            financial = assess_resale(lot, detail, reference) if detail else {"status": "sem_detalhes"}
            financial["market_reference"] = market.get(lot_id)
            current = None
            if detail:
                stamp = fingerprint(
                    criteria,
                    settings.gemini_model,
                    evidence_payload(lot, detail, financial),
                )
                if analysis and analysis["input_fingerprint"] == stamp:
                    current = analysis["result"]
            active = lot_open(lot)
            disappeared = lot["last_seen_at"] < (collection.get("last_success_started_at") or "")
            stale = lot["last_seen_at"] < utc_timestamp(datetime.now(timezone.utc) - timedelta(seconds=max(1800, settings.scrape_interval_seconds * 2)))
            fees_stale = bool(detail and detail["checked_at"] < utc_timestamp(datetime.now(timezone.utc) - timedelta(days=1)))
            approved = bool(
                active and not disappeared and not stale and not fees_stale
                and detail and detail.get("condition_text") and reference and reference["match_exact"]
                and current and current.get("decision") == "potencial" and financial.get("status") == "dentro_teto"
            )
            return {
                **lot,
                "detail": detail,
                "fipe_reference": reference,
                "market": {key: value for key, value in market[lot_id].items() if key != "listings"} if lot_id in market else None,
                "favorite": lot_id in favorites,
                "stale": stale or disappeared,
                "no_longer_listed": disappeared,
                "fees_stale": fees_stale,
                "analysis_outdated": bool(analysis and not current),
                "market_supported": is_car(lot),
                "analysis_supported": is_car(lot),
                "financial": financial,
                "ai_analysis": current,
                "analysis_status": "bom_negocio" if approved else (current.get("decision") if current else "nao_analisado"),
            }

        class Handler(BaseHTTPRequestHandler):
            timeout = 30

            def do_HEAD(self) -> None:
                path = urlparse(self.path).path
                if path in {"/", "/api/health"}:
                    self.send_response(HTTPStatus.OK)
                    self.end_headers()
                    return
                self.send_error(HTTPStatus.NOT_FOUND)

            def do_GET(self) -> None:
                path = urlparse(self.path).path
                if path == "/":
                    self.serve_static("dist/index.html" if (Path("web") / "dist/index.html").exists() else "index.html", "text/html; charset=utf-8")
                elif path.startswith("/assets/"):
                    self.serve_static(f"dist{path}", mimetypes.guess_type(path)[0] or "application/octet-stream")
                elif path == "/web/styles.css":
                    self.serve_static("styles.css", "text/css; charset=utf-8")
                elif path == "/main.jsx":
                    self.serve_static("main.jsx", "application/javascript; charset=utf-8")
                elif path == "/react.css":
                    self.serve_static("react.css", "text/css; charset=utf-8")
                elif path == "/api/health":
                    try:
                        with db.session() as conn:
                            conn.execute("SELECT 1").fetchone()
                        self.send_json({"status": "ok"})
                    except Exception:
                        logger.exception("Banco indisponível no healthcheck")
                        self.send_json({"status": "degraded"}, HTTPStatus.SERVICE_UNAVAILABLE)
                elif path == "/api/auth/status":
                    identity = self.identity()
                    self.send_json({"configured": bool(settings.api_token), "authenticated": bool(identity),
                                    "registration": registration_available(settings),
                                    "recovery": bool(settings.public_url and settings.smtp_host and settings.smtp_from),
                                    "role": ("admin" if identity["customer_id"] is None else "customer") if identity else None})
                elif path in {"/api/account", "/api/account/export", "/api/account/alerts", "/api/admin/customers"}:
                    get_customer_route(self, accounts, jobs, billing, path)
                elif re.fullmatch(r"/api/analysis-jobs/\d+", path):
                    if self.authorized():
                        result = jobs.status(self.identity()["customer_id"], int(path.split("/")[-1]))
                        self.send_json(result or {"error": "Análise não encontrada"}, HTTPStatus.OK if result else HTTPStatus.NOT_FOUND)
                elif re.fullmatch(r"/api/lots/\d+/history", path):
                    if self.authorized():
                        lot_id = int(path.split("/")[3])
                        if not db.get_lot(lot_id):
                            self.send_json({"error": "Lote não encontrado"}, HTTPStatus.NOT_FOUND)
                        else:
                            self.send_json(db.lot_history(lot_id))
                elif path in {"/api/lots", "/api/sources", "/api/candidates", "/api/ai/status", "/api/market/status", "/api/filters", "/api/opportunities", "/api/notifications", "/api/collection"} and not self.authorized():
                    return
                elif path in {"/api/filters", "/api/opportunities", "/api/notifications"} and not self.authorized(admin=True):
                    return
                elif path in {"/api/lots", "/api/candidates"}:
                    identity = self.identity()
                    owner = identity["customer_id"]
                    source = self.source()
                    source_name = "fixture-local" if source == "sample" else SOURCES[source]["name"]
                    collection = db.get_json_setting(f"collection:{source}") or {}
                    details = db.list_lot_details()
                    references = db.list_valuation_references()
                    analyses = jobs.analyses(owner)
                    market = db.list_market_references()
                    criteria = self.criteria()
                    favorites = accounts.favorites(owner) if owner is not None else set()
                    items = []
                    for lot in db.list_lots():
                        if lot["source_site"] != source_name:
                            continue
                        if path.endswith("/candidates") and lot["id"] not in analyses:
                            continue
                        item = review_item(lot, details, references, analyses, market, criteria, collection, favorites)
                        if path.endswith("/candidates"):
                            if item["analysis_status"] != "bom_negocio":
                                continue
                            item["lot_id"] = lot["id"]
                            item["screening_status"] = "potencial"
                            item["group"] = lot["title"]
                            item["known_total"] = (lot.get("current_bid") or lot.get("initial_value") or 0) * (1 + item["detail"]["commission_percent"] / 100) + item["detail"]["fixed_fees"]
                        items.append(item)
                    self.send_json({"items": items, "source": source, "collection": collection})
                elif path == "/api/sources":
                    admin = self.identity()["customer_id"] is None
                    self.send_json({"items": [{"key": key, **source} for key, source in SOURCES.items() if admin or not source["sample"]], "selected": self.source()})
                elif path == "/api/collection":
                    self.send_json(db.get_json_setting(f"collection:{self.source()}") or {})
                elif path == "/api/admin/operations":
                    if self.authorized(admin=True):
                        with db.session() as conn:
                            queue = {row["status"]: row["total"] for row in conn.execute("SELECT status, COUNT(*) AS total FROM analysis_jobs WHERE status IN ('queued', 'running') GROUP BY status")}
                        self.send_json({"collection": db.get_json_setting("collection:freitas") or {},
                                        "worker": db.get_json_setting("analysis_worker") or {}, "queue": queue})
                elif path == "/api/ai/status":
                    identity = self.identity()
                    owner = identity["customer_id"]
                    if owner is None:
                        with db.session() as conn:
                            total = conn.execute("SELECT COUNT(*) AS total FROM analysis_jobs WHERE charged_at >= ?", (usage_windows()[0],)).fetchone()["total"]
                        remaining = max(0, settings.ai_daily_limit - total)
                    else:
                        remaining = jobs.remaining(identity, accounts.usage(owner))
                    self.send_json({"configured": bool(settings.gemini_api_key), "provider": "Gemini", "model": settings.gemini_model, "remaining_today": remaining, "criteria": self.criteria()})
                elif path == "/api/market/status":
                    self.send_json({"configured": bool(settings.reef_api_key), "source": "Webmotors via ReefAPI"})
                elif path == "/api/filters":
                    self.send_json({"items": db.list_filters()})
                elif path == "/api/opportunities":
                    self.send_json({"items": db.list_opportunities()})
                elif path == "/api/notifications":
                    self.send_json({"items": db.list_notifications()})
                else:
                    self.send_error(HTTPStatus.NOT_FOUND)

            def do_POST(self) -> None:
                try:
                    self.read_body()
                    self.check_origin()
                    self.post_route()
                except BillingUnavailable as exc:
                    self.send_json({"error": str(exc)}, HTTPStatus.SERVICE_UNAVAILABLE)
                except (ValueError, TypeError, KeyError) as exc:
                    self.send_json({"error": str(exc) if isinstance(exc, ValueError) else "Dados inválidos"}, HTTPStatus.BAD_REQUEST)

            def post_route(self) -> None:
                path = urlparse(self.path).path
                if path in {"/api/auth/login", "/api/auth/logout", "/api/auth/register", "/api/auth/recover", "/api/auth/verify", "/api/auth/reset"}:
                    return auth_route(self, accounts, settings, path)
                if path == "/api/billing/webhook":
                    billing.webhook(self.read_body(), self.headers.get("Stripe-Signature", ""))
                    return self.send_json({"ok": True})
                if path in {"/api/account/filter", "/api/account/delete", "/api/billing/checkout", "/api/billing/portal"} or re.fullmatch(r"/api/(?:admin/customers/\d+/pilot|lots/\d+/favorite)", path):
                    return post_customer_route(self, accounts, billing, path)
                if path == "/api/fipe/catalog" or re.fullmatch(r"/api/lots/\d+/fipe", path):
                    if not self.authorized(admin=True):
                        return
                    try:
                        payload = self.read_json()
                        if path == "/api/fipe/catalog":
                            catalog_path = str(payload.get("path") or "")
                            if not re.fullmatch(r"cars/brands(?:/\d+/models(?:/\d+/years)?)?", catalog_path):
                                raise ValueError("Consulta FIPE invalida")
                            rows = cached_fipe(catalog_path, lambda: fipe_client.get(catalog_path))
                            self.send_json({"items": rows})
                        else:
                            lot_id = int(path.split("/")[3])
                            lot = db.get_lot(lot_id)
                            if not lot or not is_car(lot):
                                raise ValueError("Lote indisponivel para consulta FIPE")
                            brand, model, year = (str(payload.get(key) or "") for key in ("brand", "model", "year"))
                            if not re.fullmatch(r"\d+", brand) or not re.fullmatch(r"\d+", model) or not re.fullmatch(r"\d{4}-\d+", year):
                                raise ValueError("Selecione marca, versao e ano")
                            if year.split("-")[0] != str(lot.get("year")):
                                raise ValueError("O ano-modelo deve corresponder ao lote")
                            key = f"vehicle/{brand}/{model}/{year}"
                            result = cached_fipe(key, lambda: fipe_client.vehicle(brand, model, year))
                            db.save_valuation_reference(lot_id, result["value"], result["model"], result["referenceMonth"], result["source_url"])
                            self.send_json({"reference": db.get_valuation_reference(lot_id)})
                    except (ValueError, TypeError) as exc:
                        self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                    return
                if re.fullmatch(r"/api/lots/\d+/market-(search|reference)", path):
                    if not self.authorized(admin=True):
                        return
                    lot_id = int(path.split("/")[3])
                    lot = db.get_lot(lot_id)
                    if not lot or not is_car(lot):
                        self.send_json({"error": "Consulta disponivel apenas para carros"}, HTTPStatus.BAD_REQUEST)
                        return
                    try:
                        payload = self.read_json()
                        query = market_query(lot, payload)
                        key = query_key(query)
                        if path.endswith("market-reference"):
                            search = db.get_market_cache(key)
                            if not search:
                                raise ValueError("Consulta expirada. Busque os anuncios novamente")
                            result = summarize_market(search, str(payload.get("trim") or ""))
                            db.save_market_reference(lot_id, result)
                            self.send_json({"reference": result})
                        else:
                            if not settings.reef_api_key:
                                raise ValueError("Consulta de mercado nao configurada")
                            with market_lock:
                                search = db.get_market_cache(key)
                                cached = search is not None
                                if search is None:
                                    if not db.reserve_market_request(settings.market_daily_limit):
                                        raise ValueError("Limite diario de consultas de mercado atingido")
                                    search = market_client.search(query)
                                    db.save_market_cache(key, search)
                            summaries = {}
                            for trim in {row["trim"] for row in search["listings"]}:
                                summaries[trim] = {key: value for key, value in summarize_market(search, trim).items() if key != "listings"}
                            self.send_json({"search": search, "summaries": summaries, "cached": cached})
                    except (ValueError, TypeError) as exc:
                        self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                    return
                elif path == "/api/run":
                    if not self.authorized(admin=True):
                        return
                    db.set_json_setting("collection_requested", utc_timestamp())
                    self.send_json({"queued": True}, HTTPStatus.ACCEPTED)
                elif path == "/api/filters":
                    if not self.authorized(admin=True):
                        return
                    payload = self.read_json()
                    errors = validate_filter_payload(payload)
                    if errors:
                        self.send_json({"errors": errors}, HTTPStatus.BAD_REQUEST)
                        return
                    filter_id = db.create_filter(
                        payload["name"],
                        payload.get("criteria") or {},
                        payload.get("channels") or ["telegram"],
                        bool(payload.get("active", True)),
                    )
                    self.send_json({"id": filter_id}, HTTPStatus.CREATED)
                elif path == "/api/source":
                    if not self.authorized():
                        return
                    payload = self.read_json()
                    source = payload.get("source")
                    if source not in SOURCES:
                        self.send_json({"error": "site desconhecido"}, HTTPStatus.BAD_REQUEST)
                        return
                    owner = self.identity()["customer_id"]
                    if owner is None:
                        db.select_source(source)
                    elif SOURCES[source]["sample"]:
                        self.send_json({"error": "Fonte restrita à administração"}, HTTPStatus.FORBIDDEN)
                        return
                    else:
                        accounts.set_preferences(owner, "selected_source", source)
                    self.send_json({"selected": source})
                elif path == "/api/review-criteria":
                    if not self.authorized():
                        return
                    criteria = str(self.read_json().get("criteria") or "").strip()
                    if not 20 <= len(criteria) <= 4000:
                        self.send_json({"error": "Informe criterios entre 20 e 4000 caracteres"}, HTTPStatus.BAD_REQUEST)
                        return
                    owner = self.identity()["customer_id"]
                    if owner is None:
                        db.save_review_criteria(criteria)
                    else:
                        accounts.set_preferences(owner, "criteria_text", criteria)
                    self.send_json({"ok": True})
                elif re.fullmatch(r"/api/lots/\d+/reference", path):
                    if not self.authorized(admin=True):
                        return
                    lot_id = int(path.split("/")[3])
                    lot = db.get_lot(lot_id)
                    if not lot or not is_car(lot):
                        self.send_error(HTTPStatus.NOT_FOUND)
                        return
                    payload = self.read_json()
                    try:
                        value = float(payload.get("fipe_value"))
                        label = str(payload.get("model_label") or "").strip()
                        month = str(payload.get("reference_month") or "").strip()
                        url = str(payload.get("source_url") or "").strip()
                        parsed = urlparse(url)
                        if not (1000 <= value <= 10000000 and 5 <= len(label) <= 120 and re.fullmatch(r"20\d\d-(0[1-9]|1[0-2])", month)
                                and parsed.scheme == "https" and parsed.hostname in {"www.fipe.org.br", "fipe.org.br", "veiculos.fipe.org.br"}):
                            raise ValueError
                    except (TypeError, ValueError):
                        self.send_json({"error": "Confira valor, versao, mes e link oficial da FIPE"}, HTTPStatus.BAD_REQUEST)
                        return
                    db.save_valuation_reference(lot_id, value, label, month, url)
                    self.send_json({"ok": True})
                elif re.fullmatch(r"/api/lots/\d+/analyze", path):
                    if self.authorized():
                        owner = self.identity()["customer_id"]
                        job_id = jobs.submit(owner, int(path.split("/")[3]))
                        self.send_json({"job_id": job_id}, HTTPStatus.ACCEPTED)
                else:
                    self.send_error(HTTPStatus.NOT_FOUND)

            def do_PUT(self) -> None:
                path = urlparse(self.path).path
                if not path.startswith("/api/filters/"):
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                if not self.authorized(admin=True):
                    return
                filter_id = parse_id(path, "/api/filters/")
                if filter_id is None:
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                payload = self.read_json()
                if "criteria" in payload and not isinstance(payload["criteria"], dict):
                    self.send_json({"errors": ["criteria deve ser objeto"]}, HTTPStatus.BAD_REQUEST)
                    return
                if not db.update_filter(filter_id, payload):
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                self.send_json({"ok": True})

            def do_DELETE(self) -> None:
                path = urlparse(self.path).path
                if not path.startswith("/api/filters/"):
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                if not self.authorized(admin=True):
                    return
                filter_id = parse_id(path, "/api/filters/")
                if filter_id is None or not db.delete_filter(filter_id):
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                self.send_json({"ok": True})

            def cookie_value(self) -> str:
                cookies = SimpleCookie()
                cookies.load(self.headers.get("Cookie", ""))
                session = cookies.get("auction_session")
                return session.value if session else ""

            def matches_token(self, value: str) -> bool:
                return bool(settings.api_token and hmac.compare_digest(value.encode(), settings.api_token.encode()))

            def identity(self):
                if not hasattr(self, "_identity"):
                    bearer = self.headers.get("Authorization", "")
                    self._identity = {"customer_id": None} if bearer.startswith("Bearer ") and self.matches_token(bearer[7:]) else accounts.identity(self.cookie_value(), settings.api_token)
                return self._identity

            def authorized(self, admin: bool = False) -> bool:
                identity = self.identity()
                if not identity:
                    self.send_json({"error": "Entre para acessar o painel"}, HTTPStatus.UNAUTHORIZED)
                    return False
                if admin and identity["customer_id"] is not None:
                    self.send_json({"error": "Acesso restrito à administração"}, HTTPStatus.FORBIDDEN)
                    return False
                return True

            def criteria(self) -> str:
                identity = self.identity()
                stored = db.get_review_criteria() if identity["customer_id"] is None else identity["criteria_text"]
                return stored or DEFAULT_CRITERIA

            def source(self) -> str:
                identity = self.identity()
                return db.selected_source() if identity["customer_id"] is None else (identity["selected_source"] or "freitas")

            def session_cookie(self, value: str, max_age: int) -> str:
                secure = "; Secure" if (settings.public_url or "").startswith("https://") else ""
                return f"auction_session={value}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Lax{secure}"

            def check_origin(self):
                origin = self.headers.get("Origin")
                allowed = settings.public_url or f"http://{self.headers.get('Host')}"
                if origin and origin != allowed:
                    raise ValueError("Origem da solicitação inválida")

            def read_body(self) -> bytes:
                if hasattr(self, "_body"):
                    return self._body
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 <= length <= 1_000_000:
                    raise ValueError("Tamanho da solicitação inválido")
                self._body = self.rfile.read(length)
                return self._body

            def read_json(self) -> dict:
                body = self.read_body()
                value = json.loads(body) if body else {}
                if not isinstance(value, dict):
                    raise ValueError("Envie um objeto JSON")
                return value

            def send_json(self, payload: dict, status: HTTPStatus = HTTPStatus.OK, headers: dict[str, str] | None = None) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def serve_static(self, filename: str, content_type: str) -> None:
                root = Path("web").resolve()
                path = (root / filename).resolve()
                if not path.is_relative_to(root) or not path.is_file():
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                body = path.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args) -> None:
                path = urlparse(self.path).path
                if path != "/api/health" and not path.startswith("/api/analysis-jobs/") and format == '"%s" %s %s':
                    logger.info("%s %s %s", self.command, path, args[1])

        return Handler


def parse_id(path: str, prefix: str) -> int | None:
    value = path.removeprefix(prefix)
    if not value.isdigit():
        return None
    return int(value)


def validate_filter_payload(payload: dict) -> list[str]:
    errors: list[str] = []
    if not payload.get("name"):
        errors.append("name e obrigatorio")
    if not isinstance(payload.get("criteria", {}), dict):
        errors.append("criteria deve ser objeto")
    channels = payload.get("channels", ["telegram"])
    if not isinstance(channels, list) or not all(channel in {"telegram", "email"} for channel in channels):
        errors.append("channels deve conter telegram e/ou email")
    return errors
