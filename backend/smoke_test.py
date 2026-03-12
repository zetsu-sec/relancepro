import os
import tempfile
from pathlib import Path

os.environ["RELANCEPRO_DISABLE_SCHEDULER"] = "1"

tmp_db = Path(tempfile.gettempdir()) / "relancepro-smoke.db"
if tmp_db.exists():
    tmp_db.unlink()
os.environ["RELANCEPRO_DB_PATH"] = str(tmp_db)

from fastapi.testclient import TestClient
import app as relancepro_app
from app import app


async def fake_fetch_media_and_ocr(media_url: str) -> str:
    return "Client: Client Test\nTéléphone: 06 12 34 56 78\nTotal TTC 2400,00 €\nRemplacement chaudière"


relancepro_app.fetch_media_and_ocr = fake_fetch_media_and_ocr
relancepro_app.send_whatsapp = lambda to_number, body, from_number: (True, None, None)
relancepro_app.send_sms = lambda to_number, body, from_number: (True, None, None)


def main():
    client = TestClient(app)

    with client:
        artisan = client.post(
            "/api/artisans",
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
        artisan_id = artisan.json()["artisan"]["id"]

        sender = client.post(
            f"/api/artisans/{artisan_id}/sender-numbers",
            json={"phone": "+19896234562", "label": "principal"},
        )
        assert sender.status_code == 200, sender.text

        intake = client.post(
            "/webhooks/whatsapp/inbound",
            data={
                "From": "whatsapp:+33611223344",
                "To": "whatsapp:+19896234562",
                "Body": "DESC=Remplacement chaudière",
                "NumMedia": "1",
                "MediaUrl0": "https://example.com/devis.jpg",
            },
        )
        assert intake.status_code == 200, intake.text
        assert intake.json()["status"] == "pending_confirmation", intake.text

        confirm = client.post(
            "/webhooks/whatsapp/inbound",
            data={
                "From": "whatsapp:+33611223344",
                "To": "whatsapp:+19896234562",
                "Body": "OK",
                "NumMedia": "0",
            },
        )
        assert confirm.status_code == 200, confirm.text
        assert confirm.json()["status"] == "quote_created", confirm.text
        quote_id = confirm.json()["quote_id"]

        inbound = client.post(
            "/webhooks/sms/inbound",
            data={
                "From": "+33612345678",
                "To": "+19896234562",
                "Body": "Oui c'est bon pour moi",
                "MessageSid": "SM_TEST_001",
            },
        )
        assert inbound.status_code == 200, inbound.text
        assert inbound.json()["matched"] is True, inbound.text
        assert inbound.json()["quote_status"] == "converted", inbound.text

        replies = client.get(f"/api/artisans/{artisan_id}/replies")
        assert replies.status_code == 200, replies.text
        assert len(replies.json()["replies"]) == 1, replies.text

        quotes = client.get(f"/api/artisans/{artisan_id}/quotes")
        assert quotes.status_code == 200, quotes.text
        found = next(q for q in quotes.json()["quotes"] if q["id"] == quote_id)
        assert found["status"] == "converted", quotes.text

        intakes = client.get(f"/api/artisans/{artisan_id}/intakes")
        assert intakes.status_code == 200, intakes.text
        assert intakes.json()["intakes"][0]["status"] == "confirmed", intakes.text

    print("SMOKE TEST OK")


if __name__ == "__main__":
    main()
