# RelancePro Backend Operations

## Auto-restart hardening

The backend is now protected by two local watchdog layers on this Windows host:

1. `run_backend.bat`
   - loops forever
   - starts `uvicorn app:app --host 0.0.0.0 --port 8080`
   - if the process exits, waits 5 seconds and restarts
   - logs to `logs/backend-runner.log`

2. `ensure_backend.ps1`
   - checks `http://127.0.0.1:8080/health`
   - if unhealthy and no runner process exists, starts `run_backend.bat`
   - logs to `logs/backend-watchdog.log`

## Scheduled tasks

Expected Windows scheduled tasks:

- `RelancePro Backend Runner`
  - trigger: at startup
  - action: launch `run_backend.bat`

- `RelancePro Backend Watchdog`
  - trigger: every 5 minutes
  - action: run `ensure_backend.ps1`

- `RelancePro Phone Stock Watchdog`
  - trigger: every hour
  - action: run `manage_phone_stock.py --min-spare 5 --max-buy 5 --country FR --address-sid <FR address sid> --bundle-sid <FR bundle sid>`
  - goal: keep at least 5 real French Twilio numbers unassigned in reserve
  - current FR address sid: `ADa0e4add3e5a1e79d56fa537e7275326d`
  - current FR bundle sid: `BU018bd496fe8e2670ca98b52d3500155c`
  - current bundle status: `pending-review` (resubmitted on 2026-03-24 after legal identity footer was deployed on `https://relancepro.app`)
  - note: purchases stay blocked until bundle status becomes `twilio-approved`

## Manual commands

Start manually:

```powershell
cd C:\Users\Administrator\.openclaw\workspace\relancepro\backend
cmd /c run_backend.bat
```

Run watchdog manually:

```powershell
powershell -ExecutionPolicy Bypass -File C:\Users\Administrator\.openclaw\workspace\relancepro\backend\ensure_backend.ps1
```

Run phone stock manager manually:

```powershell
cd C:\Users\Administrator\.openclaw\workspace\relancepro\backend
py -3 manage_phone_stock.py --min-spare 5 --max-buy 5
```

Dry run:

```powershell
cd C:\Users\Administrator\.openclaw\workspace\relancepro\backend
py -3 manage_phone_stock.py --dry-run --min-spare 5 --max-buy 5
```

Health check:

```powershell
Invoke-WebRequest http://127.0.0.1:8080/health -UseBasicParsing
```

## Logs

- `logs/backend-runner.log`
- `logs/backend-watchdog.log`

## Failure mode covered

If the backend dies, the runner loop restarts it.
If the machine reboots and nothing is listening on 8080, the startup task and watchdog bring it back.
