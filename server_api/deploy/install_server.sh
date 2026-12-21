#!/usr/bin/env bash
set -euo pipefail

REPO_URL="${REPO_URL:-https://github.com/ZenoTzz/ign-daily.git}"
APP_DIR="${APP_DIR:-/srv/ign-daily}"
APP_VENV="${APP_VENV:-/srv/ign-daily-venv}"
API_DIR="${API_DIR:-/srv/ign-daily-api}"
API_PORT="${API_PORT:-8010}"
SERVER_NAME="${SERVER_NAME:-_}"
RUN_USER="${RUN_USER:-${SUDO_USER:-ubuntu}}"

APP_DIR="$(realpath -m "$APP_DIR")"
APP_VENV="$(realpath -m "$APP_VENV")"
API_DIR="$(realpath -m "$API_DIR")"

for managed_path in "$APP_DIR" "$API_DIR" "$APP_VENV"; do
  case "$managed_path" in
    /srv/*) ;;
    *) echo "Refusing unsafe managed path: $managed_path" >&2; exit 1 ;;
  esac
done

if ! id "$RUN_USER" >/dev/null 2>&1; then
  RUN_USER="$(id -un)"
fi

if ! command -v sudo >/dev/null 2>&1; then
  echo "sudo is required." >&2
  exit 1
fi

sudo apt-get update
sudo apt-get install -y git nginx python3 python3-venv python3-pip curl unzip

sudo mkdir -p "$APP_DIR" "$APP_VENV" "$API_DIR" /var/log/ign-daily /srv/ign-daily-ops
sudo chown -R "$RUN_USER:$RUN_USER" "$APP_DIR" "$APP_VENV" "$API_DIR" /var/log/ign-daily /srv/ign-daily-ops
sudo touch /var/lock/ign-daily-write.lock
sudo chown "$RUN_USER:$RUN_USER" /var/lock/ign-daily-write.lock
sudo chmod 0664 /var/lock/ign-daily-write.lock

if [ -d "$APP_DIR/.git" ]; then
  sudo -u "$RUN_USER" git -C "$APP_DIR" pull --ff-only origin main
else
  if find "$APP_DIR" -mindepth 1 -maxdepth 1 -print -quit | grep -q .; then
    echo "Refusing to replace non-empty directory without a Git repository: $APP_DIR" >&2
    exit 1
  fi
  sudo -u "$RUN_USER" git clone "$REPO_URL" "$APP_DIR"
fi

sudo -u "$RUN_USER" python3 -m venv "$APP_VENV"
sudo -u "$RUN_USER" "$APP_VENV/bin/pip" install --upgrade pip
sudo -u "$RUN_USER" "$APP_VENV/bin/pip" install requests beautifulsoup4 lxml python-dotenv openpyxl

sudo -u "$RUN_USER" cp "$APP_DIR/server_api/ign_daily_api.py" "$API_DIR/ign_daily_api.py"
sudo -u "$RUN_USER" cp "$APP_DIR/server_api/translation_quality.py" "$API_DIR/translation_quality.py"
sudo -u "$RUN_USER" cp "$APP_DIR/server_api/requirements.txt" "$API_DIR/requirements.txt"
sudo -u "$RUN_USER" python3 -m venv "$API_DIR/venv"
sudo -u "$RUN_USER" "$API_DIR/venv/bin/pip" install --upgrade pip
sudo -u "$RUN_USER" "$API_DIR/venv/bin/pip" install -r "$API_DIR/requirements.txt"

if [ ! -f "$API_DIR/.env" ]; then
  admin_password="$(python3 - <<'PY'
import secrets, string
alphabet = string.ascii_letters + string.digits
print("".join(secrets.choice(alphabet) for _ in range(24)))
PY
)"
  sudo -u "$RUN_USER" tee "$API_DIR/.env" >/dev/null <<EOF
IGN_DAILY_ADMIN_USER=admin
IGN_DAILY_ADMIN_PASSWORD=$admin_password
IGN_DAILY_STORAGE_MODE=local
IGN_DAILY_COOKIE_SECURE=0
IGN_DAILY_CORS_ORIGINS=
IGN_DAILY_WECHAT_APPID=
IGN_DAILY_WECHAT_APP_SECRET=
EOF
  sudo chmod 600 "$API_DIR/.env"
  echo "Generated temporary API admin password: $admin_password"
  echo "Run server_api/deploy/configure_secrets.sh to replace it."
fi

cat >/tmp/ign-daily-api.service <<EOF
[Unit]
Description=IGN Daily Private API
After=network.target

[Service]
Type=simple
User=$RUN_USER
Group=$RUN_USER
WorkingDirectory=$API_DIR
EnvironmentFile=-$API_DIR/.env
ExecStart=$API_DIR/venv/bin/uvicorn ign_daily_api:app --host 127.0.0.1 --port $API_PORT
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
sudo mv /tmp/ign-daily-api.service /etc/systemd/system/ign-daily-api.service

cat >/tmp/ign-daily-nginx <<EOF
server {
    listen 80 default_server;
    listen [::]:80 default_server;
    server_name $SERVER_NAME;

    root $APP_DIR;
    index index.html;
    charset utf-8;
    client_max_body_size 20m;

    # API file routes may end in .json. ^~ keeps the generic static .json
    # location below from intercepting authenticated /api/files/... requests.
    location ^~ /api/ {
        proxy_pass http://127.0.0.1:$API_PORT/;
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout 120s;
    }

    location ^~ /.well-known/acme-challenge/ {
        root /var/www/html;
        default_type text/plain;
    }

    location ~ /\\. {
        deny all;
        access_log off;
        log_not_found off;
    }

    location = /sw.js {
        add_header Cache-Control "no-store";
        try_files \$uri =404;
    }

    location ~* \\.(?:html|json)$ {
        add_header Cache-Control "no-store";
        try_files \$uri =404;
    }

    location /data/ {
        add_header Cache-Control "no-store";
        try_files \$uri =404;
    }

    include /etc/nginx/snippets/ign-daily-private-data.conf;

    location ~* \\.(?:js|css|png|jpg|jpeg|webp|gif|svg|ico|xlsx)$ {
        expires 7d;
        add_header Cache-Control "public";
        try_files \$uri =404;
    }

    location / {
        try_files \$uri \$uri/ /index.html;
    }
}
EOF
sudo mv /tmp/ign-daily-nginx /etc/nginx/sites-available/ign-daily
sudo bash "$APP_DIR/server_api/deploy/apply_nginx_security.sh"
sudo rm -f /etc/nginx/sites-enabled/default
sudo ln -sfn /etc/nginx/sites-available/ign-daily /etc/nginx/sites-enabled/ign-daily

cat >/tmp/ign-daily-config-env.sh <<EOF
#!/usr/bin/env bash
APP_DIR=$APP_DIR
PY=$APP_VENV/bin/python
export APP_DIR PY
export PYTHONUNBUFFERED=1
export IGN_DAILY_SKIP_GIT=1
export IGN_DAILY_DOUBAN_LOOKUP="${IGN_DAILY_DOUBAN_LOOKUP:-1}"
load_automation_config() {
  eval "\$(\$PY - <<'PYCONF'
import json, shlex, sys
from pathlib import Path
sys.path.insert(0, '$APP_DIR/scripts')
from api_provider import resolve_role_config
path = Path('$APP_DIR/data/automation-config.json')
data = json.loads(path.read_text(encoding='utf-8-sig')) if path.exists() else {}
def emit(key, value):
    print(f"export {key}={shlex.quote(str(value if value is not None else ''))}")
title_cfg = resolve_role_config(data, 'title')
full_cfg = resolve_role_config(data, 'fulltext')
emit('TITLE_TRANSLATOR', data.get('title_translator', 'openclaw'))
emit('FULLTEXT_TRANSLATOR', data.get('fulltext_translator', 'openclaw'))
emit('API_BASE_URL', full_cfg['base_url'] or data.get('api_base_url') or 'https://api.apikey.fan/v1')
emit('API_TITLE_MODEL', title_cfg['model'])
emit('API_TITLE_BASE_URL', title_cfg['base_url'])
emit('API_TITLE_KEY_ENV', title_cfg['api_key_env'])
emit('API_TITLE_THINKING', title_cfg['thinking'])
emit('API_FULLTEXT_MODEL', full_cfg['model'])
emit('API_FULLTEXT_BASE_URL', full_cfg['base_url'])
emit('API_FULLTEXT_KEY_ENV', full_cfg['api_key_env'])
emit('API_FULLTEXT_THINKING', full_cfg['thinking'])
batch = str(data.get('api_fulltext_batch') or '5').strip().lower()
emit('API_FULLTEXT_LIMIT', '999' if batch == 'all' else batch)
try:
    conc = int(data.get('api_fulltext_concurrency') or 3)
except (TypeError, ValueError):
    conc = 3
emit('API_FULLTEXT_CONCURRENCY', max(1, min(6, conc)))
PYCONF
)"
}
api_key_available() {
  local base_url="\${1:-}"
  local model="\${2:-}"
  local key_env="\${3:-}"
  \$PY - "\$base_url" "\$model" "\$key_env" <<'PYKEY'
import os, sys
from pathlib import Path
sys.path.insert(0, '$APP_DIR/scripts')
from api_provider import resolve_api_key
keys = dict(os.environ)
p = Path('$APP_DIR/.env')
if p.exists():
    for line in p.read_text(encoding='utf-8-sig').splitlines():
        line = line.strip()
        if line and not line.startswith('#') and '=' in line:
            k, v = line.split('=', 1)
            keys[k.strip()] = v.strip().strip('"').strip("'")
arg_base, arg_model, arg_env = (sys.argv[1:4] + ['', '', ''])[:3]
if arg_base or arg_model or arg_env:
    ok = bool(resolve_api_key(arg_base, model=arg_model, key_env=arg_env, env_map=keys))
else:
    ok_title = bool(resolve_api_key(os.environ.get('API_TITLE_BASE_URL', os.environ.get('API_BASE_URL', '')), model=os.environ.get('API_TITLE_MODEL', ''), key_env=os.environ.get('API_TITLE_KEY_ENV', ''), env_map=keys))
    ok_full = bool(resolve_api_key(os.environ.get('API_FULLTEXT_BASE_URL', os.environ.get('API_BASE_URL', '')), model=os.environ.get('API_FULLTEXT_MODEL', ''), key_env=os.environ.get('API_FULLTEXT_KEY_ENV', ''), env_map=keys))
    ok = ok_title or ok_full
print('1' if ok else '0')
PYKEY
}
with_write_lock() {
  exec 9>/var/lock/ign-daily-write.lock
  flock -n 9 || { echo "IGN_DAILY_LOCKED: another write job is running"; exit 0; }
}
EOF
sudo -u "$RUN_USER" mv /tmp/ign-daily-config-env.sh /srv/ign-daily-ops/config-env.sh

cat >/tmp/ign-daily-run-rss.sh <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
source /srv/ign-daily-ops/config-env.sh
source "$APP_DIR/server_api/deploy/worker_locks.sh"
with_worker_lock
load_automation_config
cd "$APP_DIR"
$PY scripts/ign_rss_incremental.py --lookback-days 2
$PY scripts/article_cache.py --recent 2 --missing --limit 20 --max-seconds 115 || true
if [[ "$(api_key_available "$API_TITLE_BASE_URL" "$API_TITLE_MODEL" "$API_TITLE_KEY_ENV")" == "1" && ( "$TITLE_TRANSLATOR" == "api" || "$TITLE_TRANSLATOR" == "deepseek" ) ]]; then
  export TRANSLATOR_BASE_URL="$API_TITLE_BASE_URL"
  export TRANSLATOR_MODEL="$API_TITLE_MODEL"
  export TRANSLATOR_API_KEY_ENV="$API_TITLE_KEY_ENV"
  export TRANSLATOR_TITLE_LIMIT=30
  export TRANSLATOR_API_TIMEOUT_SECONDS=180
  export TRANSLATOR_THINKING_MODE="$API_TITLE_THINKING"
  export TRANSLATOR_REASONING_EFFORT="$API_TITLE_THINKING"
  $PY scripts/fetch_exchange_rates.py
  $PY scripts/translate_titles_deepseek.py --all
fi
$PY scripts/agent_doctor.py
EOF

cat >/tmp/ign-daily-run-api-translation.sh <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
source /srv/ign-daily-ops/config-env.sh
source "$APP_DIR/server_api/deploy/worker_locks.sh"
with_worker_lock
load_automation_config
cd "$APP_DIR"
if [[ "$(api_key_available)" != "1" ]]; then
  echo "API_TRANSLATION_SKIP: TRANSLATOR_API_KEY/DEEPSEEK_API_KEY/GEMINI_API_KEY is not set"
  exit 78
fi
if [[ "$TITLE_TRANSLATOR" == "api" || "$TITLE_TRANSLATOR" == "deepseek" ]]; then
  export TRANSLATOR_BASE_URL="$API_TITLE_BASE_URL"
  export TRANSLATOR_MODEL="$API_TITLE_MODEL"
  export TRANSLATOR_API_KEY_ENV="$API_TITLE_KEY_ENV"
  export TRANSLATOR_TITLE_LIMIT=30
  export TRANSLATOR_API_TIMEOUT_SECONDS=180
  export TRANSLATOR_THINKING_MODE="$API_TITLE_THINKING"
  export TRANSLATOR_REASONING_EFFORT="$API_TITLE_THINKING"
  $PY scripts/article_cache.py --all --queued --missing --limit 30 || true
  $PY scripts/translate_titles_deepseek.py --all
fi
if [[ "$FULLTEXT_TRANSLATOR" == "api" || "$FULLTEXT_TRANSLATOR" == "deepseek" ]]; then
  export TRANSLATOR_BASE_URL="$API_FULLTEXT_BASE_URL"
  export TRANSLATOR_MODEL="$API_FULLTEXT_MODEL"
  export TRANSLATOR_API_KEY_ENV="$API_FULLTEXT_KEY_ENV"
  export TRANSLATOR_FULLTEXT_LIMIT="$API_FULLTEXT_LIMIT"
  export TRANSLATOR_FULLTEXT_CONCURRENCY="${API_FULLTEXT_CONCURRENCY:-${TRANSLATOR_FULLTEXT_CONCURRENCY:-3}}"
  export TRANSLATOR_API_TIMEOUT_SECONDS=900
  export TRANSLATOR_FULLTEXT_TIME_BUDGET_SECONDS=3300
  export TRANSLATOR_FULLTEXT_MAX_TOKENS=32000
  export TRANSLATOR_FULLTEXT_CHUNK_MAX_TOKENS=8000
  export TRANSLATOR_FULLTEXT_REPAIR_MAX_TOKENS=32000
  export TRANSLATOR_THINKING_MODE="$API_FULLTEXT_THINKING"
  export TRANSLATOR_REASONING_EFFORT="$API_FULLTEXT_THINKING"
  export TRANSLATOR_FULLTEXT_REASONING_EFFORT="$API_FULLTEXT_THINKING"
  $PY scripts/fetch_exchange_rates.py
  $PY scripts/article_cache.py --all --queued --missing --limit "$TRANSLATOR_FULLTEXT_LIMIT" || true
  $PY scripts/translate_fulltext_api.py --all
fi
$PY scripts/agent_doctor.py
EOF

cat >/tmp/ign-daily-run-exchange.sh <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
source /srv/ign-daily-ops/config-env.sh
source "$APP_DIR/server_api/deploy/worker_locks.sh"
with_worker_lock
cd "$APP_DIR"
$PY scripts/fetch_exchange_rates.py
$PY scripts/agent_doctor.py
EOF

cat >/tmp/ign-daily-run-balance.sh <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
source /srv/ign-daily-ops/config-env.sh
load_automation_config
if [[ "${API_BASE_URL,,}" != *"deepseek.com"* ]]; then
  exit 0
fi
source "$APP_DIR/server_api/deploy/worker_locks.sh"
with_worker_lock
cd "$APP_DIR"
if [[ "$(api_key_available)" != "1" ]]; then
  echo "BALANCE_SKIP: TRANSLATOR_API_KEY/DEEPSEEK_API_KEY/GEMINI_API_KEY is not set"
  exit 78
fi
export TRANSLATOR_BASE_URL="$API_BASE_URL"
$PY scripts/deepseek_balance.py
EOF

sudo -u "$RUN_USER" mv /tmp/ign-daily-run-rss.sh /srv/ign-daily-ops/run-rss.sh
sudo -u "$RUN_USER" mv /tmp/ign-daily-run-api-translation.sh /srv/ign-daily-ops/run-api-translation.sh
sudo -u "$RUN_USER" mv /tmp/ign-daily-run-exchange.sh /srv/ign-daily-ops/run-exchange.sh
sudo -u "$RUN_USER" mv /tmp/ign-daily-run-balance.sh /srv/ign-daily-ops/run-balance.sh
chmod +x /srv/ign-daily-ops/*.sh
for lock in write worker maintenance; do
  sudo touch "/var/lock/ign-daily-$lock.lock"
  sudo chown "$RUN_USER:$RUN_USER" "/var/lock/ign-daily-$lock.lock"
  sudo chmod 0664 "/var/lock/ign-daily-$lock.lock"
done

cat >/tmp/ign-daily-cron <<EOF
SHELL=/bin/bash
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

17,47 * * * * /srv/ign-daily-ops/run-rss.sh >> /var/log/ign-daily/rss.log 2>&1
20,50 * * * * /srv/ign-daily-ops/run-api-translation.sh >> /var/log/ign-daily/api-translation.log 2>&1
20 8 * * * /srv/ign-daily-ops/run-exchange.sh >> /var/log/ign-daily/exchange.log 2>&1
*/30 * * * * /srv/ign-daily-ops/run-balance.sh >> /var/log/ign-daily/balance.log 2>&1
35 3 * * * /bin/bash $APP_DIR/server_api/deploy/backup_data.sh >> /var/log/ign-daily/backup.log 2>&1
10 4 * * * cd $APP_DIR && $PY scripts/snapshot_runtime_to_github.py --app-dir $APP_DIR >> /var/log/ign-daily/snapshot.log 2>&1
EOF
sudo -u "$RUN_USER" crontab /tmp/ign-daily-cron
rm -f /tmp/ign-daily-cron

sudo tee /etc/logrotate.d/ign-daily >/dev/null <<'EOF'
/var/log/ign-daily/*.log {
    daily
    rotate 14
    compress
    missingok
    notifempty
    copytruncate
}
EOF

sudo systemctl daemon-reload
sudo systemctl enable ign-daily-api
sudo systemctl restart ign-daily-api
sudo nginx -t
sudo systemctl enable nginx
sudo systemctl reload nginx
sudo APP_DIR="$APP_DIR" RUN_USER="$RUN_USER" \
  bash "$APP_DIR/server_api/deploy/install_runtime_permission_guard.sh"

echo "Install complete."
echo "Visit: http://$SERVER_NAME/"
echo "API health: http://$SERVER_NAME/api/health"
