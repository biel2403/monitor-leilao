from __future__ import annotations

import json
import logging
import re
from http import HTTPStatus

from auction_monitor.accounts import PLANS, email_address, send_account_email
from auction_monitor.analysis_jobs import effective_plan

logger = logging.getLogger(__name__)


def registration_available(settings) -> bool:
    return bool(settings.registration_enabled and settings.public_url and settings.smtp_host and settings.smtp_from)


def auth_route(handler, accounts, settings, path):
    if path == "/api/auth/logout":
        accounts.revoke(handler.cookie_value(), settings.api_token)
        return handler.send_json({"authenticated": False}, headers={"Set-Cookie": handler.session_cookie("", 0)})
    payload = handler.read_json()
    action = path.rsplit("/", 1)[-1]
    if not accounts.allow_attempt(f"auth:{action}:{handler.client_address[0]}", 60, 15):
        return handler.send_json({"error": "Muitas tentativas. Tente novamente em 15 minutos."}, HTTPStatus.TOO_MANY_REQUESTS)
    if action in {"verify", "reset"}:
        if not accounts.consume(str(payload.get("code") or ""), action, payload.get("password")):
            raise ValueError("Link inválido ou expirado")
        return handler.send_json({"ok": True})
    email = email_address(payload.get("email")) if "email" in payload or action != "login" else ""
    if not accounts.allow_attempt(f"auth:{action}:{email}", 5 if action == "login" else 3, 15):
        return handler.send_json({"error": "Muitas tentativas. Tente novamente em 15 minutos."}, HTTPStatus.TOO_MANY_REQUESTS)
    if action == "login":
        if email:
            account = accounts.authenticate(email, payload.get("password"))
            authenticated = account is not None
            customer_id = account["id"] if account else None
        else:
            authenticated = handler.matches_token(str(payload.get("token") or ""))
            customer_id = None
        if not authenticated:
            return handler.send_json({"error": "Credenciais inválidas ou e-mail ainda não confirmado"}, HTTPStatus.UNAUTHORIZED)
        accounts.revoke(handler.cookie_value(), settings.api_token)
        value = accounts.new_token(customer_id, "session", 12, settings.api_token if customer_id is None else None)
        return handler.send_json({"authenticated": True, "role": "customer" if customer_id else "admin"}, headers={"Set-Cookie": handler.session_cookie(value, 43200)})
    if action == "register":
        if not registration_available(settings):
            raise ValueError("Cadastro indisponível")
        accounts.create(email, payload.get("password"))
    if not settings.public_url or not settings.smtp_host or not settings.smtp_from:
        raise ValueError("Envio de e-mail indisponível")
    account = accounts.find(email)
    if account:
        purpose = "verify" if not account["verified"] else "reset"
        if action == "recover" or purpose == "verify":
            code = accounts.new_token(account["id"], purpose, 1)
            try:
                subject = "Confirme sua conta" if purpose == "verify" else "Redefina sua senha"
                send_account_email(settings, email, subject, f"{subject} no Leilão Intelligence Desk:\n{settings.public_url}/#{purpose}={code}\n\nO link vence em uma hora.")
            except (OSError, ValueError):
                logger.warning("Falha no envio de e-mail de conta")
    return handler.send_json({"ok": True})


def get_customer_route(handler, accounts, jobs, billing, path):
    if not handler.authorized():
        return
    identity = handler.identity()
    customer_id = identity["customer_id"]
    if path == "/api/admin/customers":
        if handler.authorized(admin=True):
            handler.send_json({"items": accounts.list_customers()})
        return
    if customer_id is None:
        return handler.send_json({"role": "admin"})
    if path == "/api/account/export":
        return handler.send_json(accounts.export(customer_id), headers={"Content-Disposition": 'attachment; filename="meus-dados.json"'})
    if path == "/api/account/alerts":
        return handler.send_json({"items": accounts.db._list(
            """SELECT a.lot_id, a.created_at, l.title, l.url FROM customer_alerts a
               JOIN lots l ON l.id = a.lot_id WHERE a.customer_id = ? ORDER BY a.created_at DESC LIMIT 50""", (customer_id,),
        )})
    usage = accounts.usage(customer_id)
    plan = effective_plan(identity)
    handler.send_json({
        "role": "customer", "email": identity["email"], "plan": plan, "plan_label": PLANS[plan][0],
        "subscription_status": identity["subscription_status"], "usage": usage,
        "daily_limit": jobs.settings.customer_daily_limit, "monthly_limit": PLANS[plan][1],
        "remaining_today": jobs.remaining(identity, usage), "jobs": accounts.recent_jobs(customer_id),
        "portal_available": bool(billing.enabled and identity["stripe_customer"]),
        "has_subscription": bool(identity["stripe_subscription"]),
        "saved_filter": json.loads(identity["catalog_filter"]) if identity["catalog_filter"] else None,
        "plans": [{"key": key, "name": PLANS[key][0], "monthly_limit": PLANS[key][1]} for key in billing.prices] if billing.enabled else [],
    })


def post_customer_route(handler, accounts, billing, path):
    if not handler.authorized():
        return
    identity = handler.identity()
    customer_id = identity["customer_id"]
    if re.fullmatch(r"/api/admin/customers/\d+/pilot", path):
        if handler.authorized(admin=True):
            payload = handler.read_json()
            target_id = int(path.split("/")[4])
            if not accounts.update_pilot(target_id, payload.get("enabled") is True):
                raise ValueError("A conta não está disponível para o plano piloto")
            handler.send_json({"ok": True})
        return
    if customer_id is None:
        return handler.send_json({"error": "Acesse com uma conta de cliente"}, HTTPStatus.FORBIDDEN)
    payload = handler.read_json()
    if path == "/api/account/filter":
        filters = {name: str(payload.get(name) or "")[:120] for name in ("query", "brand", "result", "classification")}
        filters["result"] = filters["result"] or "all"
        filters["classification"] = filters["classification"] or "all"
        if filters["result"] not in {"all", "cost", "pending", "analyzed", "favorites", "archived"} or filters["classification"] not in {"all", "small_damage", "medium_damage", "financial"}:
            raise ValueError("Filtro inválido")
        filters["alerts"] = payload.get("alerts") is True
        if filters["alerts"] and not any(filters.get(name) not in {"", "all"} for name in ("query", "brand", "classification")):
            raise ValueError("Defina uma busca, marca ou classificação para receber alertas")
        if filters["alerts"] and filters["result"] in {"analyzed", "favorites", "archived"}:
            raise ValueError("Alertas de novos lotes exigem que o filtro inclua lotes ainda não analisados")
        accounts.set_preferences(customer_id, "catalog_filter", filters)
    elif path == "/api/account/delete":
        if not accounts.allow_attempt(f"delete:{customer_id}", 5, 15):
            return handler.send_json({"error": "Muitas tentativas"}, HTTPStatus.TOO_MANY_REQUESTS)
        if not accounts.authenticate(identity["email"], payload.get("password")):
            return handler.send_json({"error": "Senha inválida"}, HTTPStatus.FORBIDDEN)
        if identity["stripe_checkout"]:
            billing.expire_checkout(identity)
        if not accounts.delete(customer_id):
            raise ValueError("Cancele a assinatura e aguarde o fim do período antes de apagar a conta")
        return handler.send_json({"ok": True}, headers={"Set-Cookie": handler.session_cookie("", 0)})
    elif path in {"/api/billing/checkout", "/api/billing/portal"}:
        if not accounts.allow_attempt(f"billing:{customer_id}", 8, 5):
            return handler.send_json({"error": "Aguarde antes de abrir uma nova sessão de cobrança"}, HTTPStatus.TOO_MANY_REQUESTS)
        url = billing.portal(identity) if path.endswith("/portal") else billing.checkout(identity, str(payload.get("plan") or ""))
        return handler.send_json({"url": url})
    else:
        lot_id = int(path.split("/")[3])
        if not accounts.db.get_lot(lot_id):
            return handler.send_json({"error": "Lote não encontrado"}, HTTPStatus.NOT_FOUND)
        accounts.set_favorite(customer_id, lot_id, payload.get("favorite") is True)
    handler.send_json({"ok": True})
