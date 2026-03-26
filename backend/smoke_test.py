import base64
import os
import smtplib
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient
from twilio.request_validator import RequestValidator

os.environ["RELANCEPRO_DISABLE_SCHEDULER"] = "1"
os.environ["RELANCEPRO_ADMIN_USERNAME"] = "admin"
os.environ["RELANCEPRO_ADMIN_PASSWORD"] = "secret-demo"
os.environ["TWILIO_ACCOUNT_SID"] = "AC_TEST"
os.environ["TWILIO_AUTH_TOKEN"] = "twilio-test-token"

tmp_db = Path(tempfile.gettempdir()) / "relancepro-smoke.db"
if tmp_db.exists():
    tmp_db.unlink()
os.environ["RELANCEPRO_DB_PATH"] = str(tmp_db)

import app as relancepro_app
from app import app


async def fake_fetch_media_and_extract(media_url: str) -> dict:
    return {
        "client_name": "Client Test",
        "client_phone": "+33612345678",
        "amount": 2400.00,
        "description": "Remplacement chaudière",
        "raw": "Client Test 06 12 34 56 78 Total TTC 2400,00 €",
        "confidence": 0.99,
    }


async def fake_extract_devis_info_openai(image_bytes: bytes, mime_type: str = "image/jpeg") -> dict:
    return {
        "client_name": "Client Upload",
        "client_phone": "+33698765432",
        "amount": 3500.00,
        "description": "Rénovation salle de bain",
        "raw": "Client Upload 06 98 76 54 32 Total TTC 3500,00 €",
        "confidence": 0.95,
    }


sent_whatsapp = []
sent_sms = []

relancepro_app.fetch_media_and_extract = fake_fetch_media_and_extract
relancepro_app.extract_devis_info_openai = fake_extract_devis_info_openai
relancepro_app.send_whatsapp = lambda to_number, body, from_number: sent_whatsapp.append((to_number, body, from_number)) or (True, None, None)
relancepro_app.send_sms = lambda to_number, body, from_number: sent_sms.append((to_number, body, from_number)) or (True, "SM_OUT_001", "queued")


def admin_headers() -> dict[str, str]:
    token = base64.b64encode(b"admin:secret-demo").decode("ascii")
    return {"Authorization": f"Basic {token}"}


def twilio_headers(client: TestClient, path: str, data: dict[str, str]) -> dict[str, str]:
    validator = RequestValidator(os.environ["TWILIO_AUTH_TOKEN"])
    url = str(client.base_url).rstrip("/") + path
    signature = validator.compute_signature(url, data)
    return {"X-Twilio-Signature": signature}


def main():
    client = TestClient(app)

    with client:
        # --- Basic auth check ---
        unauthorized = client.post(
            "/api/artisans",
            json={
                "name": "NoAuth",
                "business_name": "NoAuth",
                "phone": "0611223344",
            },
        )
        assert unauthorized.status_code == 401, unauthorized.text

        # --- Create artisan ---
        artisan = client.post(
            "/api/artisans",
            headers=admin_headers(),
            json={
                "name": "Alexandre",
                "business_name": "Zetsu Plomberie",
                "phone": "0611223344",
                "whatsapp_phone": "0611223344",
                "email": "alex@example.com",
                "metier": "Plombier",
                "plan": "solo",
            },
        )
        assert artisan.status_code == 200, artisan.text
        artisan_data = artisan.json()
        artisan_id = artisan_data["artisan"]["id"]
        # Verify portal_token and portal_url are generated
        assert "portal_url" in artisan_data, f"Missing portal_url: {artisan_data}"
        portal_token = artisan_data["artisan"]["portal_token"]
        assert portal_token and len(portal_token) > 10, f"Invalid portal_token: {portal_token}"

        # --- Assign sender number ---
        sender = client.post(
            f"/api/artisans/{artisan_id}/sender-numbers",
            headers=admin_headers(),
            json={"phone": "+19896234562", "label": "principal"},
        )
        assert sender.status_code == 200, sender.text

        # --- Lead capture ---
        lead = client.post(
            "/api/leads",
            json={
                "name": "Jean Dupont",
                "company": "Dupont Plomberie",
                "email": "jean@dupont.fr",
                "phone": "0612345678",
                "metier": "Plomberie",
                "volume": "11 à 30",
                "message": "Je veux tester.",
            },
        )
        assert lead.status_code in (200, 502), lead.text  # 502 if Gmail not configured

        leads_page = client.get("/app/leads", headers=admin_headers())
        assert leads_page.status_code == 200, leads_page.text
        assert "Dupont Plomberie" in leads_page.text, leads_page.text

        # --- WhatsApp intake flow (still works) ---
        bad_webhook = client.post(
            "/webhooks/sms/inbound",
            data={
                "From": "+33612345678",
                "To": "+19896234562",
                "Body": "OK",
                "MessageSid": "SM_BAD_001",
            },
        )
        assert bad_webhook.status_code == 403, bad_webhook.text

        intake_payload = {
            "From": "whatsapp:+33611223344",
            "To": "whatsapp:+19896234562",
            "Body": "DESC=Remplacement chaudière",
            "NumMedia": "1",
            "MediaUrl0": "https://example.com/devis.jpg",
        }
        intake = client.post(
            "/webhooks/whatsapp/inbound",
            headers=twilio_headers(client, "/webhooks/whatsapp/inbound", intake_payload),
            data=intake_payload,
        )
        assert intake.status_code == 200, intake.text
        assert intake.headers["X-RelancePro-Twilio-Validation"] == "validated", intake.headers

        intakes = client.get(f"/api/artisans/{artisan_id}/intakes", headers=admin_headers())
        assert intakes.status_code == 200, intakes.text
        assert intakes.json()["intakes"][0]["status"] == "pending_confirmation", intakes.text

        confirm_payload = {
            "From": "whatsapp:+33611223344",
            "To": "whatsapp:+19896234562",
            "Body": "OK",
            "NumMedia": "0",
        }
        confirm = client.post(
            "/webhooks/whatsapp/inbound",
            headers=twilio_headers(client, "/webhooks/whatsapp/inbound", confirm_payload),
            data=confirm_payload,
        )
        assert confirm.status_code == 200, confirm.text

        quotes = client.get(f"/api/artisans/{artisan_id}/quotes", headers=admin_headers())
        assert quotes.status_code == 200, quotes.text
        assert len(quotes.json()["quotes"]) == 1, quotes.text
        quote_id = quotes.json()["quotes"][0]["id"]
        assert quotes.json()["quotes"][0]["status"] == "active", quotes.text

        # --- SMS reply (negative) ---
        inbound_payload = {
            "From": "+33612345678",
            "To": "+19896234562",
            "Body": "pas ok pour moi",
            "MessageSid": "SM_TEST_001",
        }
        inbound = client.post(
            "/webhooks/sms/inbound",
            headers=twilio_headers(client, "/webhooks/sms/inbound", inbound_payload),
            data=inbound_payload,
        )
        assert inbound.status_code == 200, inbound.text
        assert inbound.headers["X-RelancePro-Twilio-Validation"] == "validated", inbound.headers

        replies = client.get(f"/api/artisans/{artisan_id}/replies", headers=admin_headers())
        assert replies.status_code == 200, replies.text
        assert len(replies.json()["replies"]) == 1, replies.text
        assert replies.json()["replies"][0]["body"] == "pas ok pour moi", replies.text

        quotes_after_reply = client.get(f"/api/artisans/{artisan_id}/quotes", headers=admin_headers())
        found = next(q for q in quotes_after_reply.json()["quotes"] if q["id"] == quote_id)
        assert found["status"] == "lost", quotes_after_reply.text

        intakes_after_confirm = client.get(f"/api/artisans/{artisan_id}/intakes", headers=admin_headers())
        assert intakes_after_confirm.json()["intakes"][0]["status"] == "confirmed", intakes_after_confirm.text

        # --- Follow-up reply (should still match, not become unmatched) ---
        followup_payload = {
            "From": "+33612345678",
            "To": "+19896234562",
            "Body": "en fait je réfléchis encore",
            "MessageSid": "SM_TEST_002",
        }
        followup = client.post(
            "/webhooks/sms/inbound",
            headers=twilio_headers(client, "/webhooks/sms/inbound", followup_payload),
            data=followup_payload,
        )
        assert followup.status_code == 200, followup.text
        assert followup.headers["X-RelancePro-Twilio-Validation"] == "validated", followup.headers

        replies_after_followup = client.get(f"/api/artisans/{artisan_id}/replies", headers=admin_headers())
        assert len(replies_after_followup.json()["replies"]) == 2, \
            f"Follow-up reply should be recorded (expected 2, got {len(replies_after_followup.json()['replies'])})"

        # Quote status should remain 'lost' (not re-classified on follow-up)
        quotes_after_followup = client.get(f"/api/artisans/{artisan_id}/quotes", headers=admin_headers())
        found_after = next(q for q in quotes_after_followup.json()["quotes"] if q["id"] == quote_id)
        assert found_after["status"] == "lost", \
            f"Quote status should remain 'lost' after follow-up, got '{found_after['status']}'"

        # --- Process relances (should be empty since quote is lost) ---
        process_relances = client.post("/api/process-relances", headers=admin_headers())
        assert process_relances.status_code == 200, process_relances.text

        # --- STOP / opt-out ---
        stop_payload = {
            "From": "+33612345678",
            "To": "+19896234562",
            "Body": "STOP",
            "MessageSid": "SM_STOP_001",
        }
        stop_resp = client.post(
            "/webhooks/sms/inbound",
            headers=twilio_headers(client, "/webhooks/sms/inbound", stop_payload),
            data=stop_payload,
        )
        assert stop_resp.status_code == 200, stop_resp.text

        # --- Portal tests ---
        # Access portal dashboard
        portal_dash = client.get(f"/my/{portal_token}")
        assert portal_dash.status_code == 200, f"Portal dashboard failed: {portal_dash.status_code}"
        assert "Bonjour Alexandre" in portal_dash.text, portal_dash.text[:500]
        assert "Zetsu Plomberie" in portal_dash.text, portal_dash.text[:500]

        # Invalid token
        bad_portal = client.get("/my/invalid-token-xyz")
        assert bad_portal.status_code == 200  # Returns HTML error page, not 403
        assert "invalide" in bad_portal.text.lower(), bad_portal.text[:300]

        # Upload page
        upload_page = client.get(f"/my/{portal_token}/upload")
        assert upload_page.status_code == 200, upload_page.text[:300]
        assert "Nouveau devis" in upload_page.text, upload_page.text[:500]

        # Upload a devis file
        fake_image = b"\xff\xd8\xff\xe0" + b"\x00" * 100  # minimal JPEG-like bytes
        upload_resp = client.post(
            f"/my/{portal_token}/upload",
            files={"devis_file": ("test_devis.jpg", fake_image, "image/jpeg")},
        )
        assert upload_resp.status_code == 200, upload_resp.text[:500]
        assert "Client Upload" in upload_resp.text, upload_resp.text[:500]
        assert "3500" in upload_resp.text or "3 500" in upload_resp.text, upload_resp.text[:500]

        # Find the intake ID from the page
        import re
        intake_match = re.search(r'/my/[^/]+/intake/(\d+)/confirm', upload_resp.text)
        assert intake_match, f"Could not find intake confirm URL in upload response"
        web_intake_id = intake_match.group(1)

        # Confirm the web intake
        confirm_resp = client.post(
            f"/my/{portal_token}/intake/{web_intake_id}/confirm",
            data={
                "client_name": "Client Upload Corrigé",
                "client_phone": "0698765432",
                "amount": "3500",
                "description": "Rénovation sdb corrigée",
            },
        )
        assert confirm_resp.status_code == 200, confirm_resp.text[:500]
        assert "créé avec succès" in confirm_resp.text or "créé" in confirm_resp.text, confirm_resp.text[:500]

        # Verify new quote exists
        quotes_after_web = client.get(f"/api/artisans/{artisan_id}/quotes", headers=admin_headers())
        web_quotes = [q for q in quotes_after_web.json()["quotes"] if q.get("source") == "whatsapp" or "web" in (q.get("source") or "")]
        assert len(quotes_after_web.json()["quotes"]) >= 2, f"Expected at least 2 quotes: {quotes_after_web.json()}"

        # Manual quote from portal
        manual_resp = client.post(
            f"/my/{portal_token}/quote/manual",
            data={
                "client_name": "Client Manuel",
                "client_phone": "0677889900",
                "amount": "1200",
                "description": "Devis test manuel",
            },
        )
        assert manual_resp.status_code == 200, manual_resp.text[:500]
        assert "créé" in manual_resp.text, manual_resp.text[:500]

        # Check 3 quotes now
        quotes_final = client.get(f"/api/artisans/{artisan_id}/quotes", headers=admin_headers())
        assert len(quotes_final.json()["quotes"]) == 3, f"Expected 3 quotes: {quotes_final.json()}"

        # --- Generate portal token API ---
        token_resp = client.post(
            f"/api/artisans/{artisan_id}/portal-token",
            headers=admin_headers(),
        )
        assert token_resp.status_code == 200, token_resp.text
        new_token = token_resp.json()["portal_token"]
        assert new_token != portal_token, "Token should be different"
        # Old token should no longer work
        old_portal = client.get(f"/my/{portal_token}")
        assert "invalide" in old_portal.text.lower(), "Old token should be invalid"
        # New token works
        new_portal = client.get(f"/my/{new_token}")
        assert "Bonjour Alexandre" in new_portal.text, new_portal.text[:500]

        # --- Health ---
        health = client.get("/health")
        assert health.status_code == 200, health.text
        health_json = health.json()
        assert health_json == {
            "status": "ok",
            "service": "RelancePro",
            "version": relancepro_app.app.version,
        }, health.text

        # --- Docs ---
        docs = client.get("/docs", headers=admin_headers())
        assert docs.status_code == 200, docs.text
        openapi = client.get("/openapi.json", headers=admin_headers())
        assert openapi.status_code == 200, openapi.text

        # --- Status webhook without auth ---
        original_auth = relancepro_app.TWILIO_AUTH
        relancepro_app.TWILIO_AUTH = ""
        status_without_auth = client.post(
            "/webhooks/twilio/status",
            data={"MessageSid": "SM_TEST_001", "MessageStatus": "delivered"},
        )
        relancepro_app.TWILIO_AUTH = original_auth
        assert status_without_auth.status_code == 200, status_without_auth.text
        assert status_without_auth.headers["X-RelancePro-Twilio-Validation"] == "skipped-no-auth-token", status_without_auth.headers

        # --- WhatsApp-first onboarding email content test ---
        from app import send_onboarding_email
        from unittest.mock import patch, MagicMock

        captured_emails = []

        def capture_email(*args, **kwargs):
            """Capture emails instead of sending via SMTP."""
            pass

        # Patch GMAIL creds and smtplib to capture the email content
        with patch.dict(os.environ, {"GMAIL_ADDRESS": "test@test.com", "GMAIL_APP_PASSWORD": "fake"}):
            # Reload the env vars
            import app as app_module
            old_gmail = app_module.GMAIL_ADDRESS
            old_gmail_pw = app_module.GMAIL_APP_PASSWORD
            app_module.GMAIL_ADDRESS = "test@test.com"
            app_module.GMAIL_APP_PASSWORD = "fake"

            captured_msg = None
            original_smtp = smtplib.SMTP_SSL

            class FakeSMTP:
                def __init__(self, *a, **kw):
                    pass
                def __enter__(self):
                    return self
                def __exit__(self, *a):
                    pass
                def login(self, *a):
                    pass
                def send_message(self, msg):
                    nonlocal captured_msg
                    captured_msg = msg

            smtplib.SMTP_SSL = FakeSMTP
            try:
                send_onboarding_email(
                    recipient_email="artisan@test.com",
                    recipient_name="Jean Plombier",
                    portal_url="https://relancepro.app/my/test-token-123",
                    assigned_phone="+33612345678",
                )
            finally:
                smtplib.SMTP_SSL = original_smtp
                app_module.GMAIL_ADDRESS = old_gmail
                app_module.GMAIL_APP_PASSWORD = old_gmail_pw

            assert captured_msg is not None, "Onboarding email was not captured"
            email_body = captured_msg.get_content()
            email_subject = captured_msg["Subject"]

            # Verify WhatsApp-first content in email
            assert "WhatsApp" in email_subject, f"Subject should mention WhatsApp: {email_subject}"
            assert "wa.me/33612345678" in email_body, f"Should contain wa.me link: {email_body[:500]}"
            assert "+33612345678" in email_body, f"Should contain phone number: {email_body[:500]}"
            assert "ÉTAPE 1" in email_body, f"Should have step 1 WhatsApp instruction: {email_body[:500]}"
            assert "optionnel" in email_body.lower(), f"Portal should be marked as optional: {email_body}"
            assert "Envoyez votre devis par WhatsApp" in email_body, f"WhatsApp-first instruction missing: {email_body[:500]}"

        # --- Portal WhatsApp CTA test ---
        # Get the current portal (using new token from earlier)
        portal_html = client.get(f"/my/{new_token}").text
        assert "wa.me/" in portal_html, f"Portal should contain wa.me link: {portal_html[:1000]}"
        assert "Ouvrir WhatsApp" in portal_html, f"Portal should have WhatsApp button: {portal_html[:1000]}"
        assert "Envoyez vos devis par WhatsApp" in portal_html, f"Portal should have WhatsApp CTA: {portal_html[:1000]}"

        # Upload page should show WhatsApp as recommended
        upload_html = client.get(f"/my/{new_token}/upload").text
        assert "Méthode recommandée" in upload_html, f"Upload page should recommend WhatsApp: {upload_html[:1000]}"
        assert "Alternative" in upload_html, f"Upload should be positioned as alternative: {upload_html[:1000]}"

    print("SMOKE TEST OK — all tests passed (portal, upload, manual, STOP, WhatsApp flow, WhatsApp-first onboarding)")


if __name__ == "__main__":
    main()
