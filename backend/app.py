import html
import logging
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import quote_plus

from apscheduler.schedulers.background import BackgroundScheduler
from dotenv import load_dotenv
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from twilio.rest import Client as TwilioClient

load_dotenv()

# --- Config ---
TWILIO_SID = os.getenv("TWILIO_ACCOUNT_SID", "")
TWILIO_AUTH = os.getenv("TWILIO_AUTH_TOKEN", "")
DB_PATH = Path(os.getenv("RELANCEPRO_DB_PATH", str(Path(__file__).parent / "relancepro.db")))
DISABLE_SCHEDULER = os.getenv("RELANCEPRO_DISABLE_SCHEDULER", "0") == "1"
APP_TITLE = "RelancePro"

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("relancepro")

app = FastAPI(title=APP_TITLE, version="0.2.0")
scheduler = BackgroundScheduler(timezone="UTC")


# --- Helpers ---
def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def dt_to_db(value: datetime) -> str:
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def db_to_dt(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def normalize_phone(raw: str, default_country: str = "FR") -> str:
    if not raw:
        return ""
    raw = raw.strip()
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


def fmt_eur(amount: Optional[float]) -> str:
    if amount is None:
        return "—"
    return f"{amount:,.2f} €".replace(",", " ")


def q(value: Optional[str]) -> str:
    return html.escape(value or "")


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db() -> None:
    conn = get_db()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS artisans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            business_name TEXT,
            phone TEXT,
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

        CREATE INDEX IF NOT EXISTS idx_clients_artisan_phone ON clients(artisan_id, phone_e164);
        CREATE INDEX IF NOT EXISTS idx_relances_status_schedule ON relances(status, scheduled_at);
        CREATE INDEX IF NOT EXISTS idx_messages_conversation_created ON messages(conversation_id, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_sender_numbers_artisan ON sender_numbers(artisan_id, is_active);
        """
    )
    conn.commit()
    conn.close()
    log.info("Database initialized at %s", DB_PATH)


RELANCE_TEMPLATES = {
    1: "Bonjour {client_name}, je reviens vers vous suite au devis envoyé par {artisan_name}. Souhaitez-vous que nous avancions sur votre projet ?",
    2: "Bonjour {client_name}, je me permets une relance concernant votre devis {amount}. Si vous le souhaitez, nous pouvons vous rappeler pour faire le point.",
    3: "Bonjour {client_name}, nous restons disponibles pour votre projet. Si vous souhaitez confirmer le devis, nous pouvons organiser la suite rapidement.",
    4: "Bonjour {client_name}, dernier message concernant votre devis. Si le projet est toujours d'actualité, répondez simplement à ce SMS et nous revenons vers vous."
}

RELANCE_DELAYS = {
    1: timedelta(days=2),
    2: timedelta(days=7),
    3: timedelta(days=14),
    4: timedelta(days=21),
}

POSITIVE_WORDS = ["oui", "ok", "d'accord", "interesse", "intéressé", "confirme", "go", "rendez", "rdv"]
NEGATIVE_WORDS = ["non", "annule", "annulé", "stop", "pas interesse", "pas intéressé"]


class ArtisanCreate(BaseModel):
    name: str = Field(..., min_length=2)
    business_name: Optional[str] = ""
    phone: Optional[str] = ""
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


def record_message(conn: sqlite3.Connection, conversation_id: int, direction: str, from_number: str, to_number: str, body: str,
                   twilio_sid: Optional[str] = None, delivery_status: Optional[str] = None) -> int:
    cursor = conn.execute(
        """
        INSERT INTO messages (conversation_id, direction, from_number, to_number, body, twilio_sid, delivery_status)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (conversation_id, direction, from_number, to_number, body, twilio_sid, delivery_status),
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
        if client_name and client_name != existing["name"]:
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
    now = utcnow()
    for step, delay in RELANCE_DELAYS.items():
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
                dt_to_db(now + delay),
            ),
        )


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
        VALUES (?, ?, ?, ?, ?, 'active', 'manual', ?)
        """,
        (
            artisan_id,
            client["id"],
            sender["id"],
            payload.amount,
            (payload.description or "").strip(),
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
    text = body.lower().strip()
    if any(word in text for word in POSITIVE_WORDS):
        return "positive"
    if any(word in text for word in NEGATIVE_WORDS):
        return "negative"
    return "neutral"


def handle_inbound_reply(from_number: str, to_number: str, body: str, message_sid: Optional[str] = None) -> dict:
    client_phone = normalize_phone(from_number)
    sender_phone = normalize_phone(to_number, default_country="")

    conn = get_db()
    conversation = conn.execute(
        """
        SELECT c.*, q.id AS quote_id, q.status AS quote_status, cl.name AS client_name, cl.phone_e164 AS client_phone,
               a.name AS artisan_name, a.phone AS artisan_phone, sn.phone_e164 AS sender_phone
        FROM conversations c
        JOIN quotes q ON q.id = c.quote_id
        JOIN clients cl ON cl.id = c.client_id
        JOIN artisans a ON a.id = c.artisan_id
        JOIN sender_numbers sn ON sn.id = c.sender_number_id
        WHERE c.status = 'active'
          AND cl.phone_e164 = ?
          AND sn.phone_e164 = ?
        ORDER BY c.id DESC
        LIMIT 1
        """,
        (client_phone, sender_phone),
    ).fetchone()

    if not conversation:
        conn.close()
        log.warning("Inbound SMS unmatched: from=%s to=%s body=%s", client_phone, sender_phone, body[:120])
        return {"matched": False, "reason": "conversation_not_found"}

    record_message(conn, conversation["id"], "inbound", client_phone, sender_phone, body, message_sid, "received")

    reply_type = classify_reply(body)
    quote_status = "replied"
    if reply_type == "positive":
        quote_status = "converted"
    elif reply_type == "negative":
        quote_status = "lost"

    now = dt_to_db(utcnow())
    conn.execute(
        "UPDATE conversations SET last_inbound_at = ?, status = 'closed' WHERE id = ?",
        (now, conversation["id"]),
    )
    conn.execute(
        "UPDATE quotes SET status = ?, last_reply_at = ? WHERE id = ?",
        (quote_status, now, conversation["quote_id"]),
    )
    conn.execute(
        "UPDATE relances SET status = 'cancelled' WHERE conversation_id = ? AND status = 'scheduled'",
        (conversation["id"],),
    )
    conn.commit()
    conn.close()

    return {
        "matched": True,
        "conversation_id": conversation["id"],
        "quote_id": conversation["quote_id"],
        "artisan_name": conversation["artisan_name"],
        "client_name": conversation["client_name"],
        "reply_type": reply_type,
        "quote_status": quote_status,
    }


def process_pending_relances() -> None:
    conn = get_db()
    now = dt_to_db(utcnow())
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
          AND r.scheduled_at <= ?
        ORDER BY r.scheduled_at ASC
        """,
        (now,),
    ).fetchall()

    processed = 0
    for row in pending:
        ok, sid, error = send_sms(row["client_phone"], row["message"], row["sender_phone"])
        status = "sent" if ok else "failed"
        sent_at = now if ok else None
        conn.execute(
            "UPDATE relances SET status = ?, sent_at = ?, error_message = ? WHERE id = ?",
            (status, sent_at, error, row["id"]),
        )
        if ok:
            record_message(conn, row["conversation_id"], "outbound", row["sender_phone"], row["client_phone"], row["message"], sid, status)
            conn.execute(
                "UPDATE conversations SET last_outbound_at = ? WHERE id = ?",
                (now, row["conversation_id"]),
            )
        processed += 1

    conn.commit()
    conn.close()
    if processed:
        log.info("Processed %s relance(s)", processed)


# --- Read models / queries ---
def fetch_artisans(conn: sqlite3.Connection):
    return conn.execute(
        """
        SELECT a.*,
               (SELECT COUNT(*) FROM sender_numbers sn WHERE sn.artisan_id = a.id AND sn.is_active = 1) AS sender_count,
               (SELECT COUNT(*) FROM quotes q WHERE q.artisan_id = a.id) AS quote_count,
               (SELECT COUNT(*) FROM quotes q WHERE q.artisan_id = a.id AND q.status = 'converted') AS converted_count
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

    return artisan, sender_numbers, quotes, replies, stats


# --- UI rendering ---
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
                --success: #0f766e;
                --warn: #b45309;
                --danger: #b91c1c;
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
            .pill {{ display:inline-block; padding: 6px 10px; border-radius: 999px; font-size: 0.82rem; font-weight: 700; }}
            .pill-active {{ background:#dbeafe; color:#1e40af; }}
            .pill-converted {{ background:#dcfce7; color:#166534; }}
            .pill-lost {{ background:#fee2e2; color:#991b1b; }}
            .pill-replied {{ background:#ede9fe; color:#5b21b6; }}
            .pill-closed {{ background:#e2e8f0; color:#334155; }}
            .btn {{ display:inline-flex; align-items:center; justify-content:center; min-height:44px; padding:0 16px; border-radius:12px; border:1px solid transparent; text-decoration:none; cursor:pointer; font-weight:600; }}
            .btn-primary {{ background: linear-gradient(135deg, var(--primary), var(--primary-dark)); color:#fff; }}
            .btn-secondary {{ background:#fff; border-color: var(--line); color: var(--text); }}
            .actions {{ display:flex; gap:12px; flex-wrap:wrap; }}
            form {{ display:grid; gap:12px; }}
            input, select, textarea {{ width:100%; border:1px solid #cbd5e1; border-radius:12px; padding:12px 14px; font:inherit; background:#fff; color:var(--text); }}
            textarea {{ min-height: 110px; resize: vertical; }}
            .small {{ font-size: 0.9rem; color: var(--muted); }}
            .two {{ display:grid; gap:12px; grid-template-columns: repeat(2, minmax(0, 1fr)); }}
            .quote-box {{ border:1px solid var(--line); border-radius:16px; padding:16px; background:#fff; }}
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


def status_pill(status: str) -> str:
    status = (status or "").lower()
    css = {
        "active": "pill-active",
        "converted": "pill-converted",
        "lost": "pill-lost",
        "replied": "pill-replied",
        "closed": "pill-closed",
        "cancelled": "pill-closed",
    }.get(status, "pill-closed")
    return f"<span class='pill {css}'>{q(status)}</span>"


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


# --- Public / Admin UI ---
@app.get("/", response_class=HTMLResponse)
async def home():
    conn = get_db()
    artisans = fetch_artisans(conn)
    conn.close()

    artisan_cards = "".join(
        f"""
        <article class='card'>
            <h3>{q(a['business_name'] or a['name'])}</h3>
            <p class='muted'>{q(a['name'])} · {q(a['metier'] or 'Métier non renseigné')}</p>
            <p class='small'>{a['sender_count']} numéro(x) dédié(s) · {a['quote_count']} devis · {a['converted_count']} converti(s)</p>
            <div class='actions' style='margin-top:14px;'>
                <a class='btn btn-secondary' href='/app/artisans/{a['id']}'>Ouvrir le tableau de bord</a>
                <a class='btn btn-secondary' href='/api/artisans/{a['id']}/quotes'>API devis</a>
            </div>
        </article>
        """
        for a in artisans
    ) or "<article class='card'><p class='muted'>Aucun artisan créé pour l’instant.</p></article>"

    body = f"""
    <div class='topbar'>
        <div>
            <div class='brand'>RelancePro — MVP opérable</div>
            <div class='muted'>Web-first, numéro SMS dédié par artisan, routage des réponses via <span class='code'>(To + From)</span>.</div>
        </div>
        <div class='actions'>
            <a class='btn btn-secondary' href='/docs'>API docs</a>
            <a class='btn btn-primary' href='/app'>Console</a>
        </div>
    </div>

    <div class='grid grid-2'>
        <section class='card'>
            <h2>Créer un artisan</h2>
            <form method='post' action='/app/artisans'>
                <div class='two'>
                    <input name='name' placeholder='Nom du contact' required>
                    <input name='business_name' placeholder='Nom de l’entreprise'>
                </div>
                <div class='two'>
                    <input name='phone' placeholder='Téléphone artisan'>
                    <input name='email' placeholder='Email' type='email'>
                </div>
                <div class='two'>
                    <input name='metier' placeholder='Métier'>
                    <select name='plan'>
                        <option value='solo'>Solo</option>
                        <option value='pro'>Pro</option>
                    </select>
                </div>
                <button class='btn btn-primary' type='submit'>Créer l’artisan</button>
            </form>
        </section>

        <section class='card'>
            <h2>Comment ce MVP gère le cas critique</h2>
            <p>Si deux artisans ont le même client, la réponse n’est pas attribuée via le seul numéro client.</p>
            <p>Elle est attribuée via la paire <span class='code'>client_phone + sender_number</span>.</p>
            <p class='small'>Exemple: le client répond au numéro dédié de l’artisan A → la conversation A est retrouvée. S’il répond au numéro dédié de l’artisan B, la conversation B est retrouvée.</p>
        </section>
    </div>

    <section style='margin-top:24px;'>
        <h2 style='margin-bottom:14px;'>Artisans</h2>
        <div class='grid grid-2'>
            {artisan_cards}
        </div>
    </section>
    """
    return layout("RelancePro", body)


@app.get("/app", response_class=HTMLResponse)
async def app_console():
    return await home()


@app.get("/app/artisans/{artisan_id}", response_class=HTMLResponse)
async def artisan_dashboard(artisan_id: int):
    conn = get_db()
    artisan, sender_numbers, quotes, replies, stats = fetch_artisan_dashboard(conn, artisan_id)
    conn.close()

    sender_options = "".join(
        f"<option value='{sn['id']}'>{q(sn['phone_e164'])} {q('— ' + sn['label'] if sn['label'] else '')}</option>"
        for sn in sender_numbers if sn['is_active']
    )

    quote_rows = "".join(
        f"""
        <tr>
            <td>#{row['id']}</td>
            <td>{q(row['client_name'])}<br><span class='small'>{q(row['client_phone'])}</span></td>
            <td>{fmt_eur(row['amount'])}</td>
            <td>{q(row['sender_phone'])}</td>
            <td>{status_pill(row['status'])}</td>
            <td>{q(row['description'] or '—')}</td>
        </tr>
        """
        for row in quotes
    ) or "<tr><td colspan='6' class='small'>Aucun devis.</td></tr>"

    reply_rows = "".join(
        f"""
        <tr>
            <td>#{row['quote_id']}</td>
            <td>{q(row['client_name'])}<br><span class='small'>{q(row['from_number'])}</span></td>
            <td>{q(row['sender_phone'])}</td>
            <td>{q(row['body'])}</td>
            <td>{status_pill(row['quote_status'])}</td>
        </tr>
        """
        for row in replies
    ) or "<tr><td colspan='5' class='small'>Aucune réponse entrante.</td></tr>"

    sender_rows = "".join(
        f"<tr><td>{q(sn['phone_e164'])}</td><td>{q(sn['label'] or '—')}</td><td>{status_pill('active' if sn['is_active'] else 'closed')}</td></tr>"
        for sn in sender_numbers
    ) or "<tr><td colspan='3' class='small'>Aucun numéro dédié.</td></tr>"

    body = f"""
    <div class='topbar'>
        <div>
            <div class='brand'>{q(artisan['business_name'] or artisan['name'])}</div>
            <div class='muted'>{q(artisan['name'])} · {q(artisan['metier'] or 'Métier non renseigné')} · {q(artisan['phone'] or 'Téléphone non renseigné')}</div>
        </div>
        <div class='actions'>
            <a class='btn btn-secondary' href='/app'>Retour</a>
            <a class='btn btn-secondary' href='/api/artisans/{artisan_id}/quotes'>API devis</a>
            <a class='btn btn-primary' href='/docs'>API docs</a>
        </div>
    </div>

    <div class='grid grid-3'>
        <section class='card'><div class='stat'>{stats['total_quotes'] or 0}</div><div class='muted'>Devis total</div></section>
        <section class='card'><div class='stat'>{stats['active_quotes'] or 0}</div><div class='muted'>Devis actifs</div></section>
        <section class='card'><div class='stat'>{fmt_eur(stats['recovered_revenue'] or 0)}</div><div class='muted'>Montant converti</div></section>
    </div>

    <div class='grid grid-2' style='margin-top:24px;'>
        <section class='card'>
            <h2>Numéro dédié</h2>
            <form method='post' action='/app/artisans/{artisan_id}/sender-numbers'>
                <div class='two'>
                    <input name='phone' placeholder='+33612345678 ou +19896234562' required>
                    <input name='label' placeholder='Label interne (ex: principal)'>
                </div>
                <button class='btn btn-primary' type='submit'>Assigner le numéro</button>
            </form>
            <table style='margin-top:18px;'>
                <thead><tr><th>Numéro</th><th>Label</th><th>Statut</th></tr></thead>
                <tbody>{sender_rows}</tbody>
            </table>
        </section>

        <section class='card'>
            <h2>Créer un devis</h2>
            <form method='post' action='/app/artisans/{artisan_id}/quotes'>
                <div class='two'>
                    <input name='client_name' placeholder='Nom du client' required>
                    <input name='client_phone' placeholder='Téléphone client' required>
                </div>
                <div class='two'>
                    <input name='amount' type='number' step='0.01' placeholder='Montant du devis'>
                    <select name='sender_number_id' {'required' if sender_numbers else ''}>
                        <option value=''>Choisir le numéro dédié</option>
                        {sender_options}
                    </select>
                </div>
                <textarea name='description' placeholder='Description du chantier / devis'></textarea>
                <button class='btn btn-primary' type='submit'>Créer le devis et programmer les relances</button>
            </form>
            <p class='small' style='margin-top:12px;'>Sans numéro dédié assigné, impossible de garantir le bon routage des réponses.</p>
        </section>
    </div>

    <div class='grid grid-2' style='margin-top:24px;'>
        <section class='card'>
            <h2>Devis récents</h2>
            <table>
                <thead><tr><th>ID</th><th>Client</th><th>Montant</th><th>Numéro expéditeur</th><th>Statut</th><th>Description</th></tr></thead>
                <tbody>{quote_rows}</tbody>
            </table>
        </section>
        <section class='card'>
            <h2>Réponses entrantes</h2>
            <table>
                <thead><tr><th>Devis</th><th>Client</th><th>Reçu sur</th><th>Message</th><th>Statut</th></tr></thead>
                <tbody>{reply_rows}</tbody>
            </table>
        </section>
    </div>
    """
    return layout(f"RelancePro — Artisan #{artisan_id}", body)


# --- API ---
@app.post("/api/artisans")
async def create_artisan_api(payload: ArtisanCreate):
    conn = get_db()
    cursor = conn.execute(
        "INSERT INTO artisans (name, business_name, phone, email, metier, plan) VALUES (?, ?, ?, ?, ?, ?)",
        (
            payload.name.strip(),
            (payload.business_name or "").strip(),
            normalize_phone(payload.phone) if payload.phone else "",
            (payload.email or "").strip(),
            (payload.metier or "").strip(),
            payload.plan or "solo",
        ),
    )
    conn.commit()
    artisan = conn.execute("SELECT * FROM artisans WHERE id = ?", (cursor.lastrowid,)).fetchone()
    conn.close()
    return JSONResponse({"status": "ok", "artisan": dict(artisan)})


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


@app.post("/api/leads")
async def create_lead_api(request: Request):
    data = await request.json()
    conn = get_db()
    conn.execute(
        "INSERT INTO leads (name, company, email, phone, metier, volume, message) VALUES (?, ?, ?, ?, ?, ?, ?)",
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
    conn.commit()
    conn.close()
    return JSONResponse({"status": "ok"})


# --- Form endpoints for internal console ---
@app.post("/app/artisans")
async def create_artisan_form(
    name: str = Form(...),
    business_name: str = Form(""),
    phone: str = Form(""),
    email: str = Form(""),
    metier: str = Form(""),
    plan: str = Form("solo"),
):
    payload = ArtisanCreate(name=name, business_name=business_name, phone=phone, email=email, metier=metier, plan=plan)
    resp = await create_artisan_api(payload)
    artisan_id = resp.body.decode()
    # simple re-read to find latest artisan id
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
    )
    await create_quote_api(artisan_id, payload)
    return RedirectResponse(url=f"/app/artisans/{artisan_id}", status_code=303)


# --- Webhooks ---
@app.post("/webhooks/sms/inbound")
async def inbound_sms_webhook(request: Request):
    form = await request.form()
    result = handle_inbound_reply(
        from_number=form.get("From", ""),
        to_number=form.get("To", ""),
        body=form.get("Body", ""),
        message_sid=form.get("MessageSid", ""),
    )
    return JSONResponse(result)


@app.post("/webhooks/twilio/status")
async def twilio_status_webhook(request: Request):
    form = await request.form()
    sid = form.get("MessageSid", "")
    status = form.get("MessageStatus", "")
    conn = get_db()
    conn.execute("UPDATE messages SET delivery_status = ? WHERE twilio_sid = ?", (status, sid))
    conn.commit()
    conn.close()
    return JSONResponse({"status": "ok"})


# --- Utilities ---
@app.post("/api/process-relances")
async def process_relances_now():
    process_pending_relances()
    return JSONResponse({"status": "ok"})


@app.get("/health")
async def health():
    conn = get_db()
    artisan_count = conn.execute("SELECT COUNT(*) AS c FROM artisans").fetchone()["c"]
    quote_count = conn.execute("SELECT COUNT(*) AS c FROM quotes").fetchone()["c"]
    conn.close()
    return {
        "status": "ok",
        "service": APP_TITLE,
        "version": app.version,
        "db_path": str(DB_PATH),
        "artisans": artisan_count,
        "quotes": quote_count,
        "twilio_enabled": bool(TWILIO_SID and TWILIO_AUTH),
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8080)
