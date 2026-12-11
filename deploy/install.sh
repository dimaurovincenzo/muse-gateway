#!/usr/bin/env bash
# Install/upgrade Muse Gateway (Muse Gadget SDK included). Run as root. Pairing: setup page or admin CLI.
# usage: install.sh <source-dir>   (e.g. an exported commit: git archive <sha> | tar -x)
set -euo pipefail
SRC=${1:?usage: install.sh <source-dir>}
PREFIX=/opt/muse-gateway
ETC=/etc/muse-gateway
MUSEGADGET_REF=${MUSEGADGET_REF:-e1daf8d6da2065692204311d57d9ac4bab690e97}
[ "$(id -u)" = 0 ] || { echo "must run as root" >&2; exit 1; }
command -v ffmpeg >/dev/null || { echo "ffmpeg is required" >&2; exit 1; }

install -d -m 0755 "$PREFIX"
install -d -m 0700 "$ETC" "$ETC/tokens"
[ -x "$PREFIX/venv/bin/python" ] || python3 -m venv "$PREFIX/venv"
"$PREFIX/venv/bin/pip" install -q --upgrade pip
"$PREFIX/venv/bin/python" -c "import musegadget" 2>/dev/null || \
  "$PREFIX/venv/bin/pip" install -q "musegadget @ git+https://github.com/facebookincubator/muse-gadget-sdk@${MUSEGADGET_REF}#subdirectory=linux"
"$PREFIX/venv/bin/pip" install -q --no-deps --force-reinstall "$SRC"
"$PREFIX/venv/bin/pip" install -q "$SRC"
[ -f "$SRC/VERSION" ] && install -m 0644 "$SRC/VERSION" "$PREFIX/VERSION"

# admin token: generated once, never printed
if [ ! -s "$ETC/admin.token" ]; then
  ( umask 077; "$PREFIX/venv/bin/python" -c "import secrets;print(secrets.token_urlsafe(48))" > "$ETC/admin.token" )
fi
chmod 0600 "$ETC/admin.token"
[ -f "$ETC/gateway.env" ] || install -m 0600 "$SRC/.env.example" "$ETC/gateway.env"

install -m 0644 "$SRC/deploy/muse-gateway.service" /etc/systemd/system/muse-gateway.service

# While the host is not paired yet, let the service write the Muse state dir so the setup page can save
# the SDK token and import a pairing. Once a pairing exists, the next install removes this permission.
STATE_DIR=$(set -a; . "$ETC/gateway.env"; echo "${MUSEGADGET_STATE_DIR:-/var/lib/musegadget}")
DROPIN=/etc/systemd/system/muse-gateway.service.d/10-setup-write.conf
if [ ! -s "$STATE_DIR/pairing.json" ]; then
  install -d -m 0700 "$STATE_DIR"
  install -d -m 0755 "$(dirname "$DROPIN")"
  printf '[Service]\nReadWritePaths=%s\n' "$STATE_DIR" > "$DROPIN"
else
  rm -f "$DROPIN"
fi
cat > /usr/local/sbin/muse-gateway-admin <<'W'
#!/bin/sh
set -a; . /etc/muse-gateway/gateway.env; set +a
exec /opt/muse-gateway/venv/bin/muse-gateway-admin "$@"
W
chmod 0700 /usr/local/sbin/muse-gateway-admin
# Expose the SDK CLI (musegadget pair, doctor...) unless the host already has one.
command -v musegadget >/dev/null || ln -s "$PREFIX/venv/bin/musegadget" /usr/local/sbin/musegadget
systemctl daemon-reload
systemctl enable muse-gateway >/dev/null 2>&1
systemctl restart muse-gateway
for i in $(seq 1 30); do
  curl -fsS "http://127.0.0.1:8790/v1/health" 2>/dev/null | grep -q '"up"' && break; sleep 1
done
systemctl is-active muse-gateway
curl -sS "http://127.0.0.1:8790/v1/health"; echo

# Setup page: a new one-time token while the setup is open (MGW_SETUP_TOKEN_OUT=FILE writes it there instead).
echo
if [ -n "${MGW_SETUP_TOKEN_OUT:-}" ]; then
  /usr/local/sbin/muse-gateway-admin setup --if-open --out "$MGW_SETUP_TOKEN_OUT"
else
  /usr/local/sbin/muse-gateway-admin setup --if-open
fi
