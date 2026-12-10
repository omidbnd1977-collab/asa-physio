"""Unit tests for RC-3 production pin guards (live SMS policy + release verify)."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from ops.production_pin_guards import (
    ALLOWED_LIVE_NOTIFY_PROVIDERS,
    EXPECTED_LIVE_SMS_SENDER,
    LIVE_POLICY_PRINT_KEYS,
    PIN_MIGRATE_SAFE_ENV,
    REQUIRED_LIVE_SERVICE,
    assert_live_pre_snapshot,
    assert_live_service_settings,
    assert_migrate_safe_env,
    assert_rollback_release_compatible,
    assert_safe_sms_settings,
    is_install_noise,
    list_unexpected_live_files,
    read_text_readonly,
    resolve_effective_env,
    verify_live_matches_release,
    verify_release_snapshot,
    write_live_pre_snapshot_markers,
)

ROOT = Path(__file__).resolve().parents[1]
DEPLOY_SH = ROOT / "ops" / "deploy_production_pin.sh"
GUARDS_PY = ROOT / "ops" / "production_pin_guards.py"
PYTHON = sys.executable


def test_live_policy_constants_match_documented_production():
    assert REQUIRED_LIVE_SERVICE == {
        "SMS_PROVIDER": "smsir",
        "REMINDER_BACKGROUND": "1",
    }
    assert EXPECTED_LIVE_SMS_SENDER == "9981800104"
    assert "SMS_SENDER" in LIVE_POLICY_PRINT_KEYS
    assert frozenset({"webhook", "smsir"}) == ALLOWED_LIVE_NOTIFY_PROVIDERS
    assert PIN_MIGRATE_SAFE_ENV == {
        "NOTIFY_PROVIDER": "webhook",
        "SMS_PROVIDER": "webhook",
        "REMINDER_BACKGROUND": "0",
    }
    # Live and migrate-child surfaces must stay distinct.
    assert REQUIRED_LIVE_SERVICE["SMS_PROVIDER"] != PIN_MIGRATE_SAFE_ENV["SMS_PROVIDER"]
    assert (
        REQUIRED_LIVE_SERVICE["REMINDER_BACKGROUND"] != PIN_MIGRATE_SAFE_ENV["REMINDER_BACKGROUND"]
    )


def test_envfile_smsir_wins_for_live_service(tmp_path: Path):
    """Intended live: smsir + REMINDER_BACKGROUND=1; NOTIFY may be webhook (historical sink)."""
    env_file = tmp_path / "runtime.env"
    env_file.write_text(
        "SMS_PROVIDER=smsir\nNOTIFY_PROVIDER=webhook\nREMINDER_BACKGROUND=1\n"
        f"SMS_SENDER={EXPECTED_LIVE_SMS_SENDER}\nSECRET=do-not-print\n",
        encoding="utf-8",
    )
    unit = tmp_path / "asa-physio.service"
    unit.write_text(
        "\n".join(
            [
                "[Service]",
                f"EnvironmentFile=-{env_file.as_posix()}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    env = resolve_effective_env([unit])
    proven = assert_live_service_settings(env)
    assert proven == {
        "SMS_PROVIDER": "smsir",
        "NOTIFY_PROVIDER": "webhook",
        "REMINDER_BACKGROUND": "1",
        "SMS_SENDER": EXPECTED_LIVE_SMS_SENDER,
    }
    assert env.get("SECRET") == "do-not-print"
    # Deprecated alias still points at live-service policy.
    assert assert_safe_sms_settings(env) == proven


def test_live_accepts_smsir_notify_provider(tmp_path: Path):
    """Go-live clinic alerts: NOTIFY_PROVIDER=smsir is production-legal on the live unit."""
    env_file = tmp_path / "runtime.env"
    env_file.write_text(
        "SMS_PROVIDER=smsir\nNOTIFY_PROVIDER=smsir\nREMINDER_BACKGROUND=1\n"
        f"SMS_SENDER={EXPECTED_LIVE_SMS_SENDER}\n",
        encoding="utf-8",
    )
    unit = tmp_path / "asa-physio.service"
    unit.write_text(f"[Service]\nEnvironmentFile={env_file.as_posix()}\n", encoding="utf-8")
    proven = assert_live_service_settings(resolve_effective_env([unit]))
    assert proven["NOTIFY_PROVIDER"] == "smsir"
    assert proven["SMS_PROVIDER"] == "smsir"
    assert proven["REMINDER_BACKGROUND"] == "1"
    assert proven["SMS_SENDER"] == EXPECTED_LIVE_SMS_SENDER


def test_unit_environment_overrides_envfile_for_live(tmp_path: Path):
    env_file = tmp_path / "runtime.env"
    env_file.write_text(
        "SMS_PROVIDER=webhook\nNOTIFY_PROVIDER=webhook\nREMINDER_BACKGROUND=0\n",
        encoding="utf-8",
    )
    unit = tmp_path / "asa-physio.service"
    unit.write_text(
        "\n".join(
            [
                "[Service]",
                f"EnvironmentFile=-{env_file.as_posix()}",
                "Environment=SMS_PROVIDER=smsir",
                "Environment=NOTIFY_PROVIDER=smsir",
                "Environment=REMINDER_BACKGROUND=1",
                f"Environment=SMS_SENDER={EXPECTED_LIVE_SMS_SENDER}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    proven = assert_live_service_settings(resolve_effective_env([unit]))
    assert proven == {
        "SMS_PROVIDER": "smsir",
        "NOTIFY_PROVIDER": "smsir",
        "REMINDER_BACKGROUND": "1",
        "SMS_SENDER": EXPECTED_LIVE_SMS_SENDER,
    }


def test_assert_live_rejects_migrate_child_values_on_service(tmp_path: Path):
    """webhook/webhook/0 is correct for migrate child, wrong for the live unit."""
    env_file = tmp_path / "runtime.env"
    env_file.write_text(
        "SMS_PROVIDER=webhook\nNOTIFY_PROVIDER=webhook\nREMINDER_BACKGROUND=0\n",
        encoding="utf-8",
    )
    unit = tmp_path / "asa-physio.service"
    unit.write_text(f"[Service]\nEnvironmentFile={env_file.as_posix()}\n", encoding="utf-8")
    env = resolve_effective_env([unit])
    with pytest.raises(RuntimeError, match="cannot prove live-service"):
        assert_live_service_settings(env)
    # Same values are valid as migrate-child overlays.
    assert assert_migrate_safe_env(env) == PIN_MIGRATE_SAFE_ENV


def test_assert_live_rejects_file_and_telegram_notify(tmp_path: Path):
    for bad in ("file", "telegram"):
        env_file = tmp_path / f"runtime-{bad}.env"
        env_file.write_text(
            f"SMS_PROVIDER=smsir\nNOTIFY_PROVIDER={bad}\nREMINDER_BACKGROUND=1\n"
            f"SMS_SENDER={EXPECTED_LIVE_SMS_SENDER}\n",
            encoding="utf-8",
        )
        unit = tmp_path / f"asa-{bad}.service"
        unit.write_text(f"[Service]\nEnvironmentFile={env_file.as_posix()}\n", encoding="utf-8")
        with pytest.raises(RuntimeError, match="NOTIFY_PROVIDER"):
            assert_live_service_settings(resolve_effective_env([unit]))


def test_assert_live_rejects_missing_keys(tmp_path: Path):
    unit = tmp_path / "asa-physio.service"
    unit.write_text("[Service]\nEnvironment=SMS_PROVIDER=smsir\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="missing:"):
        assert_live_service_settings(resolve_effective_env([unit]))


def test_drop_in_can_restore_live_policy(tmp_path: Path):
    base = tmp_path / "asa-physio.service"
    base.write_text(
        "[Service]\nEnvironment=SMS_PROVIDER=webhook\n"
        "Environment=NOTIFY_PROVIDER=webhook\nEnvironment=REMINDER_BACKGROUND=0\n",
        encoding="utf-8",
    )
    drop = tmp_path / "override.conf"
    drop.write_text(
        "[Service]\nEnvironment=SMS_PROVIDER=smsir\n"
        "Environment=NOTIFY_PROVIDER=webhook\nEnvironment=REMINDER_BACKGROUND=1\n"
        f"Environment=SMS_SENDER={EXPECTED_LIVE_SMS_SENDER}\n",
        encoding="utf-8",
    )
    env = resolve_effective_env([base, drop])
    proven = assert_live_service_settings(env)
    assert proven["SMS_PROVIDER"] == "smsir"
    assert proven["SMS_SENDER"] == EXPECTED_LIVE_SMS_SENDER
    assert proven["REMINDER_BACKGROUND"] == "1"
    assert proven["NOTIFY_PROVIDER"] == "webhook"


def test_migrate_safe_env_rejects_live_values():
    with pytest.raises(RuntimeError, match="cannot prove migrate-child"):
        assert_migrate_safe_env(
            {
                "SMS_PROVIDER": "smsir",
                "NOTIFY_PROVIDER": "smsir",
                "REMINDER_BACKGROUND": "1",
            }
        )


def test_read_text_readonly_uses_elevated_access_without_chmod(tmp_path: Path):
    """Unreadable EnvironmentFile is read via elevated access; mode/owner stay untouched."""
    secret = "do-not-print-secret-value-9f3a"
    env_file = tmp_path / "runtime-overrides.env"
    body = (
        "SMS_PROVIDER=smsir\n"
        "NOTIFY_PROVIDER=webhook\n"
        "REMINDER_BACKGROUND=1\n"
        f"SMS_SENDER={EXPECTED_LIVE_SMS_SENDER}\n"
        f"SMS_API_KEY={secret}\n"
    )
    env_file.write_text(body, encoding="utf-8")
    env_file.chmod(0o000)
    mode_before = env_file.stat().st_mode
    owner_before = (env_file.stat().st_uid, env_file.stat().st_gid)

    elev_calls: list[Path] = []

    def elev(path: Path) -> str:
        elev_calls.append(path)
        # Simulate sudo -n cat without changing the file.
        assert (path.stat().st_mode & 0o777) == 0
        return body

    text = read_text_readonly(env_file, elevated_reader=elev)
    assert "SMS_PROVIDER=smsir" in text
    assert elev_calls == [env_file]
    assert env_file.stat().st_mode == mode_before
    assert (env_file.stat().st_uid, env_file.stat().st_gid) == owner_before
    env_file.chmod(0o600)


def test_resolve_effective_env_reads_unreadable_envfile_via_elevated(tmp_path: Path):
    secret = "live-secret-must-stay-unread-in-logs"
    env_file = tmp_path / "runtime.env"
    env_file.write_text(
        "SMS_PROVIDER=smsir\nNOTIFY_PROVIDER=smsir\nREMINDER_BACKGROUND=1\n"
        f"SMS_SENDER={EXPECTED_LIVE_SMS_SENDER}\nSECRET_KEY={secret}\n",
        encoding="utf-8",
    )
    env_file.chmod(0o000)
    mode_before = stat.S_IMODE(env_file.stat().st_mode)

    unit = tmp_path / "asa-physio.service"
    unit.write_text(f"[Service]\nEnvironmentFile={env_file.as_posix()}\n", encoding="utf-8")

    def elev(path: Path) -> str:
        assert path == env_file
        return (
            "SMS_PROVIDER=smsir\nNOTIFY_PROVIDER=smsir\nREMINDER_BACKGROUND=1\n"
            f"SMS_SENDER={EXPECTED_LIVE_SMS_SENDER}\nSECRET_KEY={secret}\n"
        )

    env = resolve_effective_env([unit], elevated_reader=elev)
    proven = assert_live_service_settings(env)
    assert proven == {
        "SMS_PROVIDER": "smsir",
        "NOTIFY_PROVIDER": "smsir",
        "REMINDER_BACKGROUND": "1",
        "SMS_SENDER": EXPECTED_LIVE_SMS_SENDER,
    }
    assert env["SECRET_KEY"] == secret
    assert stat.S_IMODE(env_file.stat().st_mode) == mode_before
    env_file.chmod(0o600)


def test_assert_sms_cli_prints_only_policy_keys_never_secrets(tmp_path: Path):
    secret = "super-secret-api-key-should-not-appear"
    phone = "09121112233"
    env_file = tmp_path / "runtime.env"
    env_file.write_text(
        "SMS_PROVIDER=smsir\nNOTIFY_PROVIDER=webhook\nREMINDER_BACKGROUND=1\n"
        f"SMS_SENDER={EXPECTED_LIVE_SMS_SENDER}\n"
        f"SMS_API_KEY={secret}\nADMIN_NOTIFICATION_PHONE={phone}\n",
        encoding="utf-8",
    )
    unit = tmp_path / "asa-physio.service"
    unit.write_text(f"[Service]\nEnvironmentFile={env_file.as_posix()}\n", encoding="utf-8")

    proc = subprocess.run(
        [PYTHON, str(GUARDS_PY), "assert-sms", "--fragment", str(unit)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout
    for key in LIVE_POLICY_PRINT_KEYS:
        assert f"proven_live_{key}=" in out
    assert f"proven_live_SMS_SENDER={EXPECTED_LIVE_SMS_SENDER}" in out
    assert secret not in out
    assert phone not in out
    assert "SMS_API_KEY" not in out
    assert "ADMIN_NOTIFICATION_PHONE" not in out
    assert secret not in proc.stderr
    assert phone not in proc.stderr


def test_assert_live_rejects_wrong_or_missing_sms_sender(tmp_path: Path):
    """Previous service lines must not remain active; missing SMS_SENDER fails closed."""
    unit_missing = tmp_path / "asa-missing.service"
    unit_missing.write_text(
        "[Service]\nEnvironment=SMS_PROVIDER=smsir\n"
        "Environment=NOTIFY_PROVIDER=webhook\nEnvironment=REMINDER_BACKGROUND=1\n",
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="SMS_SENDER"):
        assert_live_service_settings(resolve_effective_env([unit_missing]))

    unit_old = tmp_path / "asa-old-line.service"
    unit_old.write_text(
        "[Service]\nEnvironment=SMS_PROVIDER=smsir\n"
        "Environment=NOTIFY_PROVIDER=webhook\nEnvironment=REMINDER_BACKGROUND=1\n"
        "Environment=SMS_SENDER=30004505000017\n",
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="service line"):
        assert_live_service_settings(resolve_effective_env([unit_old]))


def test_deploy_script_live_proof_is_readonly_no_chmod_chown_or_unit_edit():
    text = DEPLOY_SH.read_text(encoding="utf-8")
    sms_idx = text.index("prove live-service SMS/notify/reminder policy")
    # Preflight live proof ends before backup/DB work.
    backup_idx = text.index("sha_file()", sms_idx)
    live_proof = text[sms_idx:backup_idx]
    assert "assert-sms" in live_proof
    assert "systemctl edit" not in live_proof
    assert "systemctl set-environment" not in live_proof
    assert "systemctl restart" not in live_proof
    assert "Do not change file mode/owner" in text
    # Whole deploy script must not run mode/owner mutations (no chmod/chown commands).
    assert "chmod " not in text
    assert "chown " not in text
    assert "chmod\t" not in text
    assert "chown\t" not in text


def _complete_release(rel: Path, *, schema: str = "22", git_sha: str = "abc") -> None:
    for name in ("api", "migrations", "public"):
        d = rel / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "marker.txt").write_text("x", encoding="utf-8")
    (rel / "build_static.py").write_text("# ok\n", encoding="utf-8")
    (rel / "GIT_SHA").write_text(f"{git_sha}\n", encoding="utf-8")
    (rel / "SCRIPT_SOURCE_SHA").write_text("def\n", encoding="utf-8")
    (rel / "SCHEMA_MIGRATIONS").write_text(f"{schema}\n", encoding="utf-8")


def test_verify_release_requires_essential_paths(tmp_path: Path):
    rel = tmp_path / "releases" / "demo"
    rel.mkdir(parents=True)
    with pytest.raises(FileNotFoundError, match="missing directory api"):
        verify_release_snapshot(rel)

    _complete_release(rel)
    verify_release_snapshot(rel)


def test_verify_release_rejects_empty_dir(tmp_path: Path):
    rel = tmp_path / "rel"
    for name in ("api", "migrations", "public"):
        (rel / name).mkdir(parents=True)
    (rel / "build_static.py").write_text("x", encoding="utf-8")
    (rel / "GIT_SHA").write_text("x", encoding="utf-8")
    (rel / "SCRIPT_SOURCE_SHA").write_text("x", encoding="utf-8")
    (rel / "SCHEMA_MIGRATIONS").write_text("22\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="directory api is empty"):
        verify_release_snapshot(rel)


def test_assert_rollback_release_requires_schema_23(tmp_path: Path):
    rel = tmp_path / "releases" / "bad"
    _complete_release(rel, schema="19", git_sha="7db56b68deadbeef")
    with pytest.raises(RuntimeError, match="SCHEMA_MIGRATIONS=19"):
        assert_rollback_release_compatible(rel, expected_schema=23)


def test_assert_rollback_release_rejects_rc1_git_sha(tmp_path: Path):
    rel = tmp_path / "releases" / "rc1"
    _complete_release(rel, schema="23", git_sha="39bfa4d3ca4f9ab62086f66e4f5f6cd619af3635")
    with pytest.raises(RuntimeError, match="forbidden"):
        assert_rollback_release_compatible(rel, expected_schema=23)


def test_verify_live_matches_release_ok_and_detects_drift(tmp_path: Path):
    rel = tmp_path / "releases" / "good"
    live = tmp_path / "live"
    _complete_release(rel)
    for name in ("api", "migrations", "public"):
        d = live / name
        d.mkdir(parents=True)
        (d / "marker.txt").write_text("x", encoding="utf-8")
    (live / "build_static.py").write_text("# ok\n", encoding="utf-8")
    assert verify_live_matches_release(live, rel) >= 4

    (live / "api" / "marker.txt").write_text("changed\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="live files differ"):
        verify_live_matches_release(live, rel)


def test_verify_live_ignores_pycache_but_flags_real_extras(tmp_path: Path):
    rel = tmp_path / "releases" / "good"
    live = tmp_path / "live"
    _complete_release(rel)
    for name in ("api", "migrations", "public"):
        d = live / name
        d.mkdir(parents=True)
        (d / "marker.txt").write_text("x", encoding="utf-8")
    (live / "build_static.py").write_text("# ok\n", encoding="utf-8")
    cache = live / "api" / "__pycache__"
    cache.mkdir()
    (cache / "mod.cpython-312.pyc").write_bytes(b"\0\0")
    assert is_install_noise(Path("api/__pycache__/mod.cpython-312.pyc"))
    assert verify_live_matches_release(live, rel) >= 4

    (live / "api" / "orphan_real.py").write_text("print('x')\n", encoding="utf-8")
    extras = list_unexpected_live_files(live, rel)
    assert "api/orphan_real.py" in extras
    with pytest.raises(RuntimeError, match="extra="):
        verify_live_matches_release(live, rel)


def test_live_pre_snapshot_markers_and_assert(tmp_path: Path):
    rel = tmp_path / "releases" / "pre-rc3-live-demo"
    _complete_release(rel, schema="22", git_sha="832d95b8b37c3f46787596b307aaa844ae9052b3")
    write_live_pre_snapshot_markers(
        rel,
        git_sha="832d95b8b37c3f46787596b307aaa844ae9052b3",
        script_source_sha="9c91b49d3d1a2ceecab41cb402080d5f1b25e9d6",
        schema_migrations=22,
        dirty_count=3,
        dirty_status="dirty",
    )
    info = assert_live_pre_snapshot(rel, expected_schema=22)
    assert info["git_sha"].startswith("832d95b8")
    assert info["dirty_count"] == "3"
    with pytest.raises(RuntimeError, match="SCHEMA_MIGRATIONS=19"):
        write_live_pre_snapshot_markers(
            rel,
            git_sha="832d95b8b37c3f46787596b307aaa844ae9052b3",
            script_source_sha="abc",
            schema_migrations=19,
            dirty_count=0,
            dirty_status="clean",
        )
        assert_live_pre_snapshot(rel, expected_schema=22)


def test_deploy_script_fails_closed_on_release_copy_and_keeps_old_releases():
    text = DEPLOY_SH.read_text(encoding="utf-8")
    assert "git archive" in text
    assert "verify-live-install" in text
    assert "pre-rc3-live-" in text
    assert "assert-live-pre-snapshot" in text
    assert "local-preserve-" in text
    assert "unknown-extras" in text
    assert "rsync -a --delete" in text
    assert "systemctl restart" in text
    assert "rollback_after_install_failure" in text
    assert "run_bundle_rollback" in text
    assert "ROLLBACK_SH=" in text
    assert "REQUIRE_BUNDLE_GUARDS=1" in text
    assert 'verify_blob "$ROLLBACK_RELPATH" "$ROLLBACK_SH"' in text
    # Stage tests before live install.
    stage_idx = text.index("stage checks: ruff + pytest")
    install_idx = text.index("install staged release into live WorkingDirectory")
    assert stage_idx < install_idx
    assert "live paths not replaced yet" in text
    # Forbid mutating git invocations (comments may mention the words).
    assert "git checkout " not in text
    assert "git reset " not in text
    assert "git clean " not in text
    assert "git pull " not in text
    assert "checkout --detach" not in text
    assert "tail -n +6" not in text
    assert "verify-release" in text
    assert "assert-rollback-release" in text
    assert "SCHEMA_MIGRATIONS" in text
    assert "recorded_head=" in text
    assert "recorded_service_state=" in text
    assert "assert-sms" in text
    assert "Do not change file mode/owner" in text
    assert "systemctl show asa-physio -p Environment --value" not in text
    assert "ops.backup_core verify" in text
    assert "select-backup" in text
    assert "assert-backup-counts" in text
    assert "assert-appointment-documents" in text
    assert "asa-*.db.gz" not in text
    assert "BACKUP_KEEP=0" in text
    # Live preflight vs migrate-child overlays are documented separately.
    assert "live-service SMS/notify/reminder policy" in text
    assert "Child-only overlays" in text
    assert "parent unchanged" in text
    # Final summary must not claim live service stays on migrate-child overlays.
    assert "SMS_PROVIDER/NOTIFY remain webhook" not in text
    assert "live SMS/notify/reminder unchanged" in text
    assert "SMS_PROVIDER=smsir" in text
    assert "REMINDER_BACKGROUND=1" in text
    assert "NOTIFY_PROVIDER=proven live" in text
    assert "migrate child only used webhook/webhook/0 overlays" in text
    # Migrate child still forced to safe overlays.
    assert "NOTIFY_PROVIDER=webhook" in text
    assert "SMS_PROVIDER=webhook" in text
    assert "REMINDER_BACKGROUND=0" in text
    assert "python3 -m api.db --only" in text
    migrate_section = text[text.index("migrate only") :]
    assert "sed -i" not in migrate_section
    assert "tee" not in migrate_section.lower()
