#!/usr/bin/env bash
# Layer 05 — code-only rollback into the live WorkingDirectory.
#   ENVNAME=production ops/rollback.sh            -> previous release
#   ENVNAME=production ops/rollback.sh <release>  -> a specific release
#
# Production (systemd): installs api/migrations/public/build_static.py from the
# release snapshot, then `systemctl restart asa-physio`.
# Staging/drill: same install, then ops/serve.sh restart.
#
# Never restores the database. After RC-2 migrate, only releases marked
# SCHEMA_MIGRATIONS=22 (EXPECTED_SCHEMA) are accepted unless
# FORCE_INCOMPATIBLE_ROLLBACK=YES (explicit break-glass).
set -euo pipefail
cd "$(dirname "$0")/.."

ENVNAME="${ENVNAME:-staging}"
UNIT_NAME="${UNIT_NAME:-asa-physio}"
EXPECTED_SCHEMA="${EXPECTED_SCHEMA:-22}"
FORBID_GIT_SHA="${FORBID_GIT_SHA:-39bfa4d3ca4f9ab62086f66e4f5f6cd619af3635}"
FORCE_INCOMPATIBLE_ROLLBACK="${FORCE_INCOMPATIBLE_ROLLBACK:-}"
GUARDS_PY="${GUARDS_PY:-ops/production_pin_guards.py}"

die() { echo "✘ $*" >&2; exit 1; }
log() { echo "▸ $*"; }

CUR="$(cat CURRENT_RELEASE 2>/dev/null || echo '')"
TARGET="${1:-}"
if [ -z "$TARGET" ]; then
  TARGET="$(ls -1t releases 2>/dev/null | grep -v "^$CUR$" | head -1 || true)"
fi
[ -n "$TARGET" ] && [ -d "releases/$TARGET" ] || die "no release to roll back to"
RELDIR="releases/$TARGET"

command -v rsync >/dev/null 2>&1 || die "rsync required for rollback install"

if [[ ! -f "$GUARDS_PY" ]]; then
  die "missing $GUARDS_PY — cannot prove schema-compatible rollback"
fi

if [[ "$FORCE_INCOMPATIBLE_ROLLBACK" == "YES" ]]; then
  echo "⚠ FORCE_INCOMPATIBLE_ROLLBACK=YES — skipping schema/GIT_SHA guards" >&2
  python3 "$GUARDS_PY" verify-release "$RELDIR" \
    || die "release snapshot incomplete: $RELDIR"
elif [[ -f "$RELDIR/SCHEMA_MIGRATIONS" || "$ENVNAME" == "production" ]]; then
  # Production always requires the marker; any release that has it is checked.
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
# Preserve non-noise extras that would be deleted, then rsync --delete (noise excluded).
if [[ -f "$GUARDS_PY" ]]; then
  mapfile -t RB_EXTRAS < <(
    python3 "$GUARDS_PY" list-unexpected-live-files "$(pwd -P)" "$RELDIR" \
      | sed '/^unexpected_count=/d'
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
fi
rsync -a --delete "${RSYNC_EXCLUDES[@]}" "$RELDIR/api/" api/ || die "rollback install failed: api"
rsync -a --delete "${RSYNC_EXCLUDES[@]}" "$RELDIR/migrations/" migrations/ || die "rollback install failed: migrations"
rsync -a --delete "${RSYNC_EXCLUDES[@]}" "$RELDIR/public/" public/ || die "rollback install failed: public"
rsync -a "$RELDIR/build_static.py" build_static.py || die "rollback install failed: build_static.py"

python3 "$GUARDS_PY" verify-live-install "$(pwd -P)" "$RELDIR" \
  || die "live tree does not match rollback release"

echo "$TARGET" > CURRENT_RELEASE

PORT="${PORT:-8080}"
if [[ "$ENVNAME" == "production" || "${ROLLBACK_SYSTEMD:-}" == "1" ]]; then
  command -v systemctl >/dev/null 2>&1 || die "systemctl required for production rollback"
  log "restart via systemctl ($UNIT_NAME)"
  sudo systemctl restart "$UNIT_NAME" || die "systemctl restart $UNIT_NAME failed"
else
  log "restart via ops/serve.sh ($ENVNAME)"
  ops/serve.sh restart "$ENVNAME"
fi

sleep 2
curl -fsS "http://127.0.0.1:${PORT}/api/readyz" >/dev/null \
  || die "still unhealthy after rollback to $TARGET"
curl -fsS "http://127.0.0.1:${PORT}/api/healthz" >/dev/null \
  || die "healthz failed after rollback to $TARGET"

echo "✔ rolled back to $TARGET"
echo "   preserve=${PRESERVE}"
echo "   note: database was not restored; schema remains as-is"
