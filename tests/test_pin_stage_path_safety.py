"""Fail-closed validation for pin deploy STAGE paths (no unsafe rm -rf)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from ops.production_pin_guards import (
    assert_safe_pin_stage,
    pin_stage_relpath,
    remove_safe_pin_stage,
    validate_release_id,
)

ROOT = Path(__file__).resolve().parents[1]
DEPLOY_SH = ROOT / "ops" / "deploy_production_pin.sh"
GUARDS_PY = ROOT / "ops" / "production_pin_guards.py"
PYTHON = sys.executable

VALID_REL = "20261208T070314Z-7db56b6"


def test_validate_release_id_accepts_deploy_format():
    assert validate_release_id(VALID_REL) == VALID_REL
    assert pin_stage_relpath(VALID_REL) == f"data/.pin-stage-{VALID_REL}"


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "../etc",
        "foo/bar",
        "20261208T070314Z-7db56b6/../x",
        "/tmp/evil",
        "not-a-stamp-7db56b6",
        "20261208T070314Z",
        ".20261208T070314Z-7db56b6",
        "20261208T070314Z-GGGGGGG",
    ],
)
def test_validate_release_id_rejects_unsafe_or_malformed(bad: str):
    with pytest.raises(ValueError):
        validate_release_id(bad)


def test_assert_safe_pin_stage_accepts_valid_relative_path(tmp_path: Path):
    app = tmp_path / "app"
    (app / "data").mkdir(parents=True)
    stage_rel = pin_stage_relpath(VALID_REL)
    path = assert_safe_pin_stage(app, stage_rel, release_id=VALID_REL)
    assert path == (app / stage_rel).resolve(strict=False)
    assert not path.exists()


def test_assert_safe_pin_stage_rejects_path_traversal(tmp_path: Path):
    app = tmp_path / "app"
    (app / "data").mkdir(parents=True)
    with pytest.raises(ValueError, match=r"\.\."):
        assert_safe_pin_stage(
            app,
            f"data/.pin-stage-{VALID_REL}/../../etc",
            release_id=VALID_REL,
        )


def test_assert_safe_pin_stage_rejects_path_outside_project(tmp_path: Path):
    app = tmp_path / "app"
    (app / "data").mkdir(parents=True)
    outside = tmp_path / "outside" / f".pin-stage-{VALID_REL}"
    outside.parent.mkdir(parents=True)
    with pytest.raises(ValueError, match="refused"):
        assert_safe_pin_stage(app, outside, release_id=VALID_REL)


def test_assert_safe_pin_stage_rejects_absolute_mismatch(tmp_path: Path):
    app = tmp_path / "app"
    (app / "data").mkdir(parents=True)
    wrong = tmp_path / "other" / "data" / f".pin-stage-{VALID_REL}"
    wrong.parent.mkdir(parents=True)
    with pytest.raises(ValueError, match="refused"):
        assert_safe_pin_stage(app, wrong, release_id=VALID_REL)


def test_assert_safe_pin_stage_rejects_stage_symlink(tmp_path: Path):
    app = tmp_path / "app"
    data = app / "data"
    data.mkdir(parents=True)
    target = tmp_path / "elsewhere"
    target.mkdir()
    stage = data / f".pin-stage-{VALID_REL}"
    stage.symlink_to(target)
    with pytest.raises(RuntimeError, match="symlink"):
        assert_safe_pin_stage(app, f"data/.pin-stage-{VALID_REL}", release_id=VALID_REL)


def test_assert_safe_pin_stage_rejects_data_symlink(tmp_path: Path):
    app = tmp_path / "app"
    app.mkdir()
    real_data = tmp_path / "real-data"
    real_data.mkdir()
    (app / "data").symlink_to(real_data)
    with pytest.raises(RuntimeError, match="symlink"):
        assert_safe_pin_stage(app, f"data/.pin-stage-{VALID_REL}", release_id=VALID_REL)


def test_remove_safe_pin_stage_only_deletes_validated_dir(tmp_path: Path):
    app = tmp_path / "app"
    stage = app / "data" / f".pin-stage-{VALID_REL}"
    stage.mkdir(parents=True)
    marker = stage / "payload.txt"
    marker.write_text("x", encoding="utf-8")
    keep = app / "data" / "backups"
    keep.mkdir()
    (keep / "asa-keep").mkdir()
    (keep / "asa-keep" / "OK").write_text("1", encoding="utf-8")

    assert remove_safe_pin_stage(app, f"data/.pin-stage-{VALID_REL}", release_id=VALID_REL)
    assert not stage.exists()
    assert (keep / "asa-keep" / "OK").is_file()


def test_remove_safe_pin_stage_refuses_symlink_and_leaves_target(tmp_path: Path):
    app = tmp_path / "app"
    data = app / "data"
    data.mkdir(parents=True)
    victim = tmp_path / "victim-data"
    victim.mkdir()
    secret = victim / "do-not-delete.txt"
    secret.write_text("keep", encoding="utf-8")
    stage = data / f".pin-stage-{VALID_REL}"
    stage.symlink_to(victim)

    with pytest.raises(RuntimeError, match="symlink"):
        remove_safe_pin_stage(app, f"data/.pin-stage-{VALID_REL}", release_id=VALID_REL)
    assert secret.is_file()
    assert secret.read_text(encoding="utf-8") == "keep"


def test_remove_safe_pin_stage_noop_when_missing(tmp_path: Path):
    app = tmp_path / "app"
    (app / "data").mkdir(parents=True)
    assert remove_safe_pin_stage(app, f"data/.pin-stage-{VALID_REL}", release_id=VALID_REL) is False


def test_cli_assert_and_remove_safe_stage(tmp_path: Path):
    app = tmp_path / "app"
    stage = app / "data" / f".pin-stage-{VALID_REL}"
    stage.mkdir(parents=True)
    (stage / "x.txt").write_text("1", encoding="utf-8")

    ok = subprocess.run(
        [
            PYTHON,
            str(GUARDS_PY),
            "assert-safe-stage",
            "--app-repo",
            str(app),
            "--stage",
            f"data/.pin-stage-{VALID_REL}",
            "--release-id",
            VALID_REL,
            "--must-exist",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok.returncode == 0, ok.stderr
    assert "stage_ok=" in ok.stdout

    bad = subprocess.run(
        [
            PYTHON,
            str(GUARDS_PY),
            "assert-safe-stage",
            "--app-repo",
            str(app),
            "--stage",
            "../outside",
            "--release-id",
            VALID_REL,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode != 0
    assert (
        "✘" in bad.stderr
        or "refused" in (bad.stderr + bad.stdout).lower()
        or ".." in (bad.stderr + bad.stdout)
    )

    rm = subprocess.run(
        [
            PYTHON,
            str(GUARDS_PY),
            "remove-safe-stage",
            "--app-repo",
            str(app),
            "--stage",
            f"data/.pin-stage-{VALID_REL}",
            "--release-id",
            VALID_REL,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert rm.returncode == 0, rm.stderr
    assert "stage_removed=true" in rm.stdout
    assert not stage.exists()


def test_validation_failure_stops_deploy_contract_no_bare_rm():
    """Deploy must validate REL/STAGE and never use bare rm -rf on STAGE."""
    text = DEPLOY_SH.read_text(encoding="utf-8")
    assert "assert-release-id" in text
    assert "assert-safe-stage" in text
    assert "remove-safe-stage" in text
    assert "unsafe STAGE path" in text
    # Bare recursive delete of $STAGE removed from cleanup/stage setup.
    assert 'rm -rf "$STAGE"' not in text
    # cleanup_stage must call remove-safe-stage, not a shell recursive rm.
    cleanup = text[text.index("cleanup_stage()") : text.index("trap cleanup_stage EXIT")]
    assert "remove-safe-stage" in cleanup
    assert "rm -rf" not in cleanup
    assert "rm -r " not in cleanup
    # Stage setup validates before mkdir and after.
    stage_setup = text[text.index('log "stage APP_SHA payload') :]
    stage_setup = stage_setup[: stage_setup.index('git -C "$APP_REPO" archive')]
    assert "assert-safe-stage" in stage_setup
    assert "remove-safe-stage" in stage_setup
    assert "--must-exist" in stage_setup
    assert 'mkdir -p "$STAGE"' in stage_setup


def test_failed_validation_does_not_delete_unrelated_paths(tmp_path: Path):
    app = tmp_path / "app"
    (app / "data" / "backups" / "asa-keep").mkdir(parents=True)
    keep = app / "data" / "backups" / "asa-keep" / "OK"
    keep.write_text("1", encoding="utf-8")
    # Wrong release id vs stage name → refuse; backups untouched.
    stage = app / "data" / f".pin-stage-{VALID_REL}"
    stage.mkdir(parents=True)
    (stage / "x").write_text("x", encoding="utf-8")
    with pytest.raises(ValueError):
        remove_safe_pin_stage(
            app,
            f"data/.pin-stage-{VALID_REL}",
            release_id="20260101T000000Z-deadbee",
        )
    assert stage.is_dir()
    assert keep.read_text(encoding="utf-8") == "1"


def test_assert_safe_pin_stage_rejects_empty_and_project_root(tmp_path: Path):
    app = tmp_path / "app"
    (app / "data").mkdir(parents=True)
    with pytest.raises(ValueError):
        assert_safe_pin_stage(app, "", release_id=VALID_REL)
    with pytest.raises(ValueError, match="refused"):
        assert_safe_pin_stage(app, ".", release_id=VALID_REL)
    with pytest.raises(ValueError, match="refused"):
        assert_safe_pin_stage(app, app, release_id=VALID_REL)
    with pytest.raises(ValueError, match="refused"):
        assert_safe_pin_stage(app, "data", release_id=VALID_REL)


def test_assert_safe_pin_stage_rejects_lookalike_stage_names(tmp_path: Path):
    app = tmp_path / "app"
    (app / "data").mkdir(parents=True)
    lookalikes = [
        f"data/.pin-stage-{VALID_REL}-extra",
        f"data/.pin-stage-{VALID_REL}.bak",
        f"data/pin-stage-{VALID_REL}",
        f"data/.pin-stage-{VALID_REL}/nested",
    ]
    for bad in lookalikes:
        with pytest.raises((ValueError, RuntimeError)):
            assert_safe_pin_stage(app, bad, release_id=VALID_REL)


def test_assert_safe_pin_stage_rejects_app_repo_symlink(tmp_path: Path):
    real_app = tmp_path / "real-app"
    (real_app / "data").mkdir(parents=True)
    linked = tmp_path / "linked-app"
    linked.symlink_to(real_app)
    with pytest.raises(RuntimeError, match="symlink"):
        assert_safe_pin_stage(linked, f"data/.pin-stage-{VALID_REL}", release_id=VALID_REL)


def test_remove_does_not_follow_child_symlink_outside_stage(tmp_path: Path):
    """Child symlink inside STAGE must not cause outside deletion on remove."""
    app = tmp_path / "app"
    stage = app / "data" / f".pin-stage-{VALID_REL}"
    stage.mkdir(parents=True)
    outside = tmp_path / "outside-keep"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text("keep-me", encoding="utf-8")
    (stage / "leak").symlink_to(outside)
    (stage / "normal.txt").write_text("x", encoding="utf-8")

    assert remove_safe_pin_stage(app, f"data/.pin-stage-{VALID_REL}", release_id=VALID_REL)
    assert not stage.exists()
    assert secret.is_file()
    assert secret.read_text(encoding="utf-8") == "keep-me"


def test_deploy_registers_cleanup_trap_only_after_stage_validation():
    text = DEPLOY_SH.read_text(encoding="utf-8")
    assert_rel = text.index("assert-release-id")
    assert_stage = text.index("unsafe STAGE path — refusing deploy")
    trap_idx = text.index("trap cleanup_stage EXIT")
    assert assert_rel < assert_stage < trap_idx
    # First assert-safe-stage invocation is before the trap.
    first_safe = text.index("assert-safe-stage")
    assert first_safe < trap_idx
