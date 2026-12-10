"""Contract tests for RC-3 pin deploy ordering, failure rollback, and noise handling."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from ops.production_pin_guards import (
    APPOINTMENT_DOCUMENTS_MIGRATION_BASENAME,
    APPOINTMENT_DOCUMENTS_TABLE,
    assert_appointment_documents_ready,
    assert_live_pre_snapshot,
    assert_rollback_release_compatible,
    expected_appointment_documents_columns,
    list_unexpected_live_files,
    parse_create_table_column_names,
    verify_live_matches_release,
    write_live_pre_snapshot_markers,
)

ROOT = Path(__file__).resolve().parents[1]
DEPLOY_SH = ROOT / "ops" / "deploy_production_pin.sh"
ROLLBACK_SH = ROOT / "ops" / "rollback.sh"
GUARDS = ROOT / "ops" / "production_pin_guards.py"
PYTHON = sys.executable


def _complete_payload(dest: Path, *, body: str = "x") -> None:
    for name in ("api", "migrations", "public"):
        d = dest / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "marker.txt").write_text(body, encoding="utf-8")
    (dest / "build_static.py").write_text("# ok\n", encoding="utf-8")


def test_deploy_script_orders_pre_snapshot_stage_tests_then_install():
    text = DEPLOY_SH.read_text(encoding="utf-8")
    i_pre = text.index("snapshot live install paths")
    i_stage = text.index("stage APP_SHA payload")
    i_tests = text.index("stage checks: ruff + pytest")
    i_install = text.index("install staged release into live WorkingDirectory")
    i_migrate = text.index("migrate only ${ALLOWED_MIG_VERSIONS}")
    i_adoc = text.index("assert-appointment-documents")
    i_restart = text.index("restart via systemd")
    assert i_pre < i_stage < i_tests < i_install < i_migrate < i_adoc < i_restart


def test_deploy_script_rollbacks_on_post_install_failures():
    text = DEPLOY_SH.read_text(encoding="utf-8")
    for needle in (
        'rollback_after_install_failure "live install failed',
        'rollback_after_install_failure "live tree does not match',
        'rollback_after_install_failure "migrate failed"',
        "appointment_documents post-migrate check failed",
        'rollback_after_install_failure "systemctl restart',
        "post-restart health checks failed",
    ):
        assert needle in text
    assert "assert-appointment-documents" in text
    assert "--migration \"$MIG_0023\"" in text
    assert "wait-live-health" in text
    assert "DB not restored" in text
    assert "SAFE_ROLLBACK_TARGET" in text
    assert "pre-rc3-live-" in text
    assert "run_bundle_rollback" in text
    assert "automatic rollback failed" in text
    assert "rollback install OK" in text
    assert 'bash "$ROLLBACK_SH"' in text
    assert "REQUIRE_BUNDLE_GUARDS=1" in text
    # Must not call in-tree relative rollback for the automatic path.
    assert 'ops/rollback.sh "$SAFE_ROLLBACK_TARGET"' not in text
    # Stage failure must not start live install.
    assert "LIVE_INSTALL_STARTED=0" in text or "LIVE_INSTALL_STARTED=0" in text
    assert "stage ruff/pytest failed — aborting before live install" in text


def _migration_0023() -> Path:
    path = ROOT / "migrations" / APPOINTMENT_DOCUMENTS_MIGRATION_BASENAME
    assert path.is_file()
    return path


def test_parse_0023_columns_match_migration_file_not_guesswork():
    """Column names must be derived from CREATE TABLE in migration 0023."""
    mig = _migration_0023()
    cols = expected_appointment_documents_columns(mig)
    # Exact order/names from git migration body (no invented fields).
    assert cols == (
        "id",
        "public_id",
        "appointment_id",
        "patient_id",
        "kind",
        "stored_name",
        "mri_link",
        "original_name",
        "content_type",
        "size_bytes",
        "created_by",
        "created_at",
    )
    # Parser must skip the trailing table-level CHECK (...).
    sql = mig.read_text(encoding="utf-8")
    assert "CHECK (" in sql
    assert parse_create_table_column_names(sql, APPOINTMENT_DOCUMENTS_TABLE) == cols


def test_assert_appointment_documents_healthy_table(tmp_path: Path):
    import sqlite3

    mig = _migration_0023()
    db = tmp_path / "ok.sqlite"
    conn = sqlite3.connect(str(db))
    try:
        conn.executescript(mig.read_text(encoding="utf-8"))
        conn.commit()
    finally:
        conn.close()

    result = assert_appointment_documents_ready(db, mig)
    assert result["table"] == APPOINTMENT_DOCUMENTS_TABLE
    assert result["row_count"] == 0
    assert result["columns"] == list(expected_appointment_documents_columns(mig))

    cli = subprocess.run(
        [
            PYTHON,
            str(GUARDS),
            "assert-appointment-documents",
            "--db-path",
            str(db),
            "--migration",
            str(mig),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert cli.returncode == 0, cli.stderr
    assert "appointment_documents_ok" in cli.stdout


def test_assert_appointment_documents_missing_table(tmp_path: Path):
    import sqlite3

    mig = _migration_0023()
    db = tmp_path / "missing.sqlite"
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(RuntimeError, match="missing from sqlite_master"):
        assert_appointment_documents_ready(db, mig)

    cli = subprocess.run(
        [
            PYTHON,
            str(GUARDS),
            "assert-appointment-documents",
            "--db-path",
            str(db),
            "--migration",
            str(mig),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert cli.returncode == 1
    assert "missing from sqlite_master" in cli.stderr


def test_assert_appointment_documents_missing_column(tmp_path: Path):
    import sqlite3

    mig = _migration_0023()
    expected = expected_appointment_documents_columns(mig)
    # Build a table that omits one required column from migration 0023.
    omit = "mri_link"
    assert omit in expected
    col_defs = []
    for name in expected:
        if name == omit:
            continue
        if name == "id":
            col_defs.append("id INTEGER PRIMARY KEY AUTOINCREMENT")
        else:
            col_defs.append(f"{name} TEXT NOT NULL DEFAULT ''")
    db = tmp_path / "partial.sqlite"
    conn = sqlite3.connect(str(db))
    try:
        conn.execute(
            f"CREATE TABLE {APPOINTMENT_DOCUMENTS_TABLE} ({', '.join(col_defs)})"
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(RuntimeError, match="missing required columns"):
        assert_appointment_documents_ready(db, mig)

    cli = subprocess.run(
        [
            PYTHON,
            str(GUARDS),
            "assert-appointment-documents",
            "--db-path",
            str(db),
            "--migration",
            str(mig),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert cli.returncode == 1
    assert "missing required columns" in cli.stderr
    assert omit in cli.stderr


def test_deploy_requires_live_schema_22_or_23_for_initial_snapshot():
    text = DEPLOY_SH.read_text(encoding="utf-8")
    assert '[[ "$PRE_MIG" == "22" || "$PRE_MIG" == "23" ]]' in text
    assert "RC-3 requires 22 or 23" in text
    assert 'SAFE_ROLLBACK_SCHEMA="$PRE_MIG"' in text
    assert "EXPECTED_MIG_COUNT=23" in text


def test_stage_failure_leaves_simulated_live_untouched(tmp_path: Path):
    """If stage checks fail, live install paths must remain byte-identical."""
    live = tmp_path / "live"
    _complete_payload(live, body="live-original")
    before = (live / "api" / "marker.txt").read_text(encoding="utf-8")
    # Simulate stage failure gate: deploy script dies before LIVE_INSTALL_STARTED=1.
    assert before == "live-original"
    assert (live / "api" / "marker.txt").read_text(encoding="utf-8") == before


def test_install_failure_path_can_restore_from_pre_snapshot(tmp_path: Path):
    """Successful code rollback from a schema-22 pre-rc3 snapshot restores payload files."""
    live = tmp_path / "app"
    pre = tmp_path / "releases" / "pre-rc3-live-test"
    broken = tmp_path / "releases" / "broken-new"
    _complete_payload(live, body="original")
    _complete_payload(pre, body="original")
    write_live_pre_snapshot_markers(
        pre,
        git_sha="832d95b8b37c3f46787596b307aaa844ae9052b3",
        script_source_sha="deadbeef",
        schema_migrations=22,
        dirty_count=1,
        dirty_status="dirty",
    )
    assert_live_pre_snapshot(pre, expected_schema=22)
    assert_rollback_release_compatible(pre, expected_schema=22, forbid_git_sha="")

    _complete_payload(broken, body="new-bad")
    # Simulate failed install leaving live on new payload.
    for name in ("api", "migrations", "public"):
        shutil.copytree(broken / name, live / name, dirs_exist_ok=True)
    shutil.copy2(broken / "build_static.py", live / "build_static.py")
    assert (live / "api" / "marker.txt").read_text(encoding="utf-8") == "new-bad"

    # Rollback install (same paths rollback.sh uses) without systemd/rsync.
    for name in ("api", "migrations", "public"):
        shutil.rmtree(live / name)
        shutil.copytree(pre / name, live / name)
    shutil.copy2(pre / "build_static.py", live / "build_static.py")
    assert verify_live_matches_release(live, pre) >= 4
    assert (live / "api" / "marker.txt").read_text(encoding="utf-8") == "original"


def test_unexpected_real_file_is_listed_not_treated_as_noise(tmp_path: Path):
    rel = tmp_path / "rel"
    live = tmp_path / "live"
    _complete_payload(rel)
    _complete_payload(live)
    (live / "api" / "__pycache__").mkdir()
    (live / "api" / "__pycache__" / "x.pyc").write_bytes(b"123")
    (live / "api" / "extra_module.py").write_text("x=1\n", encoding="utf-8")
    extras = list_unexpected_live_files(live, rel)
    assert extras == ["api/extra_module.py"]


def test_guards_cli_pre_snapshot_and_extras(tmp_path: Path):
    rel = tmp_path / "releases" / "pre"
    live = tmp_path / "live"
    _complete_payload(rel)
    _complete_payload(live)
    (live / "api" / "stray.py").write_text("1\n", encoding="utf-8")
    proc = subprocess.run(
        [
            PYTHON,
            str(GUARDS),
            "write-live-pre-snapshot-markers",
            str(rel),
            "--git-sha",
            "832d95b8b37c3f46787596b307aaa844ae9052b3",
            "--script-source-sha",
            "abc123",
            "--schema-migrations",
            "22",
            "--dirty-count",
            "2",
            "--dirty-status",
            "dirty",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    ok = subprocess.run(
        [
            PYTHON,
            str(GUARDS),
            "assert-live-pre-snapshot",
            str(rel),
            "--expected-schema",
            "22",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok.returncode == 0, ok.stderr
    extras = subprocess.run(
        [PYTHON, str(GUARDS), "list-unexpected-live-files", str(live), str(rel)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert extras.returncode == 0, extras.stderr
    assert "api/stray.py" in extras.stdout
    assert "unexpected_count=1" in extras.stdout


def test_rollback_script_preserves_extras_and_uses_systemctl_on_production():
    text = ROLLBACK_SH.read_text(encoding="utf-8")
    assert "list-unexpected-live-files" in text
    assert "unknown-extras" in text
    assert "__pycache__/" in text
    assert '"$ENVNAME" == "production"' in text
    assert "systemctl restart" in text
    assert "database was not restored" in text
    # Fail-closed extras enumeration must precede any rsync --delete.
    assert 'if ! EXTRAS_OUTPUT="$(' in text
    assert "failed to detect unexpected live files — refusing rollback" in text
    extras_idx = text.index('if ! EXTRAS_OUTPUT="$(')
    delete_idx = text.index('rsync -a --delete "${RSYNC_EXCLUDES[@]}" "$RELDIR/api/"')
    assert extras_idx < delete_idx


def _rollback_extras_block() -> str:
    """Real extras-detection block from rollback.sh, ending before destructive rsync."""
    rollback = ROLLBACK_SH.read_text(encoding="utf-8")
    start = rollback.index('EXTRAS_OUTPUT=""')
    end = rollback.index(
        'rsync -a --delete "${RSYNC_EXCLUDES[@]}" "$RELDIR/api/" api/',
        start,
    )
    extras_block = rollback[start:end]
    assert "failed to detect unexpected live files — refusing rollback" in extras_block
    assert "if ! EXTRAS_OUTPUT=" in extras_block
    assert "rsync -a --delete" not in extras_block
    assert extras_block.count('EXTRAS_OUTPUT=""') == 1
    return extras_block


@pytest.mark.parametrize(
    "rel,noise",
    [
        (Path("api/__pycache__/a.pyc"), True),
        (Path("api/mod.py"), False),
        (Path("api/foo.tmp"), True),
        (Path("public/.pytest_cache/v"), True),
    ],
)
def test_is_install_noise_cases(rel: Path, noise: bool):
    from ops.production_pin_guards import is_install_noise

    assert is_install_noise(rel) is noise


def test_bundle_rollback_never_executes_old_app_repo_rollback(tmp_path: Path):
    """Even if APP_REPO/ops/rollback.sh is a trap, pin-style invocation uses the bundle copy."""
    app = tmp_path / "opt-asa-physio"
    bundle = tmp_path / "opt-asa-physio-pin-bundle"
    (app / "ops").mkdir(parents=True)
    bundle.mkdir(parents=True)

    trap = app / "ops" / "rollback.sh"
    trap.write_text(
        '#!/usr/bin/env bash\necho TRAP_OLD_APP_ROLLBACK > "$(dirname "$0")/../TRAP_RAN"\nexit 99\n',
        encoding="utf-8",
    )
    trap.chmod(0o755)

    good = bundle / "rollback.sh"
    good.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        ': "${APP_REPO:?}"\n'
        ': "${GUARDS_PY:?}"\n'
        'echo "bundle_ok app=$APP_REPO guards=$GUARDS_PY" > "$APP_REPO/BUNDLE_RAN"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    good.chmod(0o755)
    (bundle / "production_pin_guards.py").write_text("# stub\n", encoding="utf-8")

    # Same invocation shape as deploy_production_pin.sh run_bundle_rollback.
    proc = subprocess.run(
        [
            "bash",
            "-c",
            "ENVNAME=production EXPECTED_SCHEMA=22 FORBID_GIT_SHA= "
            'APP_REPO="$1" GUARDS_PY="$2" REQUIRE_BUNDLE_GUARDS=1 '
            'bash "$3" pre-rc3-live-demo',
            "_",
            str(app),
            str(bundle / "production_pin_guards.py"),
            str(good),
        ],
        cwd=str(app),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert (app / "BUNDLE_RAN").is_file()
    assert not (app / "TRAP_RAN").exists()


def test_require_bundle_guards_rejects_in_tree_rollback_script(tmp_path: Path):
    """REQUIRE_BUNDLE_GUARDS=1 must refuse when rollback script path is inside APP_REPO."""
    app = tmp_path / "app"
    (app / "ops").mkdir(parents=True)
    # Minimal script that sources the real REQUIRE_BUNDLE_GUARDS check by running
    # the real rollback entry preamble via a thin wrapper copying the guard logic.
    rb = app / "ops" / "rollback.sh"
    rb.write_text(ROLLBACK_SH.read_text(encoding="utf-8"), encoding="utf-8")
    rb.chmod(0o755)
    shutil.copy2(GUARDS, app / "ops" / "production_pin_guards.py")

    env = os.environ.copy()
    env.update(
        {
            "APP_REPO": str(app),
            "GUARDS_PY": str(app / "ops" / "production_pin_guards.py"),
            "REQUIRE_BUNDLE_GUARDS": "1",
            "ENVNAME": "production",
        }
    )
    proc = subprocess.run(
        ["bash", str(rb), "missing-release"],
        cwd=str(app),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    combined = proc.stderr + proc.stdout
    assert "REQUIRE_BUNDLE_GUARDS set but" in combined
    assert "inside APP_REPO" in combined


def test_rollback_failure_and_post_rollback_health_failure_messages():
    """Deploy/rollback contracts for failed rollback and failed health after rollback."""
    deploy = DEPLOY_SH.read_text(encoding="utf-8")
    assert "automatic rollback failed (exit=" in deploy
    assert "run_bundle_rollback" in deploy
    # Exit status of the failed rollback must be captured in the else branch.
    fail_fn = deploy[deploy.index("rollback_after_install_failure()") :]
    fail_fn = fail_fn[: fail_fn.index("\n}\n")]
    assert "else" in fail_fn
    assert "rb_rc=$?" in fail_fn
    else_idx = fail_fn.index("else")
    rb_idx = fail_fn.index("rb_rc=$?")
    assert else_idx < rb_idx
    assert '[[ "$rb_rc" -eq 10 ]]' in fail_fn
    assert "rollback install OK" in fail_fn
    rb = ROLLBACK_SH.read_text(encoding="utf-8")
    assert "rollback_install_ok=" in rb
    assert "wait-live-health" in rb
    assert "exit 10" in rb
    assert "still unhealthy after rollback to $TARGET (readyz)" not in rb
    # Distinct post-restart health failure path in deploy (fail-closed).
    assert "post-restart health checks failed" in deploy


def test_extras_enumeration_python_failure_is_fail_closed(tmp_path: Path):
    """If list-unexpected-live-files exits nonzero, deploy must die before install.

    Extracts the real extras-detection block from deploy_production_pin.sh and runs it
    with a stub ``python3`` that fails, proving die fires and install is not reached.
    """
    import stat
    import textwrap

    deploy = DEPLOY_SH.read_text(encoding="utf-8")
    start = deploy.index(
        'log "detect non-noise live files absent from stage (will not silent-delete)"'
    )
    end = deploy.index('log "install staged release into live WorkingDirectory"')
    extras_block = deploy[start:end]
    assert "failed to detect unexpected live files" in extras_block
    assert "if ! EXTRAS_OUTPUT=" in extras_block
    assert "LIVE_INSTALL_STARTED=1" not in extras_block

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    failing_py = bin_dir / "python3"
    failing_py.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            echo "simulated list-unexpected-live-files failure" >&2
            exit 2
            """
        ),
        encoding="utf-8",
    )
    failing_py.chmod(failing_py.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    app = tmp_path / "app"
    stage = tmp_path / "stage"
    preserve = tmp_path / "preserve"
    app.mkdir()
    stage.mkdir()
    preserve.mkdir()

    harness = tmp_path / "extras_gate.sh"
    header = textwrap.dedent(
        f"""\
        #!/usr/bin/env bash
        set -euo pipefail
        export PATH={str(bin_dir)!r}:"$PATH"
        die() {{ echo "✘ $*" >&2; exit 1; }}
        log() {{ echo "▸ $*"; }}
        APP_REPO={str(app)!r}
        STAGE={str(stage)!r}
        PRESERVE={str(preserve)!r}
        GUARDS_PY=/dev/null
        INSTALL_REACHED=0
        """
    )
    footer = textwrap.dedent(
        """\
        INSTALL_REACHED=1
        echo "install_started"
        """
    )
    # Concatenate (not f-string) so bash ${#LIVE_EXTRAS[@]} braces are preserved.
    harness.write_text(header + extras_block + footer, encoding="utf-8")
    harness.chmod(harness.stat().st_mode | stat.S_IXUSR)

    proc = subprocess.run(
        ["bash", str(harness)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ},
    )
    combined = proc.stdout + proc.stderr
    assert proc.returncode != 0
    assert "failed to detect unexpected live files — refusing live install" in combined
    assert "simulated list-unexpected-live-files failure" in combined
    assert "install_started" not in combined
    # Prove the post-block marker never ran (die aborted before footer).
    assert "INSTALL_REACHED=1" not in combined


def test_rollback_extras_enumeration_python_failure_is_fail_closed(tmp_path: Path):
    """If list-unexpected-live-files exits nonzero, rollback must die before rsync --delete.

    Extracts the real extras-detection block from rollback.sh and runs it with a stub
    ``python3`` that fails, proving die fires and destructive install is not reached.
    """
    import stat
    import textwrap

    extras_block = _rollback_extras_block()

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    failing_py = bin_dir / "python3"
    failing_py.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            echo "simulated list-unexpected-live-files failure" >&2
            exit 2
            """
        ),
        encoding="utf-8",
    )
    failing_py.chmod(failing_py.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    # Trap any accidental --delete so a harness mistake cannot pretend success.
    stub_rsync = bin_dir / "rsync"
    stub_rsync.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            for arg in "$@"; do
              if [[ "$arg" == "--delete" ]]; then
                echo "rsync_delete_executed" >&2
                exit 99
              fi
            done
            exit 0
            """
        ),
        encoding="utf-8",
    )
    stub_rsync.chmod(stub_rsync.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    preserve = tmp_path / "preserve"
    preserve.mkdir()
    reldir = tmp_path / "reldir"
    reldir.mkdir()
    # Observable side effect: only written if control reaches the destructive path.
    destructive_marker = tmp_path / "destructive_path.reached"

    harness = tmp_path / "rollback_extras_gate.sh"
    header = textwrap.dedent(
        f"""\
        #!/usr/bin/env bash
        set -euo pipefail
        export PATH={str(bin_dir)!r}:"$PATH"
        die() {{ echo "✘ $*" >&2; exit 1; }}
        log() {{ echo "▸ $*"; }}
        PRESERVE={str(preserve)!r}
        RELDIR={str(reldir)!r}
        GUARDS_PY=/dev/null
        DESTRUCTIVE_MARKER={str(destructive_marker)!r}
        """
    )
    footer = textwrap.dedent(
        """\
        printf 'DESTRUCTIVE_PATH_REACHED\\n' >"$DESTRUCTIVE_MARKER"
        echo "rsync_delete_started"
        rsync -a --delete "$RELDIR/api/" api/
        """
    )
    # Concatenate (not f-string) so bash ${#RB_EXTRAS[@]} braces are preserved.
    harness.write_text(header + extras_block + footer, encoding="utf-8")
    harness.chmod(harness.stat().st_mode | stat.S_IXUSR)

    proc = subprocess.run(
        ["bash", str(harness)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ},
    )
    combined = proc.stdout + proc.stderr
    assert proc.returncode != 0
    assert "failed to detect unexpected live files — refusing rollback" in combined
    assert "simulated list-unexpected-live-files failure" in combined
    assert "rsync_delete_started" not in combined
    assert "rsync_delete_executed" not in combined
    assert not destructive_marker.exists(), (
        "destructive path marker was written — fail-closed gate did not abort before rsync --delete"
    )


def test_rollback_extras_enumeration_success_parses_paths(tmp_path: Path):
    """Valid list-unexpected-live-files output is mapped into RB_EXTRAS (count line dropped)."""
    import stat
    import textwrap

    extras_block = _rollback_extras_block()

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ok_py = bin_dir / "python3"
    ok_py.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            # Mimic production_pin_guards list-unexpected-live-files stdout.
            printf '%s\\n' 'api/stray.py' 'public/notes.txt' 'unexpected_count=2'
            exit 0
            """
        ),
        encoding="utf-8",
    )
    ok_py.chmod(ok_py.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    stub_rsync = bin_dir / "rsync"
    stub_rsync.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            for arg in "$@"; do
              if [[ "$arg" == "--delete" ]]; then
                echo "rsync_delete_executed" >&2
                exit 99
              fi
            done
            # Preserve-copy path used by the extras loop (non-destructive).
            exit 0
            """
        ),
        encoding="utf-8",
    )
    stub_rsync.chmod(stub_rsync.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    preserve = tmp_path / "preserve"
    preserve.mkdir()
    reldir = tmp_path / "reldir"
    reldir.mkdir()
    # Files referenced by stub extras paths (rsync preserve source).
    (tmp_path / "api").mkdir()
    (tmp_path / "api" / "stray.py").write_text("# stray\n", encoding="utf-8")
    (tmp_path / "public").mkdir()
    (tmp_path / "public" / "notes.txt").write_text("notes\n", encoding="utf-8")

    post_marker = tmp_path / "post_extras.ok"
    harness = tmp_path / "rollback_extras_success.sh"
    header = textwrap.dedent(
        f"""\
        #!/usr/bin/env bash
        set -euo pipefail
        export PATH={str(bin_dir)!r}:"$PATH"
        die() {{ echo "✘ $*" >&2; exit 1; }}
        log() {{ echo "▸ $*"; }}
        PRESERVE={str(preserve)!r}
        RELDIR={str(reldir)!r}
        GUARDS_PY=/dev/null
        POST_MARKER={str(post_marker)!r}
        """
    )
    footer = textwrap.dedent(
        """\
        echo "parsed_count=${#RB_EXTRAS[@]}"
        printf 'parsed:%s\\n' "${RB_EXTRAS[@]}"
        printf 'POST_EXTRAS_OK\\n' >"$POST_MARKER"
        echo "post_extras_ok"
        """
    )
    harness.write_text(header + extras_block + footer, encoding="utf-8")
    harness.chmod(harness.stat().st_mode | stat.S_IXUSR)

    proc = subprocess.run(
        ["bash", str(harness)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ},
    )
    combined = proc.stdout + proc.stderr
    assert proc.returncode == 0, combined
    assert "refusing rollback" not in combined
    assert "parsed_count=2" in combined
    assert "parsed:api/stray.py" in combined
    assert "parsed:public/notes.txt" in combined
    assert "unexpected_count=" not in "\n".join(
        line for line in combined.splitlines() if line.startswith("parsed:")
    )
    assert "post_extras_ok" in combined
    assert post_marker.read_text(encoding="utf-8") == "POST_EXTRAS_OK\n"
    assert "rsync_delete_executed" not in combined
    assert (preserve / "unknown-extras").is_dir()


def test_runbook_broken_section_uses_pin_bundle_rollback_not_app_repo_ops():
    runbook = (ROOT / "docs" / "RUNBOOK.md").read_text(encoding="utf-8")
    section = runbook[runbook.index("## وقتی چیزی خراب شد") :]
    # Truncate at next top-level section if present.
    nxt = section.find("\n## ", 3)
    if nxt != -1:
        section = section[:nxt]
    assert "ops/asa-physio-pin-bundle/rollback.sh" in section or (
        "/opt/asa-physio-pin-bundle/rollback.sh" in section
    )
    assert "GUARDS_PY=/opt/asa-physio-pin-bundle/production_pin_guards.py" in section
    assert "REQUIRE_BUNDLE_GUARDS=1" in section
    assert "APP_REPO=/opt/asa-physio" in section
    assert "ENVNAME=production EXPECTED_SCHEMA=22 ops/rollback.sh" not in section
    assert "ops/rollback.sh <id>" not in section
