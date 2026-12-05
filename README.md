# Kicks Mtaani

Nakuru's go-to spot for basketball merch.

## Structure

- `docs/` — HTML/CSS site & Admin Panel (deployed on GitHub Pages)
- `backend/` — FastAPI API (deployed on Render)

## Local Development

Start both frontend and backend servers with one command.

**Linux / macOS**

```bash
./start.sh
```

**Windows** (PowerShell, with Docker Desktop running)

```powershell
.\start-dev.ps1
```

If PowerShell blocks the script, run:

```powershell
powershell -ExecutionPolicy Bypass -File .\start-dev.ps1
```

- **Storefront:** http://127.0.0.1:5500
- **Admin Panel:** http://127.0.0.1:5500/admin.html
- **API Docs:** http://127.0.0.1:8001/docs

Database schema is managed by Alembic. Both start scripts apply pending migrations before starting the backend.

**Linux / macOS**

```bash
cd backend
venv/bin/python -m alembic upgrade head   # apply migrations
venv/bin/python -m alembic current        # show DB revision
```

**Windows**

```powershell
cd backend
.\venv\Scripts\python.exe -m alembic upgrade head   # apply migrations
.\venv\Scripts\python.exe -m alembic current        # show DB revision
```

## Live Links

- Frontend: https://kariuki14.github.io/Kicks-Mtaani/
- API: https://kicks-mtaani-api.onrender.com

## Orders and manual M-Pesa

Checkout creates a pending order and reserves its inventory. Customers are sent to WhatsApp with the order number and payment instructions. Payment is manual: staff must verify the M-Pesa confirmation in the business statement before selecting **Confirm M-Pesa** in the admin Orders panel. Mark the order fulfilled only after delivery or pickup; cancelling an unpaid order restores its stock.

Configure public payment details in the backend environment (`MPESA_PAYBILL` or `MPESA_TILL_NUMBER`, plus optional `MPESA_ACCOUNT_NAME`). If no destination is configured, customers are asked to confirm the current details through WhatsApp. The app does not verify M-Pesa payments automatically.

## Health and request tracing

- `GET /api/health/live` checks that the API process is responding.
- `GET /api/health/ready` checks API and database readiness; `/api/health` remains an alias.
- API responses include an `X-Request-ID`. Backend logs include the request ID, method, path, status, and duration so an issue can be correlated without logging request bodies or customer details.
