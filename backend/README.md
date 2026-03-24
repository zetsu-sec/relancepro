# RelancePro Backend MVP

Backend **web-first** pour le suivi de devis artisan.

## Direction produit (post-Twilio)

Twilio a été abandonné (bundle FR réglementaire rejeté, jamais approuvé).
Le produit pivote vers :
- **Import web** pour la saisie de devis (photo/PDF via navigateur)
- **SMS sortants** via un fournisseur FR (OVH SMS, Brevo, ou équivalent) avec expéditeur partagé "RelancePro"
- **Pas de numéro dédié par artisan** en V1 — un seul expéditeur partagé
- **Pas de WhatsApp** en V1 — déféré à V2 (Meta Cloud API direct)

Voir `reviews/01-architecture.md` et `reviews/05-execution-plan.md` pour le plan complet.

### Flow V1
1. L'artisan s'inscrit et paye via Stripe.
2. Il accède au **tableau de bord web** (mobile-friendly).
3. Il **importe un devis** (photo/PDF) ou saisit les infos manuellement.
4. RelancePro extrait les infos (OCR/Vision), l'artisan confirme.
5. Les **SMS de relance partent automatiquement** depuis l'expéditeur RelancePro.
6. Si le client répond, l'artisan est notifié par email.
7. Le tableau de bord affiche tous les devis, statuts et conversions.

## Hardening MVP
- **Basic Auth obligatoire** sur `/`, `/app`, `/docs`, `/openapi.json` et les routes admin protégées sous `/api/artisans*` + `/api/process-relances`.
- `/health` est volontairement minimal et ne révèle plus le chemin DB ni des compteurs internes.
- `classify_reply()` évite les faux positifs évidents (`pas ok`, `pas intéressé`, etc.).
- Garde-fou simple contre les doubles envois: une relance est d'abord claimée en `processing`, puis annulée si un SMS identique a déjà été enregistré.

## Tables principales
- `artisans`
- `sender_numbers`
- `clients` (unicité sur `artisan_id + phone_e164`)
- `quotes`
- `conversations`
- `messages`
- `relances`
- `intake_sessions` (devis en attente de confirmation)
- `leads`
- `customers` (Stripe)

## Ce que fait ce MVP
- création d'artisans
- import de devis via le dashboard web
- OCR + détection des infos
- confirmation artisan via le dashboard
- création du devis et planification automatique des relances
- envoi de SMS sortants (transport à brancher : OVH/Brevo)
- backoffice interne sur `/app`

## Variables d'environnement
- `RELANCEPRO_ADMIN_USERNAME`
- `RELANCEPRO_ADMIN_PASSWORD`
- `OPENAI_API_KEY`
- `OPENAI_VISION_MODEL`
- `RELANCEPRO_DB_PATH` (optionnel)
- `RELANCEPRO_DISABLE_SCHEDULER=1` pour tests
- `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`, `STRIPE_PRICE_ID_SOLO`, `STRIPE_PRICE_ID_PRO`
- SMS provider vars (OVH_APPLICATION_KEY, etc.) — see `.env.example`

## Run local
```bash
cd backend
py -3 -m pip install -r requirements.txt
py -3 -m uvicorn app:app --reload --port 8080
```

Puis ouvrir:
- `http://localhost:8080/app` (Basic Auth requis)
- `http://localhost:8080/docs` (Basic Auth requis)
- `http://localhost:8080/health`

### Exemple Basic Auth
```bash
curl -u admin:change-me-now http://localhost:8080/app
curl -u admin:change-me-now http://localhost:8080/api/artisans/1/quotes
```

## Endpoints utiles
### Admin / API protégés
- `POST /api/artisans`
- `POST /api/artisans/{artisan_id}/sender-numbers`
- `POST /api/artisans/{artisan_id}/quotes`
- `GET /api/artisans/{artisan_id}/quotes`
- `GET /api/artisans/{artisan_id}/replies`
- `GET /api/artisans/{artisan_id}/intakes`
- `POST /api/process-relances`

### Public / non protégés par Basic Auth
- `POST /api/leads`
- `GET /health`

### Webhooks (legacy Twilio — à remplacer par poller OVH)
- `POST /webhooks/whatsapp/inbound` — legacy, non fonctionnel
- `POST /webhooks/sms/inbound` — legacy, non fonctionnel
- `POST /webhooks/twilio/status` — legacy, non fonctionnel

## Smoke test
```bash
cd backend
py -3 smoke_test.py
```

Le test couvre:
- rejet d'un accès API sans Basic Auth
- création artisan + numéro dédié avec auth
- envoi d'un devis via webhook (test mode)
- confirmation artisan
- réponse client SMS négative (`pas ok`) correctement classée en `lost`
- accès docs/openapi avec Basic Auth
- `/health` minimal
