#!/usr/bin/env bash
# Copy the app to your server and (re)start it.
#   ./deploy.sh user@server            update code and settings
#   ./deploy.sh user@server --token    also upload data/token.enc (first time or after auth.py)
set -euo pipefail
cd "$(dirname "$0")"
HOST="${1:?usage: ./deploy.sh user@server [--token]}"
DIR=gmail-bot
[ -f .env ] || { echo "Missing .env" >&2; exit 1; }

ssh "$HOST" "mkdir -p $DIR/data && chmod 700 $DIR"
COPYFILE_DISABLE=1 tar --exclude='__pycache__' -czf - \
  app requirements.txt Dockerfile docker-compose.yml .dockerignore setup-vm.sh .env |
  ssh "$HOST" "umask 077 && tar -xzf - -C $DIR && chmod -R a+rX $DIR/app $DIR/requirements.txt && chmod 600 $DIR/.env"

upload() { ssh "$HOST" "sudo tee $DIR/data/$2 >/dev/null" < "$1"; }
if [ "${2:-}" = "--token" ]; then upload data/token.enc token.enc; fi
if [ -f triage_rules.txt ]; then upload triage_rules.txt triage_rules.txt; fi

ssh -t "$HOST" "cd $DIR && sudo chown -R 10001:10001 data && sudo chmod 700 data && sudo find data -type f -exec chmod 600 {} + &&
  if command -v docker >/dev/null; then sudo docker compose up -d --build && sudo docker compose ps;
  else echo 'First time: run  cd $DIR && sudo bash setup-vm.sh  on the server, then deploy again.'; fi"
