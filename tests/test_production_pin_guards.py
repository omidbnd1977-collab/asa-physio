"""Unit tests for RC-1 production pin guards (SMS env resolve + release verify)."""

from __future__ import annotations

from pathlib import Path

import pytest

from ops.production_pin_guards import (
    assert_live_pre_snapshot,
    assert_rollback_release_compatible,
    assert_safe_sms_settings,
    is_install_noise,
    list_unexpected_live_files,
    resolve_effective_env,
    verify_live_matches_release,
    verify_release_snapshot,
    write_live_pre_snapshot_markers,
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


def test_assert_rollback_release_requires_schema_22(tmp_path: Path):
    rel = tmp_path / "releases" / "bad"
    _complete_release(rel, schema="19", git_sha="7db56b68deadbeef")
    with pytest.raises(RuntimeError, match="SCHEMA_MIGRATIONS=19"):
        assert_rollback_release_compatible(rel, expected_schema=22)


def test_assert_rollback_release_rejects_rc1_git_sha(tmp_path: Path):
    rel = tmp_path / "releases" / "rc1"
    _complete_release(rel, schema="22", git_sha="39bfa4d3ca4f9ab62086f66e4f5f6cd619af3635")
    with pytest.raises(RuntimeError, match="forbidden"):
        assert_rollback_release_compatible(rel, expected_schema=22)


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
    rel = tmp_path / "releases" / "pre-rc2-live-demo"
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
    assert "pre-rc2-live-" in text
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
    assert "systemctl show asa-physio -p Environment --value" not in text
    assert "ops.backup_core verify" in text
    assert "select-backup" in text
    assert "assert-backup-counts" in text
    assert "asa-*.db.gz" not in text
    assert "BACKUP_KEEP=0" in text
    assert "NOTIFY_PROVIDER=webhook" in text
    assert "SMS_PROVIDER=webhook" in text
    assert "REMINDER_BACKGROUND=0" in text
    assert "python3 -m api.db --only" in text
