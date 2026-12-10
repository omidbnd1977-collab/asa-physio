"""Local checks for separating APP_SHA tree from SCRIPT_SHA deploy tooling (RC-3)."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
# Application pin: visit-docs + migrations through 0023 + SMS line guard.
APP_SHA = "96f8a8767ee2c2ba0bf0f955f2fd4e46946240ae"
RC1_APP_SHA = "39bfa4d3ca4f9ab62086f66e4f5f6cd619af3635"
RC2_PREV_APP_SHA = "7db56b68d74a330650bb1fad7c03dfccfaae2c16"
SCRIPT_PATH = "ops/deploy_production_pin.sh"
EXTRACT_PATH = "ops/extract_production_pin_bundle.sh"
GUARDS_PATH = "ops/production_pin_guards.py"
ROLLBACK_PATH = "ops/rollback.sh"

PINNED_CHECKSUMS = {
    "migrations/0018_patient_sms_consent.sql": (
        "2e030029c07abf5f213548ce042b39c03a16f2408ff117d86cd65db5079e13af"
    ),
    "migrations/0019_sms_inbound_provider_msg_id.sql": (
        "61f27dca2286925f7694adb8ddf372c3e2d64b6e619220b02596219ce8303474"
    ),
    "migrations/0020_sms_live_eligible.sql": (
        "1525aeaa8d09d7a15737e617a078c367fc5260b2ddaca5c0c854e8ff8d0c2e50"
    ),
    "migrations/0021_sms_admin_live_unique.sql": (
        "91d5ae55cbeef2cb132a33f2271586961f73091a5343f03f6f61b3be770275bf"
    ),
    "migrations/0022_sms_uncertain_idempotent_cost.sql": (
        "1709cc31d1c2c4e4db355482f747218fcb5331506a72f229d214ac957a050b46"
    ),
    "migrations/0023_appointment_documents.sql": (
        "ccf86daebdd40014b4169e076f4dbc7b6550c02729c53b0c77e9fa152d3509f4"
    ),
}


def _git(*args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def _git_bytes(*args: str) -> bytes:
    return subprocess.check_output(["git", *args], cwd=ROOT)


def _git_ok(*args: str) -> bool:
    return (
        subprocess.run(
            ["git", *args],
            cwd=ROOT,
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


def _require_app_sha_ancestor_of(commit: str) -> None:
    """Fail closed if APP_SHA is missing or not a true ancestor of ``commit``."""
    if not _git_ok("cat-file", "-t", APP_SHA):
        raise AssertionError(
            f"APP_SHA object missing: {APP_SHA} — fetch full history (fetch-depth: 0)"
        )
    if _git_ok("merge-base", "--is-ancestor", APP_SHA, commit):
        return
    shallow = _git("rev-parse", "--is-shallow-repository")
    raise AssertionError(
        f"APP_SHA {APP_SHA} is not an ancestor of {commit} "
        f"(shallow={shallow}). A later `git fetch --depth=1` after a full "
        "checkout truncates history and breaks this check; CI must keep full history."
    )


@pytest.fixture(scope="module")
def script_sha() -> str:
    """SCRIPT_SHA is HEAD when it carries pin tooling and descends from APP_SHA."""
    head = _git("rev-parse", "HEAD")
    _require_app_sha_ancestor_of(head)
    for rel in (SCRIPT_PATH, EXTRACT_PATH, GUARDS_PATH, ROLLBACK_PATH):
        _git("cat-file", "-e", f"{head}:{rel}")
    return head


def test_app_pin_commit_exists_and_has_rc3_migrations_and_visit_docs():
    assert _git("cat-file", "-t", APP_SHA) == "commit"
    for rel in PINNED_CHECKSUMS:
        body = _git_bytes("show", f"{APP_SHA}:{rel}")
        assert body.startswith(b"--")
    # RC-3 app pin must ship visit-documents migration + module.
    assert _git_ok("cat-file", "-e", f"{APP_SHA}:migrations/0023_appointment_documents.sql")
    assert _git_ok("cat-file", "-e", f"{APP_SHA}:api/visit_docs.py")
    # Historical pins remain ancestors (rollback docs reference them).
    assert _git_ok("merge-base", "--is-ancestor", RC1_APP_SHA, APP_SHA)
    assert _git_ok("merge-base", "--is-ancestor", RC2_PREV_APP_SHA, APP_SHA)


def test_script_sha_tooling_differs_from_app_tree_pin_constants(script_sha: str):
    """SCRIPT_SHA pin bytes install APP_SHA; APP tree may still carry a prior REQUIRED_SHA literal."""
    app_script = _git_bytes("show", f"{APP_SHA}:{SCRIPT_PATH}").decode()
    script_tooling = _git_bytes("show", f"{script_sha}:{SCRIPT_PATH}").decode()
    assert 'ALLOWED_MIG_VERSIONS="0018,0019,0020,0021,0022,0023"' in script_tooling
    assert "EXPECTED_MIG_COUNT=23" in script_tooling
    assert f'REQUIRED_SHA="{APP_SHA}"' in script_tooling
    assert "wait-live-health" in script_tooling
    assert '--expected-migrations "$EXPECTED_MIG_COUNT"' in script_tooling
    assert "api/visit_docs.py" in script_tooling
    assert "assert-appointment-documents" in script_tooling
    # Application commit is an ancestor of the pin bump: its in-tree deploy script
    # still names the previous REQUIRED_SHA until the SCRIPT_SHA pin commit updates it.
    if script_sha != APP_SHA:
        assert f'REQUIRED_SHA="{APP_SHA}"' not in app_script
        assert 'ALLOWED_MIG_VERSIONS="0018,0019,0020,0021,0022,0023"' in app_script
        assert "EXPECTED_MIG_COUNT=23" in app_script


def test_extract_bundle_bytes_match_script_sha(tmp_path: Path, script_sha: str):
    """Simulate extract: write blobs from SCRIPT_SHA outside the app tree and verify hash-object."""
    bundle = tmp_path / "pin-bundle"
    bundle.mkdir()
    for rel, name in (
        (SCRIPT_PATH, "deploy_production_pin.sh"),
        (GUARDS_PATH, "production_pin_guards.py"),
        (ROLLBACK_PATH, "rollback.sh"),
        (EXTRACT_PATH, "extract_production_pin_bundle.sh"),
    ):
        out = bundle / name
        blob = _git_bytes("show", f"{script_sha}:{rel}")
        out.write_bytes(blob)
        expected = _git("rev-parse", f"{script_sha}:{rel}")
        actual = _git("hash-object", str(out))
        assert actual == expected, rel
        assert hashlib.sha256(blob).hexdigest() == hashlib.sha256(out.read_bytes()).hexdigest()


def test_extract_script_requires_and_records_rollback_blob():
    extract = (ROOT / EXTRACT_PATH).read_text(encoding="utf-8")
    assert 'ROLLBACK_PATH="ops/rollback.sh"' in extract
    assert "ROLLBACK_BLOB=" in extract
    assert "rollback=$OUT_ROLLBACK" in extract
    deploy = (ROOT / SCRIPT_PATH).read_text(encoding="utf-8")
    assert 'ROLLBACK_RELPATH="ops/rollback.sh"' in deploy
    assert 'verify_blob "$ROLLBACK_RELPATH" "$ROLLBACK_SH"' in deploy
    assert 'bash "$ROLLBACK_SH"' in deploy
    assert "REQUIRE_BUNDLE_GUARDS=1" in deploy
    # Must not invoke in-tree relative ops/rollback.sh for automatic rollback.
    assert 'ops/rollback.sh "$SAFE_ROLLBACK_TARGET"' not in deploy


def test_script_requires_descendant_relationship(script_sha: str):
    _require_app_sha_ancestor_of(script_sha)
    assert _git_ok("merge-base", "--is-ancestor", APP_SHA, script_sha)


def test_ancestry_check_fails_closed_when_app_sha_not_ancestor(tmp_path: Path):
    """Orphan commit proves we still require a real ancestor edge to APP_SHA."""
    orphan = subprocess.check_output(
        [
            "git",
            "-c",
            "user.name=pin-test",
            "-c",
            "user.email=pin-test@example.invalid",
            "commit-tree",
            f"{APP_SHA}^{{tree}}",
            "-m",
            "orphan pin ancestry probe",
        ],
        cwd=ROOT,
        text=True,
    ).strip()
    assert orphan
    assert orphan != APP_SHA
    # Orphan shares tree with APP_SHA but is not a descendant in history.
    assert not _git_ok("merge-base", "--is-ancestor", APP_SHA, orphan)
    with pytest.raises(AssertionError, match="not an ancestor"):
        _require_app_sha_ancestor_of(orphan)


def test_pinned_migration_checksums_at_app_sha():
    for rel, digest in PINNED_CHECKSUMS.items():
        body = _git_bytes("show", f"{APP_SHA}:{rel}")
        assert hashlib.sha256(body).hexdigest() == digest


def test_deploy_script_checksum_constants_match_app_sha_files(script_sha: str):
    text = _git_bytes("show", f"{script_sha}:{SCRIPT_PATH}").decode()
    mapping = {
        "CHECKSUM_0018": PINNED_CHECKSUMS["migrations/0018_patient_sms_consent.sql"],
        "CHECKSUM_0019": PINNED_CHECKSUMS["migrations/0019_sms_inbound_provider_msg_id.sql"],
        "CHECKSUM_0020": PINNED_CHECKSUMS["migrations/0020_sms_live_eligible.sql"],
        "CHECKSUM_0021": PINNED_CHECKSUMS["migrations/0021_sms_admin_live_unique.sql"],
        "CHECKSUM_0022": PINNED_CHECKSUMS["migrations/0022_sms_uncertain_idempotent_cost.sql"],
        "CHECKSUM_0023": PINNED_CHECKSUMS["migrations/0023_appointment_documents.sql"],
    }
    for key, digest in mapping.items():
        assert f'{key}="{digest}"' in text
