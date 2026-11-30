#!/usr/bin/env bash
# Extract Production pin deploy tooling from SCRIPT_SHA without changing HEAD.
#
# Separation of concerns:
# - Application tree will run at APP_SHA (39bfa4d3…)
# - Deploy script bytes come only from SCRIPT_SHA (deploy-fix commit, e.g. f702119… or later)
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

APP_SHA="39bfa4d3ca4f9ab62086f66e4f5f6cd619af3635"
SCRIPT_PATH="ops/deploy_production_pin.sh"
EXTRACT_PATH="ops/extract_production_pin_bundle.sh"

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
git -C "$APP_REPO" cat-file -e "${SCRIPT_SHA}:${SCRIPT_PATH}" \
  || die "$SCRIPT_PATH not present in $SCRIPT_SHA"

OUT_DEPLOY="$BUNDLE_ABS/deploy_production_pin.sh"
OUT_MANIFEST="$BUNDLE_ABS/MANIFEST.txt"

log "extracting $SCRIPT_PATH from $SCRIPT_SHA (leaving HEAD untouched)"
BEFORE_HEAD="$(git -C "$APP_REPO" rev-parse HEAD)"
git -C "$APP_REPO" show "${SCRIPT_SHA}:${SCRIPT_PATH}" > "$OUT_DEPLOY"
chmod +x "$OUT_DEPLOY"

deploy_blob="$(git -C "$APP_REPO" rev-parse "${SCRIPT_SHA}:${SCRIPT_PATH}")"
deploy_file_hash="$(git -C "$APP_REPO" hash-object "$OUT_DEPLOY")"
[[ "$deploy_file_hash" == "$deploy_blob" ]] || die "extracted deploy script blob mismatch"

if git -C "$APP_REPO" cat-file -e "${SCRIPT_SHA}:${EXTRACT_PATH}" 2>/dev/null; then
  OUT_EXTRACT="$BUNDLE_ABS/extract_production_pin_bundle.sh"
  git -C "$APP_REPO" show "${SCRIPT_SHA}:${EXTRACT_PATH}" > "$OUT_EXTRACT"
  chmod +x "$OUT_EXTRACT"
  extract_blob="$(git -C "$APP_REPO" rev-parse "${SCRIPT_SHA}:${EXTRACT_PATH}")"
  extract_file_hash="$(git -C "$APP_REPO" hash-object "$OUT_EXTRACT")"
  [[ "$extract_file_hash" == "$extract_blob" ]] || die "extracted extract script blob mismatch"
fi

AFTER_HEAD="$(git -C "$APP_REPO" rev-parse HEAD)"
[[ "$BEFORE_HEAD" == "$AFTER_HEAD" ]] || die "HEAD changed during extract — abort"

{
  echo "APP_SHA=$APP_SHA"
  echo "SCRIPT_SHA=$SCRIPT_SHA"
  echo "DEPLOY_BLOB=$deploy_blob"
  echo "APP_REPO=$APP_ABS"
  echo "PIN_BUNDLE_DIR=$BUNDLE_ABS"
  echo "EXTRACTED_AT_UTC=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
} > "$OUT_MANIFEST"

echo "✔ pin bundle ready (git HEAD unchanged: $AFTER_HEAD)"
echo "   deploy=$OUT_DEPLOY"
echo "   next:"
echo "     git -C \"$APP_ABS\" checkout --detach $APP_SHA"
echo "     CONFIRM_PRODUCTION=YES APP_REPO=\"$APP_ABS\" SCRIPT_SOURCE_SHA=$SCRIPT_SHA \\"
echo "       bash \"$OUT_DEPLOY\""
