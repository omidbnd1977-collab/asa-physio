#!/usr/bin/env bash
# Layer 05 — one command, reproducible, with a release trail for rollback.
#   ops/deploy.sh [staging|production|drill]
#
# Staging is isolated from Production:
#   tree /srv/asa-staging, PORT 8081, unit asa-physio-staging, local data/ under that tree.
# Production RC-2 must use ops/deploy_production_pin.sh (external bundle), not this script.
set -euo pipefail
cd "$(dirname "$0")/.."
ENVNAME="${1:-staging}"
REL="$(date -u +%Y%m%dT%H%M%SZ)-$(git rev-parse --short HEAD 2>/dev/null || echo nogit)"
RELDIR="releases/$REL"

echo "▸ 1/7 preflight"
[ -f ".env.$ENVNAME" ] || { echo "missing .env.$ENVNAME (copy .env.example)" >&2; exit 1; }
set -a; . "./.env.$ENVNAME"; set +a
: "${SECRET_KEY:?SECRET_KEY must be set}"

if [[ "$ENVNAME" == "staging" ]]; then
  # Staging always uses the staging unit — ignore inherited UNIT_NAME=asa-physio.
  UNIT_NAME="asa-physio-staging"
  REQUIRE_ARGS=()
  if [[ "${REQUIRE_STAGING_ROOT:-}" == "1" ]]; then
    REQUIRE_ARGS+=(--require-staging-root)
  fi
  python3 -m ops.staging_isolation check-staging \
    --cwd "$(pwd -P)" \
    --db-path "${DB_PATH:-data/asa.db}" \
    --port "${PORT:-}" \
    --bind-host "${BIND_HOST:-}" \
    --unit-name "$UNIT_NAME" \
    "${REQUIRE_ARGS[@]}" \
    >/dev/null
  # Fail closed if .env.staging can send real SMS.ir / paid notify traffic.
  python3 -m ops.staging_isolation check-notify-safe \
    --env-file ".env.$ENVNAME" \
    >/dev/null
  PORT="${PORT:-8081}"
  BIND_HOST="${BIND_HOST:-127.0.0.1}"
  echo "   staging_isolation ok (PORT=$PORT BIND_HOST=$BIND_HOST UNIT=$UNIT_NAME)"
fi

echo "▸ 2/7 checks"
ruff check api tests build_static.py
ruff format --check api tests build_static.py
# run the suite with the deployment environment stripped: tests must never see a real DB
env -u DB_PATH -u BACKUP_DIR -u NOTIFY_PROVIDER -u NOTIFY_WEBHOOK -u NOTIFY_FILE \
    -u TELEGRAM_BOT_TOKEN -u TELEGRAM_CHAT_ID -u ALERT_WEBHOOK -u AI_API_KEY \
    -u SECRET_KEY -u APP_ENV -u STATIC_DIR \
    python3 -m pytest -q

echo "▸ 3/7 backup before touching anything"
ops/backup.sh >/dev/null && echo "   backup taken"

echo "▸ 4/7 build static (fingerprinted)"
python3 work/build_pages.py >/dev/null
python3 build_static.py

echo "▸ 5/7 migrate (forward only)"
python3 -m api.db

echo "▸ 6/7 snapshot release $REL"
mkdir -p "$RELDIR"
cp -r api migrations public build_static.py "$RELDIR"/ 2>/dev/null || true
git rev-parse HEAD > "$RELDIR/GIT_SHA" 2>/dev/null || echo nogit > "$RELDIR/GIT_SHA"
echo "$REL" > CURRENT_RELEASE
ls -1t releases 2>/dev/null | tail -n +6 | xargs -r -I{} rm -rf "releases/{}"

echo "▸ 7/7 restart"
if [[ "$ENVNAME" == "staging" ]]; then
  mkdir -p data/backups data/uploads
  # Root CI deploys must leave data readable/writable by asa-staging (never production).
  if id "${STAGING_USER:-asa-staging}" >/dev/null 2>&1; then
    if [[ "$(id -u)" -eq 0 ]]; then
      python3 -m ops.staging_isolation ensure-staging-ownership \
        --cwd "$(pwd -P)" --user "${STAGING_USER:-asa-staging}"
    elif command -v sudo >/dev/null 2>&1 && sudo -n true >/dev/null 2>&1; then
      sudo -n python3 -m ops.staging_isolation ensure-staging-ownership \
        --cwd "$(pwd -P)" --user "${STAGING_USER:-asa-staging}"
    else
      echo "⚠ cannot chown staging data to ${STAGING_USER:-asa-staging} (need root or passwordless sudo)" >&2
    fi
  else
    echo "   ownership_skipped=no_such_user:${STAGING_USER:-asa-staging}"
  fi

  # Exactly one restart method — never systemd and serve.sh together.
  # Never start staging uvicorn as root (CI SSH is often root).
  STAGING_RESTART_MODE=""
  if command -v systemctl >/dev/null 2>&1 \
    && systemctl cat asa-physio-staging.service >/dev/null 2>&1; then
    STAGING_RESTART_MODE=systemd
    echo "   restart_mode=systemd"
    echo "   restart via systemctl (asa-physio-staging)"
    sudo systemctl restart asa-physio-staging
  elif [[ "$(id -u)" -eq 0 ]]; then
    if id "${STAGING_USER:-asa-staging}" >/dev/null 2>&1; then
      STAGING_RESTART_MODE=serve-user
      echo "   restart_mode=serve-user"
      echo "   restart via sudo -u ${STAGING_USER:-asa-staging} ops/serve.sh"
      sudo -u "${STAGING_USER:-asa-staging}" -H -- "$(pwd -P)/ops/serve.sh" restart staging
    else
      echo "✘ refusing to start staging uvicorn as root; install asa-physio-staging.service or create user asa-staging" >&2
      exit 1
    fi
  else
    STAGING_RESTART_MODE=serve
    echo "   restart_mode=serve"
    ops/serve.sh restart staging
  fi
  case "$STAGING_RESTART_MODE" in
    systemd|serve-user|serve) ;;
    *)
      echo "✘ staging restart_mode unset/invalid: ${STAGING_RESTART_MODE:-}" >&2
      exit 1
      ;;
  esac
else
  ops/serve.sh restart "$ENVNAME"
fi
sleep 2
curl -fsS "http://127.0.0.1:${PORT:-8080}/api/readyz" >/dev/null \
  && echo "✔ deployed $REL to $ENVNAME" \
  || { echo "✘ readyz failed — run: ops/rollback.sh" >&2; exit 1; }
