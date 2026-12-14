"""Local checks for separating APP_SHA tree from SCRIPT_SHA deploy tooling (RC-4).

Pin deploy stages ``git archive APP_SHA`` (no ``.git``) then runs pytest inside
the stage. Those runs must still verify real git objects: the deploy script sets
``PIN_GIT_DIR`` to ``APP_REPO/.git`` and writes ``GIT_SHA`` /
``SCRIPT_SOURCE_SHA`` markers into the stage before pytest.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
# Application pin: admin_patient_registered + migrations through 0024 on RC-3 base.
# Stage overrides via GIT_SHA when present (see ``_resolved_app_sha``).
APP_SHA = "84ccf9d12df401403ad4ab3ab27cf00731ec9a0e"
RC1_APP_SHA = "39bfa4d3ca4f9ab62086f66e4f5f6cd619af3635"
RC2_PREV_APP_SHA = "7db56b68d74a330650bb1fad7c03dfccfaae2c16"
RC3_PREV_APP_SHA = "1bc68c85922835440ac99b30513da96636bceab0"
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
    "migrations/0024_sms_admin_patient_registered.sql": (
        "23d64850acdb8ca57f39d56ce9e52fe8cd7a39701275d507845321b280a63cc7"
    ),
}


def _git_dir_args() -> list[str]:
    """Prefer PIN_GIT_DIR (stage) so object reads work without a stage ``.git``."""
    pin = (os.environ.get("PIN_GIT_DIR") or "").strip()
    if pin:
        return ["--git-dir", pin]
    return []


def _git(*args: str) -> str:
    return subprocess.check_output(
        ["git", *_git_dir_args(), *args],
        cwd=ROOT,
        text=True,
    ).strip()


def _git_bytes(*args: str) -> bytes:
    return subprocess.check_output(
        ["git", *_git_dir_args(), *args],
        cwd=ROOT,
    )


def _git_ok(*args: str) -> bool:
    return (
        subprocess.run(
            ["git", *_git_dir_args(), *args],
            cwd=ROOT,
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


def _read_sha_marker(name: str) -> str | None:
    path = ROOT / name
    if not path.is_file():
        return None
    value = path.read_text(encoding="utf-8").strip()
    return value or None


def _resolved_app_sha() -> str:
    """APP pin: stage ``GIT_SHA`` marker wins; else the module constant."""
    return _read_sha_marker("GIT_SHA") or APP_SHA


def _resolved_script_sha() -> str:
    """SCRIPT pin: stage ``SCRIPT_SOURCE_SHA`` marker wins; else worktree HEAD."""
    marked = _read_sha_marker("SCRIPT_SOURCE_SHA")
    if marked:
        return marked
    return _git("rev-parse", "HEAD")


def _require_app_sha_ancestor_of(commit: str, *, app_sha: str | None = None) -> None:
    """Fail closed if APP_SHA is missing or not a true ancestor of ``commit``."""
    app = app_sha or _resolved_app_sha()
    if not _git_ok("cat-file", "-t", app):
        raise AssertionError(
            f"APP_SHA object missing: {app} — fetch full history (fetch-depth: 0); "
            "stage runs need PIN_GIT_DIR pointing at APP_REPO/.git"
        )
    if _git_ok("merge-base", "--is-ancestor", app, commit):
        return
    shallow = _git("rev-parse", "--is-shallow-repository")
    raise AssertionError(
        f"APP_SHA {app} is not an ancestor of {commit} "
        f"(shallow={shallow}). A later `git fetch --depth=1` after a full "
        "checkout truncates history and breaks this check; CI must keep full history."
    )


@pytest.fixture(scope="module")
def app_sha() -> str:
    sha = _resolved_app_sha()
    assert _git("cat-file", "-t", sha) == "commit"
    return sha


@pytest.fixture(scope="module")
def script_sha(app_sha: str) -> str:
    """SCRIPT_SHA from stage marker or HEAD; must carry pin tooling and descend from APP."""
    head = _resolved_script_sha()
    _require_app_sha_ancestor_of(head, app_sha=app_sha)
    for rel in (SCRIPT_PATH, EXTRACT_PATH, GUARDS_PATH, ROLLBACK_PATH):
        _git("cat-file", "-e", f"{head}:{rel}")
    return head


def test_app_pin_commit_exists_and_has_rc4_migrations_and_admin_reg(app_sha: str):
    assert _git("cat-file", "-t", app_sha) == "commit"
    for rel in PINNED_CHECKSUMS:
        body = _git_bytes("show", f"{app_sha}:{rel}")
        assert body.startswith(b"--")
    # RC-4 app pin must ship visit-documents + admin registration migration + module.
    assert _git_ok("cat-file", "-e", f"{app_sha}:migrations/0023_appointment_documents.sql")
    assert _git_ok("cat-file", "-e", f"{app_sha}:migrations/0024_sms_admin_patient_registered.sql")
    assert _git_ok("cat-file", "-e", f"{app_sha}:api/visit_docs.py")
    sms_py = _git_bytes("show", f"{app_sha}:api/sms.py").decode()
    assert "admin_patient_registered" in sms_py
    # Historical pins remain ancestors (rollback docs reference them).
    assert _git_ok("merge-base", "--is-ancestor", RC1_APP_SHA, app_sha)
    assert _git_ok("merge-base", "--is-ancestor", RC2_PREV_APP_SHA, app_sha)
    assert _git_ok("merge-base", "--is-ancestor", RC3_PREV_APP_SHA, app_sha)


def test_script_sha_tooling_differs_from_app_tree_pin_constants(script_sha: str, app_sha: str):
    """SCRIPT_SHA pin bytes install APP_SHA; APP tree may still carry a prior REQUIRED_SHA."""
    app_script = _git_bytes("show", f"{app_sha}:{SCRIPT_PATH}").decode()
    script_tooling = _git_bytes("show", f"{script_sha}:{SCRIPT_PATH}").decode()
    assert 'ALLOWED_MIG_VERSIONS="0018,0019,0020,0021,0022,0023,0024"' in script_tooling
    assert "EXPECTED_MIG_COUNT=24" in script_tooling
    assert f'REQUIRED_SHA="{app_sha}"' in script_tooling
    assert "wait-live-health" in script_tooling
    assert '--expected-migrations "$EXPECTED_MIG_COUNT"' in script_tooling
    assert "api/visit_docs.py" in script_tooling
    assert "assert-appointment-documents" in script_tooling
    assert "admin_patient_registered" in script_tooling
    assert "-u SMS_SENDER" in script_tooling
    assert "PIN_GIT_DIR=" in script_tooling
    # Application commit is an ancestor of the pin bump: its in-tree deploy script
    # still names the previous RC-3 REQUIRED_SHA until the SCRIPT_SHA pin commit updates it.
    if script_sha != app_sha:
        assert f'REQUIRED_SHA="{app_sha}"' not in app_script
        assert f'REQUIRED_SHA="{RC3_PREV_APP_SHA}"' in app_script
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
    assert "-u SMS_SENDER" in deploy
    assert 'PIN_GIT_DIR="' in deploy or "PIN_GIT_DIR=" in deploy
    # Must not invoke in-tree relative ops/rollback.sh for automatic rollback.
    assert 'ops/rollback.sh "$SAFE_ROLLBACK_TARGET"' not in deploy


def test_script_requires_descendant_relationship(script_sha: str, app_sha: str):
    _require_app_sha_ancestor_of(script_sha, app_sha=app_sha)
    assert _git_ok("merge-base", "--is-ancestor", app_sha, script_sha)


def test_ancestry_check_fails_closed_when_app_sha_not_ancestor(tmp_path: Path, app_sha: str):
    """Orphan commit proves we still require a real ancestor edge to APP_SHA."""
    orphan = subprocess.check_output(
        [
            "git",
            *_git_dir_args(),
            "-c",
            "user.name=pin-test",
            "-c",
            "user.email=pin-test@example.invalid",
            "commit-tree",
            f"{app_sha}^{{tree}}",
            "-m",
            "orphan pin ancestry probe",
        ],
        cwd=ROOT,
        text=True,
    ).strip()
    assert orphan
    assert orphan != app_sha
    # Orphan shares tree with APP_SHA but is not a descendant in history.
    assert not _git_ok("merge-base", "--is-ancestor", app_sha, orphan)
    with pytest.raises(AssertionError, match="not an ancestor"):
        _require_app_sha_ancestor_of(orphan, app_sha=app_sha)


def test_pinned_migration_checksums_at_app_sha(app_sha: str):
    for rel, digest in PINNED_CHECKSUMS.items():
        body = _git_bytes("show", f"{app_sha}:{rel}")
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
        "CHECKSUM_0024": PINNED_CHECKSUMS["migrations/0024_sms_admin_patient_registered.sql"],
    }
    for key, digest in mapping.items():
        assert f'{key}="{digest}"' in text
