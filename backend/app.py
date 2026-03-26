import base64
import binascii
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import smtplib
import sqlite3
import ssl
import tempfile
import unicodedata
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Optional

import httpx
from apscheduler.schedulers.background import BackgroundScheduler
from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from pydantic import BaseModel, Field
from twilio.request_validator import RequestValidator
from twilio.rest import Client as TwilioClient

from cockpit import init_cockpit, register_cockpit_routes

load_dotenv()
load_dotenv(Path(__file__).resolve().parent.parent / ".gmail-contact.env")

# --- Config ---
TWILIO_SID = os.getenv("TWILIO_ACCOUNT_SID", "")
TWILIO_AUTH = os.getenv("TWILIO_AUTH_TOKEN", "")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_VISION_MODEL = os.getenv("OPENAI_VISION_MODEL", "gpt-4.1-mini")
DB_PATH = Path(os.getenv("RELANCEPRO_DB_PATH", str(Path(__file__).parent / "relancepro.db")))
DISABLE_SCHEDULER = os.getenv("RELANCEPRO_DISABLE_SCHEDULER", "0") == "1"
ADMIN_USERNAME = os.getenv("RELANCEPRO_ADMIN_USERNAME", "")
ADMIN_PASSWORD = os.getenv("RELANCEPRO_ADMIN_PASSWORD", "")
SESSION_SECRET = os.getenv("RELANCEPRO_SESSION_SECRET", "") or (ADMIN_PASSWORD + "_session_hmac_key_v1" if ADMIN_PASSWORD else "")
SESSION_MAX_AGE = int(os.getenv("RELANCEPRO_SESSION_MAX_AGE", "86400"))  # 24h default
SESSION_COOKIE_NAME = "relancepro_session"
GMAIL_ADDRESS = os.getenv("GMAIL_ADDRESS", "")
GMAIL_APP_PASSWORD = os.getenv("GMAIL_APP_PASSWORD", "")
STRIPE_SECRET_KEY = os.getenv("STRIPE_SECRET_KEY", "")
STRIPE_WEBHOOK_SECRET = os.getenv("STRIPE_WEBHOOK_SECRET", "")
STRIPE_PRICE_ID = os.getenv("STRIPE_PRICE_ID", "")
STRIPE_PRICE_ID_SOLO = os.getenv("STRIPE_PRICE_ID_SOLO", "")
STRIPE_PRICE_ID_PRO = os.getenv("STRIPE_PRICE_ID_PRO", "")
PUBLIC_SITE_URL = os.getenv("PUBLIC_SITE_URL", "https://relancepro.app")
APP_TITLE = "RelancePro"

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("relancepro")

app = FastAPI(title=APP_TITLE, version="0.7.0")
scheduler = BackgroundScheduler(timezone="UTC")

ADMIN_PROTECTED_PREFIXES = ("/app", "/api/artisans")
ADMIN_PROTECTED_EXACT_PATHS = {"/docs", "/openapi.json", "/redoc", "/api/process-relances"}
NEGATIVE_REPLY_PATTERNS = (
    r"\bpas ok\b",
    r"\bpas d accord\b",
    r"\bpas interesse\b",
    r"\bplus interesse\b",
    r"\bpas pour le moment\b",
    r"\bpas maintenant\b",
    r"\bne .* pas\b",
    r"\bnon\b",
    r"\bannul(?:e|er|ee|ees)?\b",
    r"\bstop\b",
    r"\brefus(?:e|er)?\b",
)
POSITIVE_REPLY_PATTERNS = (
    r"\boui\b",
    r"\bok\b",
    r"\bd accord\b",
    r"\binteresse\b",
    r"\bconfirme(?:r)?\b",
    r"\bgo\b",
    r"\brendez vous\b",
    r"\brdv\b",
)


# --- Helpers ---
def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def dt_to_db(value: datetime) -> str:
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def q(value: Optional[str]) -> str:
    return html.escape(value or "")


def resolve_checkout_price(plan: str) -> tuple[str, str]:
    normalized = (plan or "solo").strip().lower()
    if normalized == "pro":
        return STRIPE_PRICE_ID_PRO or STRIPE_PRICE_ID, "pro"
    return STRIPE_PRICE_ID_SOLO or STRIPE_PRICE_ID, "solo"


def normalize_text(value: str) -> str:
    text = unicodedata.normalize("NFKD", value or "").encode("ascii", "ignore").decode("ascii")
    text = text.lower().replace("'", " ").replace("'", " ")
    text = re.sub(r"[^a-z0-9+]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def normalize_phone(raw: str, default_country: str = "FR") -> str:
    if not raw:
        return ""
    raw = raw.strip().replace("whatsapp:", "")
    if raw.startswith("+"):
        return "+" + re.sub(r"\D", "", raw)

    digits = re.sub(r"\D", "", raw)
    if not digits:
        return ""
    if digits.startswith("00"):
        return "+" + digits[2:]
    if default_country == "FR" and len(digits) == 10 and digits.startswith("0"):
        return "+33" + digits[1:]
    if default_country == "FR" and len(digits) == 9:
        return "+33" + digits
    if len(digits) >= 8:
        return "+" + digits
    return digits


def send_lead_presentation_email(recipient_email: str, recipient_name: str = "") -> None:
    if not GMAIL_ADDRESS or not GMAIL_APP_PASSWORD:
        raise RuntimeError("Gmail delivery is not configured")
    if not recipient_email:
        raise RuntimeError("Missing recipient email")

    display_name = (recipient_name or "").strip() or "Bonjour"
    message = EmailMessage()
    message["From"] = f"RelancePro <{GMAIL_ADDRESS}>"
    message["To"] = recipient_email.strip()
    message["Subject"] = "RelancePro - présentation et fonctionnement"
    message.set_content(
        f"""{display_name},

Merci pour votre intérêt pour RelancePro.

RelancePro aide les artisans à suivre leurs devis sans CRM :
- vous uploadez votre devis (photo ou PDF) sur votre espace en ligne
- on détecte automatiquement les infos du client
- vous validez en un clic
- les relances SMS partent automatiquement
- si le client répond, vous êtes notifié

Pour qui :
- artisans et petites équipes qui envoient déjà des devis
- besoin de relancer proprement sans ajouter un outil lourd

Tarifs actuels :
- Solo : 49€/mois
- Pro : 79€/mois

Si vous voulez tester ou voir si le flow colle à votre activité, répondez simplement à ce mail avec :
- votre métier
- votre volume de devis mensuel

On vous ouvre un accès en quelques minutes.

À bientôt,
RelancePro
https://relancepro.app
"""
    )

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context()) as smtp:
        smtp.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD.replace(" ", ""))
        smtp.send_message(message)


def send_onboarding_email(recipient_email: str, recipient_name: str = "", portal_url: str = "", assigned_phone: str = "") -> None:
    if not GMAIL_ADDRESS or not GMAIL_APP_PASSWORD:
        raise RuntimeError("Gmail delivery is not configured")
    if not recipient_email:
        raise RuntimeError("Missing recipient email")

    display_name = (recipient_name or "").strip() or "Bonjour"

    # WhatsApp contact line — primary intake method
    if assigned_phone:
        # Build wa.me link (strip the leading +)
        wa_number = assigned_phone.lstrip("+")
        wa_link = f"https://wa.me/{wa_number}"
        whatsapp_line = (
            f"📱 Votre numéro WhatsApp RelancePro : {assigned_phone}\n"
            f"👉 Cliquez ici pour ouvrir la conversation : {wa_link}"
        )
    else:
        whatsapp_line = "Votre numéro WhatsApp dédié sera assigné sous peu — on vous recontacte rapidement."

    portal_line = f"🌐 Votre espace de suivi (optionnel) : {portal_url}" if portal_url else ""

    message = EmailMessage()
    message["From"] = f"RelancePro <{GMAIL_ADDRESS}>"
    message["To"] = recipient_email.strip()
    message["Subject"] = "RelancePro - votre compte est activé — envoyez votre 1er devis par WhatsApp"
    message.set_content(
        f"""{display_name},

Votre abonnement RelancePro est bien activé. Voici comment démarrer.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
📱 ÉTAPE 1 : Envoyez votre devis par WhatsApp
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

{whatsapp_line}

Prenez en photo votre devis (ou envoyez le PDF) directement sur ce numéro WhatsApp.
C'est tout. Pas besoin de site, pas besoin de formulaire.

RelancePro analyse automatiquement le document et vous renvoie un résumé :
nom du client, téléphone, montant.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
✅ ÉTAPE 2 : Répondez OK pour lancer les relances
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Vérifiez le résumé, corrigez si besoin (NOM=..., TEL=..., MONTANT=...),
puis répondez simplement OK. Les relances SMS démarrent automatiquement.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
📊 ÉTAPE 3 : Suivez vos relances (optionnel)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

{portal_line}
Votre espace en ligne vous permet de suivre l'état de vos devis,
voir les réponses clients et l'historique des relances.
Il est 100% optionnel — tout se fait par WhatsApp.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Conseils pour bien démarrer :
- Envoyez un premier devis de test par WhatsApp pour voir le parcours
- Vous pouvez aussi envoyer des PDFs directement
- Si le client répond au SMS, vous êtes notifié par WhatsApp

Si vous avez une question, répondez simplement à ce mail.

À bientôt,
RelancePro
https://relancepro.app
"""
    )

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context()) as smtp:
        smtp.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD.replace(" ", ""))
        smtp.send_message(message)


def list_twilio_incoming_numbers() -> list[tuple[str, str]]:
    """Return Twilio incoming phone numbers as normalized E.164 + label pairs."""
    if not TWILIO_SID or not TWILIO_AUTH:
        return []
    try:
        client = TwilioClient(TWILIO_SID, TWILIO_AUTH)
        numbers = []
        for item in client.incoming_phone_numbers.list(limit=50):
            normalized = normalize_phone(item.phone_number, default_country="")
            if normalized.startswith("+"):
                numbers.append((normalized, (getattr(item, "friendly_name", "") or "").strip()))
        return numbers
    except Exception:
        log.exception("Failed to list Twilio incoming numbers")
        return []


def sync_phone_pool_with_twilio() -> set[str]:
    """Mirror real Twilio numbers into phone_pool and drop stale unassigned placeholders."""
    twilio_numbers = list_twilio_incoming_numbers()
    real_numbers = {phone for phone, _label in twilio_numbers}
    if not real_numbers:
        return set()

    conn = get_db()
    try:
        for phone, label in twilio_numbers:
            existing = conn.execute("SELECT id FROM phone_pool WHERE phone_e164 = ?", (phone,)).fetchone()
            clean_label = label or "Twilio"
            if existing:
                conn.execute("UPDATE phone_pool SET label = ? WHERE id = ?", (clean_label, existing["id"]))
            else:
                conn.execute(
                    "INSERT INTO phone_pool (phone_e164, label, whatsapp_enabled, sms_enabled) VALUES (?, ?, 1, 1)",
                    (phone, clean_label),
                )

        conn.execute(
            "DELETE FROM phone_pool WHERE assigned_to_customer_id IS NULL AND phone_e164 NOT IN ({})".format(
                ",".join("?" for _ in real_numbers)
            ),
            tuple(real_numbers),
        )
        conn.commit()
        return real_numbers
    finally:
        conn.close()


def assign_phone_from_pool(customer_id: int) -> Optional[str]:
    """Assign an available real Twilio number from the pool to a customer. Returns the phone or None."""
    real_numbers = sync_phone_pool_with_twilio()
    conn = get_db()
    try:
        if real_numbers:
            placeholders = ",".join("?" for _ in real_numbers)
            row = conn.execute(
                f"SELECT id, phone_e164 FROM phone_pool WHERE assigned_to_customer_id IS NULL AND phone_e164 IN ({placeholders}) ORDER BY id LIMIT 1",
                tuple(real_numbers),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT id, phone_e164 FROM phone_pool WHERE assigned_to_customer_id IS NULL ORDER BY id LIMIT 1"
            ).fetchone()

        if not row:
            log.error("No available dedicated Twilio number for customer_id=%s", customer_id)
            return None

        conn.execute("UPDATE phone_pool SET assigned_to_customer_id = ? WHERE id = ?", (customer_id, row["id"]))
        conn.execute("UPDATE customers SET assigned_phone = ? WHERE id = ?", (row["phone_e164"], customer_id))
        conn.commit()
        return row["phone_e164"]
    finally:
        conn.close()


def generate_portal_token() -> str:
    """Generate a secure URL-safe token for artisan portal access."""
    return secrets.token_urlsafe(32)


def activate_customer(customer_id: int) -> dict:
    """Activate a customer after successful payment: assign phone, create artisan, generate portal token, send onboarding email."""
    conn = get_db()
    try:
        cust = conn.execute("SELECT * FROM customers WHERE id = ?", (customer_id,)).fetchone()
        if not cust:
            return {"error": "customer_not_found"}
        if cust["status"] == "active":
            return {"status": "already_active", "customer_id": customer_id}

        conn.execute(
            "UPDATE customers SET status = 'active', activated_at = ? WHERE id = ?",
            (dt_to_db(utcnow()), customer_id),
        )
        conn.commit()
    finally:
        conn.close()

    assigned_phone = assign_phone_from_pool(customer_id)
    if not assigned_phone:
        log.warning("Customer %s paid successfully but no dedicated number is available - portal still usable", customer_id)

    # Generate portal token
    portal_token = generate_portal_token()

    # Create matching artisan record for the existing quote/relance flow
    conn = get_db()
    try:
        cursor = conn.execute(
            "INSERT INTO artisans (name, business_name, phone, whatsapp_phone, email, plan, portal_token) VALUES (?, ?, ?, ?, ?, 'solo', ?)",
            (cust["name"], cust["company"] or "", cust["phone"] or "", cust["phone"] or "", cust["email"], portal_token),
        )
        artisan_id = cursor.lastrowid
        conn.execute("UPDATE customers SET artisan_id = ? WHERE id = ?", (artisan_id, customer_id))

        if assigned_phone:
            conn.execute(
                "INSERT INTO sender_numbers (artisan_id, phone_e164, label) VALUES (?, ?, 'Numéro RelancePro')",
                (artisan_id, assigned_phone),
            )

        conn.commit()
    finally:
        conn.close()

    portal_url = f"{PUBLIC_SITE_URL}/my/{portal_token}"

    try:
        send_onboarding_email(
            recipient_email=cust["email"],
            recipient_name=cust["name"],
            portal_url=portal_url,
            assigned_phone=assigned_phone or "",
        )
    except Exception:
        log.exception("Onboarding email failed for customer_id=%s", customer_id)

    return {"status": "activated", "customer_id": customer_id, "assigned_phone": assigned_phone, "portal_token": portal_token, "portal_url": portal_url}


def verify_stripe_signature(payload: bytes, sig_header: str) -> Optional[dict]:
    """Verify Stripe webhook signature and return parsed event, or None if invalid."""
    if not STRIPE_WEBHOOK_SECRET:
        log.warning("STRIPE_WEBHOOK_SECRET not set - cannot verify webhook")
        return None
    elements = {}
    for item in sig_header.split(","):
        key, _, value = item.strip().partition("=")
        elements.setdefault(key, []).append(value)
    timestamp = elements.get("t", [None])[0]
    signatures = elements.get("v1", [])
    if not timestamp or not signatures:
        return None
    signed_payload = f"{timestamp}.".encode() + payload
    expected = hmac.new(STRIPE_WEBHOOK_SECRET.encode(), signed_payload, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, s) for s in signatures):
        return None
    return json.loads(payload)


def fmt_eur(amount: Optional[float]) -> str:
    if amount is None:
        return "-"
    return f"{amount:,.2f} €".replace(",", " ")


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def ensure_column(conn: sqlite3.Connection, table: str, column_name: str, column_def: str) -> None:
    columns = {row['name'] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column_name not in columns:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column_def}")


def init_db() -> None:
    conn = get_db()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS artisans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            business_name TEXT,
            phone TEXT,
            whatsapp_phone TEXT,
            email TEXT,
            metier TEXT,
            plan TEXT DEFAULT 'solo',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS sender_numbers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            artisan_id INTEGER NOT NULL,
            phone_e164 TEXT NOT NULL UNIQUE,
            label TEXT,
            whatsapp_enabled INTEGER NOT NULL DEFAULT 1,
            sms_enabled INTEGER NOT NULL DEFAULT 1,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (artisan_id) REFERENCES artisans(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS clients (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            artisan_id INTEGER NOT NULL,
            name TEXT,
            phone_e164 TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (artisan_id, phone_e164),
            FOREIGN KEY (artisan_id) REFERENCES artisans(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS quotes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            artisan_id INTEGER NOT NULL,
            client_id INTEGER NOT NULL,
            sender_number_id INTEGER NOT NULL,
            amount REAL,
            description TEXT,
            status TEXT NOT NULL DEFAULT 'active',
            source TEXT NOT NULL DEFAULT 'manual',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            activated_at TEXT,
            last_reply_at TEXT,
            FOREIGN KEY (artisan_id) REFERENCES artisans(id) ON DELETE CASCADE,
            FOREIGN KEY (client_id) REFERENCES clients(id) ON DELETE CASCADE,
            FOREIGN KEY (sender_number_id) REFERENCES sender_numbers(id) ON DELETE RESTRICT
        );

        CREATE TABLE IF NOT EXISTS conversations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            artisan_id INTEGER NOT NULL,
            client_id INTEGER NOT NULL,
            quote_id INTEGER NOT NULL UNIQUE,
            sender_number_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            last_inbound_at TEXT,
            last_outbound_at TEXT,
            FOREIGN KEY (artisan_id) REFERENCES artisans(id) ON DELETE CASCADE,
            FOREIGN KEY (client_id) REFERENCES clients(id) ON DELETE CASCADE,
            FOREIGN KEY (quote_id) REFERENCES quotes(id) ON DELETE CASCADE,
            FOREIGN KEY (sender_number_id) REFERENCES sender_numbers(id) ON DELETE RESTRICT
        );

        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id INTEGER NOT NULL,
            direction TEXT NOT NULL,
            channel TEXT NOT NULL DEFAULT 'sms',
            from_number TEXT,
            to_number TEXT,
            body TEXT NOT NULL,
            twilio_sid TEXT,
            delivery_status TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS relances (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id INTEGER NOT NULL,
            quote_id INTEGER NOT NULL,
            step INTEGER NOT NULL,
            message TEXT NOT NULL,
            scheduled_at TEXT NOT NULL,
            sent_at TEXT,
            status TEXT NOT NULL DEFAULT 'scheduled',
            error_message TEXT,
            FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
            FOREIGN KEY (quote_id) REFERENCES quotes(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS intake_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            artisan_id INTEGER NOT NULL,
            sender_number_id INTEGER NOT NULL,
            media_url TEXT,
            raw_ocr TEXT,
            client_name TEXT,
            client_phone TEXT,
            amount REAL,
            description TEXT,
            status TEXT NOT NULL DEFAULT 'pending_confirmation',
            source_channel TEXT NOT NULL DEFAULT 'whatsapp',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            confirmed_at TEXT,
            FOREIGN KEY (artisan_id) REFERENCES artisans(id) ON DELETE CASCADE,
            FOREIGN KEY (sender_number_id) REFERENCES sender_numbers(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS leads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT,
            company TEXT,
            email TEXT,
            phone TEXT,
            metier TEXT,
            volume TEXT,
            message TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS customers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            company TEXT,
            email TEXT NOT NULL,
            phone TEXT,
            reminder_frequency TEXT NOT NULL DEFAULT 'standard',
            stripe_customer_id TEXT,
            stripe_subscription_id TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            assigned_phone TEXT,
            artisan_id INTEGER,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            activated_at TEXT,
            FOREIGN KEY (artisan_id) REFERENCES artisans(id) ON DELETE SET NULL
        );

        CREATE TABLE IF NOT EXISTS phone_pool (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            phone_e164 TEXT NOT NULL UNIQUE,
            label TEXT,
            whatsapp_enabled INTEGER NOT NULL DEFAULT 1,
            sms_enabled INTEGER NOT NULL DEFAULT 1,
            assigned_to_customer_id INTEGER,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (assigned_to_customer_id) REFERENCES customers(id) ON DELETE SET NULL
        );

        CREATE TABLE IF NOT EXISTS stripe_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT NOT NULL UNIQUE,
            event_type TEXT NOT NULL,
            processed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE INDEX IF NOT EXISTS idx_clients_artisan_phone ON clients(artisan_id, phone_e164);
        CREATE INDEX IF NOT EXISTS idx_relances_status_schedule ON relances(status, scheduled_at);
        CREATE INDEX IF NOT EXISTS idx_messages_conversation_created ON messages(conversation_id, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_sender_numbers_artisan ON sender_numbers(artisan_id, is_active);
        CREATE INDEX IF NOT EXISTS idx_intake_status_sender ON intake_sessions(status, artisan_id, sender_number_id);
        """
    )

    ensure_column(conn, 'artisans', 'business_name', 'business_name TEXT')
    ensure_column(conn, 'artisans', 'whatsapp_phone', 'whatsapp_phone TEXT')
    ensure_column(conn, 'artisans', 'portal_token', 'portal_token TEXT')
    ensure_column(conn, 'sender_numbers', 'whatsapp_enabled', 'whatsapp_enabled INTEGER NOT NULL DEFAULT 1')
    ensure_column(conn, 'sender_numbers', 'sms_enabled', 'sms_enabled INTEGER NOT NULL DEFAULT 1')
    ensure_column(conn, 'messages', 'channel', "channel TEXT NOT NULL DEFAULT 'sms'")
    ensure_column(conn, 'leads', 'email_status', "email_status TEXT NOT NULL DEFAULT 'pending'")
    ensure_column(conn, 'leads', 'email_sent_at', 'email_sent_at TEXT')
    ensure_column(conn, 'leads', 'email_error', 'email_error TEXT')
    ensure_column(conn, 'clients', 'sms_opt_out', 'sms_opt_out INTEGER NOT NULL DEFAULT 0')
    ensure_column(conn, 'intake_sessions', 'source_channel', "source_channel TEXT NOT NULL DEFAULT 'whatsapp'")

    artisan_columns = {row['name'] for row in conn.execute("PRAGMA table_info(artisans)").fetchall()}
    if 'whatsapp' in artisan_columns:
        conn.execute("UPDATE artisans SET whatsapp_phone = COALESCE(NULLIF(whatsapp_phone, ''), whatsapp) WHERE whatsapp_phone IS NULL OR whatsapp_phone = ''")

    conn.commit()
    conn.close()
    log.info("Database initialized at %s", DB_PATH)


SMS_OPT_OUT_FOOTER = "\nSTOP pour ne plus recevoir de messages."

RELANCE_TEMPLATES = {
    1: "Bonjour {client_name}, je reviens vers vous suite au devis envoyé par {artisan_name}. Souhaitez-vous que nous avancions sur votre projet ?" + SMS_OPT_OUT_FOOTER,
    2: "Bonjour {client_name}, je me permets une relance concernant votre devis {amount}. Si vous le souhaitez, nous pouvons vous rappeler pour faire le point." + SMS_OPT_OUT_FOOTER,
    3: "Bonjour {client_name}, nous restons disponibles pour votre projet. Si vous souhaitez confirmer le devis, nous pouvons organiser la suite rapidement." + SMS_OPT_OUT_FOOTER,
    4: "Bonjour {client_name}, dernier message concernant votre devis. Si le projet est toujours d'actualité, répondez simplement à ce SMS et nous revenons vers vous." + SMS_OPT_OUT_FOOTER,
}

# Quiet hours for France: don't send SMS before 8h or after 20h (Paris time)
FR_QUIET_HOUR_START = 20  # 20:00
FR_QUIET_HOUR_END = 8     # 08:00

STOP_PATTERNS = (r"\bstop\b", r"\bse desinscrire\b", r"\bdesinscription\b", r"\bdesabonner\b")

RELANCE_DELAYS = {
    1: timedelta(days=2),
    2: timedelta(days=7),
    3: timedelta(days=14),
    4: timedelta(days=21),
}


class ArtisanCreate(BaseModel):
    name: str = Field(..., min_length=2)
    business_name: Optional[str] = ""
    phone: Optional[str] = ""
    whatsapp_phone: Optional[str] = ""
    email: Optional[str] = ""
    metier: Optional[str] = ""
    plan: Optional[str] = "solo"


class SenderNumberCreate(BaseModel):
    phone: str = Field(..., min_length=4)
    label: Optional[str] = ""


class QuoteCreate(BaseModel):
    client_name: str = Field(..., min_length=2)
    client_phone: str = Field(..., min_length=6)
    amount: Optional[float] = None
    description: Optional[str] = ""
    sender_number_id: Optional[int] = None
    source: Optional[str] = "manual"


def is_admin_auth_configured() -> bool:
    return bool(ADMIN_USERNAME and ADMIN_PASSWORD)


def is_admin_protected_path(path: str) -> bool:
    if path in ADMIN_PROTECTED_EXACT_PATHS:
        return True
    return any(path.startswith(prefix) for prefix in ADMIN_PROTECTED_PREFIXES)


def parse_basic_auth_header(authorization_header: str) -> tuple[str, str] | None:
    if not authorization_header:
        return None
    scheme, _, credentials = authorization_header.partition(" ")
    if scheme.lower() != "basic" or not credentials:
        return None
    try:
        decoded = base64.b64decode(credentials).decode("utf-8")
    except (ValueError, UnicodeDecodeError, binascii.Error):
        return None
    username, separator, password = decoded.partition(":")
    if not separator:
        return None
    return username, password


def is_admin_authenticated_basic(request: Request) -> bool:
    """Check Basic Auth credentials (fallback for API calls)."""
    creds = parse_basic_auth_header(request.headers.get("Authorization", ""))
    if not creds:
        return False
    username, password = creds
    return secrets.compare_digest(username, ADMIN_USERNAME) and secrets.compare_digest(password, ADMIN_PASSWORD)


def _sign_session(payload: str) -> str:
    """HMAC-sign a session payload. Returns 'payload.signature'."""
    sig = hmac.new(SESSION_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def _verify_session(token: str) -> Optional[str]:
    """Verify a signed session token. Returns payload if valid, None otherwise."""
    if not token or "." not in token:
        return None
    parts = token.rsplit(".", 1)
    if len(parts) != 2:
        return None
    payload, signature = parts
    expected = hmac.new(SESSION_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        return None
    # Check expiry
    try:
        data = json.loads(base64.urlsafe_b64decode(payload + "==").decode())
        issued_at = data.get("iat", 0)
        if (datetime.now(timezone.utc).timestamp() - issued_at) > SESSION_MAX_AGE:
            return None
        return payload
    except Exception:
        return None


def create_session_token(username: str) -> str:
    """Create a signed session cookie value for the given admin user."""
    payload_data = {
        "sub": username,
        "iat": int(datetime.now(timezone.utc).timestamp()),
    }
    payload = base64.urlsafe_b64encode(json.dumps(payload_data).encode()).rstrip(b"=").decode()
    return _sign_session(payload)


def is_admin_authenticated_session(request: Request) -> bool:
    """Check if the request has a valid session cookie."""
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        return None
    return _verify_session(token) is not None


def is_admin_authenticated(request: Request) -> bool:
    """Check admin auth via session cookie OR Basic Auth (fallback for API)."""
    if is_admin_authenticated_session(request):
        return True
    return is_admin_authenticated_basic(request)


def admin_unauthorized_response(request: Request, path: str, detail: str, status_code: int) -> Response:
    # For API endpoints, return JSON 401 with Basic Auth header for programmatic access
    if path.startswith("/api/"):
        headers = {"WWW-Authenticate": 'Basic realm="RelancePro Admin"'}
        return JSONResponse({"detail": detail}, status_code=status_code, headers=headers)
    # For HTML pages (/app/*), redirect to login page
    login_url = f"/app/login?next={path}"
    return RedirectResponse(url=login_url, status_code=302)


def twilio_validation_headers(validation_state: str) -> dict[str, str]:
    return {"X-RelancePro-Twilio-Validation": validation_state}


async def validate_twilio_webhook(request: Request) -> tuple[dict[str, str], str]:
    form = await request.form()
    form_data = {key: form.get(key, "") for key in form.keys()}
    if not TWILIO_AUTH:
        return form_data, "skipped-no-auth-token"

    signature = request.headers.get("X-Twilio-Signature", "")
    if not signature:
        raise HTTPException(403, "Missing Twilio signature")

    public_url = str(request.url)
    forwarded_proto = request.headers.get("x-forwarded-proto")
    forwarded_host = request.headers.get("x-forwarded-host")
    if forwarded_proto and forwarded_host:
        public_url = f"{forwarded_proto}://{forwarded_host}{request.url.path}"
        if request.url.query:
            public_url = f"{public_url}?{request.url.query}"

    validator = RequestValidator(TWILIO_AUTH)
    if not validator.validate(public_url, form_data, signature):
        raise HTTPException(403, "Invalid Twilio signature")

    return form_data, "validated"


def extract_devis_info(text: str) -> dict:
    result = {"client_name": None, "client_phone": None, "amount": None, "description": None, "raw": text}
    if not text:
        return result

    phone_patterns = [
        r'(?:0|\+33\s?)[1-9](?:[\s.-]?\d{2}){4}',
        r'(?:06|07)[\s.-]?\d{2}[\s.-]?\d{2}[\s.-]?\d{2}[\s.-]?\d{2}',
    ]
    for pattern in phone_patterns:
        match = re.search(pattern, text)
        if match:
            result["client_phone"] = normalize_phone(match.group())
            break

    amount_patterns = [
        r'(?:total|ttc|montant|net\s+[àa]\s+payer)[^\d]*(\d[\d\s]*[.,]\d{2})\s*€?',
        r'(\d[\d\s]*[.,]\d{2})\s*€\s*(?:ttc|total)',
        r'(?:total|ttc)[^\d]*(\d+)\s*€',
        r'(\d{1,3}(?:[\s.]\d{3})*(?:,\d{2}))\s*€',
    ]
    for pattern in amount_patterns:
        match = re.search(pattern, text.lower())
        if match:
            amount_str = match.group(1).replace(' ', '').replace('.', '').replace(',', '.')
            try:
                result["amount"] = float(amount_str)
            except ValueError:
                pass
            break

    name_patterns = [
        r'(?:client|destinataire|m\.|mme|mr|monsieur|madame)[:\s]+([A-ZÀ-Ü][a-zà-ü]+(?:\s+[A-ZÀ-Ü][a-zà-ü]+){0,3})',
        r'(?:nom|à l.attention de)[:\s]+([A-ZÀ-Ü][a-zà-ü]+(?:\s+[A-ZÀ-Ü][a-zà-ü]+){0,3})',
    ]
    for pattern in name_patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            result["client_name"] = match.group(1).strip()
            break

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if lines:
        result["description"] = lines[0][:160]

    return result


def parse_hint_overrides(text: str) -> dict:
    result = {"client_name": None, "client_phone": None, "amount": None, "description": None}
    if not text:
        return result

    patterns = {
        "client_name": r'(?:^|\b)(?:NOM|NAME)\s*=\s*([^\n]+)',
        "client_phone": r'(?:^|\b)(?:TEL|PHONE)\s*=\s*([^\n]+)',
        "amount": r'(?:^|\b)(?:MONTANT|AMOUNT)\s*=\s*([^\n]+)',
        "description": r'(?:^|\b)(?:DESC|DESCRIPTION)\s*=\s*([^\n]+)',
    }

    for key, pattern in patterns.items():
        match = re.search(pattern, text, re.IGNORECASE)
        if not match:
            continue
        value = match.group(1).strip()
        if key == "client_phone":
            result[key] = normalize_phone(value)
        elif key == "amount":
            value = value.replace('€', '').replace(' ', '').replace(',', '.')
            try:
                result[key] = float(value)
            except ValueError:
                result[key] = None
        else:
            result[key] = value
    return result


def merge_detected_info(detected: dict, hints: dict) -> dict:
    merged = dict(detected)
    for key, value in hints.items():
        if value not in (None, ""):
            merged[key] = value
    return merged


async def ocr_image_tesseract_bytes(image_bytes: bytes) -> str:
    try:
        import pytesseract
        from PIL import Image

        with tempfile.NamedTemporaryFile(delete=False, suffix='.jpg') as tmp:
            tmp.write(image_bytes)
            tmp_path = tmp.name
        img = Image.open(tmp_path)
        text = pytesseract.image_to_string(img, lang='fra')
        Path(tmp_path).unlink(missing_ok=True)
        return text
    except Exception as exc:
        log.warning("Tesseract OCR failed: %s", exc)
        return ""


async def extract_devis_info_openai(image_bytes: bytes, mime_type: str = 'image/jpeg') -> dict:
    if not OPENAI_API_KEY:
        return {"client_name": None, "client_phone": None, "amount": None, "description": None, "raw": "", "confidence": None}

    import base64 as image_base64
    data_url = f"data:{mime_type};base64," + image_base64.b64encode(image_bytes).decode("utf-8")
    schema = {
        "type": "object",
        "properties": {
            "client_name": {"type": ["string", "null"]},
            "client_phone": {"type": ["string", "null"]},
            "amount": {"type": ["number", "null"]},
            "description": {"type": ["string", "null"]},
            "raw": {"type": ["string", "null"]},
            "confidence": {"type": ["number", "null"]}
        },
        "required": ["client_name", "client_phone", "amount", "description", "raw", "confidence"],
        "additionalProperties": False,
    }

    payload = {
        "model": OPENAI_VISION_MODEL,
        "messages": [
            {
                "role": "system",
                "content": (
                    "Vous extrayez les informations utiles d'un devis photo/PDF pour un service de relance artisan. "
                    "Répondez uniquement en JSON valide selon le schéma demandé. "
                    "Si un champ est absent, mets null. Normalise le téléphone français si possible. "
                    "description doit être un résumé très court du chantier/devis. raw doit contenir le texte utile lu."
                ),
            },
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Lis ce devis et extrais client_name, client_phone, amount, description, raw, confidence."},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            },
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "devis_extraction",
                "schema": schema,
                "strict": True,
            },
        },
        "temperature": 0,
    }

    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            response = await client.post(
                "https://api.openai.com/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {OPENAI_API_KEY}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
            response.raise_for_status()
            data = response.json()
            content = data["choices"][0]["message"]["content"]
            import json
            parsed = json.loads(content)
            if parsed.get("client_phone"):
                parsed["client_phone"] = normalize_phone(parsed["client_phone"])
            return {
                "client_name": parsed.get("client_name"),
                "client_phone": parsed.get("client_phone"),
                "amount": parsed.get("amount"),
                "description": parsed.get("description"),
                "raw": parsed.get("raw") or "",
                "confidence": parsed.get("confidence"),
            }
    except Exception as exc:
        log.warning("OpenAI vision extraction failed: %s", exc)
        return {"client_name": None, "client_phone": None, "amount": None, "description": None, "raw": "", "confidence": None}


async def fetch_media_and_extract(media_url: str) -> dict:
    try:
        auth = (TWILIO_SID, TWILIO_AUTH) if TWILIO_SID and TWILIO_AUTH else None
        async with httpx.AsyncClient(timeout=60.0, auth=auth, follow_redirects=True) as client:
            response = await client.get(media_url)
            response.raise_for_status()
            content_type = response.headers.get('content-type', 'image/jpeg').split(';')[0].strip()
            image_bytes = response.content

        ai_result = await extract_devis_info_openai(image_bytes, content_type)
        if any(ai_result.get(k) for k in ["client_name", "client_phone", "amount", "description"]):
            return ai_result

        raw_ocr = await ocr_image_tesseract_bytes(image_bytes)
        fallback = extract_devis_info(raw_ocr)
        fallback["confidence"] = None
        return fallback
    except Exception as exc:
        log.warning("Media extraction failed: %s", exc)
        return {"client_name": None, "client_phone": None, "amount": None, "description": None, "raw": "", "confidence": None}


def compose_intake_summary(intake: sqlite3.Row, sender_phone: str) -> str:
    return (
        "Devis reçu. J'ai détecté:\n"
        f"- Client: {intake['client_name'] or 'non détecté'}\n"
        f"- Téléphone: {intake['client_phone'] or 'non détecté'}\n"
        f"- Montant: {fmt_eur(intake['amount'])}\n"
        f"- Description: {intake['description'] or 'non détectée'}\n\n"
        f"Veuillez répondre OK pour lancer les relances depuis {sender_phone}.\n"
        "Vous pouvez aussi corriger avec: NOM=..., TEL=..., MONTANT=..., DESC=...\n"
        "Ou répondre CANCEL pour annuler."
    )


def empty_twiml_response(validation_state: str = "not-applicable") -> Response:
    return Response(
        content='<?xml version="1.0" encoding="UTF-8"?><Response></Response>',
        media_type='text/xml',
        headers=twilio_validation_headers(validation_state),
    )


def record_message(conn: sqlite3.Connection, conversation_id: int, direction: str, channel: str, from_number: str, to_number: str,
                   body: str, twilio_sid: Optional[str] = None, delivery_status: Optional[str] = None) -> int:
    cursor = conn.execute(
        """
        INSERT INTO messages (conversation_id, direction, channel, from_number, to_number, body, twilio_sid, delivery_status)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (conversation_id, direction, channel, from_number, to_number, body, twilio_sid, delivery_status),
    )
    return cursor.lastrowid


def choose_sender_number(conn: sqlite3.Connection, artisan_id: int, sender_number_id: Optional[int] = None) -> sqlite3.Row:
    if sender_number_id is not None:
        sender = conn.execute(
            "SELECT * FROM sender_numbers WHERE id = ? AND artisan_id = ? AND is_active = 1",
            (sender_number_id, artisan_id),
        ).fetchone()
    else:
        sender = conn.execute(
            "SELECT * FROM sender_numbers WHERE artisan_id = ? AND is_active = 1 ORDER BY id ASC LIMIT 1",
            (artisan_id,),
        ).fetchone()
    if not sender:
        raise HTTPException(400, "Aucun numéro expéditeur dédié n'est assigné à cet artisan")
    return sender


def upsert_client(conn: sqlite3.Connection, artisan_id: int, client_name: str, client_phone: str) -> sqlite3.Row:
    client_phone_e164 = normalize_phone(client_phone)
    if not client_phone_e164:
        raise HTTPException(400, "Numéro client invalide")

    existing = conn.execute(
        "SELECT * FROM clients WHERE artisan_id = ? AND phone_e164 = ?",
        (artisan_id, client_phone_e164),
    ).fetchone()
    if existing:
        if client_name and client_name != (existing["name"] or ""):
            conn.execute("UPDATE clients SET name = ? WHERE id = ?", (client_name, existing["id"]))
            conn.commit()
            existing = conn.execute("SELECT * FROM clients WHERE id = ?", (existing["id"],)).fetchone()
        return existing

    cursor = conn.execute(
        "INSERT INTO clients (artisan_id, name, phone_e164) VALUES (?, ?, ?)",
        (artisan_id, client_name.strip(), client_phone_e164),
    )
    conn.commit()
    return conn.execute("SELECT * FROM clients WHERE id = ?", (cursor.lastrowid,)).fetchone()


def format_relance_message(step: int, artisan_name: str, client_name: Optional[str], amount: Optional[float]) -> str:
    safe_client_name = client_name or ""
    amount_text = fmt_eur(amount) if amount is not None else "concernant votre devis"
    return RELANCE_TEMPLATES[step].format(
        client_name=safe_client_name,
        artisan_name=artisan_name,
        amount=amount_text,
    ).replace("  ", " ").strip()


def schedule_relances(conn: sqlite3.Connection, conversation_id: int, quote_id: int, artisan_name: str,
                      client_name: Optional[str], amount: Optional[float]) -> None:
    # Guard: skip if relances already exist for this conversation (idempotency)
    existing = conn.execute(
        "SELECT COUNT(*) FROM relances WHERE conversation_id = ?", (conversation_id,)
    ).fetchone()[0]
    if existing:
        log.warning("schedule_relances: conversation %s already has %s relance(s), skipping", conversation_id, existing)
        return

    now = utcnow()
    for step, delay in RELANCE_DELAYS.items():
        scheduled_at = dt_to_db(now + delay)
        conn.execute(
            """
            INSERT INTO relances (conversation_id, quote_id, step, message, scheduled_at, status)
            VALUES (?, ?, ?, ?, ?, 'scheduled')
            """,
            (
                conversation_id,
                quote_id,
                step,
                format_relance_message(step, artisan_name, client_name, amount),
                scheduled_at,
            ),
        )
        log.info("Scheduled relance step %s for conversation %s at %s", step, conversation_id, scheduled_at)


def send_sms(to_number: str, body: str, from_number: str) -> tuple[bool, Optional[str], Optional[str]]:
    if not TWILIO_SID or not TWILIO_AUTH:
        log.info("[DRY RUN] SMS from %s to %s: %s", from_number, to_number, body[:160])
        return True, None, None
    try:
        client = TwilioClient(TWILIO_SID, TWILIO_AUTH)
        message = client.messages.create(body=body, from_=from_number, to=to_number)
        return True, message.sid, getattr(message, "status", None)
    except Exception as exc:
        log.error("SMS send failed from %s to %s: %s", from_number, to_number, exc)
        return False, None, str(exc)


def send_whatsapp(to_number: str, body: str, from_number: str) -> tuple[bool, Optional[str], Optional[str]]:
    from_wa = from_number if from_number.startswith("whatsapp:") else f"whatsapp:{from_number}"
    to_wa = to_number if to_number.startswith("whatsapp:") else f"whatsapp:{to_number}"
    if not TWILIO_SID or not TWILIO_AUTH:
        log.info("[DRY RUN] WhatsApp from %s to %s: %s", from_wa, to_wa, body[:400])
        return True, None, None
    try:
        client = TwilioClient(TWILIO_SID, TWILIO_AUTH)
        message = client.messages.create(body=body, from_=from_wa, to=to_wa)
        return True, message.sid, getattr(message, "status", None)
    except Exception as exc:
        log.error("WhatsApp send failed from %s to %s: %s", from_wa, to_wa, exc)
        return False, None, str(exc)


def create_quote(conn: sqlite3.Connection, artisan_id: int, payload: QuoteCreate) -> dict:
    artisan = conn.execute("SELECT * FROM artisans WHERE id = ?", (artisan_id,)).fetchone()
    if not artisan:
        raise HTTPException(404, "Artisan introuvable")

    sender = choose_sender_number(conn, artisan_id, payload.sender_number_id)
    client = upsert_client(conn, artisan_id, payload.client_name, payload.client_phone)

    activated_at = dt_to_db(utcnow())
    cursor = conn.execute(
        """
        INSERT INTO quotes (artisan_id, client_id, sender_number_id, amount, description, status, source, activated_at)
        VALUES (?, ?, ?, ?, ?, 'active', ?, ?)
        """,
        (
            artisan_id,
            client["id"],
            sender["id"],
            payload.amount,
            (payload.description or "").strip(),
            payload.source or "manual",
            activated_at,
        ),
    )
    quote_id = cursor.lastrowid

    conv_cursor = conn.execute(
        """
        INSERT INTO conversations (artisan_id, client_id, quote_id, sender_number_id, status)
        VALUES (?, ?, ?, ?, 'active')
        """,
        (artisan_id, client["id"], quote_id, sender["id"]),
    )
    conversation_id = conv_cursor.lastrowid

    schedule_relances(conn, conversation_id, quote_id, artisan["name"], client["name"], payload.amount)
    conn.commit()

    return {
        "quote_id": quote_id,
        "conversation_id": conversation_id,
        "client": dict(client),
        "sender_number": dict(sender),
    }


def classify_reply(body: str) -> str:
    text = normalize_text(body)
    if not text:
        return "neutral"
    if any(re.search(pattern, text) for pattern in NEGATIVE_REPLY_PATTERNS):
        return "negative"
    if any(re.search(pattern, text) for pattern in POSITIVE_REPLY_PATTERNS):
        return "positive"
    return "neutral"


def notify_artisan_reply(conversation: sqlite3.Row, inbound_body: str, reply_type: str, quote_status: str) -> None:
    artisan_target = normalize_phone(conversation["artisan_whatsapp_phone"] or conversation["artisan_phone"] or "")
    if not artisan_target:
        log.warning("No artisan contact available for reply notification on quote %s", conversation["quote_id"])
        return

    reply_labels = {
        "positive": "positive",
        "negative": "négative",
        "neutral": "à traiter",
    }
    status_labels = {
        "converted": "à reprendre vite (chaud)",
        "lost": "a priori perdu",
        "replied": "a répondu",
    }

    message = (
        f"Réponse client reçue sur le devis #{conversation['quote_id']}\n"
        f"Client: {conversation['client_name'] or conversation['client_phone']}\n"
        f"Type: {reply_labels.get(reply_type, 'à traiter')}\n"
        f"Statut: {status_labels.get(quote_status, quote_status)}\n"
        f"Message: {inbound_body.strip() or '-'}"
    )

    ok, _, _ = send_whatsapp(artisan_target, message, conversation["sender_phone"])
    if ok:
        return

    send_sms(artisan_target, message, conversation["sender_phone"])


def handle_inbound_sms_reply(from_number: str, to_number: str, body: str, message_sid: Optional[str] = None) -> dict:
    client_phone = normalize_phone(from_number)
    sender_phone = normalize_phone(to_number, default_country="")

    # Handle STOP / opt-out
    normalized_body = normalize_text(body)
    if any(re.search(p, normalized_body) for p in STOP_PATTERNS):
        conn = get_db()
        handled = handle_stop_request(conn, client_phone)
        conn.close()
        log.info("STOP request from %s: opt_out=%s", client_phone, handled)
        return {"matched": True, "action": "opt_out", "client_phone": client_phone}

    conn = get_db()

    # First try to match an active conversation (normal case).
    # If none found, fall back to the most recent 'replied' conversation
    # for the same client+sender pair so follow-up messages are not lost.
    conversation = conn.execute(
        """
        SELECT c.*, q.id AS quote_id, q.status AS quote_status, cl.name AS client_name, cl.phone_e164 AS client_phone,
               a.name AS artisan_name, a.phone AS artisan_phone, a.whatsapp_phone AS artisan_whatsapp_phone, sn.phone_e164 AS sender_phone
        FROM conversations c
        JOIN quotes q ON q.id = c.quote_id
        JOIN clients cl ON cl.id = c.client_id
        JOIN artisans a ON a.id = c.artisan_id
        JOIN sender_numbers sn ON sn.id = c.sender_number_id
        WHERE c.status IN ('active', 'replied')
          AND cl.phone_e164 = ?
          AND sn.phone_e164 = ?
        ORDER BY CASE c.status WHEN 'active' THEN 0 ELSE 1 END, c.id DESC
        LIMIT 1
        """,
        (client_phone, sender_phone),
    ).fetchone()

    if not conversation:
        conn.close()
        log.warning("Inbound SMS unmatched: from=%s to=%s body=%s", client_phone, sender_phone, body[:120])
        return {"matched": False, "reason": "conversation_not_found"}

    record_message(conn, conversation["id"], "inbound", "sms", client_phone, sender_phone, body, message_sid, "received")

    reply_type = classify_reply(body)
    is_first_reply = conversation["status"] == "active"

    now = dt_to_db(utcnow())
    conn.execute(
        "UPDATE conversations SET last_inbound_at = ? WHERE id = ?",
        (now, conversation["id"]),
    )

    if is_first_reply:
        # First reply: transition conversation to 'replied', update quote, cancel relances
        quote_status = "replied"
        if reply_type == "positive":
            quote_status = "converted"
        elif reply_type == "negative":
            quote_status = "lost"

        conn.execute(
            "UPDATE conversations SET status = 'replied' WHERE id = ?",
            (conversation["id"],),
        )
        conn.execute(
            "UPDATE quotes SET status = ?, last_reply_at = ? WHERE id = ?",
            (quote_status, now, conversation["quote_id"]),
        )
        conn.execute(
            "UPDATE relances SET status = 'cancelled' WHERE conversation_id = ? AND status IN ('scheduled', 'processing')",
            (conversation["id"],),
        )
    else:
        # Follow-up reply on already-replied conversation: keep existing quote status
        quote_status = conversation["quote_status"]
        log.info("Follow-up reply on conversation %s (already %s)", conversation["id"], conversation["status"])

    conn.commit()
    conn.close()

    notify_artisan_reply(conversation, body, reply_type, quote_status)

    return {
        "matched": True,
        "conversation_id": conversation["id"],
        "quote_id": conversation["quote_id"],
        "artisan_name": conversation["artisan_name"],
        "client_name": conversation["client_name"],
        "reply_type": reply_type,
        "quote_status": quote_status,
    }


async def process_whatsapp_intake(artisan: sqlite3.Row, sender: sqlite3.Row, media_url: str, caption: str) -> sqlite3.Row:
    detected = await fetch_media_and_extract(media_url) if media_url else {"client_name": None, "client_phone": None, "amount": None, "description": None, "raw": "", "confidence": None}
    hints = parse_hint_overrides(caption)
    merged = merge_detected_info(detected, hints)

    conn = get_db()
    conn.execute(
        "UPDATE intake_sessions SET status = 'cancelled' WHERE artisan_id = ? AND sender_number_id = ? AND status = 'pending_confirmation'",
        (artisan["id"], sender["id"]),
    )
    cursor = conn.execute(
        """
        INSERT INTO intake_sessions (artisan_id, sender_number_id, media_url, raw_ocr, client_name, client_phone, amount, description, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending_confirmation')
        """,
        (
            artisan["id"],
            sender["id"],
            media_url,
            merged.get("raw", ""),
            merged.get("client_name"),
            merged.get("client_phone"),
            merged.get("amount"),
            merged.get("description"),
        ),
    )
    conn.commit()
    intake = conn.execute("SELECT * FROM intake_sessions WHERE id = ?", (cursor.lastrowid,)).fetchone()
    conn.close()
    return intake


def find_pending_intake(conn: sqlite3.Connection, artisan_id: int, sender_number_id: int) -> Optional[sqlite3.Row]:
    return conn.execute(
        """
        SELECT * FROM intake_sessions
        WHERE artisan_id = ? AND sender_number_id = ? AND status = 'pending_confirmation'
        ORDER BY id DESC LIMIT 1
        """,
        (artisan_id, sender_number_id),
    ).fetchone()


def apply_intake_corrections(conn: sqlite3.Connection, intake: sqlite3.Row, body: str) -> sqlite3.Row:
    corrections = parse_hint_overrides(body)
    client_name = corrections.get("client_name") or intake["client_name"]
    client_phone = corrections.get("client_phone") or intake["client_phone"]
    amount = corrections.get("amount") if corrections.get("amount") is not None else intake["amount"]
    description = corrections.get("description") or intake["description"]

    conn.execute(
        "UPDATE intake_sessions SET client_name = ?, client_phone = ?, amount = ?, description = ? WHERE id = ?",
        (client_name, client_phone, amount, description, intake["id"]),
    )
    conn.commit()
    return conn.execute("SELECT * FROM intake_sessions WHERE id = ?", (intake["id"],)).fetchone()


def confirm_intake_to_quote(conn: sqlite3.Connection, artisan: sqlite3.Row, sender: sqlite3.Row, intake: sqlite3.Row) -> dict:
    if not intake["client_phone"]:
        raise HTTPException(400, "Téléphone client manquant. Répondez TEL=... sur WhatsApp avant OK.")

    payload = QuoteCreate(
        client_name=intake["client_name"] or "Client",
        client_phone=intake["client_phone"],
        amount=intake["amount"],
        description=intake["description"] or "Devis reçu via WhatsApp",
        sender_number_id=sender["id"],
        source="whatsapp",
    )
    created = create_quote(conn, artisan["id"], payload)
    conn.execute(
        "UPDATE intake_sessions SET status = 'confirmed', confirmed_at = ? WHERE id = ?",
        (dt_to_db(utcnow()), intake["id"]),
    )
    conn.commit()
    return created


def is_fr_quiet_hours() -> bool:
    """Check if current time in France is within quiet hours (20h-8h). French law-inspired SMS courtesy."""
    try:
        from zoneinfo import ZoneInfo
        paris_now = datetime.now(ZoneInfo("Europe/Paris"))
        return paris_now.hour >= FR_QUIET_HOUR_START or paris_now.hour < FR_QUIET_HOUR_END
    except Exception:
        return False


def is_client_opted_out(conn: sqlite3.Connection, client_phone: str) -> bool:
    """Check if client has opted out of SMS."""
    row = conn.execute(
        "SELECT sms_opt_out FROM clients WHERE phone_e164 = ? AND sms_opt_out = 1 LIMIT 1",
        (client_phone,),
    ).fetchone()
    return row is not None


def handle_stop_request(conn: sqlite3.Connection, client_phone: str) -> bool:
    """Mark a client as opted-out. Returns True if updated."""
    updated = conn.execute(
        "UPDATE clients SET sms_opt_out = 1 WHERE phone_e164 = ?",
        (client_phone,),
    ).rowcount
    if updated:
        # Cancel all pending relances for this client
        conn.execute(
            """
            UPDATE relances SET status = 'cancelled', error_message = 'client_opted_out'
            WHERE status IN ('scheduled', 'processing')
              AND conversation_id IN (
                SELECT c.id FROM conversations c
                JOIN clients cl ON cl.id = c.client_id
                WHERE cl.phone_e164 = ?
              )
            """,
            (client_phone,),
        )
        conn.commit()
    return updated > 0


def process_pending_relances() -> None:
    # Skip if French quiet hours
    if is_fr_quiet_hours():
        log.info("Skipping relance processing - French quiet hours (20h-8h)")
        return

    conn = get_db()
    now = dt_to_db(utcnow())

    # Safety guard: only pick the EARLIEST due relance per conversation.
    # This prevents sending multiple follow-ups in a burst if the scheduler
    # was down and several relances became past-due simultaneously.
    pending = conn.execute(
        """
        SELECT r.id, r.step, r.message, c.id AS conversation_id, c.quote_id, cl.phone_e164 AS client_phone,
               sn.phone_e164 AS sender_phone
        FROM relances r
        JOIN conversations c ON c.id = r.conversation_id
        JOIN clients cl ON cl.id = c.client_id
        JOIN sender_numbers sn ON sn.id = c.sender_number_id
        JOIN quotes q ON q.id = c.quote_id
        WHERE r.status = 'scheduled'
          AND c.status = 'active'
          AND q.status = 'active'
          AND sn.sms_enabled = 1
          AND r.scheduled_at <= ?
          AND r.id = (
              SELECT r2.id FROM relances r2
              WHERE r2.conversation_id = r.conversation_id
                AND r2.status = 'scheduled'
                AND r2.scheduled_at <= ?
              ORDER BY r2.step ASC
              LIMIT 1
          )
        ORDER BY r.scheduled_at ASC
        """,
        (now, now),
    ).fetchall()

    processed = 0
    skipped_duplicates = 0
    for row in pending:
        claimed = conn.execute(
            "UPDATE relances SET status = 'processing', error_message = NULL WHERE id = ? AND status = 'scheduled'",
            (row["id"],),
        ).rowcount
        if not claimed:
            continue

        # Check opt-out before sending
        if is_client_opted_out(conn, row["client_phone"]):
            conn.execute(
                "UPDATE relances SET status = 'cancelled', error_message = ? WHERE id = ?",
                ("client_opted_out", row["id"]),
            )
            continue

        duplicate = conn.execute(
            """
            SELECT 1
            FROM messages
            WHERE conversation_id = ?
              AND direction = 'outbound'
              AND channel = 'sms'
              AND to_number = ?
              AND body = ?
            LIMIT 1
            """,
            (row["conversation_id"], row["client_phone"], row["message"]),
        ).fetchone()
        if duplicate:
            conn.execute(
                "UPDATE relances SET status = 'cancelled', error_message = ? WHERE id = ?",
                ("duplicate_guard: outbound message already recorded", row["id"]),
            )
            skipped_duplicates += 1
            continue

        ok, sid, error = send_sms(row["client_phone"], row["message"], row["sender_phone"])
        status = "sent" if ok else "failed"
        sent_at = now if ok else None
        conn.execute(
            "UPDATE relances SET status = ?, sent_at = ?, error_message = ? WHERE id = ?",
            (status, sent_at, error, row["id"]),
        )
        if ok:
            record_message(conn, row["conversation_id"], "outbound", "sms", row["sender_phone"], row["client_phone"], row["message"], sid, status)
            conn.execute(
                "UPDATE conversations SET last_outbound_at = ? WHERE id = ?",
                (now, row["conversation_id"]),
            )
        processed += 1

    conn.commit()
    conn.close()
    if processed or skipped_duplicates:
        log.info("Processed %s relance(s), skipped %s duplicate(s)", processed, skipped_duplicates)


# --- Queries ---
def fetch_artisans(conn: sqlite3.Connection):
    return conn.execute(
        """
        SELECT a.*, a.portal_token,
               (SELECT COUNT(*) FROM sender_numbers sn WHERE sn.artisan_id = a.id AND sn.is_active = 1) AS sender_count,
               (SELECT COUNT(*) FROM quotes q WHERE q.artisan_id = a.id) AS quote_count,
               (SELECT COUNT(*) FROM quotes q WHERE q.artisan_id = a.id AND q.status = 'converted') AS converted_count,
               (SELECT COUNT(*) FROM intake_sessions i WHERE i.artisan_id = a.id AND i.status = 'pending_confirmation') AS pending_intakes
        FROM artisans a
        ORDER BY a.id DESC
        """
    ).fetchall()


def fetch_artisan_dashboard(conn: sqlite3.Connection, artisan_id: int):
    artisan = conn.execute("SELECT * FROM artisans WHERE id = ?", (artisan_id,)).fetchone()
    if not artisan:
        raise HTTPException(404, "Artisan introuvable")

    sender_numbers = conn.execute(
        "SELECT * FROM sender_numbers WHERE artisan_id = ? ORDER BY id ASC",
        (artisan_id,),
    ).fetchall()

    quotes = conn.execute(
        """
        SELECT q.*, cl.name AS client_name, cl.phone_e164 AS client_phone, sn.phone_e164 AS sender_phone
        FROM quotes q
        JOIN clients cl ON cl.id = q.client_id
        JOIN sender_numbers sn ON sn.id = q.sender_number_id
        WHERE q.artisan_id = ?
        ORDER BY q.id DESC
        LIMIT 50
        """,
        (artisan_id,),
    ).fetchall()

    replies = conn.execute(
        """
        SELECT m.*, q.id AS quote_id, q.status AS quote_status, cl.name AS client_name, sn.phone_e164 AS sender_phone
        FROM messages m
        JOIN conversations c ON c.id = m.conversation_id
        JOIN quotes q ON q.id = c.quote_id
        JOIN clients cl ON cl.id = c.client_id
        JOIN sender_numbers sn ON sn.id = c.sender_number_id
        WHERE c.artisan_id = ? AND m.direction = 'inbound'
        ORDER BY m.id DESC
        LIMIT 30
        """,
        (artisan_id,),
    ).fetchall()

    intakes = conn.execute(
        """
        SELECT i.*, sn.phone_e164 AS sender_phone
        FROM intake_sessions i
        JOIN sender_numbers sn ON sn.id = i.sender_number_id
        WHERE i.artisan_id = ?
        ORDER BY i.id DESC
        LIMIT 20
        """,
        (artisan_id,),
    ).fetchall()

    stats = conn.execute(
        """
        SELECT
            COUNT(*) AS total_quotes,
            SUM(CASE WHEN status = 'active' THEN 1 ELSE 0 END) AS active_quotes,
            SUM(CASE WHEN status = 'converted' THEN 1 ELSE 0 END) AS converted_quotes,
            SUM(CASE WHEN status = 'lost' THEN 1 ELSE 0 END) AS lost_quotes,
            SUM(CASE WHEN status = 'converted' THEN COALESCE(amount, 0) ELSE 0 END) AS recovered_revenue
        FROM quotes
        WHERE artisan_id = ?
        """,
        (artisan_id,),
    ).fetchone()

    return artisan, sender_numbers, quotes, replies, intakes, stats


def fetch_recent_leads(conn: sqlite3.Connection, limit: int = 50):
    rows = conn.execute(
        """
        SELECT *
        FROM leads
        ORDER BY id DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    total = conn.execute("SELECT COUNT(*) AS total FROM leads").fetchone()["total"]
    return rows, total


# --- UI ---
def layout(title: str, body: str) -> HTMLResponse:
    content = f"""
    <!DOCTYPE html>
    <html lang='fr'>
    <head>
        <meta charset='utf-8'>
        <meta name='viewport' content='width=device-width, initial-scale=1'>
        <title>{q(title)}</title>
        <style>
            :root {{
                --bg: #f8fafc;
                --surface: #ffffff;
                --line: #e2e8f0;
                --text: #0f172a;
                --muted: #64748b;
                --primary: #1d4ed8;
                --primary-dark: #1e3a8a;
            }}
            * {{ box-sizing: border-box; }}
            body {{ margin: 0; font-family: Inter, Arial, sans-serif; background: var(--bg); color: var(--text); }}
            .wrap {{ width: min(1180px, calc(100% - 32px)); margin: 32px auto 48px; }}
            .topbar {{ display:flex; justify-content:space-between; align-items:center; gap:16px; margin-bottom:28px; flex-wrap:wrap; }}
            .brand {{ font-weight: 800; font-size: 1.25rem; }}
            .muted {{ color: var(--muted); }}
            .grid {{ display:grid; gap:20px; }}
            .grid-2 {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
            .grid-3 {{ grid-template-columns: repeat(3, minmax(0, 1fr)); }}
            .card {{ background: var(--surface); border: 1px solid var(--line); border-radius: 20px; padding: 22px; box-shadow: 0 10px 30px rgba(15, 23, 42, 0.04); }}
            h1, h2, h3 {{ margin: 0 0 12px; line-height: 1.1; }}
            h1 {{ font-size: 2rem; }}
            h2 {{ font-size: 1.4rem; }}
            h3 {{ font-size: 1.05rem; }}
            p {{ margin: 0 0 12px; }}
            table {{ width:100%; border-collapse: collapse; font-size: 0.95rem; }}
            th, td {{ text-align:left; padding: 12px 10px; border-bottom: 1px solid var(--line); vertical-align: top; }}
            th {{ color: var(--muted); font-weight: 600; }}
            .stat {{ font-size: 1.8rem; font-weight: 800; margin-bottom: 6px; }}
            .pill {{ display:inline-block; padding: 6px 10px; border-radius: 999px; font-size: 0.82rem; font-weight: 700; background:#e2e8f0; color:#334155; }}
            .btn {{ display:inline-flex; align-items:center; justify-content:center; min-height:44px; padding:0 16px; border-radius:12px; border:1px solid transparent; text-decoration:none; cursor:pointer; font-weight:600; }}
            .btn-primary {{ background: linear-gradient(135deg, var(--primary), var(--primary-dark)); color:#fff; }}
            .btn-secondary {{ background:#fff; border-color: var(--line); color: var(--text); }}
            .actions {{ display:flex; gap:12px; flex-wrap:wrap; }}
            form {{ display:grid; gap:12px; }}
            input, select, textarea {{ width:100%; border:1px solid #cbd5e1; border-radius:12px; padding:12px 14px; font:inherit; background:#fff; color:var(--text); }}
            textarea {{ min-height: 110px; resize: vertical; }}
            .small {{ font-size: 0.9rem; color: var(--muted); }}
            .two {{ display:grid; gap:12px; grid-template-columns: repeat(2, minmax(0, 1fr)); }}
            .code {{ font-family: Consolas, monospace; background:#eff6ff; padding: 2px 6px; border-radius: 8px; }}
            @media (max-width: 900px) {{ .grid-2, .grid-3, .two {{ grid-template-columns: 1fr; }} .wrap {{ width: min(100%, calc(100% - 20px)); }} }}
        </style>
    </head>
    <body>
        <div class='wrap'>
            {body}
        </div>
    </body>
    </html>
    """
    return HTMLResponse(content)


@app.middleware("http")
async def admin_auth_middleware(request: Request, call_next):
    path = request.url.path
    # Login/logout pages are always accessible (no auth required)
    if path in ("/app/login", "/app/logout"):
        return await call_next(request)
    if is_admin_protected_path(path):
        if not is_admin_auth_configured():
            return admin_unauthorized_response(request, path, "Admin authentication is not configured", 503)
        if not is_admin_authenticated(request):
            return admin_unauthorized_response(request, path, "Authentication required", 401)
    return await call_next(request)


# --- Initialize and register cockpit routes ---
init_cockpit(
    get_db_fn=get_db,
    generate_portal_token_fn=generate_portal_token,
    normalize_phone_fn=normalize_phone,
    assign_phone_from_pool_fn=assign_phone_from_pool,
    sync_phone_pool_with_twilio_fn=sync_phone_pool_with_twilio,
    public_site_url=PUBLIC_SITE_URL,
)
register_cockpit_routes(app)


@app.get("/app/login", response_class=HTMLResponse)
async def admin_login_page(request: Request, next: str = "/app", error: str = ""):
    """Admin login page with username/password form."""
    # If already authenticated, redirect straight to the dashboard
    if is_admin_authenticated(request):
        return RedirectResponse(url=next or "/app", status_code=302)

    error_html = ""
    if error:
        error_html = '<div class="alert alert-error">Identifiant ou mot de passe incorrect.</div>'

    content = f"""<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>RelancePro — Connexion admin</title>
<style>
:root {{
    --bg: #f1f5f9; --surface: #ffffff; --line: #e2e8f0; --text: #0f172a;
    --muted: #64748b; --primary: #2563eb; --primary-dark: #1e3a8a;
    --danger: #dc2626; --red-bg: #fef2f2;
}}
* {{ box-sizing: border-box; }}
body {{ margin:0; font-family:Inter,-apple-system,sans-serif; background:var(--bg); color:var(--text); display:flex; align-items:center; justify-content:center; min-height:100vh; }}
.login-card {{ background:var(--surface); border:1px solid var(--line); border-radius:20px; padding:40px 36px; width:min(420px,calc(100% - 32px)); box-shadow:0 10px 40px rgba(0,0,0,.06); }}
.login-card h1 {{ margin:0 0 6px; font-size:1.6rem; text-align:center; }}
.login-card .subtitle {{ text-align:center; color:var(--muted); margin-bottom:24px; font-size:0.95rem; }}
.login-card form {{ display:grid; gap:16px; }}
.login-card label {{ font-weight:600; font-size:0.9rem; display:block; margin-bottom:4px; }}
.login-card input {{ width:100%; border:1px solid #cbd5e1; border-radius:12px; padding:12px 14px; font:inherit; background:#fff; color:var(--text); }}
.login-card input:focus {{ outline:none; border-color:var(--primary); box-shadow:0 0 0 3px rgba(37,99,235,.12); }}
.btn-login {{ display:flex; align-items:center; justify-content:center; width:100%; min-height:48px; border-radius:12px; border:none; background:linear-gradient(135deg,var(--primary),var(--primary-dark)); color:#fff; font-weight:700; font-size:1rem; cursor:pointer; }}
.btn-login:hover {{ opacity:.92; }}
.alert {{ padding:12px 16px; border-radius:10px; margin-bottom:14px; font-weight:500; }}
.alert-error {{ background:var(--red-bg); color:#991b1b; }}
.brand {{ text-align:center; margin-bottom:20px; font-size:2rem; }}
</style>
</head>
<body>
<div class="login-card">
    <div class="brand">⚡</div>
    <h1>RelancePro</h1>
    <p class="subtitle">Connexion au tableau de bord admin</p>
    {error_html}
    <form method="post" action="/app/login">
        <input type="hidden" name="next" value="{q(next or '/app')}">
        <div>
            <label for="username">Identifiant</label>
            <input id="username" name="username" type="text" autocomplete="username" required autofocus>
        </div>
        <div>
            <label for="password">Mot de passe</label>
            <input id="password" name="password" type="password" autocomplete="current-password" required>
        </div>
        <button class="btn-login" type="submit">Se connecter</button>
    </form>
</div>
</body>
</html>"""
    return HTMLResponse(content)


@app.post("/app/login")
async def admin_login_submit(
    username: str = Form(...),
    password: str = Form(...),
    next: str = Form("/app"),
):
    """Validate credentials and set session cookie."""
    if not is_admin_auth_configured():
        return RedirectResponse(url="/app/login?error=1&next=" + (next or "/app"), status_code=302)

    if secrets.compare_digest(username, ADMIN_USERNAME) and secrets.compare_digest(password, ADMIN_PASSWORD):
        token = create_session_token(username)
        # Sanitize redirect target — only allow internal paths
        redirect_to = next if next and next.startswith("/") else "/app"
        response = RedirectResponse(url=redirect_to, status_code=303)
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=token,
            max_age=SESSION_MAX_AGE,
            httponly=True,
            samesite="lax",
            secure=False,  # Allow HTTP for local dev; Netlify adds HTTPS
            path="/",
        )
        return response
    else:
        return RedirectResponse(url=f"/app/login?error=1&next={next or '/app'}", status_code=302)


@app.get("/app/logout")
async def admin_logout(request: Request):
    """Clear session cookie and redirect to login."""
    response = RedirectResponse(url="/app/login", status_code=302)
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return response


@app.get("/", response_class=HTMLResponse)
async def home():
    """Root redirects to the cockpit dashboard."""
    return RedirectResponse(url="/app", status_code=302)


@app.get("/app/artisans/{artisan_id}", response_class=HTMLResponse)
async def artisan_dashboard(artisan_id: int):
    conn = get_db()
    artisan, sender_numbers, quotes, replies, intakes, stats = fetch_artisan_dashboard(conn, artisan_id)

    # Also fetch customer info linked to this artisan
    customer = conn.execute(
        "SELECT * FROM customers WHERE artisan_id = ?", (artisan_id,)
    ).fetchone()
    conn.close()

    sender_rows = "".join(
        f"<tr><td class='mono'>{q(sn['phone_e164'])}</td><td>{q(sn['label'] or '-')}</td><td>{'✅' if sn['whatsapp_enabled'] else '❌'}</td><td>{'✅' if sn['sms_enabled'] else '❌'}</td></tr>"
        for sn in sender_numbers
    ) or "<tr><td colspan='4' class='small'>Aucun numéro dédié.</td></tr>"

    quote_rows = "".join(
        f"<tr><td>#{row['id']}</td><td>{q(row['client_name'])}<br><span class='small'>{q(row['client_phone'])}</span></td><td>{fmt_eur(row['amount'])}</td><td class='mono'>{q(row['sender_phone'])}</td><td><span class='pill'>{q(row['status'])}</span></td></tr>"
        for row in quotes
    ) or "<tr><td colspan='5' class='small'>Aucun devis.</td></tr>"

    reply_rows = "".join(
        f"<tr><td>#{row['quote_id']}</td><td>{q(row['client_name'])}</td><td class='mono'>{q(row['sender_phone'])}</td><td>{q(row['body'][:120])}</td><td><span class='pill'>{q(row['quote_status'])}</span></td></tr>"
        for row in replies
    ) or "<tr><td colspan='5' class='small'>Aucune réponse SMS.</td></tr>"

    intake_rows = "".join(
        f"<tr><td>#{row['id']}</td><td class='mono'>{q(row['sender_phone'])}</td><td>{q(row['client_name'] or '-')}<br><span class='small'>{q(row['client_phone'] or '-')}</span></td><td>{fmt_eur(row['amount'])}</td><td><span class='pill'>{q(row['status'])}</span></td></tr>"
        for row in intakes
    ) or "<tr><td colspan='5' class='small'>Aucun intake WhatsApp.</td></tr>"

    _ptok = artisan['portal_token'] if 'portal_token' in artisan.keys() and artisan['portal_token'] else None
    if _ptok:
        _portal_info = f"<p class='small'>🔗 Portail: <a href='/my/{_ptok}' target='_blank'>{PUBLIC_SITE_URL}/my/{_ptok[:16]}...</a></p>"
        _portal_btn = f"<a class='btn btn-secondary' href='/my/{_ptok}' target='_blank'>Voir portail</a>"
        _regen_btn = (
            "<form method='post' action='/api/artisans/" + str(artisan_id) + "/portal-token' style='display:inline' "
            """onsubmit="return confirm('Régénérer le token ?')">"""
            "<button class='btn btn-secondary' type='submit'>🔄 Token</button></form>"
        )
    else:
        _portal_info = f"<p class='small' style='color:#d97706;'>⚠️ Pas de token portail</p>"
        _portal_btn = f"<form method='post' action='/api/artisans/{artisan_id}/portal-token' style='display:inline'><button class='btn btn-primary' type='submit'>Générer token portail</button></form>"
        _regen_btn = ""

    _cust_info = ""
    if customer:
        _cust_info = f"""
        <p class='small'>
            Client #{customer['id']}: {q(customer['name'])} · {q(customer['email'])} · Statut: {q(customer['status'])} · N° assigné: {q(customer['assigned_phone'] or '—')}
            {(' · Stripe: ' + q(customer['stripe_subscription_id'])) if customer['stripe_subscription_id'] else ''}
        </p>"""

    body = f"""
    <div style='display:flex;justify-content:space-between;align-items:start;gap:16px;flex-wrap:wrap;margin-bottom:20px'>
        <div>
            <h1 style='margin:0'>{q(artisan['business_name'] or artisan['name'])}</h1>
            <p class='muted' style='margin:4px 0'>
                {q(artisan['name'])} · {q(artisan['metier'] or 'Métier non renseigné')} ·
                📞 {q(artisan['phone'] or '—')} · 📧 {q(artisan['email'] or '—')}
            </p>
            {_portal_info}
            {_cust_info}
        </div>
        <div class='actions'>
            <a class='btn btn-secondary' href='/app'>← Cockpit</a>
            {_portal_btn}
            {_regen_btn}
        </div>
    </div>

    <div class='grid grid-3' style='margin-bottom:20px'>
        <section class='card'><div class='stat'>{stats['total_quotes'] or 0}</div><div class='muted'>Devis total</div></section>
        <section class='card'><div class='stat'>{stats['active_quotes'] or 0}</div><div class='muted'>Devis actifs</div></section>
        <section class='card'><div class='stat'>{fmt_eur(stats['recovered_revenue'] or 0)}</div><div class='muted'>Montant converti</div></section>
    </div>

    <div class='grid grid-2'>
        <section class='card'>
            <h2>Assigner un numéro dédié</h2>
            <form method='post' action='/app/artisans/{artisan_id}/sender-numbers'>
                <div class='two'>
                    <input name='phone' placeholder='+19896234562' required>
                    <input name='label' placeholder='principal / lyon / test'>
                </div>
                <button class='btn btn-primary' type='submit'>Assigner</button>
            </form>
            <table style='margin-top:18px;'>
                <thead><tr><th>Numéro</th><th>Label</th><th>WhatsApp</th><th>SMS</th></tr></thead>
                <tbody>{sender_rows}</tbody>
            </table>
        </section>

        <section class='card'>
            <h2>Créer un devis manuellement</h2>
            <form method='post' action='/app/artisans/{artisan_id}/quotes'>
                <div class='two'>
                    <input name='client_name' placeholder='Nom client' required>
                    <input name='client_phone' placeholder='Téléphone client' required>
                </div>
                <div class='two'>
                    <input name='amount' type='number' step='0.01' placeholder='Montant'>
                    <input name='sender_number_id' type='number' placeholder='ID numéro dédié'>
                </div>
                <textarea name='description' placeholder='Description'></textarea>
                <button class='btn btn-secondary' type='submit'>Créer en manuel</button>
            </form>
            <p class='small'>Backoffice / secours uniquement. L'artisan envoie normalement ses devis par WhatsApp.</p>
        </section>
    </div>

    <div class='grid grid-2' style='margin-top:20px;'>
        <section class='card'>
            <h2>Intakes (WhatsApp & Web)</h2>
            <table>
                <thead><tr><th>ID</th><th>N° dédié</th><th>Client détecté</th><th>Montant</th><th>Statut</th></tr></thead>
                <tbody>{intake_rows}</tbody>
            </table>
        </section>
        <section class='card'>
            <h2>Réponses SMS</h2>
            <table>
                <thead><tr><th>Devis</th><th>Client</th><th>N° reçu</th><th>Message</th><th>Statut</th></tr></thead>
                <tbody>{reply_rows}</tbody>
            </table>
        </section>
    </div>

    <div class='card' style='margin-top:20px;'>
        <h2>Devis</h2>
        <table>
            <thead><tr><th>ID</th><th>Client</th><th>Montant</th><th>N° expéditeur</th><th>Statut</th></tr></thead>
            <tbody>{quote_rows}</tbody>
        </table>
    </div>
    """
    return layout(f"RelancePro - Artisan #{artisan_id}", body)


# --- Lifecycle ---
@app.on_event("startup")
async def startup_event():
    init_db()
    if not DISABLE_SCHEDULER and not scheduler.running:
        scheduler.add_job(process_pending_relances, "interval", minutes=5, id="relancepro-scheduler", replace_existing=True)
        scheduler.start()
        log.info("Scheduler started")


@app.on_event("shutdown")
async def shutdown_event():
    if scheduler.running:
        scheduler.shutdown(wait=False)


# --- APIs ---
@app.post("/api/artisans")
async def create_artisan_api(payload: ArtisanCreate):
    portal_token = generate_portal_token()
    conn = get_db()
    cursor = conn.execute(
        "INSERT INTO artisans (name, business_name, phone, whatsapp_phone, email, metier, plan, portal_token) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            payload.name.strip(),
            (payload.business_name or "").strip(),
            normalize_phone(payload.phone) if payload.phone else "",
            normalize_phone(payload.whatsapp_phone) if payload.whatsapp_phone else (normalize_phone(payload.phone) if payload.phone else ""),
            (payload.email or "").strip(),
            (payload.metier or "").strip(),
            payload.plan or "solo",
            portal_token,
        ),
    )
    conn.commit()
    artisan = conn.execute("SELECT * FROM artisans WHERE id = ?", (cursor.lastrowid,)).fetchone()
    conn.close()
    portal_url = f"{PUBLIC_SITE_URL}/my/{portal_token}"
    return JSONResponse({"status": "ok", "artisan": dict(artisan), "portal_url": portal_url})


@app.post("/api/artisans/{artisan_id}/sender-numbers")
async def create_sender_number_api(artisan_id: int, payload: SenderNumberCreate):
    conn = get_db()
    artisan = conn.execute("SELECT * FROM artisans WHERE id = ?", (artisan_id,)).fetchone()
    if not artisan:
        conn.close()
        raise HTTPException(404, "Artisan introuvable")

    normalized = normalize_phone(payload.phone, default_country="")
    if not normalized.startswith("+"):
        conn.close()
        raise HTTPException(400, "Le numéro expéditeur doit être en format international")

    cursor = conn.execute(
        "INSERT INTO sender_numbers (artisan_id, phone_e164, label) VALUES (?, ?, ?)",
        (artisan_id, normalized, (payload.label or "").strip()),
    )
    conn.commit()
    sender = conn.execute("SELECT * FROM sender_numbers WHERE id = ?", (cursor.lastrowid,)).fetchone()
    conn.close()
    return JSONResponse({"status": "ok", "sender_number": dict(sender)})


@app.post("/api/artisans/{artisan_id}/quotes")
async def create_quote_api(artisan_id: int, payload: QuoteCreate):
    conn = get_db()
    created = create_quote(conn, artisan_id, payload)
    quote_row = conn.execute(
        "SELECT q.*, cl.name AS client_name, cl.phone_e164 AS client_phone, sn.phone_e164 AS sender_phone FROM quotes q JOIN clients cl ON cl.id = q.client_id JOIN sender_numbers sn ON sn.id = q.sender_number_id WHERE q.id = ?",
        (created["quote_id"],),
    ).fetchone()
    conn.close()
    return JSONResponse({"status": "ok", "quote": dict(quote_row), "conversation_id": created["conversation_id"]})


@app.get("/api/artisans/{artisan_id}/quotes")
async def list_quotes_api(artisan_id: int):
    conn = get_db()
    quotes = conn.execute(
        """
        SELECT q.*, cl.name AS client_name, cl.phone_e164 AS client_phone, sn.phone_e164 AS sender_phone
        FROM quotes q
        JOIN clients cl ON cl.id = q.client_id
        JOIN sender_numbers sn ON sn.id = q.sender_number_id
        WHERE q.artisan_id = ?
        ORDER BY q.id DESC
        """,
        (artisan_id,),
    ).fetchall()
    conn.close()
    return JSONResponse({"quotes": [dict(row) for row in quotes]})


@app.get("/api/artisans/{artisan_id}/replies")
async def list_replies_api(artisan_id: int):
    conn = get_db()
    rows = conn.execute(
        """
        SELECT m.*, q.id AS quote_id, q.status AS quote_status, cl.name AS client_name, sn.phone_e164 AS sender_phone
        FROM messages m
        JOIN conversations c ON c.id = m.conversation_id
        JOIN quotes q ON q.id = c.quote_id
        JOIN clients cl ON cl.id = c.client_id
        JOIN sender_numbers sn ON sn.id = c.sender_number_id
        WHERE c.artisan_id = ? AND m.direction = 'inbound'
        ORDER BY m.id DESC
        """,
        (artisan_id,),
    ).fetchall()
    conn.close()
    return JSONResponse({"replies": [dict(row) for row in rows]})


@app.get("/api/artisans/{artisan_id}/intakes")
async def list_intakes_api(artisan_id: int):
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM intake_sessions WHERE artisan_id = ? ORDER BY id DESC",
        (artisan_id,),
    ).fetchall()
    conn.close()
    return JSONResponse({"intakes": [dict(row) for row in rows]})


@app.post("/api/leads")
async def create_lead_api(request: Request):
    data = await request.json()
    conn = get_db()
    cursor = conn.execute(
        "INSERT INTO leads (name, company, email, phone, metier, volume, message, email_status) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending')",
        (
            data.get("name", ""),
            data.get("company", ""),
            data.get("email", ""),
            data.get("phone", ""),
            data.get("metier", ""),
            data.get("volume", ""),
            data.get("message", ""),
        ),
    )
    lead_id = cursor.lastrowid
    conn.commit()

    try:
        send_lead_presentation_email(
            recipient_email=data.get("email", ""),
            recipient_name=data.get("name", ""),
        )
        conn.execute(
            "UPDATE leads SET email_status = 'sent', email_sent_at = ?, email_error = NULL WHERE id = ?",
            (dt_to_db(utcnow()), lead_id),
        )
        conn.commit()
    except Exception as exc:
        error_message = str(exc)[:1000]
        log.exception("Lead email delivery failed for lead_id=%s", lead_id)
        conn.execute(
            "UPDATE leads SET email_status = 'error', email_error = ? WHERE id = ?",
            (error_message, lead_id),
        )
        conn.commit()
        conn.close()
        return JSONResponse({"status": "error", "message": "email_delivery_failed"}, status_code=502)

    conn.close()
    return JSONResponse({"status": "ok"})


@app.post("/api/process-relances")
async def process_relances_now():
    process_pending_relances()
    return JSONResponse({"status": "ok"})


# --- Form endpoints for admin UI ---
@app.post("/app/artisans")
async def create_artisan_form(
    name: str = Form(...),
    business_name: str = Form(""),
    phone: str = Form(""),
    whatsapp_phone: str = Form(""),
    email: str = Form(""),
    metier: str = Form(""),
    plan: str = Form("solo"),
):
    payload = ArtisanCreate(
        name=name,
        business_name=business_name,
        phone=phone,
        whatsapp_phone=whatsapp_phone,
        email=email,
        metier=metier,
        plan=plan,
    )
    await create_artisan_api(payload)
    conn = get_db()
    latest = conn.execute("SELECT id FROM artisans ORDER BY id DESC LIMIT 1").fetchone()
    conn.close()
    return RedirectResponse(url=f"/app/artisans/{latest['id']}", status_code=303)


@app.post("/app/artisans/{artisan_id}/sender-numbers")
async def create_sender_number_form(artisan_id: int, phone: str = Form(...), label: str = Form("")):
    payload = SenderNumberCreate(phone=phone, label=label)
    await create_sender_number_api(artisan_id, payload)
    return RedirectResponse(url=f"/app/artisans/{artisan_id}", status_code=303)


@app.post("/app/artisans/{artisan_id}/quotes")
async def create_quote_form(
    artisan_id: int,
    client_name: str = Form(...),
    client_phone: str = Form(...),
    amount: Optional[float] = Form(None),
    description: str = Form(""),
    sender_number_id: Optional[int] = Form(None),
):
    payload = QuoteCreate(
        client_name=client_name,
        client_phone=client_phone,
        amount=amount,
        description=description,
        sender_number_id=sender_number_id,
        source="manual",
    )
    await create_quote_api(artisan_id, payload)
    return RedirectResponse(url=f"/app/artisans/{artisan_id}", status_code=303)


# --- Artisan Portal (web-first, token-based) ---

def get_artisan_by_token(token: str) -> Optional[sqlite3.Row]:
    """Lookup artisan by portal token. Returns None if not found."""
    if not token or len(token) < 10:
        return None
    conn = get_db()
    artisan = conn.execute("SELECT * FROM artisans WHERE portal_token = ?", (token,)).fetchone()
    conn.close()
    return artisan


def portal_layout(title: str, body: str, token: str = "") -> HTMLResponse:
    nav = ""
    if token:
        nav = f"""
        <nav style='display:flex;gap:16px;align-items:center;flex-wrap:wrap;margin-bottom:24px;'>
            <a class='brand' href='/my/{token}' style='text-decoration:none;color:var(--text);'>RelancePro</a>
            <a class='btn btn-secondary' href='/my/{token}'>Suivi & historique</a>
            <a class='btn btn-secondary' href='/my/{token}/upload'>Ajouter un devis</a>
        </nav>
        """
    content = f"""
    <!DOCTYPE html>
    <html lang='fr'>
    <head>
        <meta charset='utf-8'>
        <meta name='viewport' content='width=device-width, initial-scale=1'>
        <title>{q(title)}</title>
        <style>
            :root {{
                --bg: #f8fafc;
                --surface: #ffffff;
                --line: #e2e8f0;
                --text: #0f172a;
                --muted: #64748b;
                --primary: #1d4ed8;
                --primary-dark: #1e3a8a;
                --success: #16a34a;
                --warning: #d97706;
                --danger: #dc2626;
            }}
            * {{ box-sizing: border-box; }}
            body {{ margin: 0; font-family: Inter, Arial, sans-serif; background: var(--bg); color: var(--text); }}
            .wrap {{ width: min(900px, calc(100% - 32px)); margin: 32px auto 48px; }}
            .brand {{ font-weight: 800; font-size: 1.25rem; }}
            .muted {{ color: var(--muted); }}
            .card {{ background: var(--surface); border: 1px solid var(--line); border-radius: 20px; padding: 22px; box-shadow: 0 10px 30px rgba(15, 23, 42, 0.04); margin-bottom: 20px; }}
            h1, h2, h3 {{ margin: 0 0 12px; line-height: 1.1; }}
            h1 {{ font-size: 1.8rem; }}
            h2 {{ font-size: 1.3rem; }}
            p {{ margin: 0 0 12px; }}
            table {{ width:100%; border-collapse: collapse; font-size: 0.95rem; }}
            th, td {{ text-align:left; padding: 12px 10px; border-bottom: 1px solid var(--line); vertical-align: top; }}
            th {{ color: var(--muted); font-weight: 600; }}
            .stat {{ font-size: 1.8rem; font-weight: 800; margin-bottom: 6px; }}
            .stats {{ display:grid; gap:16px; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); margin-bottom:20px; }}
            .pill {{ display:inline-block; padding: 4px 10px; border-radius: 999px; font-size: 0.82rem; font-weight: 700; }}
            .pill-active {{ background:#dcfce7; color:#166534; }}
            .pill-converted {{ background:#dbeafe; color:#1e40af; }}
            .pill-lost {{ background:#fef2f2; color:#991b1b; }}
            .pill-replied {{ background:#fef3c7; color:#92400e; }}
            .pill-pending {{ background:#f1f5f9; color:#475569; }}
            .btn {{ display:inline-flex; align-items:center; justify-content:center; min-height:44px; padding:0 20px; border-radius:12px; border:1px solid transparent; text-decoration:none; cursor:pointer; font-weight:600; font-size:1rem; }}
            .btn-primary {{ background: linear-gradient(135deg, var(--primary), var(--primary-dark)); color:#fff; }}
            .btn-secondary {{ background:#fff; border-color: var(--line); color: var(--text); }}
            .btn-success {{ background: var(--success); color:#fff; }}
            .btn-danger {{ background:#fff; border-color: var(--danger); color: var(--danger); }}
            form {{ display:grid; gap:14px; }}
            input, select, textarea {{ width:100%; border:1px solid #cbd5e1; border-radius:12px; padding:12px 14px; font:inherit; background:#fff; color:var(--text); }}
            input[type=file] {{ padding:10px; }}
            textarea {{ min-height: 80px; resize: vertical; }}
            .two {{ display:grid; gap:12px; grid-template-columns: repeat(2, minmax(0, 1fr)); }}
            .small {{ font-size: 0.9rem; color: var(--muted); }}
            .alert {{ padding:14px 18px; border-radius:12px; margin-bottom:16px; font-weight:500; }}
            .alert-success {{ background:#dcfce7; color:#166534; }}
            .alert-error {{ background:#fef2f2; color:#991b1b; }}
            .alert-info {{ background:#dbeafe; color:#1e40af; }}
            @media (max-width: 600px) {{ .two {{ grid-template-columns: 1fr; }} .stats {{ grid-template-columns: repeat(2, 1fr); }} }}
        </style>
    </head>
    <body>
        <div class='wrap'>
            {nav}
            {body}
        </div>
    </body>
    </html>
    """
    return HTMLResponse(content)


def status_pill(status: str) -> str:
    cls = {
        "active": "pill-active",
        "converted": "pill-converted",
        "lost": "pill-lost",
        "replied": "pill-replied",
    }.get(status, "pill-pending")
    return f"<span class='pill {cls}'>{q(status)}</span>"


@app.get("/my/{token}", response_class=HTMLResponse)
async def portal_dashboard(token: str):
    """Artisan portal - dashboard with quotes, stats, replies."""
    artisan = get_artisan_by_token(token)
    if not artisan:
        return portal_layout("Accès refusé", "<div class='card'><h1>Lien invalide</h1><p>Ce lien d'accès n'est pas valide ou a expiré. Vérifiez votre email d'activation.</p></div>")

    conn = get_db()
    artisan_id = artisan["id"]

    stats = conn.execute(
        """
        SELECT
            COUNT(*) AS total_quotes,
            SUM(CASE WHEN status = 'active' THEN 1 ELSE 0 END) AS active_quotes,
            SUM(CASE WHEN status = 'converted' THEN 1 ELSE 0 END) AS converted_quotes,
            SUM(CASE WHEN status = 'lost' THEN 1 ELSE 0 END) AS lost_quotes,
            SUM(CASE WHEN status = 'converted' THEN COALESCE(amount, 0) ELSE 0 END) AS recovered_revenue
        FROM quotes
        WHERE artisan_id = ?
        """,
        (artisan_id,),
    ).fetchone()

    quotes = conn.execute(
        """
        SELECT q.*, cl.name AS client_name, cl.phone_e164 AS client_phone, sn.phone_e164 AS sender_phone
        FROM quotes q
        JOIN clients cl ON cl.id = q.client_id
        JOIN sender_numbers sn ON sn.id = q.sender_number_id
        WHERE q.artisan_id = ?
        ORDER BY q.id DESC
        LIMIT 50
        """,
        (artisan_id,),
    ).fetchall()

    replies = conn.execute(
        """
        SELECT m.*, q.id AS quote_id, q.status AS quote_status, cl.name AS client_name
        FROM messages m
        JOIN conversations c ON c.id = m.conversation_id
        JOIN quotes q ON q.id = c.quote_id
        JOIN clients cl ON cl.id = c.client_id
        WHERE c.artisan_id = ? AND m.direction = 'inbound'
        ORDER BY m.id DESC
        LIMIT 20
        """,
        (artisan_id,),
    ).fetchall()

    intakes = conn.execute(
        """
        SELECT i.*, sn.phone_e164 AS sender_phone
        FROM intake_sessions i
        JOIN sender_numbers sn ON sn.id = i.sender_number_id
        WHERE i.artisan_id = ?
        ORDER BY i.id DESC
        LIMIT 10
        """,
        (artisan_id,),
    ).fetchall()

    sender = conn.execute(
        "SELECT * FROM sender_numbers WHERE artisan_id = ? AND is_active = 1 ORDER BY id ASC LIMIT 1",
        (artisan_id,),
    ).fetchone()
    conn.close()

    if sender:
        wa_number = sender['phone_e164'].lstrip('+')
        wa_link = f"https://wa.me/{wa_number}"
        sender_info = (
            f"<div class='card' style='border-left:4px solid var(--success);margin-bottom:20px;'>"
            f"<h2>📱 Envoyez vos devis par WhatsApp</h2>"
            f"<p>Numéro dédié: <strong>{q(sender['phone_e164'])}</strong></p>"
            f"<p>Prenez en photo votre devis ou envoyez le PDF directement sur WhatsApp — on s'occupe du reste.</p>"
            f"<a class='btn btn-success' href='{wa_link}' target='_blank' style='margin-top:8px;'>📱 Ouvrir WhatsApp</a>"
            f"</div>"
        )
    else:
        sender_info = "<p class='small' style='color:var(--warning);'>⚠️ Aucun numéro de relance assigné - contactez le support.</p>"

    quote_rows = "".join(
        f"""<tr>
            <td>#{row['id']}</td>
            <td>{q(row['client_name'] or '-')}<br><span class='small'>{q(row['client_phone'])}</span></td>
            <td>{fmt_eur(row['amount'])}</td>
            <td>{q(row['description'] or '-')[:60]}</td>
            <td>{status_pill(row['status'])}</td>
            <td class='small'>{q(row['created_at'] or '-')}</td>
        </tr>"""
        for row in quotes
    ) or "<tr><td colspan='6' class='small'>Aucun devis pour l'instant. Envoyez votre premier devis par WhatsApp ou <a href='/my/{}/upload'>ajoutez-le ici</a>.</td></tr>".format(token)

    reply_rows = "".join(
        f"""<tr>
            <td>#{row['quote_id']}</td>
            <td>{q(row['client_name'] or '-')}</td>
            <td>{q(row['body'][:100])}</td>
            <td>{status_pill(row['quote_status'])}</td>
            <td class='small'>{q(row['created_at'] or '-')}</td>
        </tr>"""
        for row in replies
    ) or "<tr><td colspan='5' class='small'>Aucune réponse reçue pour l'instant.</td></tr>"

    pending_intakes = [i for i in intakes if i["status"] == "pending_confirmation"]
    pending_section = ""
    if pending_intakes:
        pending_cards = "".join(
            f"""<div class='card' style='border-left:4px solid var(--warning);'>
                <h3>Devis en attente de validation</h3>
                <p><strong>Client:</strong> {q(i['client_name'] or 'Non détecté')} · <strong>Tél:</strong> {q(i['client_phone'] or 'Non détecté')}</p>
                <p><strong>Montant:</strong> {fmt_eur(i['amount'])} · <strong>Description:</strong> {q(i['description'] or 'Non détectée')}</p>
                <div style='display:flex;gap:10px;margin-top:10px;'>
                    <form method='post' action='/my/{token}/intake/{i["id"]}/confirm' style='display:inline;'>
                        <button class='btn btn-success' type='submit'>✓ Valider et lancer les relances</button>
                    </form>
                    <form method='post' action='/my/{token}/intake/{i["id"]}/cancel' style='display:inline;'>
                        <button class='btn btn-danger' type='submit'>✕ Annuler</button>
                    </form>
                </div>
            </div>"""
            for i in pending_intakes
        )
        pending_section = f"<section>{pending_cards}</section>"

    body = f"""
    <h1>Bonjour {q(artisan['name'])} 👋</h1>
    <p class='muted'>{q(artisan['business_name'] or '')} · {q(artisan['metier'] or '')}</p>

    {sender_info}

    {pending_section}

    <div class='stats'>
        <div class='card'><div class='stat'>{stats['total_quotes'] or 0}</div><div class='muted'>Devis total</div></div>
        <div class='card'><div class='stat'>{stats['active_quotes'] or 0}</div><div class='muted'>En relance</div></div>
        <div class='card'><div class='stat'>{stats['converted_quotes'] or 0}</div><div class='muted'>Convertis</div></div>
        <div class='card'><div class='stat'>{fmt_eur(stats['recovered_revenue'] or 0)}</div><div class='muted'>Montant récupéré</div></div>
    </div>

    <div style='margin-bottom:20px;'>
        <a class='btn btn-secondary' href='/my/{token}/upload'>📄 Uploader un devis depuis le navigateur (alternatif)</a>
    </div>

    <section class='card'>
        <h2>Mes devis</h2>
        <table>
            <thead><tr><th>ID</th><th>Client</th><th>Montant</th><th>Description</th><th>Statut</th><th>Date</th></tr></thead>
            <tbody>{quote_rows}</tbody>
        </table>
    </section>

    <section class='card'>
        <h2>Réponses clients</h2>
        <table>
            <thead><tr><th>Devis</th><th>Client</th><th>Message</th><th>Résultat</th><th>Date</th></tr></thead>
            <tbody>{reply_rows}</tbody>
        </table>
    </section>
    """
    return portal_layout(f"RelancePro - {artisan['name']}", body, token)


@app.get("/my/{token}/upload", response_class=HTMLResponse)
async def portal_upload_page(token: str):
    """Artisan portal - upload a quote (image/PDF) or manual entry."""
    artisan = get_artisan_by_token(token)
    if not artisan:
        return portal_layout("Accès refusé", "<div class='card'><h1>Lien invalide</h1><p>Ce lien d'accès n'est pas valide.</p></div>")

    conn = get_db()
    sender = conn.execute(
        "SELECT * FROM sender_numbers WHERE artisan_id = ? AND is_active = 1 ORDER BY id ASC LIMIT 1",
        (artisan["id"],),
    ).fetchone()
    conn.close()

    no_sender_warning = ""
    if not sender:
        no_sender_warning = "<div class='alert alert-error'>⚠️ Aucun numéro de relance n'est encore assigné à votre compte. Contactez le support pour en obtenir un avant d'envoyer des devis.</div>"

    # WhatsApp CTA block
    if sender:
        wa_number = sender['phone_e164'].lstrip('+')
        wa_link = f"https://wa.me/{wa_number}"
        wa_block = f"""
    <div class='card' style='border-left:4px solid var(--success);'>
        <h2>📱 Méthode recommandée : envoyez par WhatsApp</h2>
        <p>Prenez en photo votre devis ou envoyez le PDF directement sur votre numéro WhatsApp dédié. C'est la méthode la plus rapide — pas besoin de navigateur.</p>
        <p><strong>Numéro : {q(sender['phone_e164'])}</strong></p>
        <a class='btn btn-success' href='{wa_link}' target='_blank'>📱 Ouvrir WhatsApp</a>
    </div>
    """
    else:
        wa_block = ""

    body = f"""
    <h1>Nouveau devis</h1>
    <p class='muted'>Envoyez votre devis par WhatsApp (recommandé) ou uploadez-le ici.</p>

    {no_sender_warning}

    {wa_block}

    <div class='card'>
        <h2>📸 Alternative : upload depuis le navigateur</h2>
        <p class='small'>Si vous ne pouvez pas utiliser WhatsApp, uploadez une photo ou un PDF de votre devis ici. RelancePro analyse automatiquement le document.</p>
        <form method='post' action='/my/{token}/upload' enctype='multipart/form-data'>
            <input type='file' name='devis_file' accept='image/*,.pdf' required>
            <p class='small'>Formats acceptés: JPEG, PNG, PDF. Max 10 Mo.</p>
            <button class='btn btn-secondary' type='submit'>📤 Analyser le devis</button>
        </form>
    </div>

    <div class='card'>
        <h2>✏️ Saisie manuelle</h2>
        <p class='small'>Si vous n'avez pas le devis sous la main, saisissez les infos directement.</p>
        <form method='post' action='/my/{token}/quote/manual'>
            <div class='two'>
                <input name='client_name' placeholder='Nom du client' required>
                <input name='client_phone' placeholder='Téléphone du client (06...)' required>
            </div>
            <div class='two'>
                <input name='amount' type='number' step='0.01' placeholder='Montant TTC (€)'>
                <input name='description' placeholder='Description courte du devis'>
            </div>
            <button class='btn btn-secondary' type='submit'>Créer le devis et lancer les relances</button>
        </form>
    </div>
    """
    return portal_layout("RelancePro - Nouveau devis", body, token)


@app.post("/my/{token}/upload")
async def portal_upload_devis(token: str, devis_file: UploadFile = File(...)):
    """Process uploaded devis file - OCR/AI extraction then show confirmation page."""
    artisan = get_artisan_by_token(token)
    if not artisan:
        raise HTTPException(403, "Accès refusé")

    conn = get_db()
    sender = conn.execute(
        "SELECT * FROM sender_numbers WHERE artisan_id = ? AND is_active = 1 ORDER BY id ASC LIMIT 1",
        (artisan["id"],),
    ).fetchone()
    conn.close()

    if not sender:
        return portal_layout(
            "Erreur",
            "<div class='alert alert-error'>Aucun numéro de relance assigné. Contactez le support.</div><a class='btn btn-secondary' href='/my/{}/upload'>Retour</a>".format(token),
            token,
        )

    # Read and validate file
    file_bytes = await devis_file.read()
    if len(file_bytes) > 10 * 1024 * 1024:
        return portal_layout(
            "Fichier trop gros",
            "<div class='alert alert-error'>Le fichier dépasse 10 Mo. Veuillez réduire la taille.</div><a class='btn btn-secondary' href='/my/{}/upload'>Retour</a>".format(token),
            token,
        )

    content_type = devis_file.content_type or "image/jpeg"
    if "pdf" in content_type:
        mime = "application/pdf"
    elif "png" in content_type:
        mime = "image/png"
    else:
        mime = "image/jpeg"

    # Run AI extraction
    ai_result = await extract_devis_info_openai(file_bytes, mime)
    if not any(ai_result.get(k) for k in ["client_name", "client_phone", "amount", "description"]):
        # Fallback to tesseract
        raw_ocr = await ocr_image_tesseract_bytes(file_bytes)
        ai_result = extract_devis_info(raw_ocr)
        ai_result["confidence"] = None

    # Save as intake session
    conn = get_db()
    conn.execute(
        "UPDATE intake_sessions SET status = 'cancelled' WHERE artisan_id = ? AND sender_number_id = ? AND status = 'pending_confirmation'",
        (artisan["id"], sender["id"]),
    )
    cursor = conn.execute(
        """
        INSERT INTO intake_sessions (artisan_id, sender_number_id, media_url, raw_ocr, client_name, client_phone, amount, description, status, source_channel)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending_confirmation', 'web')
        """,
        (
            artisan["id"],
            sender["id"],
            "web_upload",
            ai_result.get("raw", ""),
            ai_result.get("client_name"),
            ai_result.get("client_phone"),
            ai_result.get("amount"),
            ai_result.get("description"),
        ),
    )
    intake_id = cursor.lastrowid
    conn.commit()
    intake = conn.execute("SELECT * FROM intake_sessions WHERE id = ?", (intake_id,)).fetchone()
    conn.close()

    confidence_text = ""
    if ai_result.get("confidence") is not None:
        pct = int(ai_result["confidence"] * 100)
        confidence_text = f"<p class='small'>Confiance de détection: {pct}%</p>"

    body = f"""
    <h1>Devis analysé ✓</h1>
    <p class='muted'>Vérifiez les informations détectées et corrigez si besoin avant de valider.</p>

    <div class='card'>
        <h2>Informations détectées</h2>
        {confidence_text}
        <form method='post' action='/my/{token}/intake/{intake_id}/confirm'>
            <div class='two'>
                <div>
                    <label class='small'>Nom du client</label>
                    <input name='client_name' value='{q(intake["client_name"] or "")}' placeholder='Nom du client'>
                </div>
                <div>
                    <label class='small'>Téléphone du client</label>
                    <input name='client_phone' value='{q(intake["client_phone"] or "")}' placeholder='06...' required>
                </div>
            </div>
            <div class='two'>
                <div>
                    <label class='small'>Montant TTC</label>
                    <input name='amount' type='number' step='0.01' value='{intake["amount"] or ""}' placeholder='Montant'>
                </div>
                <div>
                    <label class='small'>Description</label>
                    <input name='description' value='{q(intake["description"] or "")}' placeholder='Description'>
                </div>
            </div>
            <button class='btn btn-success' type='submit'>✓ Valider et lancer les relances</button>
        </form>
        <form method='post' action='/my/{token}/intake/{intake_id}/cancel' style='margin-top:10px;'>
            <button class='btn btn-danger' type='submit'>✕ Annuler</button>
        </form>
    </div>

    <div class='card'>
        <h3>Texte brut extrait</h3>
        <pre style='white-space:pre-wrap;font-size:0.85rem;color:var(--muted);max-height:200px;overflow:auto;'>{q(ai_result.get("raw", "") or "Aucun texte extrait")}</pre>
    </div>
    """
    return portal_layout("RelancePro - Confirmer le devis", body, token)


@app.post("/my/{token}/intake/{intake_id}/confirm")
async def portal_confirm_intake(
    token: str,
    intake_id: int,
    client_name: str = Form(None),
    client_phone: str = Form(None),
    amount: Optional[float] = Form(None),
    description: str = Form(None),
):
    """Confirm an intake and create the quote + relances."""
    artisan = get_artisan_by_token(token)
    if not artisan:
        raise HTTPException(403, "Accès refusé")

    conn = get_db()
    intake = conn.execute(
        "SELECT * FROM intake_sessions WHERE id = ? AND artisan_id = ?",
        (intake_id, artisan["id"]),
    ).fetchone()

    if not intake:
        conn.close()
        return portal_layout(
            "Erreur",
            "<div class='alert alert-error'>Devis introuvable.</div><a class='btn btn-secondary' href='/my/{}/'>Retour</a>".format(token),
            token,
        )

    if intake["status"] != "pending_confirmation":
        conn.close()
        return portal_layout(
            "Déjà traité",
            "<div class='alert alert-info'>Ce devis a déjà été traité.</div><a class='btn btn-secondary' href='/my/{}/'>Retour</a>".format(token),
            token,
        )

    # Apply form corrections
    final_name = (client_name or intake["client_name"] or "Client").strip()
    final_phone = (client_phone or intake["client_phone"] or "").strip()
    final_amount = amount if amount is not None else intake["amount"]
    final_desc = (description or intake["description"] or "").strip()

    if final_phone:
        final_phone = normalize_phone(final_phone)

    if not final_phone:
        conn.close()
        return portal_layout(
            "Téléphone manquant",
            "<div class='alert alert-error'>Le numéro de téléphone du client est requis pour envoyer les relances SMS. Revenez en arrière et corrigez.</div><a class='btn btn-secondary' href='/my/{}/'>Retour</a>".format(token),
            token,
        )

    # Update intake with corrections
    conn.execute(
        "UPDATE intake_sessions SET client_name = ?, client_phone = ?, amount = ?, description = ? WHERE id = ?",
        (final_name, final_phone, final_amount, final_desc, intake_id),
    )
    conn.commit()

    # Reload
    intake = conn.execute("SELECT * FROM intake_sessions WHERE id = ?", (intake_id,)).fetchone()
    sender = conn.execute(
        "SELECT * FROM sender_numbers WHERE artisan_id = ? AND is_active = 1 ORDER BY id ASC LIMIT 1",
        (artisan["id"],),
    ).fetchone()

    if not sender:
        conn.close()
        return portal_layout(
            "Erreur",
            "<div class='alert alert-error'>Aucun numéro de relance assigné.</div><a class='btn btn-secondary' href='/my/{}/'>Retour</a>".format(token),
            token,
        )

    try:
        created = confirm_intake_to_quote(conn, artisan, sender, intake)
        conn.close()
    except HTTPException as exc:
        conn.close()
        return portal_layout(
            "Erreur",
            f"<div class='alert alert-error'>{q(str(exc.detail))}</div><a class='btn btn-secondary' href='/my/{token}/'>Retour</a>",
            token,
        )

    body = f"""
    <div class='alert alert-success'>✓ Devis #{created['quote_id']} créé avec succès ! Les relances SMS sont programmées.</div>

    <div class='card'>
        <h2>Récapitulatif</h2>
        <p><strong>Client:</strong> {q(final_name)}</p>
        <p><strong>Téléphone:</strong> {q(final_phone)}</p>
        <p><strong>Montant:</strong> {fmt_eur(final_amount)}</p>
        <p><strong>Description:</strong> {q(final_desc or '-')}</p>
        <p class='small'>Les relances partiront automatiquement à J+2, J+7, J+14 et J+21.</p>
    </div>

    <div style='display:flex;gap:12px;'>
        <a class='btn btn-primary' href='/my/{token}/upload'>📄 Uploader un autre devis</a>
        <a class='btn btn-secondary' href='/my/{token}'>Tableau de bord</a>
    </div>
    """
    return portal_layout("RelancePro - Devis créé", body, token)


@app.post("/my/{token}/intake/{intake_id}/cancel")
async def portal_cancel_intake(token: str, intake_id: int):
    """Cancel a pending intake."""
    artisan = get_artisan_by_token(token)
    if not artisan:
        raise HTTPException(403, "Accès refusé")

    conn = get_db()
    conn.execute(
        "UPDATE intake_sessions SET status = 'cancelled' WHERE id = ? AND artisan_id = ? AND status = 'pending_confirmation'",
        (intake_id, artisan["id"]),
    )
    conn.commit()
    conn.close()

    return RedirectResponse(url=f"/my/{token}", status_code=303)


@app.post("/my/{token}/quote/manual")
async def portal_manual_quote(
    token: str,
    client_name: str = Form(...),
    client_phone: str = Form(...),
    amount: Optional[float] = Form(None),
    description: str = Form(""),
):
    """Create a quote manually from the portal."""
    artisan = get_artisan_by_token(token)
    if not artisan:
        raise HTTPException(403, "Accès refusé")

    conn = get_db()
    sender = conn.execute(
        "SELECT * FROM sender_numbers WHERE artisan_id = ? AND is_active = 1 ORDER BY id ASC LIMIT 1",
        (artisan["id"],),
    ).fetchone()

    if not sender:
        conn.close()
        return portal_layout(
            "Erreur",
            "<div class='alert alert-error'>Aucun numéro de relance assigné.</div><a class='btn btn-secondary' href='/my/{}/upload'>Retour</a>".format(token),
            token,
        )

    normalized_phone = normalize_phone(client_phone)
    if not normalized_phone:
        conn.close()
        return portal_layout(
            "Erreur",
            "<div class='alert alert-error'>Numéro de téléphone client invalide.</div><a class='btn btn-secondary' href='/my/{}/upload'>Retour</a>".format(token),
            token,
        )

    payload = QuoteCreate(
        client_name=client_name.strip(),
        client_phone=normalized_phone,
        amount=amount,
        description=description.strip() or "Devis saisi manuellement",
        sender_number_id=sender["id"],
        source="web_manual",
    )

    try:
        created = create_quote(conn, artisan["id"], payload)
        conn.close()
    except HTTPException as exc:
        conn.close()
        return portal_layout(
            "Erreur",
            f"<div class='alert alert-error'>{q(str(exc.detail))}</div><a class='btn btn-secondary' href='/my/{token}/upload'>Retour</a>",
            token,
        )

    body = f"""
    <div class='alert alert-success'>✓ Devis #{created['quote_id']} créé ! Les relances SMS sont programmées.</div>

    <div class='card'>
        <h2>Récapitulatif</h2>
        <p><strong>Client:</strong> {q(client_name)}</p>
        <p><strong>Téléphone:</strong> {q(normalized_phone)}</p>
        <p><strong>Montant:</strong> {fmt_eur(amount)}</p>
        <p><strong>Description:</strong> {q(description or '-')}</p>
    </div>

    <div style='display:flex;gap:12px;'>
        <a class='btn btn-primary' href='/my/{token}/upload'>📄 Uploader un autre devis</a>
        <a class='btn btn-secondary' href='/my/{token}'>Tableau de bord</a>
    </div>
    """
    return portal_layout("RelancePro - Devis créé", body, token)


@app.get("/my/{token}/magic-login", response_class=HTMLResponse)
async def portal_magic_login(token: str):
    """Simple magic link redirect - validates token and sends to dashboard."""
    artisan = get_artisan_by_token(token)
    if not artisan:
        return portal_layout("Accès refusé", "<div class='card'><h1>Lien invalide</h1><p>Ce lien d'accès n'est pas valide ou a expiré.</p></div>")
    return RedirectResponse(url=f"/my/{token}", status_code=302)


# --- Admin: generate portal token for existing artisan ---
@app.post("/api/artisans/{artisan_id}/portal-token")
async def generate_artisan_portal_token(artisan_id: int):
    """Generate or regenerate a portal token for an artisan."""
    conn = get_db()
    artisan = conn.execute("SELECT * FROM artisans WHERE id = ?", (artisan_id,)).fetchone()
    if not artisan:
        conn.close()
        raise HTTPException(404, "Artisan introuvable")

    token = generate_portal_token()
    conn.execute("UPDATE artisans SET portal_token = ? WHERE id = ?", (token, artisan_id))
    conn.commit()
    conn.close()

    portal_url = f"{PUBLIC_SITE_URL}/my/{token}"
    return JSONResponse({"status": "ok", "portal_token": token, "portal_url": portal_url})


# --- Webhooks ---
@app.post("/webhooks/sms/inbound")
async def inbound_sms_webhook(request: Request):
    form, validation_state = await validate_twilio_webhook(request)
    handle_inbound_sms_reply(
        from_number=form.get("From", ""),
        to_number=form.get("To", ""),
        body=form.get("Body", ""),
        message_sid=form.get("MessageSid", ""),
    )
    return empty_twiml_response(validation_state)


@app.post("/webhooks/twilio/status")
async def twilio_status_webhook(request: Request):
    form, validation_state = await validate_twilio_webhook(request)
    sid = form.get("MessageSid", "")
    status = form.get("MessageStatus", "")
    conn = get_db()
    conn.execute("UPDATE messages SET delivery_status = ? WHERE twilio_sid = ?", (status, sid))
    conn.commit()
    conn.close()
    return JSONResponse({"status": "ok"}, headers=twilio_validation_headers(validation_state))


@app.post("/webhooks/whatsapp/inbound")
async def whatsapp_inbound_webhook(request: Request):
    form, validation_state = await validate_twilio_webhook(request)
    from_number = normalize_phone(form.get("From", ""))
    to_number = normalize_phone(form.get("To", ""), default_country="")
    body = (form.get("Body", "") or "").strip()
    media_url = form.get("MediaUrl0", "") if int(form.get("NumMedia", 0) or 0) > 0 else ""

    conn = get_db()
    sender = conn.execute(
        "SELECT * FROM sender_numbers WHERE phone_e164 = ? AND whatsapp_enabled = 1 AND is_active = 1",
        (to_number,),
    ).fetchone()
    if not sender:
        conn.close()
        return empty_twiml_response(validation_state)

    artisan = conn.execute(
        "SELECT * FROM artisans WHERE id = ?",
        (sender["artisan_id"],),
    ).fetchone()
    if not artisan:
        conn.close()
        return empty_twiml_response(validation_state)

    known_from = normalize_phone(artisan["whatsapp_phone"] or artisan["phone"] or "")
    if known_from and from_number != known_from:
        conn.close()
        return empty_twiml_response(validation_state)

    pending = find_pending_intake(conn, artisan["id"], sender["id"])
    conn.close()

    if media_url:
        intake = await process_whatsapp_intake(artisan, sender, media_url, body)
        summary = compose_intake_summary(intake, sender["phone_e164"])
        send_whatsapp(from_number, summary, sender["phone_e164"])
        return empty_twiml_response(validation_state)

    if pending:
        text = body.strip()
        upper = text.upper()
        if upper in {"OK", "OUI", "VALIDER", "GO"}:
            conn = get_db()
            intake = find_pending_intake(conn, artisan["id"], sender["id"])
            try:
                created = confirm_intake_to_quote(conn, artisan, sender, intake)
                conn.close()
                send_whatsapp(
                    from_number,
                    f"C'est validé. Devis #{created['quote_id']} créé et relances programmées depuis {sender['phone_e164']}.",
                    sender["phone_e164"],
                )
                return empty_twiml_response(validation_state)
            except HTTPException as exc:
                conn.close()
                send_whatsapp(from_number, str(exc.detail), sender["phone_e164"])
                return empty_twiml_response(validation_state)

        if upper in {"CANCEL", "ANNULER", "STOP"}:
            conn = get_db()
            conn.execute("UPDATE intake_sessions SET status = 'cancelled' WHERE id = ?", (pending["id"],))
            conn.commit()
            conn.close()
            send_whatsapp(from_number, "Traitement annulé. Vous pouvez envoyer un nouveau devis quand vous le souhaitez.", sender["phone_e164"])
            return empty_twiml_response(validation_state)

        conn = get_db()
        updated = apply_intake_corrections(conn, pending, text)
        conn.close()
        send_whatsapp(from_number, compose_intake_summary(updated, sender["phone_e164"]), sender["phone_e164"])
        return empty_twiml_response(validation_state)

    send_whatsapp(
        from_number,
        "Veuillez envoyer une photo ou un PDF du devis sur ce numéro. Après analyse, je vous demanderai simplement de répondre OK pour lancer les relances.",
        sender["phone_e164"],
    )
    return empty_twiml_response(validation_state)


# --- Stripe / Payment endpoints ---


class CheckoutRequest(BaseModel):
    name: str = Field(..., min_length=2)
    company: str = ""
    email: str = Field(..., min_length=5)
    phone: str = ""
    reminder_frequency: str = "standard"
    plan: str = "solo"


@app.post("/api/create-checkout-session")
async def create_checkout_session(data: CheckoutRequest):
    if not STRIPE_SECRET_KEY:
        return JSONResponse(
            {"status": "error", "message": "Le paiement n'est pas encore configuré. Contactez-nous par email."},
            status_code=503,
        )

    stripe_price_id, normalized_plan = resolve_checkout_price(data.plan)
    if not stripe_price_id:
        return JSONResponse(
            {"status": "error", "message": "Aucun tarif configuré pour cette offre. Contactez-nous par email."},
            status_code=503,
        )

    # Create/update customer record
    conn = get_db()
    try:
        existing = conn.execute("SELECT id FROM customers WHERE email = ? AND status = 'pending'", (data.email,)).fetchone()
        if existing:
            conn.execute(
                "UPDATE customers SET name = ?, company = ?, phone = ?, reminder_frequency = ? WHERE id = ?",
                (data.name, data.company, data.phone, data.reminder_frequency, existing["id"]),
            )
            customer_id = existing["id"]
        else:
            cursor = conn.execute(
                "INSERT INTO customers (name, company, email, phone, reminder_frequency) VALUES (?, ?, ?, ?, ?)",
                (data.name, data.company, data.email, data.phone, data.reminder_frequency),
            )
            customer_id = cursor.lastrowid
        conn.commit()
    finally:
        conn.close()

    # Create Stripe Checkout Session via API
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                "https://api.stripe.com/v1/checkout/sessions",
                auth=(STRIPE_SECRET_KEY, ""),
                data={
                    "mode": "subscription",
                    "payment_method_types[0]": "card",
                    "line_items[0][price]": stripe_price_id,
                    "line_items[0][quantity]": "1",
                    "customer_email": data.email,
                    "client_reference_id": str(customer_id),
                    "success_url": f"{PUBLIC_SITE_URL}/success.html?session_id={{CHECKOUT_SESSION_ID}}",
                    "cancel_url": f"{PUBLIC_SITE_URL}/#activer",
                    "metadata[customer_id]": str(customer_id),
                    "metadata[name]": data.name,
                    "metadata[company]": data.company,
                    "metadata[plan]": normalized_plan,
                },
            )
        if resp.status_code != 200:
            log.error("Stripe checkout creation failed: %s %s", resp.status_code, resp.text[:500])
            return JSONResponse(
                {"status": "error", "message": "Erreur lors de la création du paiement. Réessayez ou contactez-nous."},
                status_code=502,
            )
        session = resp.json()
        return JSONResponse({"status": "ok", "checkout_url": session["url"]})
    except Exception:
        log.exception("Stripe checkout session creation error")
        return JSONResponse(
            {"status": "error", "message": "Erreur de connexion au service de paiement."},
            status_code=502,
        )


@app.post("/webhooks/stripe")
async def stripe_webhook(request: Request):
    payload = await request.body()
    sig_header = request.headers.get("stripe-signature", "")

    if not STRIPE_WEBHOOK_SECRET:
        log.warning("Stripe webhook received but STRIPE_WEBHOOK_SECRET not configured - ignoring")
        return JSONResponse({"status": "ignored", "reason": "webhook_secret_not_configured"})

    event = verify_stripe_signature(payload, sig_header)
    if event is None:
        raise HTTPException(status_code=400, detail="Invalid Stripe signature")

    event_id = event.get("id", "")
    event_type = event.get("type", "")

    # Idempotency: skip already-processed events
    conn = get_db()
    try:
        already = conn.execute("SELECT id FROM stripe_events WHERE event_id = ?", (event_id,)).fetchone()
        if already:
            conn.close()
            return JSONResponse({"status": "ok", "message": "already_processed"})
        conn.execute(
            "INSERT INTO stripe_events (event_id, event_type) VALUES (?, ?)",
            (event_id, event_type),
        )
        conn.commit()
    finally:
        conn.close()

    if event_type == "checkout.session.completed":
        session_data = event.get("data", {}).get("object", {})
        customer_id_str = session_data.get("client_reference_id") or session_data.get("metadata", {}).get("customer_id")
        stripe_customer_id = session_data.get("customer", "")
        stripe_subscription_id = session_data.get("subscription", "")

        if customer_id_str:
            try:
                cid = int(customer_id_str)
            except (ValueError, TypeError):
                log.error("Invalid customer_id in Stripe session: %s", customer_id_str)
                return JSONResponse({"status": "ok", "message": "invalid_customer_id"})

            conn = get_db()
            try:
                conn.execute(
                    "UPDATE customers SET stripe_customer_id = ?, stripe_subscription_id = ? WHERE id = ?",
                    (stripe_customer_id, stripe_subscription_id, cid),
                )
                conn.commit()
            finally:
                conn.close()

            result = activate_customer(cid)
            log.info("Customer activation result: %s", result)
        else:
            log.warning("checkout.session.completed without client_reference_id: %s", event_id)

    return JSONResponse({"status": "ok"})


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "service": APP_TITLE,
        "version": app.version,
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8080)
