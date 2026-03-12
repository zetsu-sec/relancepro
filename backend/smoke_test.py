import os
import tempfile
from pathlib import Path

os.environ["RELANCEPRO_DISABLE_SCHEDULER"] = "1"

tmp_db = Path(tempfile.gettempdir()) / "relancepro-smoke.db"
if tmp_db.exists():
    tmp_db.unlink()
os.environ["RELANCEPRO_DB_PATH"] = str(tmp_db)

from fastapi.testclient import TestClient
from app import app


def main():
    client = TestClient(app)

    with client:
        artisan = client.post(
            "/api/artisans",
            json={
                "name": "Alexandre",
                "business_name": "Zetsu Plomberie",
                "phone": "0611223344",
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

        quote = client.post(
            f"/api/artisans/{artisan_id}/quotes",
            json={
                "client_name": "Client Test",
                "client_phone": "0612345678",
                "amount": 2400,
                "description": "Remplacement chaudière",
            },
        )
        assert quote.status_code == 200, quote.text
        quote_id = quote.json()["quote"]["id"]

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

    print("SMOKE TEST OK")


if __name__ == "__main__":
    main()
