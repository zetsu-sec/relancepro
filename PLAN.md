# RelancePro — Plan d'Exécution

## Produit retenu
**Flow simplifié, orienté terrain :**
1. L'artisan nous donne son numéro.
2. On lui assigne un **numéro dédié** RelancePro (WhatsApp + SMS).
3. Il envoie une **photo/PDF de devis** à ce numéro sur WhatsApp.
4. Le backend extrait les infos et lui renvoie un résumé.
5. Il répond juste **OK**.
6. Les relances SMS partent automatiquement au client.
7. Si le client répond, la réponse revient sur le **même numéro dédié**.

## Point critique résolu
Deux artisans peuvent avoir le même client.

Le routage ne se fait jamais uniquement sur le numéro client.
Il se fait avec :
- `From = numéro du client`
- `To = numéro dédié de l'artisan`

Donc aucune ambiguïté entre artisan A et artisan B.

## Stack MVP
- **Landing**: Netlify (vitrine + capture leads)
- **Backend**: FastAPI
- **OCR**: Tesseract local (fallback MVP)
- **WhatsApp entrant**: Twilio WhatsApp
- **SMS sortant/entrant**: Twilio SMS
- **DB**: SQLite
- **Backoffice**: dashboard interne léger sur `/app`

## Ce qui est déjà en place
- landing redesignée et déployée
- backend MVP web-first / WhatsApp-first
- création artisan
- assignation numéro dédié
- intake WhatsApp en attente de validation
- confirmation via `OK`
- création devis + scheduling relances
- webhook SMS entrant avec routage `(To + From)`
- smoke test local

## Ce qu'il reste à brancher pour le vrai go-live
1. Activer de vrais numéros Twilio par artisan
2. Vérifier la réception média WhatsApp sur les numéros choisis
3. Durcir l'OCR (devis réels, plusieurs formats)
4. Ajouter notifications / forwarding à l'artisan si besoin
5. Ajouter auth propre au backoffice
6. Mettre en place monitoring / logs d'échec

## V2 éventuelle
- imports PDF plus robustes
- templates de relance par métier
- stats de conversion avancées
- app mobile seulement si le marché la réclame vraiment
