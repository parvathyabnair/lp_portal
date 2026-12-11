# CANNA LP Portal — UAT Deployment Guide (`10.10.42.12`)

This repository includes both a **Docker Compose + Nginx** stack (matching the infrastructure architecture) and **bare-metal systemd + Nginx** unit files.

---

## Option A: Docker Compose + Nginx (Recommended)

### 1. First-Time Setup on `10.10.42.12`

1. Install Docker Engine & Docker Compose plugin (`docker compose version`), plus `git`.
2. Ensure the SSH public key of your deployer / CI key is authorized for the UAT Linux user:
   ```bash
   mkdir -p ~/.ssh && chmod 700 ~/.ssh
   # Append your public key to ~/.ssh/authorized_keys
   chmod 600 ~/.ssh/authorized_keys
   ```
3. Clone the repository on `10.10.42.12`:
   ```bash
   sudo mkdir -p /opt/lp-portal
   sudo chown -R "$USER":"$USER" /opt/lp-portal
   git clone -b dev git@gitlab.canna.lan:calin/lp-portal.git /opt/lp-portal
   cd /opt/lp-portal
   ```
4. Create `.env` from `.env.uat.example` and replace placeholders:
   ```bash
   cp .env.uat.example .env
   python3 -c 'import secrets; print(secrets.token_hex(32))'  # use for DJANGO_SECRET_KEY
   ```
   Update `DJANGO_SECRET_KEY`, `DB_PASSWORD`, and (if HTTPS/domain is used) `DJANGO_ALLOWED_HOSTS` & `DJANGO_CSRF_TRUSTED_ORIGINS`.
5. Build and start PostgreSQL, Gunicorn (`web`), and Nginx (`nginx`):
   ```bash
   docker compose up -d --build
   ```
   Container startup automatically waits for PostgreSQL, applies migrations, and runs `collectstatic`.
6. Seed initial roles/DocumentTypes/countries and create the first superuser:
   ```bash
   docker compose exec web python manage.py seed_portal
   docker compose exec web python manage.py createsuperuser
   ```
7. Verify health:
   ```bash
   curl -fsS http://10.10.42.12/healthz/
   ```

### 2. Subsequent UAT Updates

```bash
cd /opt/lp-portal
git pull --ff-only origin dev
docker compose up -d --build
```

### 3. GitLab CI/CD Automated Deploy (`deploy_uat`)

In GitLab (**Settings -> CI/CD -> Variables**), configure:
- `UAT_HOST`: `10.10.42.12` (defaults to `10.10.42.12` in `.gitlab-ci.yml`)
- `UAT_USER`: SSH username on `10.10.42.12`
- `UAT_APP_DIR`: `/opt/lp-portal` (defaults to `/opt/lp-portal`)
- `UAT_SSH_PRIVATE_KEY`: private SSH key matching an authorized key on `10.10.42.12` (masked/file-protected as appropriate)

Pipelines on `dev` / `main` run `test_django` automatically and expose a manual `deploy_uat` trigger.

---

## Option B: Direct Host Install (systemd + Nginx)

Reference files are provided at:
- `deploy/systemd/lp-portal.service` (copy to `/etc/systemd/system/lp-portal.service`)
- `deploy/nginx/lp-portal-host.conf` (copy to `/etc/nginx/sites-available/lp-portal` and symlink to `sites-enabled`)
