from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone

from auction_monitor.accounts import BRAZIL, PLANS, usage_windows
from auction_monitor.ai_analysis import analyze_with_gemini, evidence_payload, fingerprint
from auction_monitor.database import utc_timestamp
from auction_monitor.financial import assess_resale, is_car
from auction_monitor.fipe import BASE_URL, FipeClient, auction_identity, best_catalog_match, catalog_name, normalized
from auction_monitor.market import MarketClient, market_query, query_key, summarize_market
from auction_monitor.ranking import condition_red_flags
from auction_monitor.scrapers.freitas import FreitasScraper

logger = logging.getLogger(__name__)
DEFAULT_CRITERIA = (
    "Objetivo: compra para revenda com margem. Para ano-modelo anterior a 2020, "
    "usar FIPE exata menos 30%; para 2020 em diante, FIPE exata menos 20%, "
    "inclusive Jetta, Nivus e T-Cross. Descontar comissao do leiloeiro e despesas "
    "administrativas do lance maximo. Sem FIPE da versao e ano corretos, nao aprovar. "
    "Avarias graves declaradas exigem descarte ou investigacao, nunca aprovacao automatica."
)


def effective_plan(customer) -> str:
    if customer["plan"] == "pilot" or customer["subscription_status"] in {"active", "trialing"}:
        return customer["plan"]
    return "free"


def lot_open(lot) -> bool:
    status = str(lot.get("status") or "").upper()
    if any(word in status for word in ("ENCERRADO", "CANCELADO", "VENDIDO", "ARREMATADO")):
        return False
    closes_at = lot.get("closes_at")
    if not closes_at:
        return status == "ABERTO PARA LANCES"
    try:
        deadline = datetime.fromisoformat(closes_at)
    except ValueError:
        return False
    return (deadline if deadline.tzinfo else deadline.replace(tzinfo=BRAZIL)) > datetime.now(timezone.utc)


class AnalysisJobs:
    def __init__(self, settings, db):
        self.settings = settings
        self.db = db
        self.fipe = FipeClient(settings.fipe_api_token)
        self.market = MarketClient(settings.reef_api_key)

    def submit(self, customer_id, lot_id: int) -> int:
        lot = self.db.get_lot(lot_id)
        if not lot or not is_car(lot):
            raise ValueError("Lote indisponível para análise")
        if not self.settings.gemini_api_key:
            raise ValueError("Gemini não configurado no servidor")
        with self.db.session() as conn:
            self.db.lock_writes(conn)
            if customer_id is not None:
                customer = conn.execute("SELECT plan, subscription_status FROM customers WHERE id = ?", (customer_id,)).fetchone()
                if not customer or not PLANS[effective_plan(customer)][1]:
                    raise ValueError("Ative um plano para analisar lotes")
            owner = "customer_id IS NULL" if customer_id is None else "customer_id = ?"
            args = () if customer_id is None else (customer_id,)
            active = conn.execute(f"SELECT id, lot_id FROM analysis_jobs WHERE {owner} AND status IN ('queued', 'running') ORDER BY id LIMIT 11", args).fetchall()
            for job in active:
                if job["lot_id"] == lot_id:
                    return job["id"]
            if len(active) >= 10:
                raise ValueError("Aguarde a conclusão das análises em andamento")
            job = conn.execute("INSERT INTO analysis_jobs (customer_id, lot_id) VALUES (?, ?) RETURNING id", (customer_id, lot_id)).fetchone()
            return job["id"]

    def status(self, customer_id, job_id: int) -> dict | None:
        rows = self.db._list("SELECT * FROM analysis_jobs WHERE id = ?", (job_id,))
        if not rows or rows[0]["customer_id"] != customer_id:
            return None
        row = rows[0]
        return {"id": job_id, "status": row["status"], "lot_id": row["lot_id"], "error": row["error"],
                "result": json.loads(row["result_json"]) if row["result_json"] else None}

    def analyses(self, customer_id) -> dict:
        if customer_id is None:
            return self.db.list_ai_analyses()
        rows = self.db._list("SELECT * FROM customer_analyses WHERE customer_id = ?", (customer_id,))
        return {row["lot_id"]: {**row, "result": json.loads(row["result_json"])} for row in rows}

    def remaining(self, customer, usage: dict) -> int:
        monthly = PLANS[effective_plan(customer)][1]
        return max(0, min(self.settings.customer_daily_limit - usage["today"], monthly - usage["month"]))

    def _reserve(self, job) -> None:
        today, month = usage_windows()
        with self.db.session() as conn:
            self.db.lock_writes(conn)
            global_used = conn.execute("SELECT COUNT(*) AS total FROM analysis_jobs WHERE charged_at >= ?", (today,)).fetchone()["total"]
            global_used += conn.execute("SELECT COUNT(*) AS total FROM ai_requests WHERE requested_at >= ?", (today,)).fetchone()["total"]
            if global_used >= self.settings.ai_daily_limit:
                raise ValueError("A capacidade diária do serviço de IA foi atingida")
            customer_id = job["customer_id"]
            if customer_id is not None:
                customer = conn.execute("SELECT plan, subscription_status FROM customers WHERE id = ?", (customer_id,)).fetchone()
                usage = conn.execute(
                    "SELECT COUNT(CASE WHEN charged_at >= ? THEN 1 END) AS today, COUNT(*) AS month FROM analysis_jobs WHERE customer_id = ? AND charged = 1 AND charged_at >= ?",
                    (today, customer_id, month),
                ).fetchone()
                if not customer or self.remaining(customer, usage) <= 0:
                    raise ValueError("Seu plano está sem análises disponíveis no período")
            if conn.execute("UPDATE analysis_jobs SET charged_at = CURRENT_TIMESTAMP, charged = 1 WHERE id = ? AND status = 'running'", (job["id"],)).rowcount != 1:
                raise ValueError("A solicitação já expirou")

    def run_next(self) -> bool:
        stale = utc_timestamp(datetime.now(timezone.utc) - timedelta(minutes=30))
        with self.db.session() as conn:
            self.db.lock_writes(conn)
            conn.execute("UPDATE analysis_jobs SET status = 'failed', charged = 0, error = 'Análise interrompida. Solicite novamente.', finished_at = CURRENT_TIMESTAMP WHERE status = 'running' AND started_at < ?", (stale,))
            job = conn.execute("SELECT * FROM analysis_jobs WHERE status = 'queued' ORDER BY id LIMIT 1").fetchone()
            if not job:
                return False
            conn.execute("UPDATE analysis_jobs SET status = 'running', started_at = CURRENT_TIMESTAMP WHERE id = ?", (job["id"],))
        try:
            self._analyze(job)
        except Exception as exc:
            logger.warning("Análise %s falhou (%s)", job["id"], type(exc).__name__)
            message = str(exc) if isinstance(exc, ValueError) else "Não foi possível concluir a análise"
            with self.db.session() as conn:
                conn.execute("UPDATE analysis_jobs SET status = 'failed', charged = 0, error = ?, finished_at = CURRENT_TIMESTAMP WHERE id = ? AND status = 'running'", (message, job["id"]))
        return True

    def automatic_fipe(self, lot) -> tuple[dict, bool]:
        brand_name, model_query = auction_identity(lot["title"])
        brands = self.db.cached_fipe("cars/brands", lambda: self.fipe.get("cars/brands"))
        brand = next((row for row in brands if normalized(catalog_name(row)) == brand_name), None)
        if brand is None:
            matching = [row for row in brands if brand_name in normalized(catalog_name(row))]
            if len(matching) != 1:
                raise ValueError("Marca não identificada na FIPE")
            brand = matching[0]
        brand_code = str(brand["code"])
        models_path = f"cars/brands/{brand_code}/models"
        candidates = best_catalog_match(model_query, self.db.cached_fipe(models_path, lambda: self.fipe.get(models_path)))
        year = str(lot.get("year") or "")
        if not re.fullmatch(r"\d{4}", year):
            raise ValueError("Ano-modelo não identificado no anúncio")
        diesel = "DIESEL" in normalized(lot["title"])
        matches = []
        for candidate in candidates:
            code = str(candidate["code"])
            path = f"{models_path}/{code}/years"
            years = self.db.cached_fipe(path, lambda: self.fipe.get(path))
            for row in years:
                year_code = str(row.get("code") or "")
                if year_code.startswith(f"{year}-") and diesel == ("DIESEL" in normalized(catalog_name(row))):
                    matches.append((candidate["match_score"], code, year_code))
        if not matches:
            raise ValueError("Nenhuma versão FIPE compatível com o ano e combustível do anúncio")
        score, code, year_code = matches[0]
        key = f"vehicle/{brand_code}/{code}/{year_code}"
        result = self.db.cached_fipe(key, lambda: self.fipe.vehicle(brand_code, code, year_code))
        exact = score >= 0.85 and (len(matches) == 1 or score - matches[1][0] >= 0.08)
        return result, exact

    def _market_reference(self, lot, reference):
        make, model = auction_identity(lot["title"])
        query = market_query(lot, {"make": make, "model": model.split()[0], "region": lot.get("state")})
        key = query_key(query)
        search = self.db.get_market_cache(key)
        if search is None:
            if not self.db.reserve_market_request(self.settings.market_daily_limit):
                raise ValueError("Limite diário de mercado atingido")
            search = self.market.search(query)
            self.db.save_market_cache(key, search)
        trims = {row["trim"] for row in search["listings"] if row["trim"]}
        label = normalized(reference["model_label"]) if reference else ""
        matches = [trim for trim in trims if len(normalized(trim).split()) >= 2 and normalized(trim) in label]
        if len(matches) != 1:
            raise ValueError("Versão de mercado não identificada com segurança")
        return summarize_market(search, matches[0])

    def _analyze(self, job) -> None:
        owner, lot_id = job["customer_id"], job["lot_id"]
        lot, detail = self.db.get_lot(lot_id), self.db.get_lot_detail(lot_id)
        if not lot or not self.settings.gemini_api_key:
            raise ValueError("Lote ou Gemini indisponível")
        if owner is None:
            criteria = self.db.get_review_criteria() or DEFAULT_CRITERIA
            cached = self.db.get_ai_analysis(lot_id)
        else:
            rows = self.db._list("SELECT * FROM customers WHERE id = ?", (owner,))
            if not rows or not PLANS[effective_plan(rows[0])][1]:
                raise ValueError("Ative um plano para analisar lotes")
            criteria = rows[0]["criteria_text"] or DEFAULT_CRITERIA
            cached = self.analyses(owner).get(lot_id)
        if (not detail or not detail.get("fees_confirmed") or not detail.get("condition_text")) and lot["source_site"] == FreitasScraper.source_name:
            try:
                info = FreitasScraper().fetch_detail(lot["url"])
                self.db.save_lot_detail(lot_id, **info)
                detail = self.db.get_lot_detail(lot_id)
            except (OSError, ValueError):
                logger.warning("Detalhes indisponíveis para lote %s", lot_id)
        if not detail:
            raise ValueError("As taxas do lote ainda não estão disponíveis")
        reference = self.db.get_valuation_reference(lot_id)
        if not reference or (reference["source_url"].startswith(BASE_URL + "/") and reference["checked_at"] < utc_timestamp(datetime.now(timezone.utc) - timedelta(days=7))):
            try:
                result, exact = self.automatic_fipe(lot)
                self.db.save_valuation_reference(lot_id, result["value"], result["model"], result["referenceMonth"], result["source_url"], exact)
                reference = self.db.get_valuation_reference(lot_id)
            except ValueError:
                logger.info("Referência FIPE indisponível para lote %s", lot_id)
        market = self.db.list_market_references().get(lot_id)
        market_fresh = market and str(market.get("collected_at") or "")[:10] >= (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()
        if self.settings.reef_api_key and not market_fresh and reference and reference["match_exact"]:
            try:
                market = self._market_reference(lot, reference)
                self.db.save_market_reference(lot_id, market)
            except ValueError:
                logger.info("Referência de mercado indisponível para lote %s", lot_id)
        financial = assess_resale(lot, detail, reference)
        financial["market_reference"] = market
        evidence = evidence_payload(lot, detail, financial)
        stamp = fingerprint(criteria, self.settings.gemini_model, evidence)
        reused = bool(cached and cached["input_fingerprint"] == stamp)
        if reused:
            report = cached["result"]
        else:
            self._reserve(job)
            try:
                report = analyze_with_gemini(criteria, self.settings.gemini_model, self.settings.gemini_api_key, evidence)
            except ValueError as exc:
                logger.warning("Gemini indisponível para lote %s", lot_id)
                raise ValueError("O Gemini não concluiu a análise. Tente novamente em instantes.") from exc
            flags = condition_red_flags(detail.get("condition_text") or "")
            if flags:
                report = {**report, "decision": "descartar", "risks": list(dict.fromkeys([*report.get("risks", []), *flags]))}
            elif report["decision"] == "potencial" and (financial["status"] != "dentro_teto" or not detail.get("condition_text") or not reference or not reference["match_exact"]):
                report = {**report, "decision": "investigar", "risks": [*report.get("risks", []), "A aprovação exige condições publicadas, FIPE compatível com a versão e lance dentro do teto."]}
        with self.db.session() as conn:
            snapshot = {key: lot[key] for key in ("id", "title", "current_bid", "initial_value")}
            snapshot.update(detail=detail, fipe_reference=reference, financial={key: value for key, value in financial.items() if key != "market_reference"},
                            market={key: value for key, value in market.items() if key != "listings"} if market else None)
            result = json.dumps({"analysis": report, "cached": reused, "snapshot": snapshot}, ensure_ascii=False)
            if conn.execute("UPDATE analysis_jobs SET status = 'done', result_json = ?, finished_at = CURRENT_TIMESTAMP WHERE id = ? AND status = 'running'", (result, job["id"])).rowcount != 1:
                return
            if owner is None:
                conn.execute("""INSERT INTO ai_analyses (lot_id, model, input_fingerprint, result_json) VALUES (?, ?, ?, ?)
                    ON CONFLICT(lot_id) DO UPDATE SET model=excluded.model, input_fingerprint=excluded.input_fingerprint, result_json=excluded.result_json, analyzed_at=CURRENT_TIMESTAMP""",
                    (lot_id, self.settings.gemini_model, stamp, json.dumps(report, ensure_ascii=False)))
            else:
                conn.execute("""INSERT INTO customer_analyses (customer_id, lot_id, model, input_fingerprint, result_json) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(customer_id, lot_id) DO UPDATE SET model=excluded.model, input_fingerprint=excluded.input_fingerprint, result_json=excluded.result_json, analyzed_at=CURRENT_TIMESTAMP""",
                    (owner, lot_id, self.settings.gemini_model, stamp, json.dumps(report, ensure_ascii=False)))
                if report["decision"] == "potencial" and lot_open(lot) and financial["status"] == "dentro_teto" and reference and reference["match_exact"] and detail.get("condition_text"):
                    conn.execute("INSERT INTO customer_alerts (customer_id, lot_id) VALUES (?, ?) ON CONFLICT DO NOTHING", (owner, lot_id))
