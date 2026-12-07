#!/usr/bin/env bash
# Pinned Production deploy for ASA Physio RC-2 (SMS schema catch-up through 0022).
#
# Designed to run from an *external* pin bundle (extracted from SCRIPT_SOURCE_SHA)
# against APP_REPO (/opt/asa-physio). systemd runs uvicorn from WorkingDirectory=APP_REPO,
# so this script stages APP_SHA bytes, verifies them, then installs into the live paths.
#
# Does NOT: git fetch/pull/checkout/reset/clean, prune old releases/backups, or restore DB.
# Does NOT require HEAD==APP_SHA or a clean worktree — live local edits under install paths
# are copied aside to data/local-preserve-<stamp>/ before install.
#
# Usage:
#   CONFIRM_PRODUCTION=YES \
#   APP_REPO=/opt/asa-physio \
#   SCRIPT_SOURCE_SHA=<deploy-fix-commit> \
#   bash /opt/asa-physio-pin-bundle/deploy_production_pin.sh
#
# Guarantees:
# - running script (+ guards module) bytes match git blobs at SCRIPT_SOURCE_SHA
# - release payload is built from REQUIRED_SHA via git archive (no checkout)
# - install is staged → verified → copied into live api/migrations/public/build_static.py
# - verified backup bundle before migrate; BACKUP_KEEP=0 (no prune)
# - migrations ONLY 0018..0022 (checksum-pinned); any other pending (e.g. 0023) aborts
# - SMS/notify/reminder proven safe from unit file + EnvironmentFile (fail-closed)
# - restart only via systemctl; health via readyz/healthz/booking
# - on post-install health failure: code rollback to schema-22 release (no DB restore)
# - rolling code back to RC-1 (39bfa4d3…) after these migrations is NOT assumed safe
set -euo pipefail

# Application pin: main tip that includes migrations 0020..0022 and excludes 0023.
REQUIRED_SHA="7db56b68d74a330650bb1fad7c03dfccfaae2c16"
ENVNAME="production"
ALLOWED_MIG_VERSIONS="0018,0019,0020,0021,0022"
EXPECTED_MIG_COUNT=22
MIG_0018="migrations/0018_patient_sms_consent.sql"
MIG_0019="migrations/0019_sms_inbound_provider_msg_id.sql"
MIG_0020="migrations/0020_sms_live_eligible.sql"
MIG_0021="migrations/0021_sms_admin_live_unique.sql"
MIG_0022="migrations/0022_sms_uncertain_idempotent_cost.sql"
# SHA-256 of migration bodies at REQUIRED_SHA (git show <sha>:path | sha256sum)
CHECKSUM_0018="2e030029c07abf5f213548ce042b39c03a16f2408ff117d86cd65db5079e13af"
CHECKSUM_0019="61f27dca2286925f7694adb8ddf372c3e2d64b6e619220b02596219ce8303474"
CHECKSUM_0020="1525aeaa8d09d7a15737e617a078c367fc5260b2ddaca5c0c854e8ff8d0c2e50"
CHECKSUM_0021="91d5ae55cbeef2cb132a33f2271586961f73091a5343f03f6f61b3be770275bf"
CHECKSUM_0022="1709cc31d1c2c4e4db355482f747218fcb5331506a72f229d214ac957a050b46"
SCRIPT_RELPATH="ops/deploy_production_pin.sh"
GUARDS_RELPATH="ops/production_pin_guards.py"
UNIT_NAME="asa-physio"
INSTALL_DIRS=(api migrations public)
INSTALL_FILES=(build_static.py)
RC1_FORBIDDEN_SHA="39bfa4d3ca4f9ab62086f66e4f5f6cd619af3635"

die() { echo "✘ $*" >&2; exit 1; }
log() { echo "▸ $*"; }

[[ "${CONFIRM_PRODUCTION:-}" == "YES" ]] || die \
  "refusing to run: set CONFIRM_PRODUCTION=YES for explicit production approval"

APP_REPO="${APP_REPO:-}"
[[ -n "$APP_REPO" ]] || die "set APP_REPO to the production application directory"
[[ -d "$APP_REPO/.git" || -f "$APP_REPO/.git" ]] || die "APP_REPO is not a git work tree"
APP_REPO="$(cd "$APP_REPO" && pwd -P)"

SCRIPT_SOURCE_SHA="${SCRIPT_SOURCE_SHA:-}"
[[ -n "$SCRIPT_SOURCE_SHA" ]] || die "set SCRIPT_SOURCE_SHA to the commit providing this script"
SCRIPT_SOURCE_SHA="$(git -C "$APP_REPO" rev-parse --verify "${SCRIPT_SOURCE_SHA}^{commit}")" \
  || die "cannot resolve SCRIPT_SOURCE_SHA"

git -C "$APP_REPO" cat-file -t "$REQUIRED_SHA" >/dev/null 2>&1 \
  || die "missing app pin object $REQUIRED_SHA in APP_REPO — fetch origin main (objects only)"
git -C "$APP_REPO" merge-base --is-ancestor "$REQUIRED_SHA" "$SCRIPT_SOURCE_SHA" \
  || die "SCRIPT_SOURCE_SHA must be a descendant of app pin $REQUIRED_SHA"

# Prove this running file is exactly the blob from SCRIPT_SOURCE_SHA (not a mixed tree copy).
SELF="$(readlink -f "$0" 2>/dev/null || python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$0")"
BUNDLE_DIR="$(dirname "$SELF")"
GUARDS_PY="$BUNDLE_DIR/production_pin_guards.py"
[[ -f "$GUARDS_PY" ]] || die "missing $GUARDS_PY next to deploy script — re-extract the pin bundle"

verify_blob() {
  local relpath="$1" file="$2"
  git -C "$APP_REPO" cat-file -e "${SCRIPT_SOURCE_SHA}:${relpath}" \
    || die "$relpath missing from $SCRIPT_SOURCE_SHA"
  local expected actual
  expected="$(git -C "$APP_REPO" rev-parse "${SCRIPT_SOURCE_SHA}:${relpath}")"
  actual="$(git -C "$APP_REPO" hash-object "$file")"
  [[ "$actual" == "$expected" ]] || die \
    "file does not match ${SCRIPT_SOURCE_SHA}:${relpath} — re-extract the pin bundle"
}

verify_blob "$SCRIPT_RELPATH" "$SELF"
verify_blob "$GUARDS_RELPATH" "$GUARDS_PY"

cd "$APP_REPO"

[[ -f ".env.${ENVNAME}" ]] || die "missing .env.${ENVNAME}"
set -a
# shellcheck disable=SC1090
. "./.env.${ENVNAME}"
set +a
: "${SECRET_KEY:?SECRET_KEY must be set in .env.${ENVNAME}}"

# --- Preflight identity (before any mutate): record HEAD + dirty + service; no git rewrite ---
log "preflight identity (before any change; no git checkout/reset/clean/pull)"
HEAD_SHA="$(git rev-parse HEAD)" || die "cannot record HEAD SHA"
[[ -n "$HEAD_SHA" ]] || die "empty HEAD SHA"
echo "   recorded_head=${HEAD_SHA}"
echo "   required_app_sha=${REQUIRED_SHA}"
if [[ "$HEAD_SHA" != "$REQUIRED_SHA" ]]; then
  echo "   note: HEAD differs from APP_SHA — install uses git archive of APP_SHA (no checkout)"
fi
DIRTY_COUNT="$(git status --porcelain | wc -l | tr -d ' ')"
echo "   recorded_dirty_paths=${DIRTY_COUNT}"
PREV_RELEASE="$(cat CURRENT_RELEASE 2>/dev/null || true)"
echo "   recorded_previous_release=${PREV_RELEASE:-<none>}"

command -v systemctl >/dev/null 2>&1 \
  || die "systemctl required for Production pin deploy (SMS safety + restart)"
command -v rsync >/dev/null 2>&1 || die "rsync required for staged install"

SERVICE_STATE="$(systemctl is-active "$UNIT_NAME" 2>/dev/null || true)"
[[ -n "$SERVICE_STATE" ]] || die "cannot record systemctl is-active for $UNIT_NAME"
echo "   recorded_service_state=${SERVICE_STATE}"
[[ "$SERVICE_STATE" == "active" ]] || die \
  "$UNIT_NAME must be active before deploy (got: ${SERVICE_STATE})"

SERVICE_SUBSTATE="$(systemctl show "$UNIT_NAME" -p SubState --value)" \
  || die "cannot record SubState for $UNIT_NAME"
[[ -n "$SERVICE_SUBSTATE" ]] || die "empty SubState for $UNIT_NAME"
echo "   recorded_service_substate=${SERVICE_SUBSTATE}"

FRAGMENT_PATH="$(systemctl show "$UNIT_NAME" -p FragmentPath --value)" \
  || die "cannot read FragmentPath for $UNIT_NAME"
[[ -n "$FRAGMENT_PATH" && -f "$FRAGMENT_PATH" ]] || die \
  "FragmentPath missing or unreadable for $UNIT_NAME (got: '${FRAGMENT_PATH:-}')"
echo "   recorded_unit_fragment=${FRAGMENT_PATH}"

DROP_IN_PATHS="$(systemctl show "$UNIT_NAME" -p DropInPaths --value 2>/dev/null || true)"
echo "   recorded_unit_drop_ins=${DROP_IN_PATHS:-<none>}"

# Prove SMS/notify/reminder from real unit + EnvironmentFile (not systemctl Environment alone).
log "prove SMS/Reminder safety from unit + EnvironmentFile"
SMS_ARGS=(--fragment "$FRAGMENT_PATH")
# shellcheck disable=SC2206
DROP_ARR=( $DROP_IN_PATHS )
for drop in "${DROP_ARR[@]+"${DROP_ARR[@]}"}"; do
  [[ -n "$drop" ]] || continue
  [[ -f "$drop" ]] || die "drop-in path not readable: $drop"
  SMS_ARGS+=(--drop-in "$drop")
done
python3 "$GUARDS_PY" assert-sms "${SMS_ARGS[@]}" \
  || die "SMS/Reminder safety not proven — refusing deploy (will not enable live SMS/Reminder)"

sha_file() { sha256sum "$1" | awk '{print $1}'; }

DB_PATH="${DB_PATH:-data/asa.db}"
BACKUP_DIR="${BACKUP_DIR:-data/backups}"
[[ -f "$DB_PATH" ]] || die "database not found at configured DB_PATH"

count_sql() {
  local db="$1" table="$2"
  python3 - "$db" "$table" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
t = sys.argv[2]
n = c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
print(n)
c.close()
PY
}

log "pre-counts from live DB"
PRE_PATIENTS="$(count_sql "$DB_PATH" patients)"
PRE_APPTS="$(count_sql "$DB_PATH" appointments)"
PRE_TREATMENT_SESSIONS="$(count_sql "$DB_PATH" treatment_sessions)"
PRE_MIG="$(count_sql "$DB_PATH" schema_migrations)"
echo "   patients=${PRE_PATIENTS} appointments=${PRE_APPTS} treatment_sessions=${PRE_TREATMENT_SESSIONS} schema_migrations=${PRE_MIG}"
# After RC-1 success Production is typically at 19; allow 17..22 for incomplete/re-run cases.
[[ "$PRE_MIG" == "17" || "$PRE_MIG" == "18" || "$PRE_MIG" == "19" \
   || "$PRE_MIG" == "20" || "$PRE_MIG" == "21" || "$PRE_MIG" == "22" ]] || die \
  "unexpected schema_migrations count before migrate: ${PRE_MIG} (expected 17..22)"

log "backup (new bundle format: asa-<stamp>/ with OK + manifest)"
# BACKUP_KEEP=0 → ops.backup_core skips retention prune (keep < 1).
# Pin deploy must never delete prior production backups.
BACKUP_KEEP=0 ops/backup.sh
BACKUP="$(python3 "$GUARDS_PY" select-backup "$BACKUP_DIR")" \
  || die "no complete OK backup bundle after ops/backup.sh (expected asa-<stamp>/)"
[[ -d "$BACKUP" ]] || die "selected backup is not a directory: $BACKUP"
# Official verify: OK marker, manifest, SHA256 sidecars, integrity_check=ok
python3 -m ops.backup_core verify "$BACKUP" \
  || die "ops.backup_core verify failed for $BACKUP — refusing migrate"
python3 "$GUARDS_PY" assert-backup-counts "$BACKUP" \
  --patients "$PRE_PATIENTS" \
  --appointments "$PRE_APPTS" \
  --treatment-sessions "$PRE_TREATMENT_SESSIONS" \
  --schema-migrations "$PRE_MIG" \
  || die "backup row counts do not match live DB — refusing migrate"
echo "   backup_bundle=${BACKUP}"

REL="$(date -u +%Y%m%dT%H%M%SZ)-$(git rev-parse --short "$REQUIRED_SHA")"
RELDIR="releases/$REL"
STAGE="data/.pin-stage-${REL}"
PRESERVE="data/local-preserve-${REL}"

cleanup_stage() {
  if [[ -d "$STAGE" ]]; then
    rm -rf "$STAGE"
  fi
}
trap cleanup_stage EXIT

log "stage APP_SHA payload into ${STAGE} (git archive; no checkout)"
rm -rf "$STAGE"
mkdir -p "$STAGE"
# Payload sources + builders needed to reproduce public/ from APP_SHA.
git -C "$APP_REPO" archive "$REQUIRED_SHA" \
  api migrations build_static.py site work \
  | tar -x -C "$STAGE" \
  || die "git archive of $REQUIRED_SHA failed"

log "build static inside stage"
(
  cd "$STAGE"
  python3 work/build_pages.py >/dev/null
  python3 build_static.py
) || die "staged static build failed"

[[ -f "$STAGE/$MIG_0018" && -f "$STAGE/$MIG_0019" && -f "$STAGE/$MIG_0020" \
   && -f "$STAGE/$MIG_0021" && -f "$STAGE/$MIG_0022" ]] \
  || die "pinned migration files missing from staged APP_SHA tree"
# Fail closed if appointment-documents migration appears in this app pin.
[[ ! -f "$STAGE/migrations/0023_appointment_documents.sql" ]] \
  || die "RC-2 pin refuses APP tree that contains migration 0023"
[[ "$(sha_file "$STAGE/$MIG_0018")" == "$CHECKSUM_0018" ]] || die "checksum mismatch: $MIG_0018"
[[ "$(sha_file "$STAGE/$MIG_0019")" == "$CHECKSUM_0019" ]] || die "checksum mismatch: $MIG_0019"
[[ "$(sha_file "$STAGE/$MIG_0020")" == "$CHECKSUM_0020" ]] || die "checksum mismatch: $MIG_0020"
[[ "$(sha_file "$STAGE/$MIG_0021")" == "$CHECKSUM_0021" ]] || die "checksum mismatch: $MIG_0021"
[[ "$(sha_file "$STAGE/$MIG_0022")" == "$CHECKSUM_0022" ]] || die "checksum mismatch: $MIG_0022"
[[ -d "$STAGE/public" && -n "$(ls -A "$STAGE/public" 2>/dev/null || true)" ]] \
  || die "staged public/ missing or empty after build"

printf '%s\n' "$REQUIRED_SHA" > "$STAGE/GIT_SHA"
printf '%s\n' "$SCRIPT_SOURCE_SHA" > "$STAGE/SCRIPT_SOURCE_SHA"
printf '%s\n' "$EXPECTED_MIG_COUNT" > "$STAGE/SCHEMA_MIGRATIONS"

log "snapshot immutable release $REL"
mkdir -p "$RELDIR"
# Fail closed on copy errors; never prune older releases in this pin path.
rsync -a \
  "$STAGE/api" "$STAGE/migrations" "$STAGE/public" \
  "$STAGE/build_static.py" \
  "$STAGE/GIT_SHA" "$STAGE/SCRIPT_SOURCE_SHA" "$STAGE/SCHEMA_MIGRATIONS" \
  "$RELDIR"/ \
  || die "release copy failed — aborting before live install"
python3 "$GUARDS_PY" verify-release "$RELDIR" \
  || die "release snapshot incomplete — aborting before live install"
python3 "$GUARDS_PY" assert-rollback-release "$RELDIR" \
  --expected-schema "$EXPECTED_MIG_COUNT" \
  --forbid-git-sha "$RC1_FORBIDDEN_SHA" \
  || die "release failed schema-22 rollback eligibility check"

log "preserve live install paths that will be replaced → ${PRESERVE}"
mkdir -p "$PRESERVE"
for d in "${INSTALL_DIRS[@]}"; do
  if [[ -e "$d" ]]; then
    rsync -a "$d" "$PRESERVE"/ || die "failed preserving live $d"
  fi
done
for f in "${INSTALL_FILES[@]}"; do
  if [[ -e "$f" ]]; then
    rsync -a "$f" "$PRESERVE"/ || die "failed preserving live $f"
  fi
done
echo "   preserve_dir=${PRESERVE}"

log "install staged release into live WorkingDirectory (api/migrations/public/build_static.py only)"
for d in "${INSTALL_DIRS[@]}"; do
  rsync -a --delete "$STAGE/$d/" "$d/" || die "live install failed for $d"
done
for f in "${INSTALL_FILES[@]}"; do
  rsync -a "$STAGE/$f" "$f" || die "live install failed for $f"
done

python3 "$GUARDS_PY" verify-live-install "$APP_REPO" "$RELDIR" \
  || die "live tree does not match release snapshot — refusing restart"
echo "$REL" > CURRENT_RELEASE || die "cannot write CURRENT_RELEASE"
echo "   installed_release=${REL}"
echo "   preserved_paths=${PRESERVE}"
echo "   untouched: data/ (except backup+preserve+stage), .env*, releases/*, backups"

log "checks against installed live tree (isolated from production DB)"
ruff check api tests build_static.py
ruff format --check api tests build_static.py
env -u DB_PATH -u BACKUP_DIR -u NOTIFY_PROVIDER -u NOTIFY_WEBHOOK -u NOTIFY_FILE \
    -u TELEGRAM_BOT_TOKEN -u TELEGRAM_CHAT_ID -u ALERT_WEBHOOK -u AI_API_KEY \
    -u SECRET_KEY -u APP_ENV -u STATIC_DIR \
    -u SMS_PROVIDER -u SMS_API_KEY -u SMS_WEBHOOK -u SMS_IR_ALLOWED_KINDS \
    python3 -m pytest -q

log "migrate only ${ALLOWED_MIG_VERSIONS}"
# .env.production may still list go-live values (e.g. NOTIFY_PROVIDER=telegram).
# api.config.Settings reads os.environ at import and rejects telegram in production.
# Override ONLY this migrate child process — never rewrite .env.production or the
# systemd unit (SMS/Reminder stay webhook/0 for the running service).
env \
  NOTIFY_PROVIDER=webhook \
  SMS_PROVIDER=webhook \
  REMINDER_BACKGROUND=0 \
  python3 -m api.db --only "$ALLOWED_MIG_VERSIONS"
POST_MIG="$(count_sql "$DB_PATH" schema_migrations)"
[[ "$POST_MIG" == "$EXPECTED_MIG_COUNT" ]] || die \
  "schema_migrations after migrate is ${POST_MIG}, expected ${EXPECTED_MIG_COUNT}"

POST_PATIENTS="$(count_sql "$DB_PATH" patients)"
POST_APPTS="$(count_sql "$DB_PATH" appointments)"
POST_TREATMENT_SESSIONS="$(count_sql "$DB_PATH" treatment_sessions)"
[[ "$POST_PATIENTS" == "$PRE_PATIENTS" ]] || die "patients count changed"
[[ "$POST_APPTS" == "$PRE_APPTS" ]] || die "appointments count changed"
[[ "$POST_TREATMENT_SESSIONS" == "$PRE_TREATMENT_SESSIONS" ]] || die "treatment_sessions count changed"

rollback_code_hint() {
  echo "   code rollback (schema ${EXPECTED_MIG_COUNT} only; no automatic DB restore):" >&2
  echo "     ENVNAME=production EXPECTED_SCHEMA=${EXPECTED_MIG_COUNT} \\" >&2
  echo "       ops/rollback.sh <schema-${EXPECTED_MIG_COUNT}-release-id>" >&2
}

log "restart via systemd (does not alter SMS/Reminder unit settings)"
if ! sudo systemctl restart "$UNIT_NAME"; then
  echo "✘ systemctl restart $UNIT_NAME failed" >&2
  rollback_code_hint
  die "restart failed"
fi

sleep 2
PORT="${PORT:-8080}"
health_ok=1
READY="$(curl -fsS "http://127.0.0.1:${PORT}/api/readyz")" || health_ok=0
if [[ "$health_ok" -eq 1 ]]; then
  echo "$READY" | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d.get("ok") is True; m=d.get("db",{}).get("migrations"); assert m==22, m' \
    || health_ok=0
fi
curl -fsS "http://127.0.0.1:${PORT}/api/healthz" >/dev/null || health_ok=0
curl -fsS -o /dev/null -w "%{http_code}" "http://127.0.0.1:${PORT}/booking" | grep -qx 200 \
  || health_ok=0

if [[ "$health_ok" -ne 1 ]]; then
  echo "✘ post-restart health checks failed" >&2
  if [[ -n "${PREV_RELEASE}" && -d "releases/${PREV_RELEASE}" ]]; then
    log "attempting code-only rollback to previous release ${PREV_RELEASE}"
    if ENVNAME=production EXPECTED_SCHEMA="$EXPECTED_MIG_COUNT" \
         FORBID_GIT_SHA="$RC1_FORBIDDEN_SHA" \
         ops/rollback.sh "$PREV_RELEASE"; then
      die "health failed after install; rolled back code to ${PREV_RELEASE} (DB not restored)"
    fi
    echo "✘ automatic rollback to ${PREV_RELEASE} also failed" >&2
  fi
  rollback_code_hint
  die "readyz/healthz/booking failed after restart"
fi

# Stage dir is disposable; keep preserve + backups + releases.
cleanup_stage
trap - EXIT

echo "✔ pinned production deploy ok (RC-2)"
echo "   recorded_head=${HEAD_SHA}"
echo "   recorded_service_state=${SERVICE_STATE}"
echo "   app_sha=${REQUIRED_SHA}"
echo "   script_sha=${SCRIPT_SOURCE_SHA}"
echo "   schema_migrations=${POST_MIG}"
echo "   backup=${BACKUP}"
echo "   release=${REL}"
echo "   preserve=${PRESERVE}"
echo "   installed_paths=api/,migrations/,public/,build_static.py"
echo "   note: SMS_PROVIDER/NOTIFY remain webhook; REMINDER_BACKGROUND=0 (proven from unit+EnvironmentFile)"
echo "   note: code rollback after migrate must target a release with SCHEMA_MIGRATIONS=${EXPECTED_MIG_COUNT} — not RC-1"
