#!/usr/bin/env bash
# Oracle Cloud Always Free (Ubuntu 22.04 / 24.04, ARM64 or AMD64) setup script
# for CashMoney (Vibe-Trading).
#
# Run on the Oracle VM from the cloned repo root:
#   bash deploy/oracle/setup-oracle.sh

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
APP_USER="${SUDO_USER:-$USER}"
BACKEND_PORT="${VIBE_BACKEND_PORT:-8899}"

echo "==> CashMoney Oracle Cloud setup starting in: $REPO_DIR (user: $APP_USER)"

# 1. Add 2 GB swap if total RAM is under 2 GB (helpful on E2.1.Micro 1 GB VMs)
TOTAL_MEM_KB="$(awk '/MemTotal/ {print $2}' /proc/meminfo)"
if [[ "$TOTAL_MEM_KB" -lt 2000000 ]] && [[ ! -f /swapfile ]]; then
  echo "==> Creating 2G swapfile for low-memory VM..."
  sudo fallocate -l 2G /swapfile
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile
  sudo swapon /swapfile
  echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi

# 2. System packages
echo "==> Installing system dependencies..."
sudo apt-get update -y
sudo apt-get install -y \
  python3 python3-venv python3-pip \
  nginx git curl ca-certificates \
  build-essential libfreetype6-dev libpng-dev

# 3. Node.js 22.x (required by frontend/package.json)
if ! command -v node >/dev/null 2>&1 || [[ "$(node -v | sed 's/v//' | cut -d. -f1)" -lt 22 ]]; then
  echo "==> Installing Node.js 22 LTS..."
  curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
  sudo apt-get install -y nodejs
fi

# 4. Python venv & dependencies
echo "==> Setting up Python virtualenv..."
if [[ ! -d "$REPO_DIR/venv" ]]; then
  python3 -m venv "$REPO_DIR/venv"
fi
"$REPO_DIR/venv/bin/pip" install --upgrade pip
"$REPO_DIR/venv/bin/pip" install -r "$REPO_DIR/agent/requirements.txt"

# Ensure .env exists (preserves existing .env if already uploaded)
if [[ ! -f "$REPO_DIR/.env" ]]; then
  cat > "$REPO_DIR/.env" <<'ENV'
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=
ENV
  echo "==> Created blank $REPO_DIR/.env — remember to add your TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID!"
fi

# 5. Build frontend static bundle
echo "==> Building frontend..."
cd "$REPO_DIR/frontend"
npm ci
VITE_API_URL="" npm run build

# 6. Configure Nginx (serves frontend + proxies /api/* and SSE to FastAPI)
echo "==> Configuring Nginx..."
sudo tee /etc/nginx/sites-available/cashmoney >/dev/null <<NGINX
server {
    listen 80 default_server;
    listen [::]:80 default_server;
    server_name _;

    root $REPO_DIR/frontend/dist;
    index index.html;

    location /api/ {
        proxy_pass http://127.0.0.1:$BACKEND_PORT;
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header Connection "";
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 86400s;
    }

    location / {
        try_files \$uri \$uri/ /index.html;
    }
}
NGINX

sudo rm -f /etc/nginx/sites-enabled/default
sudo ln -sf /etc/nginx/sites-available/cashmoney /etc/nginx/sites-enabled/cashmoney
sudo nginx -t
sudo systemctl enable nginx
sudo systemctl restart nginx

# 7. Open HTTP/HTTPS in Oracle Ubuntu iptables & ufw
echo "==> Opening ports 80 and 443 in OS firewall..."
if command -v iptables >/dev/null 2>&1; then
  sudo iptables -C INPUT -p tcp --dport 80 -j ACCEPT 2>/dev/null || \
    sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 80 -j ACCEPT || true
  sudo iptables -C INPUT -p tcp --dport 443 -j ACCEPT 2>/dev/null || \
    sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 443 -j ACCEPT || true
  if command -v netfilter-persistent >/dev/null 2>&1; then
    sudo netfilter-persistent save || true
  fi
fi
if command -v ufw >/dev/null 2>&1 && sudo ufw status | grep -q "Status: active"; then
  sudo ufw allow 80/tcp || true
  sudo ufw allow 443/tcp || true
fi

# 8. Create systemd service for always-on backend
echo "==> Creating systemd service cashmoney-backend..."
sudo tee /etc/systemd/system/cashmoney-backend.service >/dev/null <<SERVICE
[Unit]
Description=CashMoney (Vibe-Trading) FastAPI Backend
After=network.target

[Service]
Type=simple
User=$APP_USER
WorkingDirectory=$REPO_DIR
Environment="VIBE_TRADING_ROOT=$REPO_DIR"
Environment="PYTHONPATH=$REPO_DIR/agent:$REPO_DIR/agent/src"
EnvironmentFile=-$REPO_DIR/.env
ExecStart=$REPO_DIR/venv/bin/python -c "import cli, sys; raise SystemExit(cli.main(sys.argv[1:]))" serve --host 127.0.0.1 --port $BACKEND_PORT
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
SERVICE

sudo systemctl daemon-reload
sudo systemctl enable cashmoney-backend
sudo systemctl restart cashmoney-backend

echo ""
echo "==> Done! Checking status..."
sudo systemctl --no-pager -l status cashmoney-backend | head -n 12 || true
echo ""
echo "Open your browser to: http://$(curl -s --max-time 3 https://ifconfig.me || echo '<YOUR_ORACLE_PUBLIC_IP>')"
