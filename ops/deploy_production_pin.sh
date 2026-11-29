#!/usr/bin/env bash
# Pinned Production deploy for ASA Physio RC-1 SMS attendance merge.
#
# Does NOT fetch, checkout, reset, or switch branches.
# Operator must already have HEAD at REQUIRED_SHA (after a prior git fetch).
#
# Usage (on VPS, after fetch + checkout to the pin SHA):
#   CONFIRM_PRODUCTION=YES bash ops/deploy_production_pin.sh
#
# Guarantees:
# - HEAD must equal REQUIRED_SHA exactly
# - working tree must be clean
# - verified backup before any DB/code side effects beyond the pin tree
# - migrations ONLY 0018 + 0019 (checksum-pinned); any other pending aborts
# - does not change SMS/Reminder runtime (systemd unit overrides stay in force)
# - on failure after migrate: print rollback hint; does NOT restore the DB
set -euo pipefail
cd "$(dirname "$0")/.."

REQUIRED_SHA="39bfa4d3ca4f9ab62086f66e4f5f6cd619af3635"
ENVNAME="production"
ALLOWED_MIG_VERSIONS="0018,0019"
EXPECTED_MIG_COUNT=19
MIG_0018="migrations/0018_patient_sms_consent.sql"
MIG_0019="migrations/0019_sms_inbound_provider_msg_id.sql"
# SHA-256 of migration bodies at REQUIRED_SHA (git show <sha>:path | sha256sum)
CHECKSUM_0018="2e030029c07abf5f213548ce042b39c03a16f2408ff117d86cd65db5079e13af"
CHECKSUM_0019="61f27dca2286925f7694adb8ddf372c3e2d64b6e619220b02596219ce8303474"

die() { echo "✘ $*" >&2; exit 1; }
log() { echo "▸ $*"; }

[[ "${CONFIRM_PRODUCTION:-}" == "YES" ]] || die \
  "refusing to run: set CONFIRM_PRODUCTION=YES for explicit production approval"

[[ -f ".env.${ENVNAME}" ]] || die "missing .env.${ENVNAME}"
# Load env for DB_PATH / PORT only — never print secret values.
set -a
# shellcheck disable=SC1090
. "./.env.${ENVNAME}"
set +a
: "${SECRET_KEY:?SECRET_KEY must be set in .env.${ENVNAME}}"

HEAD_SHA="$(git rev-parse HEAD 2>/dev/null || true)"
[[ -n "$HEAD_SHA" ]] || die "not a git repository / cannot read HEAD"
[[ "$HEAD_SHA" == "$REQUIRED_SHA" ]] || die \
  "HEAD is ${HEAD_SHA}, required ${REQUIRED_SHA} — checkout that commit yourself (no auto checkout)"

if [[ -n "$(git status --porcelain)" ]]; then
  die "working tree is dirty — commit/stash locally first; deploy pin will not modify git state"
fi

# Migration files must match the pinned checksums (tamper / wrong tree).
sha_file() { sha256sum "$1" | awk '{print $1}'; }
[[ -f "$MIG_0018" && -f "$MIG_0019" ]] || die "pinned migration files missing"
[[ "$(sha_file "$MIG_0018")" == "$CHECKSUM_0018" ]] || die "checksum mismatch: $MIG_0018"
[[ "$(sha_file "$MIG_0019")" == "$CHECKSUM_0019" ]] || die "checksum mismatch: $MIG_0019"

# SMS / Reminder must remain safe under systemd (do not rewrite unit or .env).
if command -v systemctl >/dev/null 2>&1; then
  UNIT_ENV="$(systemctl show asa-physio -p Environment --value 2>/dev/null || true)"
  echo "$UNIT_ENV" | tr ' ' '\n' | grep -qx 'SMS_PROVIDER=webhook' \
    || die "asa-physio unit must keep SMS_PROVIDER=webhook (no live SMS)"
  echo "$UNIT_ENV" | tr ' ' '\n' | grep -qx 'NOTIFY_PROVIDER=webhook' \
    || die "asa-physio unit must keep NOTIFY_PROVIDER=webhook"
  echo "$UNIT_ENV" | tr ' ' '\n' | grep -qx 'REMINDER_BACKGROUND=0' \
    || die "asa-physio unit must keep REMINDER_BACKGROUND=0"
  systemctl is-active --quiet asa-physio \
    || die "asa-physio service is not active before deploy"
fi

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
PRE_SESSIONS="$(count_sql "$DB_PATH" sessions)"
PRE_MIG="$(count_sql "$DB_PATH" schema_migrations)"
echo "   patients=${PRE_PATIENTS} appointments=${PRE_APPTS} sessions=${PRE_SESSIONS} schema_migrations=${PRE_MIG}"
[[ "$PRE_MIG" == "17" || "$PRE_MIG" == "18" || "$PRE_MIG" == "19" ]] || die \
  "unexpected schema_migrations count before migrate: ${PRE_MIG} (expected 17..19)"

log "backup"
ops/backup.sh
BACKUP="$(ls -1t "$BACKUP_DIR"/asa-*.db.gz 2>/dev/null | head -1 || true)"
[[ -n "$BACKUP" && -f "$BACKUP" ]] || die "backup file missing after ops/backup.sh"
gzip -t "$BACKUP" || die "backup gzip integrity failed: $BACKUP"

VERIFY_DB="$(mktemp "${TMPDIR:-/tmp}/asa-bak-XXXXXX.db")"
trap 'rm -f "$VERIFY_DB"' EXIT
gunzip -c "$BACKUP" > "$VERIFY_DB"
python3 - "$VERIFY_DB" "$PRE_PATIENTS" "$PRE_APPTS" "$PRE_SESSIONS" "$PRE_MIG" <<'PY'
import sqlite3, sys
db, p, a, s, m = sys.argv[1], *map(int, sys.argv[2:])
c = sqlite3.connect(db)
row = c.execute("PRAGMA integrity_check").fetchone()
assert row and row[0] == "ok", f"integrity_check failed: {row}"
got_p = c.execute("SELECT COUNT(*) FROM patients").fetchone()[0]
got_a = c.execute("SELECT COUNT(*) FROM appointments").fetchone()[0]
got_s = c.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
got_m = c.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
assert got_p == p and got_a == a and got_s == s and got_m == m, (
    f"backup counts mismatch: patients {got_p}/{p}, appointments {got_a}/{a}, "
    f"sessions {got_s}/{s}, schema_migrations {got_m}/{m}"
)
print("backup_verified integrity=ok counts_match")
c.close()
PY

log "checks (isolated from production DB)"
ruff check api tests build_static.py
ruff format --check api tests build_static.py
env -u DB_PATH -u BACKUP_DIR -u NOTIFY_PROVIDER -u NOTIFY_WEBHOOK -u NOTIFY_FILE \
    -u TELEGRAM_BOT_TOKEN -u TELEGRAM_CHAT_ID -u ALERT_WEBHOOK -u AI_API_KEY \
    -u SECRET_KEY -u APP_ENV -u STATIC_DIR \
    -u SMS_PROVIDER -u SMS_API_KEY -u SMS_WEBHOOK -u SMS_IR_ALLOWED_KINDS \
    python3 -m pytest -q

log "build static"
python3 work/build_pages.py >/dev/null
python3 build_static.py

log "migrate only ${ALLOWED_MIG_VERSIONS}"
python3 -m api.db --only "$ALLOWED_MIG_VERSIONS"
POST_MIG="$(count_sql "$DB_PATH" schema_migrations)"
[[ "$POST_MIG" == "$EXPECTED_MIG_COUNT" ]] || die \
  "schema_migrations after migrate is ${POST_MIG}, expected ${EXPECTED_MIG_COUNT}"

# Patient/appointment data must not shrink.
POST_PATIENTS="$(count_sql "$DB_PATH" patients)"
POST_APPTS="$(count_sql "$DB_PATH" appointments)"
POST_SESSIONS="$(count_sql "$DB_PATH" sessions)"
[[ "$POST_PATIENTS" == "$PRE_PATIENTS" ]] || die "patients count changed"
[[ "$POST_APPTS" == "$PRE_APPTS" ]] || die "appointments count changed"
[[ "$POST_SESSIONS" == "$PRE_SESSIONS" ]] || die "sessions count changed"

REL="$(date -u +%Y%m%dT%H%M%SZ)-$(git rev-parse --short HEAD)"
RELDIR="releases/$REL"
log "snapshot release $REL"
mkdir -p "$RELDIR"
cp -r api migrations public build_static.py "$RELDIR"/ 2>/dev/null || true
git rev-parse HEAD > "$RELDIR/GIT_SHA"
echo "$REL" > CURRENT_RELEASE
ls -1t releases 2>/dev/null | tail -n +6 | xargs -r -I{} rm -rf "releases/{}"

log "restart via systemd (preserves SMS/Reminder unit overrides)"
if command -v systemctl >/dev/null 2>&1; then
  sudo systemctl restart asa-physio
else
  die "systemctl not available — refusing ops/serve.sh (would bypass SMS safety overrides)"
fi

sleep 2
PORT="${PORT:-8080}"
READY="$(curl -fsS "http://127.0.0.1:${PORT}/api/readyz")" || die "readyz failed — run: ENVNAME=production ops/rollback.sh (DB restore needs separate approval)"
echo "$READY" | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d.get("ok") is True; m=d.get("db",{}).get("migrations"); assert m==19, m'
curl -fsS "http://127.0.0.1:${PORT}/api/healthz" >/dev/null || die "healthz failed"
curl -fsS -o /dev/null -w "%{http_code}" "http://127.0.0.1:${PORT}/booking" | grep -qx 200 \
  || die "booking page not 200"

echo "✔ pinned production deploy ok"
echo "   sha=${REQUIRED_SHA}"
echo "   schema_migrations=${POST_MIG}"
echo "   backup=${BACKUP}"
echo "   release=${REL}"
echo "   note: SMS_PROVIDER/NOTIFY remain webhook; REMINDER_BACKGROUND=0 (unit overrides)"
