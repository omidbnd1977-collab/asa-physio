"""Local checks for separating APP_SHA tree from SCRIPT_SHA deploy tooling."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
APP_SHA = "39bfa4d3ca4f9ab62086f66e4f5f6cd619af3635"
SCRIPT_PATH = "ops/deploy_production_pin.sh"
EXTRACT_PATH = "ops/extract_production_pin_bundle.sh"
GUARDS_PATH = "ops/production_pin_guards.py"


def _git(*args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def _git_bytes(*args: str) -> bytes:
    return subprocess.check_output(["git", *args], cwd=ROOT)


@pytest.fixture(scope="module")
def script_sha() -> str:
    """Current HEAD must contain the pin tooling and be a descendant of APP_SHA."""
    head = _git("rev-parse", "HEAD")
    _git("merge-base", "--is-ancestor", APP_SHA, head)
    # Tooling files must exist at HEAD.
    _git("cat-file", "-e", f"{head}:{SCRIPT_PATH}")
    _git("cat-file", "-e", f"{head}:{EXTRACT_PATH}")
    _git("cat-file", "-e", f"{head}:{GUARDS_PATH}")
    return head


def test_app_pin_commit_exists_and_has_migrations():
    assert _git("cat-file", "-t", APP_SHA) == "commit"
    for rel in (
        "migrations/0018_patient_sms_consent.sql",
        "migrations/0019_sms_inbound_provider_msg_id.sql",
    ):
        body = _git_bytes("show", f"{APP_SHA}:{rel}")
        assert body.startswith(b"--")
        # Must NOT contain deploy pin script (keeps concerns separated in history).
    # App pin predates tooling commit; deploy script may be absent there.
    missing = subprocess.run(
        ["git", "cat-file", "-e", f"{APP_SHA}:{SCRIPT_PATH}"],
        cwd=ROOT,
        capture_output=True,
    )
    assert missing.returncode != 0


def test_extract_bundle_bytes_match_script_sha(tmp_path: Path, script_sha: str):
    """Simulate extract: write blobs from SCRIPT_SHA outside the app tree and verify hash-object."""
    bundle = tmp_path / "pin-bundle"
    bundle.mkdir()
    for rel, name in (
        (SCRIPT_PATH, "deploy_production_pin.sh"),
        (GUARDS_PATH, "production_pin_guards.py"),
        (EXTRACT_PATH, "extract_production_pin_bundle.sh"),
    ):
        out = bundle / name
        blob = _git_bytes("show", f"{script_sha}:{rel}")
        out.write_bytes(blob)
        expected = _git("rev-parse", f"{script_sha}:{rel}")
        actual = _git("hash-object", str(out))
        assert actual == expected, rel
        assert hashlib.sha256(blob).hexdigest() == hashlib.sha256(out.read_bytes()).hexdigest()


def test_script_requires_descendant_relationship(script_sha: str):
    assert _git("merge-base", "--is-ancestor", APP_SHA, script_sha) == ""


def test_pinned_migration_checksums_at_app_sha():
    expected = {
        "migrations/0018_patient_sms_consent.sql": (
            "2e030029c07abf5f213548ce042b39c03a16f2408ff117d86cd65db5079e13af"
        ),
        "migrations/0019_sms_inbound_provider_msg_id.sql": (
            "61f27dca2286925f7694adb8ddf372c3e2d64b6e619220b02596219ce8303474"
        ),
    }
    for rel, digest in expected.items():
        body = _git_bytes("show", f"{APP_SHA}:{rel}")
        assert hashlib.sha256(body).hexdigest() == digest
