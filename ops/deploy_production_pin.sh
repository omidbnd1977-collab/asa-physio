#!/usr/bin/env bash
# Pinned Production deploy for ASA Physio RC-4 (admin_patient_registered + migration 0024).
# Previous RC-3 pin (APP_SHA 1bc68c8… / allowlist through 0023 / EXPECTED_MIG_COUNT=23) is
# unchanged on Production until this SCRIPT_SHA bundle is explicitly extracted and deployed.
#
# Designed to run from an *external* pin bundle (extracted from SCRIPT_SOURCE_SHA)
# against APP_REPO (/opt/asa-physio). systemd runs uvicorn from WorkingDirectory=APP_REPO,
# so this script stages APP_SHA bytes, verifies+tests them, then installs into live paths.
#
# Does NOT: git fetch/pull/checkout/reset/clean, prune old releases/backups, or restore DB.
# Does NOT require HEAD==APP_SHA or a clean worktree.
# Does NOT rewrite live SMS allowlist / NOTIFY / REMINDER unit settings.
#
# Phase order (fail closed; live files unchanged until stage tests pass):
#   1) preflight + SMS proof + DB backup
#   2) snapshot live api/migrations/public/build_static.py → releases/pre-rc3-live-…
#      with SCHEMA_MIGRATIONS=<live PRE_MIG>, HEAD, dirty markers (no live mutate)
#   3) git archive APP_SHA → stage; build static; checksum migrations 0018…0024
#   4) ruff + pytest INSIDE stage (before any live replace)
#   5) snapshot stage → releases/<rc4-id>/ (SCHEMA_MIGRATIONS=24)
#   6) preserve live extras explicitly; install stage → live; verify-live-install
#   7) migrate allowlist; systemctl restart; readyz/healthz/booking
#   8) any post-install failure → code rollback to pre-rc3-live snapshot (no DB restore)
#
# Usage:
#   CONFIRM_PRODUCTION=YES \
#   APP_REPO=/opt/asa-physio \
#   SCRIPT_SOURCE_SHA=<deploy-fix-commit> \
#   bash /opt/asa-physio-pin-bundle/deploy_production_pin.sh
set -euo pipefail

REQUIRED_SHA="84ccf9d12df401403ad4ab3ab27cf00731ec9a0e"
ENVNAME="production"
ALLOWED_MIG_VERSIONS="0018,0019,0020,0021,0022,0023,0024"
EXPECTED_MIG_COUNT=24
MIG_0018="migrations/0018_patient_sms_consent.sql"
MIG_0019="migrations/0019_sms_inbound_provider_msg_id.sql"
MIG_0020="migrations/0020_sms_live_eligible.sql"
MIG_0021="migrations/0021_sms_admin_live_unique.sql"
MIG_0022="migrations/0022_sms_uncertain_idempotent_cost.sql"
MIG_0023="migrations/0023_appointment_documents.sql"
MIG_0024="migrations/0024_sms_admin_patient_registered.sql"
CHECKSUM_0018="2e030029c07abf5f213548ce042b39c03a16f2408ff117d86cd65db5079e13af"
CHECKSUM_0019="61f27dca2286925f7694adb8ddf372c3e2d64b6e619220b02596219ce8303474"
CHECKSUM_0020="1525aeaa8d09d7a15737e617a078c367fc5260b2ddaca5c0c854e8ff8d0c2e50"
CHECKSUM_0021="91d5ae55cbeef2cb132a33f2271586961f73091a5343f03f6f61b3be770275bf"
CHECKSUM_0022="1709cc31d1c2c4e4db355482f747218fcb5331506a72f229d214ac957a050b46"
CHECKSUM_0023="ccf86daebdd40014b4169e076f4dbc7b6550c02729c53b0c77e9fa152d3509f4"
CHECKSUM_0024="23d64850acdb8ca57f39d56ce9e52fe8cd7a39701275d507845321b280a63cc7"
SCRIPT_RELPATH="ops/deploy_production_pin.sh"
GUARDS_RELPATH="ops/production_pin_guards.py"
ROLLBACK_RELPATH="ops/rollback.sh"
UNIT_NAME="asa-physio"
INSTALL_DIRS=(api migrations public)
INSTALL_FILES=(build_static.py)
RC1_FORBIDDEN_SHA="39bfa4d3ca4f9ab62086f66e4f5f6cd619af3635"
RC2_PREV_APP_SHA="7db56b68d74a330650bb1fad7c03dfccfaae2c16"
RC3_PREV_APP_SHA="1bc68c85922835440ac99b30513da96636bceab0"
RSYNC_EXCLUDES=(--exclude '__pycache__/' --exclude '*.pyc' --exclude '*.pyo' --exclude '.pytest_cache/')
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

SELF="$(readlink -f "$0" 2>/dev/null || python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$0")"
BUNDLE_DIR="$(dirname "$SELF")"
GUARDS_PY="$BUNDLE_DIR/production_pin_guards.py"
ROLLBACK_SH="$BUNDLE_DIR/rollback.sh"
[[ -f "$GUARDS_PY" ]] || die "missing $GUARDS_PY next to deploy script — re-extract the pin bundle"
[[ -f "$ROLLBACK_SH" ]] || die "missing $ROLLBACK_SH next to deploy script — re-extract the pin bundle"
# Pin tooling must live outside APP_REPO so an old in-tree ops/rollback.sh is never used.
case "$BUNDLE_DIR" in
  "$APP_REPO"|"$APP_REPO"/*) die "pin bundle must not be inside APP_REPO ($APP_REPO)" ;;
esac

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
verify_blob "$ROLLBACK_RELPATH" "$ROLLBACK_SH"
echo "   pin_bundle_dir=${BUNDLE_DIR}"
echo "   pin_rollback=${ROLLBACK_SH}"
echo "   pin_guards=${GUARDS_PY}"

cd "$APP_REPO"

[[ -f ".env.${ENVNAME}" ]] || die "missing .env.${ENVNAME}"
set -a
# shellcheck disable=SC1090
. "./.env.${ENVNAME}"
set +a
: "${SECRET_KEY:?SECRET_KEY must be set in .env.${ENVNAME}}"

log "preflight identity (before any change; no git checkout/reset/clean/pull)"
HEAD_SHA="$(git rev-parse HEAD)" || die "cannot record HEAD SHA"
[[ -n "$HEAD_SHA" ]] || die "empty HEAD SHA"
echo "   recorded_head=${HEAD_SHA}"
echo "   required_app_sha=${REQUIRED_SHA}"
if [[ "$HEAD_SHA" != "$REQUIRED_SHA" ]]; then
  echo "   note: HEAD differs from APP_SHA — install uses git archive of APP_SHA (no checkout)"
fi
DIRTY_PORCELAIN="$(git status --porcelain || true)"
DIRTY_COUNT="$(printf '%s\n' "$DIRTY_PORCELAIN" | sed '/^$/d' | wc -l | tr -d ' ')"
if [[ "$DIRTY_COUNT" == "0" ]]; then
  DIRTY_STATUS="clean"
else
  DIRTY_STATUS="dirty"
fi
echo "   recorded_dirty_paths=${DIRTY_COUNT}"
echo "   recorded_dirty_status=${DIRTY_STATUS}"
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

# Read-only live proof: assert-sms opens unit/EnvironmentFile or sudo -n cat.
# Do not change file mode/owner and do not edit/restart the unit here.
log "prove live-service SMS/notify/reminder policy from unit + EnvironmentFile (not migrate-child)"
SMS_ARGS=(--fragment "$FRAGMENT_PATH")
# shellcheck disable=SC2206
DROP_ARR=( $DROP_IN_PATHS )
for drop in "${DROP_ARR[@]+"${DROP_ARR[@]}"}"; do
  [[ -n "$drop" ]] || continue
  [[ -e "$drop" ]] || die "drop-in path missing: $drop"
  SMS_ARGS+=(--drop-in "$drop")
done
python3 "$GUARDS_PY" assert-sms "${SMS_ARGS[@]}" \
  || die "live-service SMS/notify/reminder policy not proven — refusing deploy (parent/systemd left unchanged)"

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
# RC-4 expects RC-3 already live (schema 23) or this pin already applied (24).
[[ "$PRE_MIG" == "23" || "$PRE_MIG" == "24" ]] || die \
  "unexpected schema_migrations count before migrate: ${PRE_MIG} (RC-4 requires 23 or 24)"

log "backup (new bundle format: asa-<stamp>/ with OK + manifest)"
BACKUP_KEEP=0 ops/backup.sh
BACKUP="$(python3 "$GUARDS_PY" select-backup "$BACKUP_DIR")" \
  || die "no complete OK backup bundle after ops/backup.sh (expected asa-<stamp>/)"
[[ -d "$BACKUP" ]] || die "selected backup is not a directory: $BACKUP"
python3 -m ops.backup_core verify "$BACKUP" \
  || die "ops.backup_core verify failed for $BACKUP — refusing migrate"
python3 "$GUARDS_PY" assert-backup-counts "$BACKUP" \
  --patients "$PRE_PATIENTS" \
  --appointments "$PRE_APPTS" \
  --treatment-sessions "$PRE_TREATMENT_SESSIONS" \
  --schema-migrations "$PRE_MIG" \
  || die "backup row counts do not match live DB — refusing migrate"
echo "   backup_bundle=${BACKUP}"

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
HEAD_SHORT="$(git rev-parse --short "$HEAD_SHA")"
PRE_REL="pre-rc3-live-${STAMP}-${HEAD_SHORT}"
PRE_RELDIR="releases/${PRE_REL}"
REL="${STAMP}-$(git rev-parse --short "$REQUIRED_SHA")"
python3 "$GUARDS_PY" assert-release-id "$REL" \
  || die "invalid REL for pin stage/preserve paths — refusing deploy"
RELDIR="releases/$REL"
STAGE="data/.pin-stage-${REL}"
PRESERVE="data/local-preserve-${REL}"
SAFE_ROLLBACK_TARGET="$PRE_REL"
SAFE_ROLLBACK_SCHEMA="$PRE_MIG"
LIVE_INSTALL_STARTED=0

# Fail closed: STAGE must be exactly APP_REPO/data/.pin-stage-<REL> (no .., abs escape, symlink).
python3 "$GUARDS_PY" assert-safe-stage \
  --app-repo "$APP_REPO" --stage "$STAGE" --release-id "$REL" \
  || die "unsafe STAGE path — refusing deploy"

cleanup_stage() {
  # Never delete STAGE via bare recursive rm. Validation failure leaves it for inspection.
  if ! python3 "$GUARDS_PY" remove-safe-stage \
    --app-repo "$APP_REPO" --stage "$STAGE" --release-id "$REL"; then
    echo "✘ STAGE cleanup refused or failed — path left in place for inspection" >&2
  fi
}
trap cleanup_stage EXIT

rollback_code_hint() {
  echo "   code rollback (schema ${SAFE_ROLLBACK_SCHEMA} only; no automatic DB restore):" >&2
  echo "     ENVNAME=production EXPECTED_SCHEMA=${SAFE_ROLLBACK_SCHEMA} FORBID_GIT_SHA= \\" >&2
  echo "     APP_REPO=${APP_REPO} GUARDS_PY=${GUARDS_PY} REQUIRE_BUNDLE_GUARDS=1 \\" >&2
  echo "       bash ${ROLLBACK_SH} ${SAFE_ROLLBACK_TARGET}" >&2
  echo "     # never use ${APP_REPO}/ops/rollback.sh (may be APP_SHA/RC-1 tooling)" >&2
}

run_bundle_rollback() {
  local target="$1"
  # Always the extracted SCRIPT_SOURCE_SHA rollback + guards — never APP_REPO/ops/*.
  ENVNAME=production \
  EXPECTED_SCHEMA="$SAFE_ROLLBACK_SCHEMA" \
  FORBID_GIT_SHA= \
  APP_REPO="$APP_REPO" \
  GUARDS_PY="$GUARDS_PY" \
  REQUIRE_BUNDLE_GUARDS=1 \
    bash "$ROLLBACK_SH" "$target"
}

rollback_after_install_failure() {
  local reason="$1"
  echo "✘ ${reason}" >&2
  if [[ "$LIVE_INSTALL_STARTED" != "1" ]]; then
    rollback_code_hint
    die "${reason} (live install not started; no code rollback needed)"
  fi
  log "attempting code-only rollback via pin bundle to ${SAFE_ROLLBACK_TARGET}"
  # Pre-live snapshot may carry a non-APP_SHA HEAD; do not apply RC-1 forbid here.
  # Rollback exit 10 = code install OK, post-restart health timed out (not install failure).
  local rb_rc=0
  if run_bundle_rollback "$SAFE_ROLLBACK_TARGET"; then
    die "${reason}; rolled back code to ${SAFE_ROLLBACK_TARGET} (DB not restored)"
  else
    rb_rc=$?
    if [[ "$rb_rc" -eq 10 ]]; then
      echo "✘ rollback CODE installed to ${SAFE_ROLLBACK_TARGET}, but post-restart health checks failed (exit=10)" >&2
      echo "   note: this is a health-check failure after successful rollback install — not an install failure" >&2
      rollback_code_hint
      die "${reason}; rollback install OK for ${SAFE_ROLLBACK_TARGET} but health checks failed after restart (exit=10; DB not restored)"
    fi
    echo "✘ automatic rollback to ${SAFE_ROLLBACK_TARGET} failed (exit=${rb_rc})" >&2
    rollback_code_hint
    die "${reason}; automatic rollback failed (exit=${rb_rc})"
  fi
}

# --- 2) Live pre-RC3 rollback snapshot (copy only; live paths unchanged) ---
log "snapshot live install paths → ${PRE_RELDIR} (SCHEMA_MIGRATIONS=${PRE_MIG}; no live mutate)"
[[ ! -e "$PRE_RELDIR" ]] || die "pre-snapshot path already exists: $PRE_RELDIR"
mkdir -p "$PRE_RELDIR"
for d in "${INSTALL_DIRS[@]}"; do
  [[ -d "$d" ]] || die "live missing required install dir before snapshot: $d"
  rsync -a "${RSYNC_EXCLUDES[@]}" "$d" "$PRE_RELDIR"/ || die "failed copying live $d into pre-snapshot"
done
for f in "${INSTALL_FILES[@]}"; do
  [[ -f "$f" ]] || die "live missing required install file before snapshot: $f"
  rsync -a "$f" "$PRE_RELDIR"/ || die "failed copying live $f into pre-snapshot"
done
python3 "$GUARDS_PY" write-live-pre-snapshot-markers "$PRE_RELDIR" \
  --git-sha "$HEAD_SHA" \
  --script-source-sha "$SCRIPT_SOURCE_SHA" \
  --schema-migrations "$PRE_MIG" \
  --dirty-count "$DIRTY_COUNT" \
  --dirty-status "$DIRTY_STATUS" \
  || die "failed writing pre-snapshot markers"
# Persist a short dirty summary (paths only; no file contents / secrets).
{
  echo "head_sha=${HEAD_SHA}"
  echo "dirty_count=${DIRTY_COUNT}"
  echo "dirty_status=${DIRTY_STATUS}"
  if [[ "$DIRTY_COUNT" != "0" ]]; then
    printf '%s\n' "$DIRTY_PORCELAIN"
  fi
} > "$PRE_RELDIR/DIRTY_STATUS.txt"
python3 "$GUARDS_PY" verify-release "$PRE_RELDIR" \
  || die "pre-snapshot incomplete"
python3 "$GUARDS_PY" assert-live-pre-snapshot "$PRE_RELDIR" \
  --expected-schema "$PRE_MIG" \
  || die "pre-snapshot failed schema-${PRE_MIG} validation"
# Eligible for rollback.sh (schema marker only; forbid SHA disabled at rollback time).
python3 "$GUARDS_PY" assert-rollback-release "$PRE_RELDIR" \
  --expected-schema "$PRE_MIG" \
  --forbid-git-sha "" \
  || die "pre-snapshot not rollback-eligible"
echo "   initial_rollback_target=${PRE_REL}"
echo "   initial_rollback_git_sha=${HEAD_SHA}"
echo "   initial_rollback_dirty=${DIRTY_STATUS} count=${DIRTY_COUNT}"

# --- 3) Stage APP_SHA (full tree for in-stage ruff/pytest) ---
log "stage APP_SHA payload into ${STAGE} (git archive; no checkout)"
python3 "$GUARDS_PY" assert-safe-stage \
  --app-repo "$APP_REPO" --stage "$STAGE" --release-id "$REL" \
  || die "unsafe STAGE path before mkdir — refusing deploy"
python3 "$GUARDS_PY" remove-safe-stage \
  --app-repo "$APP_REPO" --stage "$STAGE" --release-id "$REL" \
  || die "refusing to clear STAGE without safe-stage validation"
mkdir -p "$STAGE"
python3 "$GUARDS_PY" assert-safe-stage \
  --app-repo "$APP_REPO" --stage "$STAGE" --release-id "$REL" --must-exist \
  || die "STAGE failed post-mkdir safety check — refusing deploy"
git -C "$APP_REPO" archive "$REQUIRED_SHA" | tar -x -C "$STAGE" \
  || die "git archive of $REQUIRED_SHA failed"

log "build static inside stage"
(
  cd "$STAGE"
  python3 work/build_pages.py >/dev/null
  python3 build_static.py
) || die "staged static build failed — live untouched"

[[ -f "$STAGE/$MIG_0018" && -f "$STAGE/$MIG_0019" && -f "$STAGE/$MIG_0020" \
   && -f "$STAGE/$MIG_0021" && -f "$STAGE/$MIG_0022" && -f "$STAGE/$MIG_0023" \
   && -f "$STAGE/$MIG_0024" ]] \
  || die "pinned migration files missing from staged APP_SHA tree"
[[ -f "$STAGE/api/visit_docs.py" ]] || die "visit_docs.py missing from staged APP_SHA tree"
grep -q "admin_patient_registered" "$STAGE/api/sms.py" \
  || die "admin_patient_registered missing from staged api/sms.py"
case ",${ALLOWED_MIG_VERSIONS}," in
  *,0023,*) ;;
  *) die "RC-4 pin must allowlist migration 0023" ;;
esac
case ",${ALLOWED_MIG_VERSIONS}," in
  *,0024,*) ;;
  *) die "RC-4 pin must allowlist migration 0024" ;;
esac
[[ "$(sha_file "$STAGE/$MIG_0018")" == "$CHECKSUM_0018" ]] || die "checksum mismatch: $MIG_0018"
[[ "$(sha_file "$STAGE/$MIG_0019")" == "$CHECKSUM_0019" ]] || die "checksum mismatch: $MIG_0019"
[[ "$(sha_file "$STAGE/$MIG_0020")" == "$CHECKSUM_0020" ]] || die "checksum mismatch: $MIG_0020"
[[ "$(sha_file "$STAGE/$MIG_0021")" == "$CHECKSUM_0021" ]] || die "checksum mismatch: $MIG_0021"
[[ "$(sha_file "$STAGE/$MIG_0022")" == "$CHECKSUM_0022" ]] || die "checksum mismatch: $MIG_0022"
[[ "$(sha_file "$STAGE/$MIG_0023")" == "$CHECKSUM_0023" ]] || die "checksum mismatch: $MIG_0023"
[[ "$(sha_file "$STAGE/$MIG_0024")" == "$CHECKSUM_0024" ]] || die "checksum mismatch: $MIG_0024"
[[ -d "$STAGE/public" && -n "$(ls -A "$STAGE/public" 2>/dev/null || true)" ]] \
  || die "staged public/ missing or empty after build"

printf '%s\n' "$REQUIRED_SHA" > "$STAGE/GIT_SHA"
printf '%s\n' "$SCRIPT_SOURCE_SHA" > "$STAGE/SCRIPT_SOURCE_SHA"
printf '%s\n' "$EXPECTED_MIG_COUNT" > "$STAGE/SCHEMA_MIGRATIONS"

# --- 4) ruff + pytest in stage ONLY (before live replace) ---
log "stage checks: ruff + pytest (live paths not replaced yet)"
(
  cd "$STAGE"
  ruff check api tests build_static.py
  ruff format --check api tests build_static.py
  # Unset live secrets/paths (incl. SMS_SENDER) so stage pytest cannot inherit
  # Production env. PIN_GIT_DIR lets pin-bundle tests read objects from APP_REPO
  # while cwd is the git-archive stage (no .git). Does not modify live SMS config.
  env -u DB_PATH -u BACKUP_DIR -u NOTIFY_PROVIDER -u NOTIFY_WEBHOOK -u NOTIFY_FILE \
      -u TELEGRAM_BOT_TOKEN -u TELEGRAM_CHAT_ID -u ALERT_WEBHOOK -u AI_API_KEY \
      -u SECRET_KEY -u APP_ENV -u STATIC_DIR \
      -u SMS_PROVIDER -u SMS_API_KEY -u SMS_WEBHOOK -u SMS_IR_ALLOWED_KINDS \
      -u SMS_SENDER \
      PIN_GIT_DIR="$APP_REPO/.git" \
      python3 -m pytest -q
) || die "stage ruff/pytest failed — aborting before live install"

# --- 5) Immutable RC-4 release snapshot from stage ---
log "snapshot immutable RC-4 release $REL"
mkdir -p "$RELDIR"
rsync -a "${RSYNC_EXCLUDES[@]}" \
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
  || die "release failed schema-24 rollback eligibility check"

# --- 6) Preserve live + explicit extras, then install ---
log "preserve live install paths → ${PRESERVE}"
mkdir -p "$PRESERVE/install" "$PRESERVE/unknown-extras"
for d in "${INSTALL_DIRS[@]}"; do
  if [[ -e "$d" ]]; then
    rsync -a "$d" "$PRESERVE/install"/ || die "failed preserving live $d"
  fi
done
for f in "${INSTALL_FILES[@]}"; do
  if [[ -e "$f" ]]; then
    rsync -a "$f" "$PRESERVE/install"/ || die "failed preserving live $f"
  fi
done

log "detect non-noise live files absent from stage (will not silent-delete)"
EXTRAS_OUTPUT=""
if ! EXTRAS_OUTPUT="$(
  python3 "$GUARDS_PY" list-unexpected-live-files "$APP_REPO" "$STAGE"
)"; then
  die "failed to detect unexpected live files — refusing live install"
fi

mapfile -t LIVE_EXTRAS < <(
  printf '%s\n' "$EXTRAS_OUTPUT" |
    sed '/^unexpected_count=/d'
)
if ((${#LIVE_EXTRAS[@]})); then
  echo "   unexpected_live_files=${#LIVE_EXTRAS[@]} (copying to ${PRESERVE}/unknown-extras/)"
  for rel in "${LIVE_EXTRAS[@]}"; do
    [[ -n "$rel" ]] || continue
    echo "   - $rel"
    mkdir -p "$PRESERVE/unknown-extras/$(dirname "$rel")"
    rsync -a "$rel" "$PRESERVE/unknown-extras/$rel" \
      || die "failed preserving unexpected live file $rel"
  done
else
  echo "   unexpected_live_files=0"
fi

log "install staged release into live WorkingDirectory"
LIVE_INSTALL_STARTED=1
for d in "${INSTALL_DIRS[@]}"; do
  # --delete only after unexpected real files were copied to preserve/unknown-extras.
  # Noise (__pycache__ etc.) is excluded from delete/compare.
  rsync -a --delete "${RSYNC_EXCLUDES[@]}" "$STAGE/$d/" "$d/" \
    || rollback_after_install_failure "live install failed for $d"
done
for f in "${INSTALL_FILES[@]}"; do
  rsync -a "$STAGE/$f" "$f" \
    || rollback_after_install_failure "live install failed for $f"
done

python3 "$GUARDS_PY" verify-live-install "$APP_REPO" "$RELDIR" \
  || rollback_after_install_failure "live tree does not match release snapshot"
echo "$REL" > CURRENT_RELEASE \
  || rollback_after_install_failure "cannot write CURRENT_RELEASE"
echo "   installed_release=${REL}"
echo "   initial_rollback_target=${SAFE_ROLLBACK_TARGET}"
echo "   preserved_paths=${PRESERVE}"

# --- 7) migrate (post-install) then restart ---
# Child-only overlays (PIN_MIGRATE_SAFE_ENV). Do NOT rewrite unit/.env; live stays smsir/1.
log "migrate only ${ALLOWED_MIG_VERSIONS} (child: webhook/webhook/0; parent unchanged)"
if ! env \
  NOTIFY_PROVIDER=webhook \
  SMS_PROVIDER=webhook \
  REMINDER_BACKGROUND=0 \
  python3 -m api.db --only "$ALLOWED_MIG_VERSIONS"; then
  rollback_after_install_failure "migrate failed"
fi
POST_MIG="$(count_sql "$DB_PATH" schema_migrations)"
if [[ "$POST_MIG" != "$EXPECTED_MIG_COUNT" ]]; then
  rollback_after_install_failure \
    "schema_migrations after migrate is ${POST_MIG}, expected ${EXPECTED_MIG_COUNT}"
fi

POST_PATIENTS="$(count_sql "$DB_PATH" patients)"
POST_APPTS="$(count_sql "$DB_PATH" appointments)"
POST_TREATMENT_SESSIONS="$(count_sql "$DB_PATH" treatment_sessions)"
[[ "$POST_PATIENTS" == "$PRE_PATIENTS" ]] \
  || rollback_after_install_failure "patients count changed"
[[ "$POST_APPTS" == "$PRE_APPTS" ]] \
  || rollback_after_install_failure "appointments count changed"
[[ "$POST_TREATMENT_SESSIONS" == "$PRE_TREATMENT_SESSIONS" ]] \
  || rollback_after_install_failure "treatment_sessions count changed"

# Fail-closed visit-documents schema check BEFORE restart. Columns come from
# migration 0023 SQL (parsed), not a guessed list. Failure → code rollback only.
log "assert appointment_documents matches ${MIG_0023} (sqlite_master + columns + SELECT)"
if ! python3 "$GUARDS_PY" assert-appointment-documents \
  --db-path "$DB_PATH" \
  --migration "$MIG_0023"; then
  rollback_after_install_failure \
    "appointment_documents post-migrate check failed (table/columns/SELECT vs ${MIG_0023}; DB not restored)"
fi

log "restart via systemd (does not alter live SMS/notify/reminder unit settings)"
if ! sudo systemctl restart "$UNIT_NAME"; then
  rollback_after_install_failure "systemctl restart $UNIT_NAME failed"
fi

# Fail-closed health wait: up to 40 × 0.5s (same budget as CI boot smoke). Separate
# status lines for readyz / migrations / healthz / booking. Never treat timeout as success.
PORT="${PORT:-8080}"
log "wait for live health after restart (readyz+migrations+healthz+booking; max 40×0.5s)"
health_rc=0
python3 "$GUARDS_PY" wait-live-health \
  --port "$PORT" \
  --attempts 40 \
  --interval 0.5 \
  --expected-migrations "$EXPECTED_MIG_COUNT" \
  --require-booking \
  || health_rc=$?
if [[ "$health_rc" -ne 0 ]]; then
  rollback_after_install_failure \
    "post-restart health checks failed (exit=${health_rc}; code install already done — see wait-live-health failed_check)"
fi

cleanup_stage
trap - EXIT

echo "✔ pinned production deploy ok (RC-4)"
echo "   recorded_head=${HEAD_SHA}"
echo "   recorded_dirty_status=${DIRTY_STATUS}"
echo "   recorded_service_state=${SERVICE_STATE}"
echo "   app_sha=${REQUIRED_SHA}"
echo "   script_sha=${SCRIPT_SOURCE_SHA}"
echo "   previous_rc3_app_sha=${RC3_PREV_APP_SHA}"
echo "   previous_rc2_app_sha=${RC2_PREV_APP_SHA}"
echo "   schema_migrations=${POST_MIG}"
echo "   backup=${BACKUP}"
echo "   release=${REL}"
echo "   initial_rollback_target=${SAFE_ROLLBACK_TARGET}"
echo "   preserve=${PRESERVE}"
echo "   installed_paths=api/,migrations/,public/,build_static.py"
echo "   stage_tests=ruff+pytest (before live install)"
echo "   post_install_checks=migrate counts + systemctl restart + wait-live-health(40×0.5s, booking)"
echo "   note: live SMS/notify/reminder unchanged (SMS_PROVIDER=smsir, REMINDER_BACKGROUND=1, NOTIFY_PROVIDER=proven live); migrate child only used webhook/webhook/0 overlays"
echo "   note: SMS_IR_ALLOWED_KINDS not rewritten — admin_patient_registered stays logged until ENV approval"
echo "   note: code rollback target is schema-${SAFE_ROLLBACK_SCHEMA} snapshot ${SAFE_ROLLBACK_TARGET}"
