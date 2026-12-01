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