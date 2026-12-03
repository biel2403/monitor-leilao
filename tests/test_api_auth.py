import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from auction_monitor.api import ApiServer
from auction_monitor.config import Settings
from auction_monitor.database import Database
from auction_monitor.service import MonitorService


class ApiFixture:
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        database_path = str(Path(self.tmp.name) / "test.sqlite3")
        self.db = Database(database_path)
        self.db.migrate()
        self.settings = Settings(
            host="127.0.0.1",
            port=0,
            api_token="test-token",
            database_path=database_path,
            scrape_interval_seconds=60,
            scraper_fixture_path="missing.json",
            telegram_bot_token=None,
            telegram_chat_id=None,
            smtp_host=None,
            smtp_port=587,
            smtp_username=None,
            smtp_password=None,
            smtp_from=None,
            smtp_to=None,
            smtp_use_tls=True,
        )
        service = MonitorService(self.settings, self.db, scrapers=[])
        self.httpd = __import__("http.server", fromlist=["ThreadingHTTPServer"]).ThreadingHTTPServer(
            ("127.0.0.1", 0), ApiServer(self.settings, self.db, service)._build_handler()
        )
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)
        self.tmp.cleanup()

    def request(self, path, method="GET", payload=None, headers=None):
        body = json.dumps(payload).encode() if payload is not None else None
        request = Request(self.base_url + path, data=body, method=method, headers=headers or {})
        return urlopen(request, timeout=3)

    def status_code(self, path, method="GET", payload=None, headers=None):
        try:
            return self.request(path, method, payload, headers).status
        except HTTPError as error:
            return error.code


class ApiAuthTest(ApiFixture, unittest.TestCase):
    def test_private_catalog_requires_authentication(self):
        self.assertEqual(self.status_code("/api/lots"), 401)
        self.assertEqual(self.status_code("/api/lots/1/analyze", method="POST"), 401)
        self.assertEqual(self.status_code("/api/fipe/catalog", method="POST", payload={"path": "cars/brands"}), 401)

    def test_login_cookie_unlocks_private_endpoints(self):
        response = self.request("/api/auth/login", method="POST", payload={"token": "test-token"}, headers={"Content-Type": "application/json"})
        cookie = response.headers["Set-Cookie"].split(";", 1)[0]
        self.assertEqual(json.loads(response.read())["authenticated"], True)
        authenticated = self.request("/api/lots", headers={"Cookie": cookie})
        self.assertEqual(authenticated.status, 200)


if __name__ == "__main__":
    unittest.main()
