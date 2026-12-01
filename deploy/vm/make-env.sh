#!/bin/sh
# Create .env with fresh random secrets (never printed). Usage: sh deploy/vm/make-env.sh app.example.com [demo]
set -eu
[ -f .env ] && { echo ".env already exists; not overwriting"; exit 0; }
umask 077
cp .env.example .env
sed -i "s|^NULLWAKE_DOMAIN=.*|NULLWAKE_DOMAIN=$1|" .env
sed -i "s|^POSTGRES_PASSWORD=.*|POSTGRES_PASSWORD=$(openssl rand -hex 24)|" .env
sed -i "s|^DEMO_READER_PASSWORD=.*|DEMO_READER_PASSWORD=$(openssl rand -hex 24)|" .env
sed -i "s|^NULLWAKE_APP_DB_PASSWORD=.*|NULLWAKE_APP_DB_PASSWORD=$(openssl rand -hex 24)|" .env
sed -i "s|^NULLWAKE_BADGE_KEY=.*|NULLWAKE_BADGE_KEY=$(openssl rand -hex 32)|" .env
[ -f worker.env ] || cp worker.env.example worker.env
if [ "${2:-}" = "demo" ]; then sed -i "s|^NULLWAKE_DEMO_MODE=.*|NULLWAKE_DEMO_MODE=true|" .env; fi
echo ".env written for $1"
