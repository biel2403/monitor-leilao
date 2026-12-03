from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import time
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from auction_monitor.accounts import PAID_PLANS
from auction_monitor.fipe import NoRedirect

logger = logging.getLogger(__name__)


class BillingUnavailable(RuntimeError):
    pass


class Billing:
    def __init__(self, settings, db):
        self.settings = settings
        self.db = db
        self.prices = {key: price for key, price in zip(PAID_PLANS, settings.stripe_prices) if re.fullmatch(r"price_[A-Za-z0-9]+", price)}

    @property
    def enabled(self):
        return bool(self.settings.stripe_secret_key and self.settings.stripe_webhook_secret and self.settings.public_url)

    def request(self, path, data=None, idempotency=None):
        headers = {"Authorization": f"Bearer {self.settings.stripe_secret_key}", "Stripe-Version": "2026-11-18.endive"}
        if idempotency:
            headers["Idempotency-Key"] = idempotency
        body = urlencode(data).encode() if data is not None else None
        try:
            with build_opener(NoRedirect()).open(Request(f"https://api.stripe.com/v1/{path}", body, headers), timeout=15) as response:
                return json.load(response)
        except (URLError, TimeoutError, ValueError) as exc:
            logger.warning("Stripe: falha em %s (%s)", path.split("/")[0], getattr(exc, "code", type(exc).__name__))
            raise BillingUnavailable("Serviço de cobrança indisponível. Tente novamente em instantes.") from None

    def checkout(self, customer, plan):
        if not self.enabled or plan not in self.prices:
            raise ValueError("Plano indisponível para assinatura")
        customer_id = customer["customer_id"]
        key = f"checkout:{customer_id}"
        lease = self.db.acquire_lease(key, 120)
        if not lease:
            raise BillingUnavailable("Já existe uma solicitação de assinatura em andamento")
        try:
            current = self.db._list("SELECT * FROM customers WHERE id = ?", (customer_id,))
            if not current or current[0]["stripe_subscription"]:
                raise ValueError("Gerencie a assinatura atual no portal de cobrança")
            customer = current[0]
            previous = customer["stripe_checkout"]
            if previous:
                session = self.request(f"checkout/sessions/{previous}")
                if session["status"] == "open":
                    if session.get("metadata", {}).get("plan") == plan:
                        return session["url"]
                    self.request(f"checkout/sessions/{previous}/expire", {})
                elif session["status"] == "complete":
                    raise BillingUnavailable("Pagamento recebido. Aguarde a confirmação da assinatura.")
            public_url = self.settings.public_url
            customer_field = {"customer": customer["stripe_customer"]} if customer["stripe_customer"] else {"customer_email": customer["email"]}
            result = self.request("checkout/sessions", {
                "mode": "subscription",
                "line_items[0][price]": self.prices[plan],
                "line_items[0][quantity]": 1,
                "success_url": f"{public_url}/?billing=success",
                "cancel_url": f"{public_url}/?billing=cancel",
                "client_reference_id": str(customer_id),
                "metadata[plan]": plan,
                "subscription_data[metadata][customer_id]": str(customer_id),
                **customer_field,
            }, idempotency=f"checkout-{customer_id}-{plan}-{previous or 'new'}")
            with self.db.session() as conn:
                conn.execute("UPDATE customers SET stripe_checkout = ? WHERE id = ? AND stripe_subscription IS NULL", (result["id"], customer_id))
            return result["url"]
        finally:
            self.db.release_lease(key, lease)

    def portal(self, customer):
        if not self.enabled or not customer["stripe_customer"]:
            raise ValueError("Portal da assinatura indisponível")
        return self.request("billing_portal/sessions", {"customer": customer["stripe_customer"], "return_url": self.settings.public_url})["url"]

    def expire_checkout(self, customer):
        if not self.enabled:
            raise BillingUnavailable("A cobrança precisa estar disponível para encerrar um checkout pendente")
        checkout = customer["stripe_checkout"]
        session = self.request(f"checkout/sessions/{checkout}")
        if session["status"] == "open":
            self.request(f"checkout/sessions/{checkout}/expire", {})
        elif session["status"] != "expired":
            raise BillingUnavailable("Aguarde a confirmação da assinatura antes de excluir a conta")
        with self.db.session() as conn:
            conn.execute("UPDATE customers SET stripe_checkout = NULL WHERE id = ? AND stripe_checkout = ?", (customer["customer_id"], checkout))

    def webhook(self, body: bytes, signature: str):
        if not self.enabled:
            raise BillingUnavailable("Recebimento de pagamentos indisponível")
        fields = [part.strip().partition("=") for part in signature.split(",")]
        stamp = next((value for name, _, value in fields if name == "t"), "")
        if not stamp.isdigit() or len(stamp) > 12 or abs(time.time() - int(stamp)) > 300:
            raise ValueError("Assinatura Stripe vencida ou inválida")
        digest = hmac.new(self.settings.stripe_webhook_secret.encode(), stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
        if not any(hmac.compare_digest(digest, value) for name, _, value in fields if name == "v1" and value.isascii()):
            raise ValueError("Assinatura Stripe inválida")
        event = json.loads(body)
        event_type = event["type"]
        if event_type not in {"customer.subscription.created", "customer.subscription.updated", "customer.subscription.deleted"}:
            return
        event_id = event["id"]
        sub_id = event["data"]["object"]["id"]
        if not re.fullmatch(r"sub_[A-Za-z0-9]+", sub_id):
            raise ValueError("Identificador de assinatura inválido")
        if self.db._list("SELECT id FROM billing_events WHERE id = ?", (event_id,)):
            return
        lease = self.db.acquire_lease(sub_id, 60)
        if not lease:
            raise BillingUnavailable("Assinatura em sincronização")
        try:
            subscription = self.request(f"subscriptions/{sub_id}")
            customer_id = str(subscription.get("metadata", {}).get("customer_id", ""))
            if not re.fullmatch(r"[0-9]{1,9}", customer_id):
                return
            items = subscription.get("items", {}).get("data", [])
            price = items[0].get("price", {}).get("id") if len(items) == 1 else None
            plan = next((name for name, key in self.prices.items() if key == price), "free")
            status = subscription["status"]
            terminal = status in {"canceled", "incomplete_expired"}
            with self.db.session() as conn:
                self.db.lock_writes(conn)
                recorded = conn.execute("INSERT INTO billing_events (id) VALUES (?) ON CONFLICT DO NOTHING RETURNING id", (event_id,)).fetchone()
                if not recorded:
                    return
                customer = conn.execute("SELECT stripe_subscription, stripe_customer FROM customers WHERE id = ?", (int(customer_id),)).fetchone()
                if not customer or customer["stripe_subscription"] not in {None, sub_id} or customer["stripe_customer"] not in {None, subscription["customer"]}:
                    return
                if terminal and customer["stripe_subscription"] != sub_id:
                    return
                conn.execute("UPDATE customers SET plan = ?, subscription_status = ?, stripe_subscription = ?, stripe_customer = ?, stripe_checkout = NULL WHERE id = ?",
                             ("free" if terminal else plan, "inactive" if terminal else status, None if terminal else sub_id, subscription["customer"], int(customer_id)))
        finally:
            self.db.release_lease(sub_id, lease)
