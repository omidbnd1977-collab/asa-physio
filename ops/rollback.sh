#!/usr/bin/env bash
# Layer 05 — code-only rollback into the live WorkingDirectory.
#
# Pin-bundle (Production RC-4) — prefer this form so APP_REPO tooling is never used:
#   ENVNAME=production EXPECTED_SCHEMA=24 \
#   APP_REPO=/opt/asa-physio \
#   GUARDS_PY=/opt/asa-physio-pin-bundle/production_pin_guards.py \
#     bash /opt/asa-physio-pin-bundle/rollback.sh <release-id>
#
# Legacy in-tree (staging/drill):
#   ENVNAME=staging ops/rollback.sh [<release>]
#
# Production restart: systemctl restart asa-physio (not ops/serve.sh).
# Never restores the database. SCHEMA_MIGRATIONS must match EXPECTED_SCHEMA
# (24 for RC-4 releases, 23 for RC-3 / pre-rc4 live snapshots, or 22 for older
# pre-rc3-live snapshots) unless FORCE_INCOMPATIBLE_ROLLBACK=YES.
set -euo pipefail

die() { echo "✘ $*" >&2; exit 1; }
log() { echo "▸ $*"; }

SELF="$(readlink -f "$0" 2>/dev/null || python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$0")"
BUNDLE_OR_OPS_DIR="$(dirname "$SELF")"

APP_REPO="${APP_REPO:-}"
if [[ -z "$APP_REPO" ]]; then
  # In-tree layout: …/APP_REPO/ops/rollback.sh
  APP_REPO="$(cd "$BUNDLE_OR_OPS_DIR/.." && pwd -P)"
else
  [[ -d "$APP_REPO" ]] || die "APP_REPO is not a directory: $APP_REPO"
  APP_REPO="$(cd "$APP_REPO" && pwd -P)"
fi

GUARDS_PY="${GUARDS_PY:-}"
if [[ -z "$GUARDS_PY" ]]; then
  if [[ -f "$BUNDLE_OR_OPS_DIR/production_pin_guards.py" ]]; then
    GUARDS_PY="$BUNDLE_OR_OPS_DIR/production_pin_guards.py"
  else
    GUARDS_PY="$APP_REPO/ops/production_pin_guards.py"
  fi
fi
[[ -f "$GUARDS_PY" ]] || die "missing GUARDS_PY: $GUARDS_PY"
GUARDS_PY="$(cd "$(dirname "$GUARDS_PY")" && pwd -P)/$(basename "$GUARDS_PY")"

# Refuse accidentally running an in-tree rollback when the caller intended the pin bundle.
# Deploy always sets both APP_REPO and GUARDS_PY to the external bundle paths.
if [[ -n "${REQUIRE_BUNDLE_GUARDS:-}" ]]; then
  case "$GUARDS_PY" in
    "$APP_REPO"/*) die "REQUIRE_BUNDLE_GUARDS set but GUARDS_PY is inside APP_REPO: $GUARDS_PY" ;;
  esac
  case "$SELF" in
    "$APP_REPO"/*) die "REQUIRE_BUNDLE_GUARDS set but rollback script is inside APP_REPO: $SELF" ;;
  esac
fi

cd "$APP_REPO"
echo "   rollback_app_repo=${APP_REPO}"
echo "   rollback_script=${SELF}"
echo "   rollback_guards=${GUARDS_PY}"

ENVNAME="${ENVNAME:-staging}"
# Unit defaults are env-specific so a staging rollback cannot restart production.
# Staging always forces asa-physio-staging (ignore inherited UNIT_NAME=asa-physio).
if [[ "$ENVNAME" == "staging" ]]; then
  UNIT_NAME="asa-physio-staging"
elif [[ "$ENVNAME" == "production" ]]; then
  UNIT_NAME="${UNIT_NAME:-asa-physio}"
else
  UNIT_NAME="${UNIT_NAME:-asa-physio}"
fi
EXPECTED_SCHEMA="${EXPECTED_SCHEMA:-23}"
FORBID_GIT_SHA="${FORBID_GIT_SHA:-39bfa4d3ca4f9ab62086f66e4f5f6cd619af3635}"
FORCE_INCOMPATIBLE_ROLLBACK="${FORCE_INCOMPATIBLE_ROLLBACK:-}"

CUR="$(cat CURRENT_RELEASE 2>/dev/null || echo '')"
TARGET="${1:-}"
if [ -z "$TARGET" ]; then
  TARGET="$(ls -1t releases 2>/dev/null | grep -v "^$CUR$" | head -1 || true)"
fi
[ -n "$TARGET" ] && [ -d "releases/$TARGET" ] || die "no release to roll back to"
RELDIR="releases/$TARGET"

command -v rsync >/dev/null 2>&1 || die "rsync required for rollback install"

if [[ "$FORCE_INCOMPATIBLE_ROLLBACK" == "YES" ]]; then
  echo "⚠ FORCE_INCOMPATIBLE_ROLLBACK=YES — skipping schema/GIT_SHA guards" >&2
  python3 "$GUARDS_PY" verify-release "$RELDIR" \
    || die "release snapshot incomplete: $RELDIR"
elif [[ -f "$RELDIR/SCHEMA_MIGRATIONS" || "$ENVNAME" == "production" ]]; then
  FORBID_ARGS=()
  if [[ -n "$FORBID_GIT_SHA" ]]; then
    FORBID_ARGS=(--forbid-git-sha "$FORBID_GIT_SHA")
  else
    FORBID_ARGS=(--forbid-git-sha "")
  fi
  python3 "$GUARDS_PY" assert-rollback-release "$RELDIR" \
    --expected-schema "$EXPECTED_SCHEMA" \
    "${FORBID_ARGS[@]}" \
    || die "refusing rollback to incompatible release $TARGET"
else
  echo "⚠ release $TARGET has no SCHEMA_MIGRATIONS (legacy non-production snapshot)" >&2
  python3 "$GUARDS_PY" verify-release "$RELDIR" \
    || die "release snapshot incomplete: $RELDIR"
fi

PRESERVE="data/local-preserve-rollback-$(date -u +%Y%m%dT%H%M%SZ)"
log "preserve live install paths → ${PRESERVE}"
mkdir -p "$PRESERVE"
for d in api migrations public; do
  if [[ -e "$d" ]]; then
    rsync -a "$d" "$PRESERVE"/ || die "failed preserving $d"
  fi
done
if [[ -e build_static.py ]]; then
  rsync -a build_static.py "$PRESERVE"/ || die "failed preserving build_static.py"
fi

RSYNC_EXCLUDES=(--exclude '__pycache__/' --exclude '*.pyc' --exclude '*.pyo' --exclude '.pytest_cache/')

log "install release $TARGET into live WorkingDirectory"
echo "rolling back: ${CUR:-<none>} -> $TARGET"
EXTRAS_OUTPUT=""
if ! EXTRAS_OUTPUT="$(
  python3 "$GUARDS_PY" list-unexpected-live-files "$(pwd -P)" "$RELDIR"
)"; then
  die "failed to detect unexpected live files — refusing rollback"
fi

mapfile -t RB_EXTRAS < <(
  printf '%s\n' "$EXTRAS_OUTPUT" |
    sed '/^unexpected_count=/d'
)
if ((${#RB_EXTRAS[@]})); then
  mkdir -p "$PRESERVE/unknown-extras"
  echo "   preserving unexpected live files before rollback delete: ${#RB_EXTRAS[@]}"
  for rel in "${RB_EXTRAS[@]}"; do
    [[ -n "$rel" ]] || continue
    mkdir -p "$PRESERVE/unknown-extras/$(dirname "$rel")"
    rsync -a "$rel" "$PRESERVE/unknown-extras/$rel" || die "failed preserving $rel"
  done
fi
rsync -a --delete "${RSYNC_EXCLUDES[@]}" "$RELDIR/api/" api/ || die "rollback install failed: api"
rsync -a --delete "${RSYNC_EXCLUDES[@]}" "$RELDIR/migrations/" migrations/ || die "rollback install failed: migrations"
rsync -a --delete "${RSYNC_EXCLUDES[@]}" "$RELDIR/public/" public/ || die "rollback install failed: public"
rsync -a "$RELDIR/build_static.py" build_static.py || die "rollback install failed: build_static.py"

python3 "$GUARDS_PY" verify-live-install "$(pwd -P)" "$RELDIR" \
  || die "live tree does not match rollback release"

echo "$TARGET" > CURRENT_RELEASE
echo "rollback_install_ok=${TARGET}"
echo "   note: code install verified; health checks follow after restart (separate outcome)"

if [[ "$ENVNAME" == "staging" ]]; then
  PORT="${PORT:-8081}"
  python3 -m ops.staging_isolation check-staging \
    --cwd "$(pwd -P)" \
    --db-path "${DB_PATH:-data/asa.db}" \
    --port "$PORT" \
    --bind-host "${BIND_HOST:-127.0.0.1}" \
    --unit-name "$UNIT_NAME" \
    >/dev/null \
    || die "staging isolation check failed — refusing rollback restart"
else
  PORT="${PORT:-8080}"
fi
if [[ "$ENVNAME" == "production" || "${ROLLBACK_SYSTEMD:-}" == "1" ]]; then
  command -v systemctl >/dev/null 2>&1 || die "systemctl required for production rollback"
  [[ "$UNIT_NAME" != "asa-physio-staging" ]] || die "production rollback cannot use staging unit"
  [[ "$UNIT_NAME" == "asa-physio" ]] || die "production rollback UNIT_NAME must be asa-physio"
  log "restart via systemctl ($UNIT_NAME)"
  sudo systemctl restart "$UNIT_NAME" || die "systemctl restart $UNIT_NAME failed"
elif [[ "$ENVNAME" == "staging" ]] \
  && command -v systemctl >/dev/null 2>&1 \
  && systemctl cat "asa-physio-staging.service" >/dev/null 2>&1; then
  [[ "$UNIT_NAME" == "asa-physio-staging" ]] || die "staging rollback cannot restart '$UNIT_NAME' (only asa-physio-staging)"
  log "restart via systemctl (asa-physio-staging)"
  # Hard-coded unit name: never interpolate a value that could become asa-physio.
  sudo systemctl restart asa-physio-staging || die "systemctl restart asa-physio-staging failed"
elif [[ "$ENVNAME" == "staging" ]]; then
  # No staging unit: never fall back to root uvicorn.
  if [[ "$(id -u)" -eq 0 ]]; then
    if id "${STAGING_USER:-asa-staging}" >/dev/null 2>&1; then
      log "restart via sudo -u ${STAGING_USER:-asa-staging} ops/serve.sh (no systemd unit)"
      sudo -u "${STAGING_USER:-asa-staging}" -H -- "$APP_REPO/ops/serve.sh" restart staging \
        || die "staging serve restart as ${STAGING_USER:-asa-staging} failed"
    else
      die "refusing to start staging uvicorn as root; install asa-physio-staging.service or create user asa-staging"
    fi
  else
    log "restart via ops/serve.sh (staging)"
    ops/serve.sh restart staging
  fi
else
  log "restart via ops/serve.sh ($ENVNAME)"
  ops/serve.sh restart "$ENVNAME"
fi

# Fail-closed health wait (40 × 0.5s). Exit 10 = install OK but health timed out —
# deploy must not describe that as a rollback *install* failure.
log "wait for live health after rollback restart (readyz+migrations+healthz; max 40×0.5s)"
health_rc=0
python3 "$GUARDS_PY" wait-live-health \
  --port "$PORT" \
  --attempts 40 \
  --interval 0.5 \
  --expected-migrations "$EXPECTED_SCHEMA" \
  || health_rc=$?
if [[ "$health_rc" -ne 0 ]]; then
  echo "✘ rollback install OK for ${TARGET}, but post-restart health checks failed (exit=${health_rc})" >&2
  echo "   note: code is already at ${TARGET}; health failure ≠ install failure" >&2
  echo "   preserve=${PRESERVE}" >&2
  echo "   note: database was not restored; schema remains as-is" >&2
  exit 10
fi

echo "✔ rolled back to $TARGET"
echo "   preserve=${PRESERVE}"
echo "   note: database was not restored; schema remains as-is"
