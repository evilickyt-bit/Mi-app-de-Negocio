#!/usr/bin/env python3
"""Check Firestore for due/overdue installments and send push notifications via ntfy."""

from __future__ import annotations

import datetime as dt
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any
from zoneinfo import ZoneInfo

TZ_VE = ZoneInfo("America/Caracas")
DEFAULT_APP_URL = "https://evilickyt-bit.github.io/Mi-app-de-Negocio/"
DEFAULT_NTFY_SERVER = "https://ntfy.sh"


def format_date_es(iso_date: str) -> str:
    try:
        parsed = dt.date.fromisoformat(str(iso_date)[:10])
        return parsed.strftime("%d/%m/%Y")
    except ValueError:
        return str(iso_date)


def days_between(due_iso: str, today_ve: dt.date) -> int:
    try:
        due = dt.date.fromisoformat(str(due_iso)[:10])
        return (today_ve - due).days
    except ValueError:
        return 0


def build_deep_link(app_url: str, debtor_id: str, inst_id: str) -> str:
    base = app_url.rstrip("/") + "/"
    query = urllib.parse.urlencode(
        {
            "mode": "negocio",
            "tab": "deudores",
            "debtor": debtor_id,
            "inst": inst_id,
        }
    )
    return f"{base}?{query}"


def collect_due_installments(
    state: dict[str, Any],
    today_ve: dt.date,
    app_url: str,
) -> list[dict[str, Any]]:
    today_str = today_ve.isoformat()
    debtors = state.get("debtors")
    if not isinstance(debtors, list):
        return []

    due_items: list[dict[str, Any]] = []
    for debtor in debtors:
        if not isinstance(debtor, dict):
            continue
        debtor_id = str(debtor.get("id") or "").strip()
        name = str(debtor.get("name") or "Cliente").strip()
        concept = str(debtor.get("concept") or "Crédito").strip()
        installments = debtor.get("installments")
        if not debtor_id or not isinstance(installments, list):
            continue

        for inst in installments:
            if not isinstance(inst, dict) or inst.get("paid"):
                continue
            inst_id = str(inst.get("id") or "").strip()
            due_date = str(inst.get("dueDate") or "").strip()[:10]
            if not inst_id or not due_date:
                continue
            if due_date > today_str:
                continue

            amount = float(inst.get("amount") or 0)
            num = inst.get("num", "?")
            overdue_days = days_between(due_date, today_ve)
            is_overdue = due_date < today_str

            due_items.append(
                {
                    "debtor_id": debtor_id,
                    "inst_id": inst_id,
                    "name": name,
                    "concept": concept,
                    "num": num,
                    "amount": amount,
                    "due_date": due_date,
                    "overdue_days": overdue_days,
                    "is_overdue": is_overdue,
                    "url": build_deep_link(app_url, debtor_id, inst_id),
                }
            )

    # Vencidas primero (más antiguas primero), luego las de hoy
    due_items.sort(key=lambda item: (item["due_date"], item["name"].lower()))
    return due_items


def build_ntfy_payload(topic: str, item: dict[str, Any]) -> dict[str, Any]:
    amount_txt = f"${item['amount']:,.2f}"
    date_txt = format_date_es(item["due_date"])

    if item["is_overdue"]:
        days = item["overdue_days"]
        day_label = "día" if days == 1 else "días"
        title = f"⚠️ Cuota vencida ({days} {day_label}): {item['name']}"
        tags = ["warning", "money_with_wings"]
        priority = 4
    else:
        title = f"📅 Cuota para cobrar hoy: {item['name']}"
        tags = ["calendar", "money_with_wings"]
        priority = 4

    message = f"{item['concept']} · Cuota #{item['num']} · {amount_txt} · Vence {date_txt}"

    return {
        "topic": topic,
        "title": title,
        "message": message,
        "priority": priority,
        "tags": tags,
        "click": item["url"],
        "actions": [
            {
                "action": "view",
                "label": "Abrir cuota",
                "url": item["url"],
                "clear": False,
            }
        ],
    }


def send_ntfy_json(
    server: str,
    payload: dict[str, Any],
    token: str = "",
) -> None:
    endpoint = server.rstrip("/") + "/"
    # UTF-8 JSON body avoids HTTP header encoding issues with Spanish accents and emojis.
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": "Mi-app-de-Negocio-Notifier/1.0",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        if resp.status >= 300:
            raise RuntimeError(f"ntfy respondió con HTTP {resp.status}")


def load_firestore_states(service_account_json: str, target_uid: str = "") -> list[tuple[str, dict[str, Any]]]:
    import firebase_admin
    from firebase_admin import credentials, firestore

    cred_dict = json.loads(service_account_json)
    cred = credentials.Certificate(cred_dict)
    if not firebase_admin._apps:
        firebase_admin.initialize_app(cred)
    db = firestore.client()

    states: list[tuple[str, dict[str, Any]]] = []
    if target_uid:
        snap = db.document(f"users/{target_uid}/finance/state").get()
        if snap.exists:
            data = snap.to_dict() or {}
            if isinstance(data.get("state"), dict):
                states.append((target_uid, data["state"]))
        return states

    for snap in db.collection_group("finance").stream():
        if snap.id != "state":
            continue
        data = snap.to_dict() or {}
        if not isinstance(data.get("state"), dict):
            continue
        path_parts = snap.reference.path.split("/")
        uid = path_parts[1] if len(path_parts) >= 4 and path_parts[0] == "users" else snap.reference.path
        states.append((uid, data["state"]))
    return states


def main() -> int:
    ntfy_topic = os.environ.get("NTFY_TOPIC", "").strip()
    ntfy_server = os.environ.get("NTFY_SERVER", DEFAULT_NTFY_SERVER).strip() or DEFAULT_NTFY_SERVER
    ntfy_token = os.environ.get("NTFY_TOKEN", "").strip()
    app_url = os.environ.get("APP_URL", DEFAULT_APP_URL).strip() or DEFAULT_APP_URL
    service_account_json = os.environ.get("FIREBASE_SERVICE_ACCOUNT", "").strip()
    target_uid = os.environ.get("FIREBASE_USER_UID", "").strip()
    dry_run = os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "yes")

    if not ntfy_topic:
        print("ERROR: Falta el secreto/variable NTFY_TOPIC.", file=sys.stderr)
        return 1
    if not service_account_json:
        print("ERROR: Falta el secreto/variable FIREBASE_SERVICE_ACCOUNT.", file=sys.stderr)
        return 1

    today_ve = dt.datetime.now(TZ_VE).date()
    print(f"Revisando cuotas para la fecha (Venezuela): {today_ve.isoformat()}")

    states = load_firestore_states(service_account_json, target_uid=target_uid)
    if not states:
        print("No se encontraron documentos de estado en Firestore (users/*/finance/state).")
        return 0

    total_sent = 0
    for uid, state in states:
        due_items = collect_due_installments(state, today_ve, app_url)
        print(f"Usuario {uid}: {len(due_items)} cuota(s) por cobrar hoy o vencidas.")
        for item in due_items:
            payload = build_ntfy_payload(ntfy_topic, item)
            if dry_run:
                print("DRY_RUN:", json.dumps(payload, ensure_ascii=False))
                continue
            try:
                send_ntfy_json(ntfy_server, payload, token=ntfy_token)
                total_sent += 1
                print(f"OK: {payload['title']} -> {item['url']}")
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="ignore")
                print(f"ERROR ntfy HTTP {exc.code} para {item['debtor_id']}/{item['inst_id']}: {err_body}", file=sys.stderr)
                return 1
            except Exception as exc:
                print(f"ERROR enviando notificación para {item['debtor_id']}/{item['inst_id']}: {exc}", file=sys.stderr)
                return 1

    print(f"Proceso completado. Notificaciones enviadas: {total_sent}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
