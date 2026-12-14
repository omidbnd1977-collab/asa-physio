#!/usr/bin/env bash
# Extract Production pin deploy tooling from SCRIPT_SHA without changing HEAD.
#
# Separation of concerns (RC-4):
# - Application tree will run at APP_SHA (84ccf9d… — admin_patient_registered + migration 0024
#   on top of RC-3 visit-docs/SMS line; in-tree pin constants at APP_SHA still name RC-3)
# - Deploy/rollback/guards bytes come only from SCRIPT_SHA (RC-4 tooling; descendant of APP_SHA)
# - Does not rewrite live Production ENV / SMS allowlist; extract only prepares the bundle
#
# Does NOT: checkout, reset, migrate, restart, or touch the database.
#
# Usage:
#   APP_REPO=/opt/asa-physio \
#   PIN_BUNDLE_DIR=/opt/asa-physio-pin-bundle \
#   SCRIPT_SHA=<commit-with-ops/deploy_production_pin.sh> \
#   bash path/to/extract_production_pin_bundle.sh
#
# Bootstrap when this file is not yet on disk:
#   git -C "$APP_REPO" show "$SCRIPT_SHA:ops/extract_production_pin_bundle.sh" | \
#     APP_REPO=... PIN_BUNDLE_DIR=... SCRIPT_SHA=... bash
set -euo pipefail

APP_SHA="84ccf9d12df401403ad4ab3ab27cf00731ec9a0e"
SCRIPT_PATH="ops/deploy_production_pin.sh"
EXTRACT_PATH="ops/extract_production_pin_bundle.sh"
GUARDS_PATH="ops/production_pin_guards.py"
ROLLBACK_PATH="ops/rollback.sh"

die() { echo "✘ $*" >&2; exit 1; }
log() { echo "▸ $*"; }

APP_REPO="${APP_REPO:-}"
[[ -n "$APP_REPO" ]] || die "set APP_REPO to the application git directory"
[[ -d "$APP_REPO/.git" || -f "$APP_REPO/.git" ]] || die "APP_REPO is not a git work tree: $APP_REPO"

PIN_BUNDLE_DIR="${PIN_BUNDLE_DIR:-}"
[[ -n "$PIN_BUNDLE_DIR" ]] || die "set PIN_BUNDLE_DIR outside the app tree"

SCRIPT_SHA="${SCRIPT_SHA:-}"
[[ -n "$SCRIPT_SHA" ]] || die "set SCRIPT_SHA to the commit that contains $SCRIPT_PATH"
SCRIPT_SHA="$(git -C "$APP_REPO" rev-parse --verify "${SCRIPT_SHA}^{commit}")"

APP_ABS="$(cd "$APP_REPO" && pwd -P)"
mkdir -p "$PIN_BUNDLE_DIR"
BUNDLE_ABS="$(cd "$PIN_BUNDLE_DIR" && pwd -P)"
case "$BUNDLE_ABS" in
  "$APP_ABS"|"$APP_ABS"/*) die "PIN_BUNDLE_DIR must not be inside APP_REPO ($APP_ABS)" ;;
esac

git -C "$APP_REPO" cat-file -t "$APP_SHA" >/dev/null 2>&1 \
  || die "missing APP_SHA object $APP_SHA — fetch origin main first"
git -C "$APP_REPO" cat-file -t "$SCRIPT_SHA" >/dev/null 2>&1 \
  || die "missing SCRIPT_SHA object $SCRIPT_SHA — fetch the deploy-fix commit"
git -C "$APP_REPO" merge-base --is-ancestor "$APP_SHA" "$SCRIPT_SHA" \
  || die "SCRIPT_SHA must be a descendant of APP_SHA ($APP_SHA)"
for rel in "$SCRIPT_PATH" "$GUARDS_PATH" "$ROLLBACK_PATH"; do
  git -C "$APP_REPO" cat-file -e "${SCRIPT_SHA}:${rel}" \
    || die "$rel not present in $SCRIPT_SHA"
done

OUT_DEPLOY="$BUNDLE_ABS/deploy_production_pin.sh"
OUT_GUARDS="$BUNDLE_ABS/production_pin_guards.py"
OUT_ROLLBACK="$BUNDLE_ABS/rollback.sh"
OUT_MANIFEST="$BUNDLE_ABS/MANIFEST.txt"

extract_blob_to() {
  local relpath="$1" dest="$2"
  git -C "$APP_REPO" show "${SCRIPT_SHA}:${relpath}" > "$dest"
  local expected actual
  expected="$(git -C "$APP_REPO" rev-parse "${SCRIPT_SHA}:${relpath}")"
  actual="$(git -C "$APP_REPO" hash-object "$dest")"
  [[ "$actual" == "$expected" ]] || die "extracted blob mismatch for $relpath"
  echo "$expected"
}

log "extracting pin tooling from $SCRIPT_SHA (leaving HEAD untouched)"
BEFORE_HEAD="$(git -C "$APP_REPO" rev-parse HEAD)"
deploy_blob="$(extract_blob_to "$SCRIPT_PATH" "$OUT_DEPLOY")"
chmod +x "$OUT_DEPLOY"
guards_blob="$(extract_blob_to "$GUARDS_PATH" "$OUT_GUARDS")"
rollback_blob="$(extract_blob_to "$ROLLBACK_PATH" "$OUT_ROLLBACK")"
chmod +x "$OUT_ROLLBACK"

if git -C "$APP_REPO" cat-file -e "${SCRIPT_SHA}:${EXTRACT_PATH}" 2>/dev/null; then
  OUT_EXTRACT="$BUNDLE_ABS/extract_production_pin_bundle.sh"
  extract_blob="$(extract_blob_to "$EXTRACT_PATH" "$OUT_EXTRACT")"
  chmod +x "$OUT_EXTRACT"
fi

AFTER_HEAD="$(git -C "$APP_REPO" rev-parse HEAD)"
[[ "$BEFORE_HEAD" == "$AFTER_HEAD" ]] || die "HEAD changed during extract — abort"

{
  echo "APP_SHA=$APP_SHA"
  echo "SCRIPT_SHA=$SCRIPT_SHA"
  echo "DEPLOY_BLOB=$deploy_blob"
  echo "GUARDS_BLOB=$guards_blob"
  echo "ROLLBACK_BLOB=$rollback_blob"
  echo "APP_REPO=$APP_ABS"
  echo "PIN_BUNDLE_DIR=$BUNDLE_ABS"
  echo "EXTRACTED_AT_UTC=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
} > "$OUT_MANIFEST"

echo "✔ pin bundle ready (git HEAD unchanged: $AFTER_HEAD)"
echo "   deploy=$OUT_DEPLOY"
echo "   guards=$OUT_GUARDS"
echo "   rollback=$OUT_ROLLBACK"
echo "   next (no git checkout/reset/clean/pull on Production):"
echo "     CONFIRM_PRODUCTION=YES APP_REPO=\"$APP_ABS\" SCRIPT_SOURCE_SHA=$SCRIPT_SHA \\"
echo "       bash \"$OUT_DEPLOY\""
echo "     # deploy stages APP_SHA via git archive, preserves live install paths,"
echo "     # installs into WorkingDirectory, then systemctl restart asa-physio"
echo "     # automatic/manual rollback uses $OUT_ROLLBACK + $OUT_GUARDS (never APP_REPO/ops)"
