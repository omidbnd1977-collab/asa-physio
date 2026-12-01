"""Unit tests for RC-1 production pin guards (SMS env resolve + release verify)."""

from __future__ import annotations

from pathlib import Path

import pytest

from ops.production_pin_guards import (
    assert_safe_sms_settings,
    resolve_effective_env,
    verify_release_snapshot,
)

ROOT = Path(__file__).resolve().parents[1]
DEPLOY_SH = ROOT / "ops" / "deploy_production_pin.sh"


def test_envfile_overridden_by_unit_environment(tmp_path: Path):
    env_file = tmp_path / "runtime.env"
    env_file.write_text(
        "SMS_PROVIDER=smsir\nNOTIFY_PROVIDER=smsir\nREMINDER_BACKGROUND=1\nSECRET=do-not-print\n",
        encoding="utf-8",
    )
    unit = tmp_path / "asa-physio.service"
    unit.write_text(
        "\n".join(
            [
                "[Service]",
                f"EnvironmentFile=-{env_file.as_posix()}",
                "Environment=SMS_PROVIDER=webhook",
                "Environment=NOTIFY_PROVIDER=webhook",
                "Environment=REMINDER_BACKGROUND=0",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    env = resolve_effective_env([unit])
    proven = assert_safe_sms_settings(env)
    assert proven == {
        "SMS_PROVIDER": "webhook",
        "NOTIFY_PROVIDER": "webhook",
        "REMINDER_BACKGROUND": "0",
    }
    # Secret may be present in resolved env but must not be required/printed by assert.
    assert env.get("SECRET") == "do-not-print"


def test_assert_sms_fails_when_live_provider_wins(tmp_path: Path):
    env_file = tmp_path / "runtime.env"
    env_file.write_text(
        "SMS_PROVIDER=smsir\nNOTIFY_PROVIDER=webhook\nREMINDER_BACKGROUND=0\n", encoding="utf-8"
    )
    unit = tmp_path / "asa-physio.service"
    unit.write_text(
        f"[Service]\nEnvironmentFile={env_file.as_posix()}\n",
        encoding="utf-8",
    )
    env = resolve_effective_env([unit])
    with pytest.raises(RuntimeError, match="cannot prove SMS/Reminder safety"):
        assert_safe_sms_settings(env)


def test_drop_in_can_restore_safety(tmp_path: Path):
    base = tmp_path / "asa-physio.service"
    base.write_text(
        "[Service]\nEnvironment=SMS_PROVIDER=smsir\n"
        "Environment=NOTIFY_PROVIDER=webhook\nEnvironment=REMINDER_BACKGROUND=0\n",
        encoding="utf-8",
    )
    drop = tmp_path / "override.conf"
    drop.write_text("[Service]\nEnvironment=SMS_PROVIDER=webhook\n", encoding="utf-8")
    env = resolve_effective_env([base, drop])
    assert assert_safe_sms_settings(env)["SMS_PROVIDER"] == "webhook"


def test_verify_release_requires_essential_paths(tmp_path: Path):
    rel = tmp_path / "releases" / "demo"
    rel.mkdir(parents=True)
    with pytest.raises(FileNotFoundError, match="missing directory api"):
        verify_release_snapshot(rel)

    for name in ("api", "migrations", "public"):
        d = rel / name
        d.mkdir()
        (d / "marker.txt").write_text("x", encoding="utf-8")
    (rel / "build_static.py").write_text("# ok\n", encoding="utf-8")
    (rel / "GIT_SHA").write_text("abc\n", encoding="utf-8")
    (rel / "SCRIPT_SOURCE_SHA").write_text("def\n", encoding="utf-8")
    verify_release_snapshot(rel)


def test_verify_release_rejects_empty_dir(tmp_path: Path):
    rel = tmp_path / "rel"
    for name in ("api", "migrations", "public"):
        (rel / name).mkdir(parents=True)
    (rel / "build_static.py").write_text("x", encoding="utf-8")
    (rel / "GIT_SHA").write_text("x", encoding="utf-8")
    (rel / "SCRIPT_SOURCE_SHA").write_text("x", encoding="utf-8")
    with pytest.raises(RuntimeError, match="directory api is empty"):
        verify_release_snapshot(rel)


def test_deploy_script_fails_closed_on_release_copy_and_keeps_old_releases():
    text = DEPLOY_SH.read_text(encoding="utf-8")
    assert "cp -a api migrations public build_static.py" in text
    assert "|| true" not in text.split("snapshot release")[-1].split("restart via systemd")[0]
    # No automatic prune of prior releases in this pin path.
    assert "rm -rf" not in text
    assert "tail -n +6" not in text
    assert "verify-release" in text
    assert "recorded_head=" in text
    assert "recorded_service_state=" in text
    assert "assert-sms" in text
    # Must not rely solely on systemctl show -p Environment for SMS proof.
    assert "systemctl show asa-physio -p Environment --value" not in text
    # New backup bundle format via official verify (not legacy asa-*.db.gz).
    assert "ops.backup_core verify" in text
    assert "select-backup" in text
    assert "assert-backup-counts" in text
    assert "asa-*.db.gz" not in text
    # Pin deploy must disable retention prune of prior backups.
    assert "BACKUP_KEEP=0" in text
    # Migrate child must override go-live env (e.g. telegram) without editing .env.
    assert "NOTIFY_PROVIDER=webhook" in text
    assert "SMS_PROVIDER=webhook" in text
    assert "REMINDER_BACKGROUND=0" in text
    assert "python3 -m api.db --only" in text
