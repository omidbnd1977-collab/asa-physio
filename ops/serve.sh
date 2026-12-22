#!/usr/bin/env bash
# start | stop | restart | status
# Staging defaults: PORT=8081 BIND_HOST=127.0.0.1 (never production :8080 / 0.0.0.0).
# Non-staging (drill/production local) keeps historical defaults: PORT=8080 BIND_HOST=0.0.0.0.
set -euo pipefail
cd "$(dirname "$0")/.."
CMD="${1:-start}"; ENVNAME="${2:-staging}"
PIDF="data/$ENVNAME.pid"; LOGF="data/$ENVNAME.log"
mkdir -p data
[ -f ".env.$ENVNAME" ] && { set -a; . "./.env.$ENVNAME"; set +a; }

if [ "$ENVNAME" = "staging" ]; then
  # Defense in depth: staging uvicorn must never run as root (use systemd or sudo -u asa-staging).
  if [ "$(id -u)" -eq 0 ]; then
    echo "✘ refusing to run staging uvicorn as root; use asa-physio-staging.service or sudo -u asa-staging" >&2
    exit 1
  fi
  python3 -m ops.staging_isolation check-staging \
    --cwd "$(pwd -P)" \
    --db-path "${DB_PATH:-data/asa.db}" \
    --port "${PORT:-}" \
    --bind-host "${BIND_HOST:-}" \
    --unit-name "${UNIT_NAME:-asa-physio-staging}" \
    >/dev/null
  python3 -m ops.staging_isolation check-notify-safe \
    --env-file ".env.$ENVNAME" \
    >/dev/null
  PORT="${PORT:-8081}"
  BIND_HOST="${BIND_HOST:-127.0.0.1}"
else
  PORT="${PORT:-8080}"
  BIND_HOST="${BIND_HOST:-0.0.0.0}"
fi

stop() {
  if [ -f "$PIDF" ] && kill -0 "$(cat "$PIDF")" 2>/dev/null; then
    kill "$(cat "$PIDF")"; sleep 1; fi
  rm -f "$PIDF"
}
case "$CMD" in
  stop) stop; echo "stopped";;
  status) [ -f "$PIDF" ] && kill -0 "$(cat "$PIDF")" 2>/dev/null && echo "running pid=$(cat "$PIDF")" || echo "not running";;
  start|restart)
    [ "$CMD" = restart ] && stop
    nohup python3 -m uvicorn api.main:app --host "$BIND_HOST" --port "$PORT" \
      --workers "${WORKERS:-1}" --no-access-log >> "$LOGF" 2>&1 &
    echo $! > "$PIDF"
    echo "started $ENVNAME on ${BIND_HOST}:$PORT pid=$(cat "$PIDF")";;
  *) echo "usage: ops/serve.sh {start|stop|restart|status} [env]" >&2; exit 1;;
esac
