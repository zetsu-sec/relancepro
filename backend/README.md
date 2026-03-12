# RelancePro Backend MVP

Backend **web-first côté business, WhatsApp-first côté artisan**.

## Direction produit retenue
L'artisan ne doit presque rien apprendre.

### Flow réel
1. On enregistre l'artisan avec son numéro personnel / WhatsApp.
2. On lui assigne un **numéro dédié** Twilio activé en **WhatsApp + SMS**.
3. Il envoie simplement une **photo ou un PDF du devis** à ce numéro WhatsApp.
4. RelancePro analyse le devis, détecte les infos et lui renvoie un résumé.
5. Il répond juste **OK**.
6. Les relances SMS partent automatiquement depuis **son numéro dédié**.
7. Les réponses client reviennent sur ce même numéro, donc le routage est non ambigu.

## Pourquoi ça résout le cas “2 artisans, même client”
On ne route jamais une réponse uniquement avec le numéro du client.

Le backend retrouve la bonne conversation avec:
- `From = numéro du client`
- `To = numéro dédié de l'artisan`

Donc si deux artisans ont le même client, la réponse n'est pas mélangée.

## Tables principales
- `artisans`
- `sender_numbers`
- `clients` (unicité sur `artisan_id + phone_e164`)
- `quotes`
- `conversations`
- `messages`
- `relances`
- `intake_sessions` (devis WhatsApp en attente de confirmation)
- `leads`

## Ce que fait ce MVP
- création d'artisans
- assignation de numéros dédiés
- réception d'un devis via WhatsApp
- OCR + détection des infos
- confirmation artisan via `OK`
- création du devis et planification automatique des relances
- webhook SMS entrant avec routage via `(To + From)`
- backoffice interne sur `/app`

## Variables d'environnement
- `TWILIO_ACCOUNT_SID`
- `TWILIO_AUTH_TOKEN`
- `RELANCEPRO_DB_PATH` (optionnel)
- `RELANCEPRO_DISABLE_SCHEDULER=1` pour tests

## Run local
```bash
cd backend
py -3 -m pip install -r requirements.txt
py -3 -m uvicorn app:app --reload --port 8080
```

Puis ouvrir:
- `http://localhost:8080/app`
- `http://localhost:8080/docs`
- `http://localhost:8080/health`

## Endpoints utiles
### Admin / API
- `POST /api/artisans`
- `POST /api/artisans/{artisan_id}/sender-numbers`
- `POST /api/artisans/{artisan_id}/quotes`
- `GET /api/artisans/{artisan_id}/quotes`
- `GET /api/artisans/{artisan_id}/replies`
- `GET /api/artisans/{artisan_id}/intakes`

### Webhooks Twilio
- `POST /webhooks/whatsapp/inbound`
- `POST /webhooks/sms/inbound`
- `POST /webhooks/twilio/status`

## Syntaxe de correction WhatsApp
Après analyse, l'artisan peut répondre:
- `OK`
- `CANCEL`
- `NOM=Jean Martin`
- `TEL=0612345678`
- `MONTANT=2450`
- `DESC=Remplacement chaudière`

## Smoke test
```bash
cd backend
py -3 smoke_test.py
```

Le test couvre:
- création artisan
- assignation numéro dédié
- envoi d'un devis via webhook WhatsApp
- confirmation par `OK`
- réponse client SMS sur le bon numéro dédié
- quote finale marquée `converted`
