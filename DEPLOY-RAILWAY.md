# Octopus V1 → GitHub → Railway

Deploy this folder so the **new** market-ready V1 (search, multi-supplier, cases) replaces the old pilot on Railway.

## Files that must be in the repo

```
octopus-mvp/
  app.py
  requirements.txt
  Procfile
  railway.toml
  templates/
    (all .html files — 13 templates)
```

Do **not** upload `__pycache__`, `*.db`, or local secrets.

---

## 1. Put code on GitHub

### Easiest: upload in the browser

1. Open https://github.com/new  
2. Repository name: `octopus-mvp` (or reuse your existing repo)  
3. Private is fine  
4. **Create repository** (skip README if you will upload files)  
5. On the empty repo: **Add file → Upload files**  
6. From this project’s `octopus-mvp` folder, upload:
   - `app.py`
   - `requirements.txt`
   - `Procfile`
   - `railway.toml`
   - entire `templates/` folder (every HTML file under `templates/`)
7. Commit message e.g. `Octopus V1 market-ready` → **Commit changes**

### Or: GitHub Desktop / CLI

Point the tool at the `octopus-mvp` folder and push to the remote.

---

## 2. Connect / redeploy on Railway

If the service already exists (previous pilot URL):

1. Railway dashboard → your Octopus project/service  
2. **Settings → Source** → connect the GitHub repo (or re-link if already connected)  
3. Ensure the **root directory** is the repo root (where `app.py` lives)  
4. **Deploy** / wait for the new build from the latest commit  

If creating fresh:

1. https://railway.app → New Project → **Deploy from GitHub repo**  
2. Select `octopus-mvp`  
3. Railway detects Python / uses `Procfile` + `railway.toml`  
4. After first deploy, set variables (below)

---

## 3. Environment variables (Railway → Variables)

| Variable | Value | Notes |
|----------|--------|--------|
| `OCTOPUS_SECRET` | long random string | Session security (required in production) |
| `OCTOPUS_DB` | `/data/octopus.db` | Only if you attach a **volume** at `/data` |
| `OCTOPUS_PRODUCTION` | `1` | Optional; marks production mode |

**Persistent DB (recommended):**  
Add a volume mounted at `/data`, then set `OCTOPUS_DB=/data/octopus.db`.  
Without a volume, SQLite resets on every redeploy.

Generate a secret e.g.:

```bash
python3 -c "import secrets; print(secrets.token_hex(32))"
```

---

## 4. Demo logins (after deploy)

Password for all: **`demo1234`**

| Role | Email |
|------|--------|
| Theatre-in-charge (AAR) | `theatre.lead@aar.demo` |
| Theatre staff | `theatre@aar.demo` |
| Orthopharm | `supplier@orthopharm.demo` |
| InnovaMed | `supplier@innovamed.demo` |
| Super admin | `admin@octopus.demo` |

---

## 5. Smoke-test after go-live

1. Login as `theatre.lead@aar.demo`  
2. **New request** → search implants → add kit + another supplier line → **Send to suppliers**  
3. Login as `supplier@orthopharm.demo` → Accept → Deliver  
4. Back as theatre lead → **Confirm actual usage**  
5. Supplier → Generate invoice (5% fee visible)  
6. Admin → Catalog / platform invoices  

---

## Start command (already in Procfile)

```
web: gunicorn -b 0.0.0.0:$PORT app:app
```

No extra build step required.
