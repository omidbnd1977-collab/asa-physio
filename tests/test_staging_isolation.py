"""Staging must never target Production tree, port, unit, or database."""

from __future__ import annotations

import os
import re
import stat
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
RUNBOOK = ROOT / "docs" / "RUNBOOK.md"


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
    assert info["staging_venv_python"] == "/srv/asa-staging/.venv/bin/python"


def test_staging_isolation_rejects_production_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from ops import staging_isolation as si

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


def test_ownership_skips_missing_user_and_refuses_production_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from ops import staging_isolation as si

    fake_prod = tmp_path / "opt" / "asa-physio"
    fake_prod.mkdir(parents=True)
    monkeypatch.setattr(si, "PRODUCTION_ROOT", fake_prod)

    with pytest.raises(SystemExit, match="production tree"):
        si.ensure_staging_ownership(fake_prod, user="asa-staging", dry_run=True)

    out = si.ensure_staging_ownership(
        tmp_path, user="definitely-missing-asa-staging-user", dry_run=True
    )
    assert out == []


def test_deploy_and_serve_scripts_wire_staging_isolation():
    deploy = DEPLOY_SH.read_text(encoding="utf-8")
    serve = SERVE_SH.read_text(encoding="utf-8")
    rollback = ROLLBACK_SH.read_text(encoding="utf-8")

    assert "ops.staging_isolation" in deploy
    assert 'UNIT_NAME="asa-physio-staging"' in deploy
    assert "check-notify-safe" in deploy
    assert "restart_mode=systemd" in deploy
    assert "restart_mode=serve-user" in deploy
    assert "restart_mode=serve" in deploy
    assert "ensure-staging-ownership" in deploy
    assert "refusing to start staging uvicorn as root" in deploy
    assert "sudo systemctl restart asa-physio-staging" in deploy
    assert 'sudo systemctl restart "$UNIT_NAME"' not in deploy
    # Exclusive branches: systemd path must not also call serve.sh in the same arm.
    systemd_arm = deploy[
        deploy.index("restart_mode=systemd") : deploy.index("restart_mode=serve-user")
    ]
    assert "ops/serve.sh restart" not in systemd_arm
    assert "systemctl restart asa-physio\n" not in systemd_arm

    assert "ops.staging_isolation" in serve
    assert "check-notify-safe" in serve
    assert '[ "$ENVNAME" = "staging" ]' in serve
    assert 'PORT="${PORT:-8081}"' in serve
    assert 'BIND_HOST="${BIND_HOST:-127.0.0.1}"' in serve
    assert 'PORT="${PORT:-8080}"' in serve
    assert 'BIND_HOST="${BIND_HOST:-0.0.0.0}"' in serve
    assert "--host 0.0.0.0" not in serve
    assert '--host "$BIND_HOST"' in serve
    assert '--port "$PORT"' in serve

    # Safety gates must run before mutating steps / uvicorn start.
    assert deploy.index("check-notify-safe") < deploy.index("ops/backup.sh")
    assert deploy.index("check-notify-safe") < deploy.index("python3 -m api.db")
    assert deploy.index("check-notify-safe") < deploy.index('echo "▸ 7/7 restart"')
    assert serve.index("check-notify-safe") < serve.index("uvicorn api.main:app")

    # Staging rollback forces the staging unit even if UNIT_NAME was inherited.
    assert re.search(
        r'ENVNAME" == "staging".*?UNIT_NAME="asa-physio-staging"',
        rollback,
        flags=re.S,
    )
    assert 'UNIT_NAME="${UNIT_NAME:-asa-physio}"' in rollback
    assert "sudo systemctl restart asa-physio-staging" in rollback
    assert "ops.staging_isolation" in rollback
    # Staging arm hard-codes the staging unit; production arm keeps "$UNIT_NAME".
    staging_restart = rollback[
        rollback.index("restart via systemctl (asa-physio-staging)") : rollback.index(
            "restart via ops/serve.sh"
        )
    ]
    assert "asa-physio-staging" in staging_restart
    assert 'restart "$UNIT_NAME"' not in staging_restart


def test_rollback_staging_default_unit_ignores_inherited_production_unit(tmp_path: Path):
    """ENVNAME=staging always selects asa-physio-staging, never production."""
    rollback = ROLLBACK_SH.read_text(encoding="utf-8")
    start = rollback.index('ENVNAME="${ENVNAME:-staging}"')
    end = rollback.index('EXPECTED_SCHEMA="${EXPECTED_SCHEMA:-23}"', start)
    block = rollback[start:end]
    harness = tmp_path / "unit_default.sh"
    harness.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            set -euo pipefail
            ENVNAME=staging
            UNIT_NAME=asa-physio
            {block}
            echo "resolved_unit=$UNIT_NAME"
            """
        ),
        encoding="utf-8",
    )
    harness.chmod(harness.stat().st_mode | stat.S_IXUSR)
    proc = subprocess.run(
        ["bash", str(harness)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "resolved_unit=asa-physio-staging" in proc.stdout
    assert "resolved_unit=asa-physio\n" not in proc.stdout


def test_deploy_restart_is_exclusive_systemd_or_serve(tmp_path: Path):
    """With a fake systemctl unit present, only systemd restart runs (not serve.sh)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "actions.log"
    log.write_text("", encoding="utf-8")

    systemctl = bin_dir / "systemctl"
    systemctl.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            echo "systemctl:$*" >>{log!s}
            if [[ "$1" == "cat" && "$2" == "asa-physio-staging.service" ]]; then
              exit 0
            fi
            if [[ "$1" == "restart" && "$2" == "asa-physio-staging" ]]; then
              exit 0
            fi
            if [[ "$1" == "restart" && "$2" == "asa-physio" ]]; then
              echo "PRODUCTION_RESTART" >>{log!s}
              exit 1
            fi
            exit 0
            """
        ),
        encoding="utf-8",
    )
    systemctl.chmod(systemctl.stat().st_mode | stat.S_IXUSR)

    sudo = bin_dir / "sudo"
    sudo.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            exec "$@"
            """
        ),
        encoding="utf-8",
    )
    sudo.chmod(sudo.stat().st_mode | stat.S_IXUSR)

    serve = bin_dir / "serve.sh"
    serve.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            echo "serve:$*" >>{log!s}
            exit 0
            """
        ),
        encoding="utf-8",
    )
    serve.chmod(serve.stat().st_mode | stat.S_IXUSR)

    deploy = DEPLOY_SH.read_text(encoding="utf-8")
    start = deploy.index('echo "▸ 7/7 restart"')
    end = deploy.index("sleep 2")
    block = deploy[start:end].replace("ops/serve.sh", str(serve))

    harness = tmp_path / "restart_gate.sh"
    harness.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            set -euo pipefail
            export PATH={str(bin_dir)!r}:"$PATH"
            ENVNAME=staging
            STAGING_USER=nosuch-staging-user-for-tests
            PORT=8081
            {block}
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
    )
    combined = proc.stdout + proc.stderr + log.read_text(encoding="utf-8")
    assert proc.returncode == 0, combined
    assert "restart_mode=systemd" in combined
    assert "systemctl:restart asa-physio-staging" in combined
    assert "serve:" not in combined
    assert "PRODUCTION_RESTART" not in combined


def test_deploy_restart_serve_only_without_systemd_unit(tmp_path: Path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "actions.log"
    log.write_text("", encoding="utf-8")

    systemctl = bin_dir / "systemctl"
    systemctl.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            echo "systemctl:$*" >>{log!s}
            if [[ "$1" == "cat" ]]; then
              exit 1
            fi
            exit 0
            """
        ),
        encoding="utf-8",
    )
    systemctl.chmod(systemctl.stat().st_mode | stat.S_IXUSR)

    serve = bin_dir / "serve.sh"
    serve.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            echo "serve:$*" >>{log!s}
            exit 0
            """
        ),
        encoding="utf-8",
    )
    serve.chmod(serve.stat().st_mode | stat.S_IXUSR)

    deploy = DEPLOY_SH.read_text(encoding="utf-8")
    start = deploy.index('echo "▸ 7/7 restart"')
    end = deploy.index("sleep 2")
    # Force non-root path by stubbing id -u -> 1000
    block = deploy[start:end].replace("ops/serve.sh", str(serve))
    block = block.replace(' "$(id -u)" ', ' "$(path_id_u)" ')
    # Use a helper name; define path_id_u in harness.

    harness = tmp_path / "restart_serve.sh"
    harness.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            set -euo pipefail
            export PATH={str(bin_dir)!r}:"$PATH"
            path_id_u() {{ echo 1000; }}
            ENVNAME=staging
            STAGING_USER=nosuch-staging-user-for-tests
            PORT=8081
            {block}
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
    )
    combined = proc.stdout + proc.stderr + log.read_text(encoding="utf-8")
    assert proc.returncode == 0, combined
    assert "restart_mode=serve" in combined
    assert "serve:restart staging" in combined
    assert "systemctl:restart" not in combined


def test_deploy_refuses_root_uvicorn_without_unit_or_staging_user(tmp_path: Path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "actions.log"
    log.write_text("", encoding="utf-8")

    systemctl = bin_dir / "systemctl"
    systemctl.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            echo "systemctl:$*" >>{log!s}
            exit 1
            """
        ),
        encoding="utf-8",
    )
    systemctl.chmod(systemctl.stat().st_mode | stat.S_IXUSR)

    serve = bin_dir / "serve.sh"
    serve.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            echo "serve_as_root:$*" >>{log!s}
            exit 0
            """
        ),
        encoding="utf-8",
    )
    serve.chmod(serve.stat().st_mode | stat.S_IXUSR)

    deploy = DEPLOY_SH.read_text(encoding="utf-8")
    start = deploy.index('echo "▸ 7/7 restart"')
    end = deploy.index("sleep 2")
    block = deploy[start:end].replace("ops/serve.sh", str(serve))
    block = block.replace(' "$(id -u)" ', ' "$(path_id_u)" ')
    block = block.replace(
        'id "${STAGING_USER:-asa-staging}"',
        'path_id_staging_user "${STAGING_USER:-asa-staging}"',
    )

    harness = tmp_path / "root_refuse.sh"
    harness.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            set -euo pipefail
            export PATH={str(bin_dir)!r}:"$PATH"
            path_id_u() {{ echo 0; }}
            path_id_staging_user() {{ return 1; }}
            ENVNAME=staging
            STAGING_USER=nosuch-staging-user-for-tests
            PORT=8081
            {block}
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
    )
    combined = proc.stdout + proc.stderr + log.read_text(encoding="utf-8")
    assert proc.returncode != 0
    assert "refusing to start staging uvicorn as root" in combined
    assert "serve_as_root:" not in combined
    assert "PRODUCTION_RESTART" not in combined
    assert "systemctl:restart asa-physio" not in combined


def test_deploy_root_fallback_uses_sudo_u_staging_user(tmp_path: Path):
    """Root + asa-staging → ownership ensure then sudo -u serve (no systemd).

    The harness pretends to be root via ``path_id_u`` but is not CAP_CHOWN-capable.
    Intercept ``ensure-staging-ownership`` so this path test never needs real chown;
    ownership fail-closed / real chown are covered by dedicated helper tests.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "actions.log"
    log.write_text("", encoding="utf-8")

    systemctl = bin_dir / "systemctl"
    systemctl.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            echo "systemctl:$*" >>{log!s}
            exit 1
            """
        ),
        encoding="utf-8",
    )
    systemctl.chmod(systemctl.stat().st_mode | stat.S_IXUSR)

    # Record ownership ensure; do not exec real chown (no CAP_CHOWN in pytest).
    python3 = bin_dir / "python3"
    python3.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            if [[ "$*" == *ensure-staging-ownership* ]]; then
              echo "ownership_ensure:$*" >>{log!s}
              exit 0
            fi
            exec {PYTHON!s} "$@"
            """
        ),
        encoding="utf-8",
    )
    python3.chmod(python3.stat().st_mode | stat.S_IXUSR)

    sudo = bin_dir / "sudo"
    sudo.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            echo "sudo:$*" >>{log!s}
            if [[ "$1" == "-u" ]]; then
              shift 2
              if [[ "$1" == "-H" ]]; then shift; fi
              if [[ "$1" == "--" ]]; then shift; fi
              exec "$@"
            fi
            # sudo -n python3 … ownership path (non-root hosts): still stubbed via PATH.
            exec "$@"
            """
        ),
        encoding="utf-8",
    )
    sudo.chmod(sudo.stat().st_mode | stat.S_IXUSR)

    # Absolute serve path will be tmp_path/ops/serve.sh from $(pwd -P)/ops/serve.sh
    ops_dir = tmp_path / "ops"
    ops_dir.mkdir()
    serve = ops_dir / "serve.sh"
    serve.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            echo "serve_user:$*" >>{log!s}
            exit 0
            """
        ),
        encoding="utf-8",
    )
    serve.chmod(serve.stat().st_mode | stat.S_IXUSR)

    deploy = DEPLOY_SH.read_text(encoding="utf-8")
    start = deploy.index('echo "▸ 7/7 restart"')
    end = deploy.index("sleep 2")
    block = deploy[start:end]
    block = block.replace(' "$(id -u)" ', ' "$(path_id_u)" ')
    block = block.replace(
        'id "${STAGING_USER:-asa-staging}"',
        'path_id_staging_user "${STAGING_USER:-asa-staging}"',
    )

    harness = tmp_path / "root_sudo_user.sh"
    harness.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            set -euo pipefail
            export PATH={str(bin_dir)!r}:"$PATH"
            path_id_u() {{ echo 0; }}
            path_id_staging_user() {{ return 0; }}
            ENVNAME=staging
            STAGING_USER=asa-staging
            PORT=8081
            {block}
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
    combined = proc.stdout + proc.stderr + log.read_text(encoding="utf-8")
    assert proc.returncode == 0, combined
    assert "ownership_ensure:" in combined
    assert "ensure-staging-ownership" in combined
    assert "restart_mode=serve-user" in combined
    assert "serve_user:restart staging" in combined
    assert "systemctl:restart asa-physio-staging" not in combined
    assert "systemctl:restart asa-physio\n" not in combined


def test_serve_sh_refuses_root_for_staging(tmp_path: Path):
    serve = SERVE_SH.read_text(encoding="utf-8")
    assert "refusing to run staging uvicorn as root" in serve
    # Run only the staging root guard by wrapping the same condition.
    harness = tmp_path / "serve_root.sh"
    harness.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            set -euo pipefail
            path_id_u() { echo 0; }
            ENVNAME=staging
            if [ "$ENVNAME" = "staging" ]; then
              if [ "$(path_id_u)" -eq 0 ]; then
                echo "✘ refusing to run staging uvicorn as root; use asa-physio-staging.service or sudo -u asa-staging" >&2
                exit 1
              fi
            fi
            echo "should_not_reach"
            """
        ),
        encoding="utf-8",
    )
    harness.chmod(harness.stat().st_mode | stat.S_IXUSR)
    proc = subprocess.run(
        ["bash", str(harness)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "refusing to run staging uvicorn as root" in proc.stderr
    assert "should_not_reach" not in proc.stdout


def test_ownership_targets_include_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from ops import staging_isolation as si

    (tmp_path / "data").mkdir()
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(
        si.pwd,
        "getpwnam",
        lambda _name: type("P", (), {"pw_uid": 1234, "pw_gid": 1234})(),
    )
    changed = si.ensure_staging_ownership(tmp_path, user="asa-staging", dry_run=True)
    assert any(p.endswith("/.git") or p.endswith(".git") for p in changed)
    assert any("data" in p for p in changed)


def test_ownership_permission_error_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Without CAP_CHOWN, ownership must abort — never silently skip isolation."""
    from ops import staging_isolation as si

    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(
        si.pwd,
        "getpwnam",
        lambda _name: type("P", (), {"pw_uid": 4242, "pw_gid": 4242})(),
    )

    def _boom(path, uid, gid):  # noqa: ANN001
        raise PermissionError(1, "Operation not permitted", str(path))

    monkeypatch.setattr(si.os, "chown", _boom)
    with pytest.raises(SystemExit, match="not permitted|ownership change"):
        si.ensure_staging_ownership(tmp_path, user="asa-staging", dry_run=False)


def test_ownership_chown_called_for_staging_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Non-dry-run path must chown data/.git (and never production) with target ids."""
    from ops import staging_isolation as si

    data = tmp_path / "data"
    data.mkdir()
    nested = data / "uploads"
    nested.mkdir()
    marker = nested / "x.txt"
    marker.write_text("x", encoding="utf-8")
    git = tmp_path / ".git"
    git.mkdir()

    monkeypatch.setattr(
        si.pwd,
        "getpwnam",
        lambda _name: type("P", (), {"pw_uid": 4242, "pw_gid": 4243})(),
    )
    seen: list[tuple[str, int, int]] = []

    def _record(path, uid, gid):  # noqa: ANN001
        seen.append((str(path), int(uid), int(gid)))

    monkeypatch.setattr(si.os, "chown", _record)
    changed = si.ensure_staging_ownership(tmp_path, user="asa-staging", dry_run=False)
    assert changed
    assert all(uid == 4242 and gid == 4243 for _, uid, gid in seen)
    paths = {p for p, _, _ in seen}
    assert str(data) in paths
    assert str(git) in paths
    assert str(nested) in paths
    assert str(marker) in paths


@pytest.mark.skipif(os.geteuid() != 0, reason="real os.chown requires root")
def test_ownership_real_chown_integration_when_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Explicit root-only integration: actually chown a temp staging tree."""
    from ops import staging_isolation as si

    data = tmp_path / "data"
    data.mkdir()
    target_uid = 65534  # typically nobody; root may assign any uid
    target_gid = 65534
    monkeypatch.setattr(
        si.pwd,
        "getpwnam",
        lambda _name: type("P", (), {"pw_uid": target_uid, "pw_gid": target_gid})(),
    )
    si.ensure_staging_ownership(tmp_path, user="asa-staging", dry_run=False)
    st = data.stat()
    assert st.st_uid == target_uid
    assert st.st_gid == target_gid


def test_ci_staging_job_targets_asa_staging_only():
    from ops.staging_isolation import assert_ci_staging_remote_safe

    text = CI_YML.read_text(encoding="utf-8")
    staging = text[text.index("deploy to staging") :]
    assert "cd /srv/asa-staging" in staging
    assert "REQUIRE_STAGING_ROOT=1" in staging
    assert "ops/deploy.sh staging" in staging
    assert "sudo -u asa-staging env GIT_TERMINAL_PROMPT=0 git fetch origin main" in staging
    assert "sudo -u asa-staging env GIT_TERMINAL_PROMPT=0 git pull --ff-only origin main" in staging
    assert "ops/deploy.sh staging" in staging
    assert "safe.directory" not in staging
    assert "cd /srv/asa;" not in staging
    assert "/opt/asa-physio" not in staging
    assert "asa-physio.service" not in staging
    assert "needs: check" in text[text.index("  staging:") :]
    assert 'echo "ssh' not in staging
    # Extract the remote SSH payload (last double-quoted remote command).
    remote = staging[staging.rindex('"set -eu;') : staging.rindex('"') + 1].strip('"')
    assert_ci_staging_remote_safe(remote)
    # Order: asa-staging git pull, then root/login-user deploy.
    pull_at = remote.index("sudo -u asa-staging env GIT_TERMINAL_PROMPT=0 git pull")
    deploy_at = remote.index("ops/deploy.sh staging")
    assert pull_at < deploy_at


def test_ci_staging_remote_rejects_root_git_and_safe_directory_star():
    from ops.staging_isolation import assert_ci_staging_remote_safe

    with pytest.raises(SystemExit, match="asa-staging|GIT_TERMINAL_PROMPT"):
        assert_ci_staging_remote_safe(
            "set -eu; cd /srv/asa-staging; git fetch origin main; git pull --ff-only origin main"
        )
    with pytest.raises(SystemExit, match="safe.directory"):
        assert_ci_staging_remote_safe(
            "set -eu; cd /srv/asa-staging; "
            "sudo -u asa-staging env GIT_TERMINAL_PROMPT=0 git -c safe.directory=* fetch origin main; "
            "sudo -u asa-staging env GIT_TERMINAL_PROMPT=0 git pull --ff-only origin main; "
            "ops/deploy.sh staging"
        )
    with pytest.raises(SystemExit, match="credentials"):
        assert_ci_staging_remote_safe(
            "set -eu; cd /srv/asa-staging; "
            "sudo -u asa-staging env GIT_TERMINAL_PROMPT=0 git fetch origin main; "
            "sudo -u asa-staging env GIT_TERMINAL_PROMPT=0 git pull --ff-only origin main; "
            "TOKEN=ghp_example ops/deploy.sh staging"
        )


def test_runbook_documents_staging_git_auth_without_secrets():
    runbook = RUNBOOK.read_text(encoding="utf-8")
    isolation = (ROOT / "ops" / "staging_isolation.py").read_text(encoding="utf-8")
    deploy = DEPLOY_SH.read_text(encoding="utf-8")
    assert "احراز هویت Git برای کاربر `asa-staging`" in runbook
    assert "GIT_TERMINAL_PROMPT=0" in runbook
    assert "Deploy Key" in runbook
    assert "public" in runbook.lower()
    assert "ghp_" not in runbook
    assert "github_pat_" not in runbook
    assert "ensure-staging-ownership" in deploy
    assert '".git"' in isolation


def test_runbook_staging_paths_match_ci():
    runbook = RUNBOOK.read_text(encoding="utf-8")
    staging_section = runbook[runbook.index("## جداسازی Staging از Production") :]
    # Truncate before production-only rollback sample that legitimately names APP_REPO.
    nxt = staging_section.find("## دستورهای روزمره")
    staging_docs = staging_section[:nxt] if nxt != -1 else staging_section
    assert "/srv/asa-staging" in staging_docs
    assert "cd /srv/asa-staging" in staging_docs
    assert "/srv/asa\n" not in staging_docs
    assert "/srv/asa`" not in staging_docs
    assert "/srv/asa)" not in staging_docs
    assert "/srv/asa " not in staging_docs
    assert "PORT=8081" in staging_docs
    assert "BIND_HOST=127.0.0.1" in staging_docs
    assert ".venv" in staging_docs


def test_staging_unit_example_is_isolated():
    from ops.staging_isolation import assert_unit_example_safe

    text = UNIT_EXAMPLE.read_text(encoding="utf-8")
    assert "WorkingDirectory=/srv/asa-staging" in text
    assert "EnvironmentFile=/srv/asa-staging/.env.staging" in text
    assert "EnvironmentFile=-/srv/asa-staging/.env.staging" not in text
    assert "--host 127.0.0.1 --port 8081" in text
    assert "User=asa-staging" in text
    assert "Group=asa-staging" in text
    assert "Conflicts=" not in text
    assert "/srv/asa-staging/.venv/bin/python" in text
    assert "/opt/asa-physio/.venv" not in text
    assert "/usr/bin/python3 -m uvicorn" not in text
    assert "--port 8080" not in text
    assert_unit_example_safe(text)


def test_staging_unit_example_rejects_conflicts_directive():
    from ops.staging_isolation import assert_unit_example_safe

    toxic = UNIT_EXAMPLE.read_text(encoding="utf-8") + "\nConflicts=asa-physio.service\n"
    with pytest.raises(SystemExit, match="Conflicts="):
        assert_unit_example_safe(toxic)


def test_staging_unit_example_rejects_optional_environment_file():
    from ops.staging_isolation import assert_unit_example_safe

    text = UNIT_EXAMPLE.read_text(encoding="utf-8").replace(
        "EnvironmentFile=/srv/asa-staging/.env.staging",
        "EnvironmentFile=-/srv/asa-staging/.env.staging",
    )
    with pytest.raises(SystemExit, match="EnvironmentFile"):
        assert_unit_example_safe(text)


def test_env_example_has_no_secrets_and_staging_safe_defaults():
    from ops.staging_isolation import assert_staging_notify_safe, parse_env_file

    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    assert "SECRET_KEY=" in text
    assert "SECRET_KEY=changeme" not in text
    assert "SECRET_KEY=sk-" not in text
    assert "PORT=8081" in text
    assert "BIND_HOST=127.0.0.1" in text
    assert "PORT=8080" not in text
    assert "BEGIN " not in text
    assert "PRIVATE KEY" not in text
    assert "NOTIFY_PROVIDER=file" in text
    assert "SMS_PROVIDER=file" in text
    assert re.search(r"^SMS_API_KEY=\s*(#.*)?$", text, flags=re.M)
    assert re.search(r"^SMS_SENDER=\s*(#.*)?$", text, flags=re.M)
    assert re.search(r"^SMS_IR_ALLOWED_KINDS=\s*(#.*)?$", text, flags=re.M)
    assert_staging_notify_safe(parse_env_file(ENV_EXAMPLE))


@pytest.mark.parametrize(
    "mutation,match",
    [
        ({"NOTIFY_PROVIDER": "smsir"}, "NOTIFY_PROVIDER"),
        ({"NOTIFY_PROVIDER": "webhook"}, "NOTIFY_PROVIDER"),
        ({"NOTIFY_PROVIDER": "telegram"}, "NOTIFY_PROVIDER"),
        ({"SMS_PROVIDER": "smsir"}, "SMS_PROVIDER"),
        ({"SMS_PROVIDER": "kavenegar"}, "SMS_PROVIDER"),
        ({"SMS_PROVIDER": "webhook"}, "SMS_PROVIDER"),
        ({"SMS_IR_ALLOWED_KINDS": "booking_admin"}, "SMS_IR_ALLOWED_KINDS"),
        ({"SMS_IR_ALLOWED_KINDS": "admin_appointment,booked"}, "SMS_IR_ALLOWED_KINDS"),
        ({"SMS_API_KEY": "not-a-real-key"}, "SMS_API_KEY"),
        ({"SMS_SENDER": "3000"}, "SMS_API_KEY|SMS_SENDER"),
    ],
)
def test_staging_notify_safe_rejects_dangerous_sms_settings(mutation, match):
    from ops.staging_isolation import assert_staging_notify_safe

    env = {
        "NOTIFY_PROVIDER": "file",
        "SMS_PROVIDER": "file",
        "SMS_IR_ALLOWED_KINDS": "",
        "SMS_API_KEY": "",
        "SMS_SENDER": "",
    }
    env.update(mutation)
    with pytest.raises(SystemExit, match=match):
        assert_staging_notify_safe(env)


def test_check_notify_safe_rejects_inherited_process_env(tmp_path: Path, monkeypatch):
    """File can look safe while an inherited shell env still enables smsir."""
    safe = tmp_path / "safe.env"
    safe.write_text(
        "SMS_PROVIDER=file\nSMS_IR_ALLOWED_KINDS=\nSMS_API_KEY=\nSMS_SENDER=\n",
        encoding="utf-8",
    )
    # Omit NOTIFY_PROVIDER in file; process still has a live provider.
    monkeypatch.setenv("NOTIFY_PROVIDER", "smsir")
    monkeypatch.setenv("SMS_PROVIDER", "file")
    monkeypatch.delenv("SMS_IR_ALLOWED_KINDS", raising=False)
    monkeypatch.delenv("SMS_API_KEY", raising=False)
    monkeypatch.delenv("SMS_SENDER", raising=False)
    proc = subprocess.run(
        [PYTHON, str(ISOLATION), "check-notify-safe", "--env-file", str(safe)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "NOTIFY_PROVIDER": "smsir", "SMS_PROVIDER": "file"},
    )
    assert proc.returncode != 0
    assert "NOTIFY_PROVIDER" in (proc.stdout + proc.stderr)


def test_staging_settings_boot_refuses_live_sms(monkeypatch):
    import importlib

    monkeypatch.setenv("APP_ENV", "staging")
    monkeypatch.setenv("SECRET_KEY", "x" * 40)
    monkeypatch.setenv("NOTIFY_PROVIDER", "smsir")
    monkeypatch.setenv("SMS_PROVIDER", "file")
    monkeypatch.setenv("SMS_API_KEY", "")
    monkeypatch.setenv("SMS_SENDER", "")
    monkeypatch.setenv("SMS_IR_ALLOWED_KINDS", "")
    import api.config as cfg

    with pytest.raises(RuntimeError, match="not allowed in staging"):
        importlib.reload(cfg)
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("NOTIFY_PROVIDER", "file")
    monkeypatch.setenv("SMS_PROVIDER", "file")
    importlib.reload(cfg)


def test_cli_check_notify_safe_ok_and_fails_closed(tmp_path: Path):
    safe = tmp_path / "safe.env"
    safe.write_text(
        "NOTIFY_PROVIDER=file\nSMS_PROVIDER=file\nSMS_IR_ALLOWED_KINDS=\n"
        "SMS_API_KEY=\nSMS_SENDER=\n",
        encoding="utf-8",
    )
    danger = tmp_path / "danger.env"
    danger.write_text(
        "NOTIFY_PROVIDER=smsir\nSMS_PROVIDER=file\nSMS_IR_ALLOWED_KINDS=\n"
        "SMS_API_KEY=\nSMS_SENDER=\n",
        encoding="utf-8",
    )
    ok = subprocess.run(
        [PYTHON, str(ISOLATION), "check-notify-safe", "--env-file", str(safe)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok.returncode == 0, ok.stderr
    assert "notify_safe=true" in ok.stdout
    assert "smsir" not in ok.stdout.lower()
    bad = subprocess.run(
        [PYTHON, str(ISOLATION), "check-notify-safe", "--env-file", str(danger)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode != 0
    assert "NOTIFY_PROVIDER" in (bad.stdout + bad.stderr)


def test_cli_check_unit_example_ok():
    proc = subprocess.run(
        [PYTHON, str(ISOLATION), "check-unit-example", "--unit-file", str(UNIT_EXAMPLE)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "unit_safe=true" in proc.stdout


def test_runbook_documents_health_and_ready_checks():
    runbook = RUNBOOK.read_text(encoding="utf-8")
    assert "## Health و Ready" in runbook
    assert "/api/healthz" in runbook
    assert "/api/readyz" in runbook
    assert "127.0.0.1:8081" in runbook
    assert "notify_provider=file" in runbook
    assert "check-notify-safe" in runbook


def test_serve_staging_defaults_reject_port_8080(tmp_path: Path):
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


def test_serve_sh_passes_bind_host_into_uvicorn():
    serve = SERVE_SH.read_text(encoding="utf-8")
    assert re.search(
        r'uvicorn api\.main:app --host "\$BIND_HOST" --port "\$PORT"',
        serve,
    )
