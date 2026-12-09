#!/usr/bin/env bash
# GCE startup script. Runs as root on every boot; written to be idempotent.
# Reads SCIBERT_API_KEY, SCIBERT_DOMAIN and MODEL_ID from instance metadata.
set -euxo pipefail
exec > >(tee -a /var/log/scibert-startup.log) 2>&1

md() { curl -sf -H "Metadata-Flavor: Google" \
  "http://metadata.google.internal/computeMetadata/v1/instance/attributes/$1" || true; }

API_KEY="$(md scibert-api-key)"
DOMAIN="$(md scibert-domain)"
MODELS="$(md scibert-models)"
MODELS="${MODELS:-scibert=allenai/scibert_scivocab_uncased,chemberta=seyonec/ChemBERTa-zinc-base-v1}"

export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y python3-venv python3-pip curl ca-certificates debian-keyring debian-archive-keyring apt-transport-https gnupg

# ---------- app ----------
install -d -m 755 /opt/scibert /var/log/scibert
if [ ! -x /opt/scibert/venv/bin/python ]; then
  python3 -m venv /opt/scibert/venv
fi
/opt/scibert/venv/bin/pip install --upgrade pip
# CPU-only torch keeps the image small; the default index would pull CUDA wheels.
/opt/scibert/venv/bin/pip install --index-url https://download.pytorch.org/whl/cpu torch
/opt/scibert/venv/bin/pip install "transformers>=4.40" fastapi "uvicorn[standard]"

# server.py travels as instance metadata, so a reboot re-materialises it.
md scibert-server-py > /opt/scibert/server.py
test -s /opt/scibert/server.py || { echo "FATAL: server.py metadata empty"; exit 1; }

cat > /etc/scibert.env <<ENVEOF
MODELS=${MODELS}
API_KEY=${API_KEY}
POOLING=mean
NORMALIZE=true
MAX_LEN=512
MAX_BATCH=32
HF_HOME=/opt/scibert/hf
ENVEOF
chmod 600 /etc/scibert.env

cat > /etc/systemd/system/scibert.service <<'UNITEOF'
[Unit]
Description=SciBERT embedding server
After=network-online.target
Wants=network-online.target

[Service]
EnvironmentFile=/etc/scibert.env
ExecStart=/opt/scibert/venv/bin/uvicorn server:app --app-dir /opt/scibert --host 127.0.0.1 --port 8080 --workers 1
Restart=always
RestartSec=5
TimeoutStartSec=900

[Install]
WantedBy=multi-user.target
UNITEOF

systemctl daemon-reload
systemctl enable --now scibert
systemctl restart scibert

# ---------- TLS reverse proxy ----------
# Caddy fetches a Let's Encrypt cert for $DOMAIN automatically (HTTP-01 on :80).
if [ ! -x /usr/bin/caddy ]; then
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
    | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
    > /etc/apt/sources.list.d/caddy-stable.list
  apt-get update -y
  apt-get install -y caddy
fi

cat > /etc/caddy/Caddyfile <<CADDYEOF
${DOMAIN} {
	encode zstd gzip
	reverse_proxy 127.0.0.1:8080 {
		transport http {
			read_timeout 300s
			write_timeout 300s
		}
	}
}
CADDYEOF

systemctl enable caddy
systemctl restart caddy
echo "startup complete for ${DOMAIN}"
