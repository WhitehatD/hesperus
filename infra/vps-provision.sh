#!/usr/bin/env bash
# Hesperus one-time VPS provisioning — run ONCE as root on infra-core
# (46.62.200.8) to carve out an isolated slice for this project on a shared
# host that also runs Forgejo, ntfy, Umami, oauth2-proxy, TimescaleDB.
#
# This is the privileged bootstrap step that CANNOT itself be done by the
# restricted `hesperus-deploy` user (chicken-and-egg, same shape as the
# firmware OTA problem) — it creates that very user. Run it once, under
# explicit review, then every subsequent deploy goes through the restricted
# path (deploy.sh via SSH forced command) instead.
#
# Usage:
#   1. Locally: ssh-keygen -t ed25519 -f hesperus_deploy_key -N ""
#      (keep hesperus_deploy_key private — it becomes GitHub Secret
#      DEPLOY_SSH_KEY; hesperus_deploy_key.pub is the DEPLOY_PUBKEY input below)
#   2. scp this script to the VPS, or paste it in a root shell
#   3. DEPLOY_PUBKEY="ssh-ed25519 AAAA..." bash vps-provision.sh
#
# Idempotent where reasonably possible — safe to re-run, but not designed to
# be run automatically/repeatedly (this is a one-time setup script, not part
# of the regular deploy loop).

set -euo pipefail

DEPLOY_PUBKEY="${DEPLOY_PUBKEY:?Set DEPLOY_PUBKEY to the hesperus-deploy public key}"
REPO_URL="https://github.com/WhitehatD/hesperus.git"
DEPLOY_DIR="/opt/hesperus"

echo "== 1/6: /opt/hesperus + repo clone =="
mkdir -p "$DEPLOY_DIR"
if [ ! -d "$DEPLOY_DIR/.git" ]; then
  git clone "$REPO_URL" "$DEPLOY_DIR"
fi
chmod +x "$DEPLOY_DIR/infra/deploy.sh"

echo "== 2/6: hesperus-deploy restricted system user =="
if ! id -u hesperus-deploy >/dev/null 2>&1; then
  # NOTE: shell must be a REAL shell, not /usr/sbin/nologin. sshd executes a
  # ForceCommand *through the user's login shell* — with nologin the session
  # dies with "This account is currently not available." and the forced
  # command never runs. The blast radius is bounded by ForceCommand (which
  # applies to every session regardless of what the client asks for), not by
  # the shell. Account still has no password and cannot be logged into
  # interactively (ForceCommand + PermitTTY no).
  useradd --system --create-home --shell /bin/bash hesperus-deploy
fi
usermod --shell /bin/bash hesperus-deploy   # idempotent: fix pre-existing nologin
usermod -aG docker hesperus-deploy   # required to run docker compose — NOTE this
                                      # is root-equivalent via the docker socket;
                                      # the ForceCommand restriction below is what
                                      # actually bounds the blast radius of the key
chown -R hesperus-deploy:hesperus-deploy "$DEPLOY_DIR"

install -d -m 700 -o hesperus-deploy -g hesperus-deploy /home/hesperus-deploy/.ssh
echo "$DEPLOY_PUBKEY" > /home/hesperus-deploy/.ssh/authorized_keys
chown hesperus-deploy:hesperus-deploy /home/hesperus-deploy/.ssh/authorized_keys
chmod 600 /home/hesperus-deploy/.ssh/authorized_keys

echo "== 3/6: sshd Match block — force deploy.sh =="
SSHD_DROPIN=/etc/ssh/sshd_config.d/hesperus-deploy.conf
cat > "$SSHD_DROPIN" <<'EOF'
# Hesperus restricted deploy user — added by infra/vps-provision.sh
#
# AcceptEnv is genuine OpenSSH protocol env-forwarding (SSH_MSG_CHANNEL_REQUEST
# "env", negotiated before "exec" — it DOES survive ForceCommand per the SSH
# protocol). It's listed here for defense-in-depth / future tooling, but is
# currently INERT: appleboy/ssh-action (what ci.yml uses) does not send real
# SendEnv requests for its `envs:` input — verified empirically 2026-08-18,
# root-caused in infra/deploy.sh's header comment. Secrets flow via a
# persistent file instead (infra/rotate-secrets.sh, run manually as root,
# outside the CI hot path) — deploy.sh carries zero secrets over SSH.
Match User hesperus-deploy
    ForceCommand /opt/hesperus/infra/deploy.sh
    AcceptEnv ANTHROPIC_API_KEY FIRMWARE_UPLOAD_TOKEN GEMINI_API_KEY MQTT_USERNAME MQTT_PASSWORD
    PermitTTY no
    X11Forwarding no
    AllowTcpForwarding no
    AllowAgentForwarding no
EOF
sshd -t   # fail loudly before reloading if the config is broken
# Unit name differs by distro: ssh.service on Debian/Ubuntu, sshd.service on
# RHEL/Fedora. infra-core is Ubuntu, but resolve it rather than assume.
if systemctl list-unit-files --type=service 2>/dev/null | grep -q '^ssh\.service'; then
  systemctl reload ssh
else
  systemctl reload sshd
fi

echo "== 4/6: ufw — board ingress ports only =="
ufw allow 8000/tcp comment 'hesperus-iot board ingress (HTTP upload)'
ufw allow 1883/tcp comment 'hesperus-iot board ingress (MQTT)'
ufw allow 2223/tcp comment 'hesperus camera device gateway (SSH tunnels)'
ufw allow 8555 comment 'hesperus go2rtc WebRTC media (TCP+UDP)'

echo "== 5/6: nginx vhost — hesperus.ciocandco.com (HTTP-only bootstrap) =="
# Two-stage write: the HTTPS server block references cert files that don't
# exist yet. Writing both blocks in one shot and running `nginx -t` before
# certbot has run would fail nginx -t, which (set -e) aborts the whole
# script. Write HTTP-only first, reload, get the cert, THEN add the HTTPS
# block and reload again.
cat > /etc/nginx/sites-available/hesperus.ciocandco.com <<'EOF'
server {
    listen 80;
    listen [::]:80;
    server_name hesperus.ciocandco.com;
    location /.well-known/acme-challenge/ { root /var/www/html; }
    location / { return 301 https://$host$request_uri; }
}
EOF
ln -sf /etc/nginx/sites-available/hesperus.ciocandco.com /etc/nginx/sites-enabled/hesperus.ciocandco.com
nginx -t
systemctl reload nginx

echo "== 6/6: certbot — standalone cert, then full vhost with HTTPS block =="
certbot certonly --webroot -w /var/www/html -d hesperus.ciocandco.com --non-interactive --agree-tos -m alex@ciocandco.com

cat > /etc/nginx/sites-available/hesperus.ciocandco.com <<'EOF'
# Hesperus dashboard — reverse proxy to the loopback-bound Next.js container.
# Standalone LE cert, independent of the main ciocandco.com multi-SAN cert —
# a cert issue on either side can never affect the other.
upstream hesperus_dashboard { server 127.0.0.1:3002; }
upstream hesperus_server    { server 127.0.0.1:8000; }
upstream hesperus_mqtt_ws   { server 127.0.0.1:9001; }

server {
    listen 80;
    listen [::]:80;
    server_name hesperus.ciocandco.com;
    location /.well-known/acme-challenge/ { root /var/www/html; }
    location / { return 301 https://$host$request_uri; }
}

server {
    listen 443 ssl http2;
    listen [::]:443 ssl;
    server_name hesperus.ciocandco.com;

    ssl_certificate     /etc/letsencrypt/live/hesperus.ciocandco.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/hesperus.ciocandco.com/privkey.pem;
    include             /etc/letsencrypt/options-ssl-nginx.conf;
    ssl_dhparam         /etc/letsencrypt/ssl-dhparams.pem;

    add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;
    add_header X-Content-Type-Options "nosniff" always;
    add_header X-Frame-Options "SAMEORIGIN" always;

    location = /healthz { access_log off; return 200 "ok\n"; }

    # MQTT-over-WebSocket — dashboard's browser client (useMQTT.ts falls back
    # to wss://<host>/mqtt when NEXT_PUBLIC_MQTT_WS_URL is unset at build time)
    location /mqtt {
        proxy_pass http://hesperus_mqtt_ws;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $host;
        proxy_read_timeout 3600s;
    }

    # /api/agent/* is served by the DASHBOARD itself (Next.js API routes:
    # agent/chat, agent/sessions, agent/sessions/[id]/messages) — NOT by
    # FastAPI. This block must come before the general /api/ block; nginx
    # prefix matching is longest-wins, so this takes precedence. Routing all
    # of /api/ to FastAPI would break the agent chat entirely.
    location /api/agent/ {
        proxy_pass http://hesperus_dashboard;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
    }

    # All other REST API paths are FastAPI (images, capture, firmware, energy,
    # schedules...). The dashboard's browser client falls back to same-origin
    # /api/* when NEXT_PUBLIC_API_URL is unset; no prefix stripping, URI as-is.
    # Live camera video signalling (WebSocket) — server/app/api/device_routes.py
    location ~ ^/api/devices/[0-9]+/stream$ {
        proxy_pass http://hesperus_server;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_read_timeout 3600s;
    }

    location /api/ {
        proxy_pass http://hesperus_server;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
    }

    location / {
        proxy_pass http://hesperus_dashboard;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
    }
}
EOF
nginx -t
systemctl reload nginx

echo "== Done. Verify with the checks in the plan's Verification section. =="
