"""Regression: pin deploy/rollback post-restart health wait (retry + check separation)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ops.production_pin_guards import (
    DEFAULT_HEALTH_ATTEMPTS,
    DEFAULT_HEALTH_INTERVAL_S,
    EXIT_BOOKING,
    EXIT_HEALTHZ,
    EXIT_MIGRATIONS,
    EXIT_OK,
    EXIT_READYZ,
    EXIT_ROLLBACK_HEALTH,
    wait_live_health,
)

ROOT = Path(__file__).resolve().parents[1]
DEPLOY_SH = ROOT / "ops" / "deploy_production_pin.sh"
ROLLBACK_SH = ROOT / "ops" / "rollback.sh"


def _ready_body(*, ok: bool = True, migrations: int = 22) -> str:
    return json.dumps({"ok": ok, "db": {"ok": True, "migrations": migrations}})


class _ScriptedGetter:
    """Return canned (status, body) sequences per URL path suffix."""

    def __init__(self, scripts: dict[str, list[tuple[int, str]]]) -> None:
        self.scripts = {k: list(v) for k, v in scripts.items()}
        self.calls: list[str] = []

    def __call__(self, url: str) -> tuple[int, str]:
        self.calls.append(url)
        for key, seq in self.scripts.items():
            if url.endswith(key):
                if not seq:
                    return 0, ""
                return seq.pop(0)
        return 0, ""


def test_wait_defaults_match_ci_budget():
    assert DEFAULT_HEALTH_ATTEMPTS == 40
    assert DEFAULT_HEALTH_INTERVAL_S == 0.5


def test_slow_startup_succeeds_after_3_to_5_seconds_of_failures():
    """3–5s of refused/unready then healthy → ok within 40×0.5s budget."""
    # 8 failures ≈ 4s of intervals if we slept; we use sleeper spy instead of real time.
    refused = [(0, "")] * 8
    ready_ok = [(200, _ready_body())]
    health_ok = [(200, '{"ok":true}')]
    booking_ok = [(200, "<html/>")]
    getter = _ScriptedGetter(
        {
            "/api/readyz": refused + ready_ok,
            "/api/healthz": health_ok,
            "/booking": booking_ok,
        }
    )
    sleeps: list[float] = []

    result = wait_live_health(
        base_url="http://127.0.0.1:8080",
        attempts=40,
        interval_s=0.5,
        expected_migrations=22,
        require_booking=True,
        getter=getter,
        sleeper=sleeps.append,
    )
    assert result.ok is True
    assert result.exit_code == EXIT_OK
    assert result.attempts_used == 9
    assert len(sleeps) == 8
    assert sleeps == [0.5] * 8
    assert result.failed_check is None


def test_always_unhealthy_fails_closed():
    getter = _ScriptedGetter({"/api/readyz": [(0, "")] * 5})
    sleeps: list[float] = []
    result = wait_live_health(
        base_url="http://127.0.0.1:8080",
        attempts=5,
        interval_s=0.5,
        expected_migrations=22,
        require_booking=False,
        getter=getter,
        sleeper=sleeps.append,
    )
    assert result.ok is False
    assert result.exit_code == EXIT_READYZ
    assert result.failed_check == "readyz"
    assert result.attempts_used == 5
    assert len(sleeps) == 4  # no sleep after final attempt


def test_health_succeeds_on_second_attempt_rollback_style():
    """Rollback path (no booking): first attempt unready, second fully healthy."""
    getter = _ScriptedGetter(
        {
            "/api/readyz": [(0, ""), (200, _ready_body())],
            "/api/healthz": [(200, '{"ok":true}')],
        }
    )
    sleeps: list[float] = []
    result = wait_live_health(
        base_url="http://127.0.0.1:8080",
        attempts=40,
        interval_s=0.5,
        expected_migrations=22,
        require_booking=False,
        getter=getter,
        sleeper=sleeps.append,
    )
    assert result.ok is True
    assert result.attempts_used == 2
    assert sleeps == [0.5]
    assert "/booking" not in "".join(getter.calls)


@pytest.mark.parametrize(
    ("scripts", "failed", "exit_code", "require_booking"),
    [
        (
            {"/api/readyz": [(0, "")] * 3},
            "readyz",
            EXIT_READYZ,
            False,
        ),
        (
            {"/api/readyz": [(200, _ready_body(migrations=19))] * 3},
            "migrations",
            EXIT_MIGRATIONS,
            False,
        ),
        (
            {
                "/api/readyz": [(200, _ready_body())] * 3,
                "/api/healthz": [(503, "no")] * 3,
            },
            "healthz",
            EXIT_HEALTHZ,
            False,
        ),
        (
            {
                "/api/readyz": [(200, _ready_body())] * 3,
                "/api/healthz": [(200, '{"ok":true}')] * 3,
                "/booking": [(500, "err")] * 3,
            },
            "booking",
            EXIT_BOOKING,
            True,
        ),
    ],
)
def test_each_endpoint_failure_is_independent(scripts, failed, exit_code, require_booking):
    getter = _ScriptedGetter(scripts)
    result = wait_live_health(
        base_url="http://127.0.0.1:9",
        attempts=3,
        interval_s=0,
        expected_migrations=22,
        require_booking=require_booking,
        getter=getter,
        sleeper=lambda _s: None,
    )
    assert result.ok is False
    assert result.failed_check == failed
    assert result.exit_code == exit_code


def test_deploy_and_rollback_scripts_use_wait_live_health_not_sleep2():
    deploy = DEPLOY_SH.read_text(encoding="utf-8")
    rollback = ROLLBACK_SH.read_text(encoding="utf-8")
    assert "wait-live-health" in deploy
    assert "wait-live-health" in rollback
    assert "--attempts 40" in deploy
    assert "--interval 0.5" in deploy
    assert "--require-booking" in deploy
    assert "--attempts 40" in rollback
    assert "--interval 0.5" in rollback
    # Fixed single-shot wait removed from health paths.
    assert "sleep 2" not in deploy
    assert "sleep 2" not in rollback
    # Deploy must not declare success without health wait.
    assert "wait for live health after restart" in deploy
    health_section = deploy[deploy.index("wait for live health after restart") :]
    assert "rollback_after_install_failure" in health_section
    assert "health_rc" in health_section


def test_rollback_separates_install_ok_from_health_failure():
    rollback = ROLLBACK_SH.read_text(encoding="utf-8")
    assert "rollback_install_ok=" in rollback
    assert "health failure ≠ install failure" in rollback or (
        "health failure" in rollback and "install failure" in rollback
    )
    assert "exit 10" in rollback
    assert EXIT_ROLLBACK_HEALTH == 10
    # Old single-shot curl messages must be gone.
    assert "still unhealthy after rollback to $TARGET (readyz)" not in rollback
    assert "healthz failed after rollback to $TARGET" not in rollback


def test_deploy_distinguishes_rollback_health_exit_10_from_install_failure():
    deploy = DEPLOY_SH.read_text(encoding="utf-8")
    fail_fn = deploy[deploy.index("rollback_after_install_failure()") :]
    fail_fn = fail_fn[: fail_fn.index("\n}\n")]
    assert 'rb_rc" -eq 10' in fail_fn.replace(" ", "") or '[[ "$rb_rc" -eq 10 ]]' in fail_fn
    assert "rollback install OK" in fail_fn
    assert "not an install failure" in fail_fn
    assert "automatic rollback failed (exit=" in fail_fn
    # Post-install health failure message no longer pretends booking was the only check.
    assert "post-restart health checks failed" in deploy
    assert (
        'rollback_after_install_failure "readyz/healthz/booking failed after restart"' not in deploy
    )


def test_preserve_and_backup_contracts_unchanged_by_health_hardening():
    """Health wait must not weaken preserve/backup/install path contracts."""
    deploy = DEPLOY_SH.read_text(encoding="utf-8")
    assert "BACKUP_KEEP=0" in deploy
    assert "ops.backup_core verify" in deploy
    assert "assert-backup-counts" in deploy
    assert "local-preserve-" in deploy
    assert "unknown-extras" in deploy
    assert "rsync -a --delete" in deploy
    # data/backups not wiped; no git mutate.
    assert "git checkout " not in deploy
    assert "git reset " not in deploy
    assert "git clean " not in deploy
    assert "rm -rf data/backups" not in deploy
    assert "asa-*.db.gz" not in deploy
    # Install surface unchanged.
    assert "INSTALL_DIRS=(api migrations public)" in deploy
    assert "build_static.py" in deploy
