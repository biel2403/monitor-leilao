from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import smtplib
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from auction_monitor.config import Settings
from auction_monitor.database import Database, utc_timestamp


ACCOUNT_SCHEMA = """
CREATE TABLE IF NOT EXISTS customers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    verified INTEGER NOT NULL DEFAULT 0,
    plan TEXT NOT NULL DEFAULT 'free',
    subscription_status TEXT NOT NULL DEFAULT 'inactive',
    stripe_subscription TEXT,
    stripe_customer TEXT,
    stripe_checkout TEXT,
    criteria_text TEXT,
    catalog_filter TEXT,
    selected_source TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS account_tokens (
    token_hash TEXT PRIMARY KEY,
    customer_id INTEGER REFERENCES customers(id) ON DELETE CASCADE,
    purpose TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS account_tokens_customer ON account_tokens(customer_id, purpose);
CREATE TABLE IF NOT EXISTS auth_attempts (
    scope TEXT NOT NULL,
    attempted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS auth_attempts_scope ON auth_attempts(scope, attempted_at);
CREATE TABLE IF NOT EXISTS favorites (
    customer_id INTEGER NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    lot_id INTEGER NOT NULL REFERENCES lots(id) ON DELETE CASCADE,
    PRIMARY KEY(customer_id, lot_id)
);
CREATE TABLE IF NOT EXISTS customer_analyses (
    customer_id INTEGER NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    lot_id INTEGER NOT NULL REFERENCES lots(id) ON DELETE CASCADE,
    model TEXT NOT NULL,
    input_fingerprint TEXT NOT NULL,
    result_json TEXT NOT NULL,
    analyzed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(customer_id, lot_id)
);
CREATE TABLE IF NOT EXISTS analysis_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id INTEGER REFERENCES customers(id) ON DELETE CASCADE,
    lot_id INTEGER NOT NULL REFERENCES lots(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'queued',
    error TEXT,
    result_json TEXT,
    charged INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    started_at TEXT,
    charged_at TEXT,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS analysis_jobs_owner ON analysis_jobs(customer_id, created_at);
CREATE INDEX IF NOT EXISTS analysis_jobs_status ON analysis_jobs(status, id);
CREATE TABLE IF NOT EXISTS billing_events (
    id TEXT PRIMARY KEY,
    received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS customer_alerts (
    customer_id INTEGER NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    lot_id INTEGER NOT NULL REFERENCES lots(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(customer_id, lot_id)
);
"""

PLANS = {
    "free": ("Cadastro", 0),
    "pilot": ("Piloto", 300),
    "basic": ("Inicial", 100),
    "pro": ("Profissional", 300),
    "team": ("Equipe", 1000),
}
PAID_PLANS = ("basic", "pro", "team")
try:
    BRAZIL = ZoneInfo("America/Sao_Paulo")
except ZoneInfoNotFoundError:
    BRAZIL = timezone(timedelta(hours=-3))


def usage_windows() -> tuple[str, str]:
    local = datetime.now(BRAZIL).replace(hour=0, minute=0, second=0, microsecond=0)
    return utc_timestamp(local.astimezone(timezone.utc)), utc_timestamp(local.replace(day=1).astimezone(timezone.utc))


def email_address(value) -> str:
    email = str(value or "").strip().casefold()
    if len(email) > 254 or not re.fullmatch(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9.-]+\.[a-z]{2,}", email):
        raise ValueError("Informe um endereço de e-mail válido")
    return email


def password_digest(password: str, salt: str) -> str:
    return hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1).hex()


def hash_password(value) -> str:
    password = str(value or "")
    if not 12 <= len(password) <= 128:
        raise ValueError("Use uma senha de 12 a 128 caracteres")
    salt = secrets.token_hex(16)
    return f"{salt}:{password_digest(password, salt)}"


def token_hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def session_digest(value: str, admin_key: str | None) -> str:
    return hmac.new(admin_key.encode(), value.encode(), hashlib.sha256).hexdigest() if admin_key else token_hash(value)


def send_account_email(settings, to: str, subject: str, message: str) -> None:
    if not settings.smtp_host or not settings.smtp_from:
        raise ValueError("Envio de e-mail indisponível")
    email = EmailMessage()
    email["From"] = settings.smtp_from
    email["To"] = to
    email["Subject"] = subject
    email.set_content(message)
    client = smtplib.SMTP_SSL if settings.smtp_port == 465 else smtplib.SMTP
    with client(settings.smtp_host, settings.smtp_port, timeout=15) as smtp:
        if settings.smtp_use_tls and settings.smtp_port != 465:
            import ssl

            smtp.starttls(context=ssl.create_default_context())
        if settings.smtp_username:
            smtp.login(settings.smtp_username, settings.smtp_password or "")
        smtp.send_message(email)


class Accounts:
    def __init__(self, db: Database):
        self.db = db

    def allow_attempt(self, scope: str, limit: int, minutes: int) -> bool:
        now = datetime.now(timezone.utc)
        since = utc_timestamp(now - timedelta(minutes=minutes))
        scope_hash = token_hash(scope)
        with self.db.session() as conn:
            self.db.lock_writes(conn)
            conn.execute("DELETE FROM auth_attempts WHERE attempted_at < ?", (utc_timestamp(now - timedelta(hours=24)),))
            count = conn.execute("SELECT COUNT(*) AS total FROM auth_attempts WHERE scope = ? AND attempted_at >= ?", (scope_hash, since)).fetchone()["total"]
            if count >= limit:
                return False
            conn.execute("INSERT INTO auth_attempts (scope) VALUES (?)", (scope_hash,))
            return True

    def create(self, email: str, password, plan: str = "free", verified: bool = False) -> int | None:
        with self.db.session() as conn:
            result = conn.execute(
                "INSERT INTO customers (email, password_hash, plan, verified) VALUES (?, ?, ?, ?) ON CONFLICT(email) DO NOTHING RETURNING id",
                (email, hash_password(password), plan, int(verified)),
            ).fetchone()
        return result["id"] if result else None

    def find(self, email: str):
        with self.db.session() as conn:
            return conn.execute("SELECT * FROM customers WHERE email = ?", (email,)).fetchone()

    def authenticate(self, email: str, password):
        customer = self.find(email)
        value = str(password or "")
        if len(value) > 128:
            return None
        salt, expected = customer["password_hash"].split(":") if customer else ("0" * 32, "0" * 128)
        if hmac.compare_digest(password_digest(value, salt), expected) and customer and customer["verified"]:
            return customer
        return None

    def new_token(self, customer_id: int | None, purpose: str, hours: int, admin_key: str | None = None) -> str:
        value = secrets.token_urlsafe(32)
        now = datetime.now(timezone.utc)
        with self.db.session() as conn:
            conn.execute("DELETE FROM account_tokens WHERE expires_at <= ?", (utc_timestamp(now),))
            conn.execute("INSERT INTO account_tokens VALUES (?, ?, ?, ?)", (session_digest(value, admin_key), customer_id, purpose, utc_timestamp(now + timedelta(hours=hours))))
        return value

    def identity(self, value: str, admin_key: str | None = None) -> dict | None:
        if not value:
            return None
        with self.db.session() as conn:
            row = conn.execute(
                """SELECT t.customer_id, c.email, c.plan, c.subscription_status, c.stripe_customer,
                          c.stripe_subscription, c.stripe_checkout, c.criteria_text, c.catalog_filter, c.selected_source
                   FROM account_tokens t LEFT JOIN customers c ON c.id = t.customer_id
                   WHERE t.purpose = 'session' AND t.expires_at > ?
                   AND ((t.token_hash = ? AND c.verified = 1) OR (t.token_hash = ? AND t.customer_id IS NULL))""",
                (utc_timestamp(), token_hash(value), session_digest(value, admin_key) if admin_key else ""),
            ).fetchone()
        return dict(row) if row else None

    def revoke(self, value: str, admin_key: str | None = None) -> None:
        with self.db.session() as conn:
            conn.execute("DELETE FROM account_tokens WHERE token_hash IN (?, ?) AND purpose = 'session'", (token_hash(value), session_digest(value, admin_key)))

    def consume(self, value: str, purpose: str, password=None) -> bool:
        new_hash = hash_password(password) if purpose == "reset" else None
        with self.db.session() as conn:
            self.db.lock_writes(conn)
            row = conn.execute("DELETE FROM account_tokens WHERE token_hash = ? AND purpose = ? AND expires_at > ? RETURNING customer_id", (token_hash(value), purpose, utc_timestamp())).fetchone()
            if not row or not row["customer_id"]:
                return False
            customer_id = row["customer_id"]
            if new_hash:
                conn.execute("UPDATE customers SET password_hash = ? WHERE id = ?", (new_hash, customer_id))
                conn.execute("DELETE FROM account_tokens WHERE customer_id = ? AND purpose IN ('session', 'reset')", (customer_id,))
            else:
                conn.execute("UPDATE customers SET verified = 1 WHERE id = ?", (customer_id,))
                conn.execute("DELETE FROM account_tokens WHERE customer_id = ? AND purpose = 'verify'", (customer_id,))
        return True

    def set_preferences(self, customer_id: int, field: str, value) -> None:
        if field not in {"criteria_text", "catalog_filter", "selected_source"}:
            raise ValueError("Preferência inválida")
        if field == "catalog_filter":
            value = json.dumps(value, ensure_ascii=False)
        with self.db.session() as conn:
            conn.execute(f"UPDATE customers SET {field} = ? WHERE id = ?", (value, customer_id))

    def favorites(self, customer_id: int) -> set[int]:
        return {row["lot_id"] for row in self.db._list("SELECT lot_id FROM favorites WHERE customer_id = ?", (customer_id,))}

    def set_favorite(self, customer_id: int, lot_id: int, favorite: bool) -> None:
        with self.db.session() as conn:
            if favorite:
                conn.execute("INSERT INTO favorites VALUES (?, ?) ON CONFLICT DO NOTHING", (customer_id, lot_id))
            else:
                conn.execute("DELETE FROM favorites WHERE customer_id = ? AND lot_id = ?", (customer_id, lot_id))

    def usage(self, customer_id: int) -> dict:
        today, month = usage_windows()
        with self.db.session() as conn:
            row = conn.execute(
                """SELECT COUNT(CASE WHEN charged_at >= ? THEN 1 END) AS today, COUNT(*) AS month
                   FROM analysis_jobs WHERE customer_id = ? AND charged = 1 AND charged_at >= ?""",
                (today, customer_id, month),
            ).fetchone()
        return dict(row)

    def recent_jobs(self, customer_id: int) -> list[dict]:
        return self.db._list(
            """SELECT j.id, j.status, j.charged, j.created_at, j.finished_at, l.title
               FROM analysis_jobs j JOIN lots l ON l.id = j.lot_id
               WHERE customer_id = ? ORDER BY j.id DESC LIMIT 50""", (customer_id,),
        )

    def list_customers(self):
        return self.db._list("SELECT id, email, verified, plan, subscription_status, created_at FROM customers ORDER BY id DESC")

    def update_pilot(self, customer_id: int, enabled: bool) -> bool:
        with self.db.session() as conn:
            row = conn.execute("UPDATE customers SET plan = ? WHERE id = ? AND plan IN ('free', 'pilot') AND subscription_status = 'inactive' RETURNING id", ("pilot" if enabled else "free", customer_id)).fetchone()
        return bool(row)

    def export(self, customer_id: int) -> dict:
        return {
            "account": self.db._list("SELECT email, plan, subscription_status, criteria_text, catalog_filter, created_at FROM customers WHERE id = ?", (customer_id,))[0],
            "favorites": sorted(self.favorites(customer_id)),
            "analyses": self.db._list("SELECT lot_id, model, result_json, analyzed_at FROM customer_analyses WHERE customer_id = ?", (customer_id,)),
            "usage": self.db._list("SELECT lot_id, status, charged, created_at, finished_at FROM analysis_jobs WHERE customer_id = ?", (customer_id,)),
            "alerts": self.db._list("SELECT lot_id, created_at FROM customer_alerts WHERE customer_id = ?", (customer_id,)),
        }

    def delete(self, customer_id: int) -> bool:
        with self.db.session() as conn:
            row = conn.execute("DELETE FROM customers WHERE id = ? AND stripe_subscription IS NULL AND stripe_checkout IS NULL RETURNING id", (customer_id,)).fetchone()
        return bool(row)


def ensure_pilot(settings: Settings, accounts: Accounts) -> None:
    if not settings.pilot_email and not settings.pilot_password:
        return
    if not settings.pilot_email or not settings.pilot_password:
        raise ValueError("Configure PILOT_EMAIL e PILOT_PASSWORD em conjunto")
    email = email_address(settings.pilot_email)
    if accounts.find(email) is None:
        accounts.create(email, settings.pilot_password, "pilot", verified=True)
