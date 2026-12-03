import hashlib
import hmac
import io
import json
import sqlite3
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from auction_monitor.accounts import Accounts, ensure_pilot
from auction_monitor.analysis_jobs import AnalysisJobs
from auction_monitor.billing import Billing
from auction_monitor.models import RawLot
from auction_monitor.operations import backup_database
from auction_monitor.scrapers.freitas import FreitasScraper

from test_api_auth import ApiFixture


class SaaSIntegrationTest(ApiFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.accounts = Accounts(self.db)
        self.password = "senha-teste-bem-longa"
        self.first = self.accounts.create("um@example.com", self.password, "pilot", verified=True)
        self.second = self.accounts.create("dois@example.com", self.password, "pilot", verified=True)
        self.lot = self.seed_lot("1")

    def seed_lot(self, external_id):
        lot = RawLot.from_dict({
            "external_id": external_id, "title": "FORD/KA SE 1.0, 18/18",
            "url": f"https://www.freitasleiloeiro.com.br/leiloes/lotedetalhes?loteNumero={external_id}",
            "year": 2018, "current_bid": 18000, "status": "ABERTO PARA LANCES",
        }, FreitasScraper.source_name)
        lot_id, _, _ = self.db.upsert_lot(lot)
        self.db.save_lot_detail(lot_id, "FINANCEIRA", 5, 850, "Veículo à venda. Confira o edital.")
        self.db.save_valuation_reference(lot_id, 41000, "Ka SE 1.0", "novembro de 2026", "https://veiculos.fipe.org.br/")
        return lot_id

    def customer_headers(self, email):
        with self.request("/api/auth/login", "POST", {"email": email, "password": self.password}) as response:
            return {"Cookie": response.headers["Set-Cookie"].split(";", 1)[0]}

    def response(self, path, method="GET", payload=None, headers=None):
        with self.request(path, method, payload, headers) as response:
            return json.load(response)

    def test_customers_cannot_see_each_others_favorites_settings_or_reports(self):
        first = self.customer_headers("um@example.com")
        second = self.customer_headers("dois@example.com")
        self.response(f"/api/lots/{self.lot}/favorite", "POST", {"favorite": True}, first)
        self.response("/api/review-criteria", "POST", {"criteria": "Critérios particulares para revenda."}, first)
        self.assertTrue(self.response("/api/lots", headers=first)["items"][0]["favorite"])
        self.assertFalse(self.response("/api/lots", headers=second)["items"][0]["favorite"])
        self.assertNotEqual(self.response("/api/ai/status", headers=first)["criteria"], self.response("/api/ai/status", headers=second)["criteria"])
        self.assertEqual(self.status_code("/api/admin/customers", headers=first), 403)
        self.assertEqual(self.status_code("/api/run", method="POST", headers=first), 403)
        jobs = AnalysisJobs(replace(self.settings, gemini_api_key="simulated"), self.db)
        job = jobs.submit(self.first, self.lot)
        self.assertEqual(self.status_code(f"/api/analysis-jobs/{job}", headers=first), 200)
        self.assertEqual(self.status_code(f"/api/analysis-jobs/{job}", headers=second), 404)
        self.assertEqual(self.status_code("/api/review-criteria", "POST", {"criteria": "Alteração indevida de critérios"}, {**first, "Origin": "https://unrelated.example"}), 400)
        self.response("/api/auth/logout", "POST", headers=first)
        self.assertEqual(self.status_code("/api/lots", headers=first), 401)

    @patch("auction_monitor.analysis_jobs.analyze_with_gemini", return_value={"decision": "potencial", "summary": "Análise simulada", "risks": []})
    def test_queue_enforces_individual_quota_and_reuses_results(self, gemini):
        jobs = AnalysisJobs(replace(self.settings, gemini_api_key="simulated", customer_daily_limit=1), self.db)
        first_job = jobs.submit(self.first, self.lot)
        self.assertEqual(jobs.submit(self.first, self.lot), first_job)
        self.assertTrue(jobs.run_next())
        result = jobs.status(self.first, first_job)
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["result"]["snapshot"]["current_bid"], 18000)
        self.assertIsNone(jobs.status(self.second, first_job))
        self.assertEqual(self.accounts.usage(self.first)["today"], 1)
        self.assertEqual(self.accounts.usage(self.second)["today"], 0)

        repeated = jobs.submit(self.first, self.lot)
        jobs.run_next()
        self.assertTrue(jobs.status(self.first, repeated)["result"]["cached"])
        next_lot = self.seed_lot("2")
        rejected = jobs.submit(self.first, next_lot)
        jobs.run_next()
        self.assertEqual(jobs.status(self.first, rejected)["status"], "failed")
        allowed = jobs.submit(self.second, next_lot)
        jobs.run_next()
        self.assertEqual(jobs.status(self.second, allowed)["status"], "done")
        self.assertEqual(gemini.call_count, 2)

    def test_password_reset_revokes_sessions(self):
        headers = self.customer_headers("um@example.com")
        code = self.accounts.new_token(self.first, "reset", 1)
        self.response("/api/auth/reset", "POST", {"code": code, "password": "uma-nova-senha-segura"})
        self.assertEqual(self.status_code("/api/lots", headers=headers), 401)
        self.assertEqual(self.status_code("/api/auth/reset", "POST", {"code": code, "password": "outra-nova-senha-segura"}), 400)

    def test_billing_activates_only_verified_events_and_is_idempotent(self):
        settings = replace(self.settings, public_url="https://test.example", stripe_secret_key="mock_key",
                           stripe_webhook_secret="mock_secret", stripe_prices=("price_BASIC1", "", ""))
        billing = Billing(settings, self.db)
        stamp = str(int(time.time()))
        event = {"id": "evt_1", "type": "customer.subscription.created", "data": {"object": {"id": "sub_TEST1"}}}
        body = json.dumps(event).encode()
        mac = hmac.new(b"mock_secret", stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
        with self.assertRaisesRegex(ValueError, "inválida"):
            billing.webhook(body, f"t={stamp},v1=invalid")
        subscription = {"metadata": {"customer_id": str(self.first)}, "status": "active",
                        "customer": "cus_TEST1", "items": {"data": [{"price": {"id": "price_BASIC1"}}]}}
        with patch.object(billing, "request", return_value=subscription) as stripe:
            billing.webhook(body, f"t={stamp},v1={mac}")
            billing.webhook(body, f"t={stamp},v1={mac}")
            stripe.assert_called_once_with("subscriptions/sub_TEST1")
            self.assertEqual(self.accounts.find("um@example.com")["plan"], "basic")
            self.assertEqual(self.accounts.find("dois@example.com")["plan"], "pilot")
            event.update(id="evt_2", type="customer.subscription.deleted")
            body = json.dumps(event).encode()
            mac = hmac.new(b"mock_secret", stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
            stripe.return_value = {**subscription, "status": "canceled"}
            billing.webhook(body, f"t={stamp},v1={mac}")
            account = self.accounts.find("um@example.com")
            self.assertEqual(account["plan"], "free")
            self.assertIsNone(account["stripe_subscription"])

    def test_backup_copies_accounts_and_lots(self):
        backup = backup_database(self.db, str(Path(self.tmp.name) / "backup"))
        conn = sqlite3.connect(backup)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT id FROM lots").fetchone()[0], self.lot)
        finally:
            conn.close()

    def test_pilot_bootstrap_creates_client_without_overwriting_account(self):
        config = replace(self.settings, pilot_email="Pilot@Example.com", pilot_password=self.password)
        ensure_pilot(config, self.accounts)
        customer = self.accounts.authenticate("pilot@example.com", self.password)
        self.assertEqual(customer["plan"], "pilot")
        ensure_pilot(replace(config, pilot_password="uma-senha-diferente"), self.accounts)
        self.assertEqual(self.accounts.authenticate("pilot@example.com", self.password)["id"], customer["id"])
        self.assertIsNone(self.accounts.authenticate("pilot@example.com", "uma-senha-diferente"))
        with self.assertRaisesRegex(ValueError, "em conjunto"):
            ensure_pilot(replace(config, pilot_password=None), self.accounts)


class FreitasPaginationTest(unittest.TestCase):
    @patch("auction_monitor.scrapers.freitas.time.sleep")
    @patch("auction_monitor.scrapers.freitas.trusted_context")
    @patch("auction_monitor.scrapers.freitas.urllib.request.urlopen")
    @patch("auction_monitor.scrapers.freitas.parse_lots")
    def test_catalog_passes_previous_fifty_page_limit(self, parse, urlopen, tls, sleep):
        pages = [[SimpleNamespace(external_id=str(number)) for number in range(start, start + 12)] for start in range(0, 612, 12)]
        # A repeated listing page is the source's end-of-catalog fallback.
        parse.side_effect = [*pages, pages[-1]]
        urlopen.return_value.__enter__.side_effect = lambda: io.BytesIO(b"listing")
        self.assertEqual(len(FreitasScraper().fetch_lots()), 612)
        self.assertEqual(parse.call_count, 52)
