# RelancePro Backend MVP

Backend web-first pour RelancePro.

## Direction produit
- **1 numéro SMS dédié par artisan**
- **web app simple** pour créer les devis et suivre les réponses
- routage entrant par **(To + From)** pour éviter toute ambiguïté si deux artisans ont le même client

## Ce que fait ce MVP
- création d'artisans
- assignation de numéros expéditeurs dédiés
- création manuelle de devis
- planification automatique de 4 relances
- webhook SMS entrant qui rattache la réponse à la bonne conversation
- petit dashboard web interne sur `/app`

## Modèle de données
- `artisans`
- `sender_numbers`
- `clients` (unicité par `artisan_id + phone_e164`)
- `quotes`
- `conversations`
- `messages`
- `relances`
- `leads`

## Variables d'environnement
- `TWILIO_ACCOUNT_SID`
- `TWILIO_AUTH_TOKEN`
- `RELANCEPRO_DB_PATH` (optionnel)
- `RELANCEPRO_DISABLE_SCHEDULER=1` pour tests/smoke

## Run local
```bash
cd backend
pip install -r requirements.txt
uvicorn app:app --reload --port 8080
```

Puis ouvrir:
- `http://localhost:8080/app`
- `http://localhost:8080/docs`
- `http://localhost:8080/health`

## Webhooks Twilio
- inbound replies: `POST /webhooks/sms/inbound`
- delivery status: `POST /webhooks/twilio/status`

## Exemple de flux
1. Créer un artisan
2. Lui assigner un numéro dédié Twilio
3. Créer un devis pour un client
4. Le backend programme les relances
5. Le client répond au numéro dédié
6. Le webhook retrouve la conversation via `(sender_number.To + client_phone.From)`
7. Les relances restantes sont annulées et le devis passe en `replied` / `converted` / `lost`

## Smoke test
```bash
cd backend
python smoke_test.py
```

Ce test vérifie:
- création artisan
- assignation numéro dédié
- création devis
- réponse entrante sur le bon numéro
- statut du devis mis à jour
