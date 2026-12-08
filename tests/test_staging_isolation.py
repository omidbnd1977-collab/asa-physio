"""Staging must never target Production tree, port, unit, or database."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
ISOLATION = ROOT / "ops" / "staging_isolation.py"
DEPLOY_SH = ROOT / "ops" / "deploy.sh"
SERVE_SH = ROOT / "ops" / "serve.sh"
ROLLBACK_SH = ROOT / "ops" / "rollback.sh"
CI_YML = ROOT / ".github" / "workflows" / "ci.yml"
UNIT_EXAMPLE = ROOT / "ops" / "asa-physio-staging.service.example"
ENV_EXAMPLE = ROOT / ".env.example"


def test_staging_isolation_accepts_safe_params(tmp_path: Path):
    from ops.staging_isolation import check_staging_env

    info = check_staging_env(
        cwd=tmp_path,
        db_path="data/asa.db",
        port=8081,
        bind_host="127.0.0.1",
        unit_name="asa-physio-staging",
        require_staging_root=False,
    )
    assert info["port"] == 8081
    assert info["bind_host"] == "127.0.0.1"
    assert info["unit_name"] == "asa-physio-staging"
    assert str(info["db_path"]).endswith("data/asa.db")


def test_staging_isolation_rejects_production_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from ops import staging_isolation as si

    # Simulate production root without requiring it to exist on this machine.
    fake_prod = tmp_path / "opt" / "asa-physio"
    fake_prod.mkdir(parents=True)
    monkeypatch.setattr(si, "PRODUCTION_ROOT", fake_prod)

    with pytest.raises(SystemExit, match="production tree"):
        si.check_staging_env(
            cwd=fake_prod,
            db_path="data/asa.db",
            port=8081,
            bind_host="127.0.0.1",
        )


def test_staging_isolation_rejects_production_db_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from ops import staging_isolation as si

    fake_prod = tmp_path / "opt" / "asa-physio"
    (fake_prod / "data").mkdir(parents=True)
    db = fake_prod / "data" / "asa.db"
    db.write_text("", encoding="utf-8")
    monkeypatch.setattr(si, "PRODUCTION_ROOT", fake_prod)

    with pytest.raises(SystemExit, match="production database"):
        si.check_staging_env(
            cwd=tmp_path,
            db_path=db,
            port=8081,
            bind_host="127.0.0.1",
        )


@pytest.mark.parametrize("port", [8080, "8080"])
def test_staging_isolation_rejects_production_port(tmp_path: Path, port):
    from ops.staging_isolation import check_staging_env

    with pytest.raises(SystemExit, match="8080"):
        check_staging_env(
            cwd=tmp_path,
            db_path="data/asa.db",
            port=port,
            bind_host="127.0.0.1",
        )


def test_staging_isolation_rejects_public_bind_by_default(tmp_path: Path):
    from ops.staging_isolation import check_staging_env

    with pytest.raises(SystemExit, match="BIND_HOST"):
        check_staging_env(
            cwd=tmp_path,
            db_path="data/asa.db",
            port=8081,
            bind_host="0.0.0.0",
        )


def test_staging_isolation_rejects_production_unit(tmp_path: Path):
    from ops.staging_isolation import check_staging_env

    with pytest.raises(SystemExit, match="production unit"):
        check_staging_env(
            cwd=tmp_path,
            db_path="data/asa.db",
            port=8081,
            bind_host="127.0.0.1",
            unit_name="asa-physio",
        )


def test_staging_isolation_rejects_non_staging_unit(tmp_path: Path):
    from ops.staging_isolation import check_staging_env

    with pytest.raises(SystemExit, match="not allowed"):
        check_staging_env(
            cwd=tmp_path,
            db_path="data/asa.db",
            port=8081,
            bind_host="127.0.0.1",
            unit_name="something-else",
        )


def test_staging_isolation_require_root(tmp_path: Path):
    from ops.staging_isolation import check_staging_env

    with pytest.raises(SystemExit, match="REQUIRE_STAGING_ROOT"):
        check_staging_env(
            cwd=tmp_path,
            db_path="data/asa.db",
            port=8081,
            bind_host="127.0.0.1",
            require_staging_root=True,
        )


def test_cli_check_staging_ok(tmp_path: Path):
    proc = subprocess.run(
        [
            PYTHON,
            str(ISOLATION),
            "check-staging",
            "--cwd",
            str(tmp_path),
            "--db-path",
            "data/asa.db",
            "--port",
            "8081",
            "--bind-host",
            "127.0.0.1",
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "port=8081" in proc.stdout


def test_deploy_and_serve_scripts_wire_staging_isolation():
    deploy = DEPLOY_SH.read_text(encoding="utf-8")
    serve = SERVE_SH.read_text(encoding="utf-8")
    rollback = ROLLBACK_SH.read_text(encoding="utf-8")

    assert "ops.staging_isolation" in deploy
    assert '[[ "$ENVNAME" == "staging" ]]' in deploy
    assert "asa-physio-staging" in deploy
    assert "only asa-physio-staging" in deploy
    assert "sudo systemctl restart asa-physio-staging" in deploy
    assert 'sudo systemctl restart "$UNIT_NAME"' not in deploy
    assert "sudo systemctl restart asa-physio\n" not in deploy
    assert 'sudo systemctl restart asa-physio"' not in deploy

    assert "ops.staging_isolation" in serve
    assert '[ "$ENVNAME" = "staging" ]' in serve
    assert 'PORT="${PORT:-8081}"' in serve
    assert 'BIND_HOST="${BIND_HOST:-127.0.0.1}"' in serve
    # Non-staging retains historical defaults.
    assert 'PORT="${PORT:-8080}"' in serve
    assert 'BIND_HOST="${BIND_HOST:-0.0.0.0}"' in serve
    assert "--host 0.0.0.0" not in serve
    assert '--host "$BIND_HOST"' in serve

    assert 'UNIT_NAME="${UNIT_NAME:-asa-physio-staging}"' in rollback
    assert 'UNIT_NAME="${UNIT_NAME:-asa-physio}"' in rollback
    assert "staging rollback cannot restart" in rollback
    assert "production rollback cannot use staging unit" in rollback
    assert "sudo systemctl restart asa-physio-staging" in rollback
    assert "ops.staging_isolation" in rollback


def test_ci_staging_job_targets_asa_staging_only():
    text = CI_YML.read_text(encoding="utf-8")
    staging = text[text.index("deploy to staging") :]
    assert "cd /srv/asa-staging" in staging
    assert "REQUIRE_STAGING_ROOT=1" in staging
    assert "ops/deploy.sh staging" in staging
    assert "cd /srv/asa;" not in staging
    assert "/opt/asa-physio" not in staging
    assert "asa-physio.service" not in staging
    assert "needs: check" in text[text.index("  staging:") :]
    assert 'echo "ssh' not in staging


def test_staging_unit_example_is_isolated():
    from ops.staging_isolation import assert_unit_example_safe

    text = UNIT_EXAMPLE.read_text(encoding="utf-8")
    assert "WorkingDirectory=/srv/asa-staging" in text
    assert "EnvironmentFile=-/srv/asa-staging/.env.staging" in text
    assert "--host 127.0.0.1 --port 8081" in text
    assert "User=asa-staging" in text
    assert "Group=asa-staging" in text
    assert "Conflicts=" not in text
    assert "Conflicts=asa-physio.service" not in text
    assert "/opt/asa-physio" not in text
    assert "--port 8080" not in text
    assert_unit_example_safe(text)


def test_staging_unit_example_rejects_conflicts_directive():
    from ops.staging_isolation import assert_unit_example_safe

    toxic = UNIT_EXAMPLE.read_text(encoding="utf-8") + "\nConflicts=asa-physio.service\n"
    with pytest.raises(SystemExit, match="Conflicts="):
        assert_unit_example_safe(toxic)


def test_env_example_has_no_secrets_and_staging_safe_defaults():
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    assert "SECRET_KEY=" in text
    assert "SECRET_KEY=changeme" not in text
    assert "SECRET_KEY=sk-" not in text
    assert "PORT=8081" in text
    assert "BIND_HOST=127.0.0.1" in text
    assert "BEGIN " not in text
    assert "PRIVATE KEY" not in text


def test_serve_staging_defaults_reject_port_8080(tmp_path: Path):
    """Harness: staging branch of serve defaults must fail closed on PORT=8080."""
    import stat

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # Isolation module path via PYTHONPATH=repo root.
    harness = tmp_path / "serve_port_gate.sh"
    harness.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            set -euo pipefail
            ENVNAME=staging
            PORT=8080
            BIND_HOST=127.0.0.1
            DB_PATH=data/asa.db
            export PYTHONPATH={str(ROOT)!r}
            python3 -m ops.staging_isolation check-staging \\
              --cwd {str(tmp_path)!r} \\
              --db-path "$DB_PATH" \\
              --port "$PORT" \\
              --bind-host "$BIND_HOST"
            """
        ),
        encoding="utf-8",
    )
    harness.chmod(harness.stat().st_mode | stat.S_IXUSR)
    proc = subprocess.run(
        ["bash", str(harness)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
    )
    assert proc.returncode != 0
    assert "8080" in (proc.stdout + proc.stderr)
