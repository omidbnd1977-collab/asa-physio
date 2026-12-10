"""Fail-closed guards that keep Staging off the Production tree and port.

Production paths (/opt/asa-physio, asa-physio.service, :8080, data/asa.db under
the production tree) must never be targeted by ENVNAME=staging deploy/serve.
"""

from __future__ import annotations

import argparse
import os
import pwd
import re
import sys
from pathlib import Path

PRODUCTION_ROOT = Path("/opt/asa-physio")
STAGING_ROOT = Path("/srv/asa-staging")
PRODUCTION_UNIT = "asa-physio"
STAGING_UNIT = "asa-physio-staging"
STAGING_USER = "asa-staging"
PRODUCTION_PORT = 8080
STAGING_PORT = 8081
STAGING_VENV_PYTHON = "/srv/asa-staging/.venv/bin/python"


def _resolve(path: Path, *, base: Path | None = None) -> Path:
    p = path.expanduser()
    if not p.is_absolute() and base is not None:
        p = base / p
    try:
        return p.resolve(strict=False)
    except OSError:
        return p.absolute()


def is_under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def assert_staging_cwd(cwd: Path, *, require_staging_root: bool) -> None:
    root = _resolve(cwd)
    if is_under(root, PRODUCTION_ROOT) or root == PRODUCTION_ROOT:
        raise SystemExit(f"refusing staging: working directory is inside production tree ({root})")
    if require_staging_root and root != STAGING_ROOT:
        raise SystemExit(
            f"refusing staging: REQUIRE_STAGING_ROOT set but cwd is {root}, expected {STAGING_ROOT}"
        )


def assert_staging_db_path(db_path: str | Path, *, cwd: Path) -> Path:
    resolved = _resolve(Path(db_path), base=cwd)
    if is_under(resolved, PRODUCTION_ROOT) or resolved == PRODUCTION_ROOT / "data" / "asa.db":
        raise SystemExit(f"refusing staging: DB_PATH points at production database ({resolved})")
    return resolved


def assert_staging_port(port: str | int | None) -> int:
    if port is None or str(port).strip() == "":
        return STAGING_PORT
    try:
        value = int(str(port).strip())
    except ValueError as exc:
        raise SystemExit(f"refusing staging: invalid PORT={port!r}") from exc
    if value == PRODUCTION_PORT:
        raise SystemExit(
            f"refusing staging: PORT={PRODUCTION_PORT} is reserved for production; "
            f"use {STAGING_PORT}"
        )
    return value


def assert_staging_bind_host(bind_host: str | None) -> str:
    host = (bind_host or "").strip() or "127.0.0.1"
    public_binds = {".".join(("0", "0", "0", "0")), "::", "[::]"}
    if host in public_binds:
        # Soft preference: allow override only with explicit escape hatch.
        if os.environ.get("ALLOW_STAGING_PUBLIC_BIND") == "YES":
            return host
        raise SystemExit(
            "refusing staging: BIND_HOST must be 127.0.0.1 "
            "(set ALLOW_STAGING_PUBLIC_BIND=YES to override)"
        )
    return host


def staging_unit_name(unit_name: str | None = None) -> str:
    name = (unit_name or "").strip() or STAGING_UNIT
    bare = name.removesuffix(".service")
    if bare == PRODUCTION_UNIT:
        raise SystemExit(
            f"refusing staging: UNIT_NAME={name} is the production unit; use {STAGING_UNIT}"
        )
    if bare != STAGING_UNIT:
        raise SystemExit(
            f"refusing staging: UNIT_NAME={name} is not allowed; "
            f"only {STAGING_UNIT} may be started/stopped/restarted for staging"
        )
    return bare


def assert_unit_example_safe(unit_text: str) -> None:
    """Static contract for the checked-in staging systemd unit example."""
    if "Conflicts=" in unit_text:
        raise SystemExit(
            "refusing staging unit: Conflicts= can stop production (asa-physio.service)"
        )
    for needle in (
        "systemctl stop asa-physio",
        "systemctl restart asa-physio",
        "systemctl start asa-physio",
        f"Conflicts={PRODUCTION_UNIT}.service",
        "/opt/asa-physio/.venv",
        "/usr/bin/python3 -m uvicorn",
        "EnvironmentFile=-/srv/asa-staging/.env.staging",
    ):
        if needle in unit_text:
            raise SystemExit(f"refusing staging unit: dangerous directive {needle!r}")
    if "User=asa-staging" not in unit_text or "Group=asa-staging" not in unit_text:
        raise SystemExit("refusing staging unit: dedicated User=/Group=asa-staging required")
    if "EnvironmentFile=/srv/asa-staging/.env.staging" not in unit_text:
        raise SystemExit(
            "refusing staging unit: required EnvironmentFile=/srv/asa-staging/.env.staging "
            "(no leading '-')"
        )
    if "--host 127.0.0.1 --port 8081" not in unit_text:
        raise SystemExit("refusing staging unit: ExecStart must bind 127.0.0.1:8081")
    if STAGING_VENV_PYTHON not in unit_text:
        raise SystemExit(
            f"refusing staging unit: ExecStart must use isolated {STAGING_VENV_PYTHON}"
        )


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE lines like a simple dotenv / bash-sourced env.

    Strips unquoted trailing `# …` comments so values match `set -a; . file`.
    Never logs values (caller decides what to print).
    """
    vals: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        # Unquoted value: drop shell-style inline `# …` comment before strip
        # so `KEY=   # comment` becomes empty (matches `set -a; . file`).
        if value.lstrip()[:1] not in ("'", '"'):
            cut = value.find(" #")
            if cut != -1:
                value = value[:cut]
            elif value.lstrip().startswith("#"):
                value = ""
        vals[key.strip()] = value.strip().strip("'").strip('"')
    return vals


def assert_staging_notify_safe(env: dict[str, str]) -> None:
    """Refuse staging env that can trigger real SMS / paid notify traffic.

    Blocks every non-file notify/SMS provider (smsir, webhook, kavenegar, …),
    any SMS.ir allowlist, and any SMS credentials. Empty provider values are
    allowed because api.config defaults them to ``file``.
    """
    notify = (env.get("NOTIFY_PROVIDER") or "").strip().lower()
    sms = (env.get("SMS_PROVIDER") or "").strip().lower()
    allow = (env.get("SMS_IR_ALLOWED_KINDS") or "").strip()
    api_key = (env.get("SMS_API_KEY") or "").strip()
    sender = (env.get("SMS_SENDER") or "").strip()

    if notify and notify != "file":
        raise SystemExit(
            f"refusing staging notify: NOTIFY_PROVIDER={notify!r} "
            "(use file to avoid real clinic SMS/notify)"
        )
    if sms and sms != "file":
        raise SystemExit(
            f"refusing staging sms: SMS_PROVIDER={sms!r} (use file to avoid real SMS traffic)"
        )
    if allow:
        raise SystemExit("refusing staging sms: SMS_IR_ALLOWED_KINDS must be empty on staging")
    if api_key or sender:
        raise SystemExit(
            "refusing staging sms: SMS_API_KEY and SMS_SENDER must be empty on staging"
        )


def effective_staging_notify_env(
    file_env: dict[str, str] | None = None,
    environ: dict[str, str] | None = None,
) -> dict[str, str]:
    """Merge env-file values with process env (process wins after ``set -a; . file``)."""
    keys = (
        "NOTIFY_PROVIDER",
        "SMS_PROVIDER",
        "SMS_IR_ALLOWED_KINDS",
        "SMS_API_KEY",
        "SMS_SENDER",
    )
    base = dict(file_env or {})
    env = environ if environ is not None else os.environ
    out: dict[str, str] = {}
    for key in keys:
        if key in env:
            out[key] = env.get(key, "")
        elif key in base:
            out[key] = base.get(key, "")
        else:
            out[key] = ""
    return out


def assert_ci_staging_remote_safe(remote_cmd: str) -> None:
    """Fail closed if CI remote shell runs git as root or disables ownership checks."""
    text = remote_cmd.strip()
    if "safe.directory=*" in text or "safe.directory '*'" in text or 'safe.directory="*"' in text:
        raise SystemExit("refusing staging CI remote: safe.directory=* is not allowed")
    if "safe.directory" in text:
        raise SystemExit(
            "refusing staging CI remote: do not set git safe.directory; "
            "run git as asa-staging instead"
        )
    # Never embed tokens/passwords in the remote command string.
    if re.search(r"(ghp_|github_pat_|x-access-token:|Authorization:)", text, flags=re.I):
        raise SystemExit("refusing staging CI remote: credentials must not appear in the command")
    # Git as tree owner, non-interactive (no root credential helper prompts).
    if "sudo -u asa-staging env GIT_TERMINAL_PROMPT=0 git fetch" not in text:
        raise SystemExit(
            "refusing staging CI remote: git fetch must run as "
            "`sudo -u asa-staging env GIT_TERMINAL_PROMPT=0 git fetch`"
        )
    if "sudo -u asa-staging env GIT_TERMINAL_PROMPT=0 git pull" not in text:
        raise SystemExit(
            "refusing staging CI remote: git pull must run as "
            "`sudo -u asa-staging env GIT_TERMINAL_PROMPT=0 git pull`"
        )
    # Bare git after ; / && / newline would run as the SSH login user (often root).
    if re.search(r"(?:;|&&|\n)\s*git\s+", text):
        raise SystemExit(
            "refusing staging CI remote: bare git must not run as the SSH login user; "
            "use `sudo -u asa-staging git …`"
        )
    # After git as asa-staging, deploy continues as the SSH login user (often root).
    if not re.search(
        r"sudo -u asa-staging env GIT_TERMINAL_PROMPT=0 git pull[^;]*;\s*ops/deploy\.sh staging",
        text,
    ):
        raise SystemExit(
            "refusing staging CI remote: ops/deploy.sh staging must run after asa-staging git pull"
        )


def ensure_staging_ownership(
    cwd: Path,
    *,
    user: str = STAGING_USER,
    dry_run: bool = False,
) -> list[str]:
    """Make staging data/release/.git paths writable by the dedicated service user.

    Refuses to touch anything under the production tree. Skips when the user
    account does not exist (local/dev machines without asa-staging).
    """
    root = _resolve(cwd)
    assert_staging_cwd(root, require_staging_root=False)
    try:
        pw = pwd.getpwnam(user)
    except KeyError:
        print(f"ownership_skipped=no_such_user:{user}")
        return []

    uid, gid = pw.pw_uid, pw.pw_gid
    changed: list[str] = []
    targets: list[Path] = []
    for rel in ("data", "releases", "CURRENT_RELEASE", ".env.staging", ".git"):
        path = root / rel
        if path.exists():
            targets.append(path)

    def _chown_tree(path: Path) -> None:
        if dry_run:
            changed.append(str(path))
            return
        try:
            os.chown(path, uid, gid)
            changed.append(str(path))
            if path.is_dir():
                for dirpath, dirnames, filenames in os.walk(path):
                    for name in dirnames + filenames:
                        os.chown(Path(dirpath) / name, uid, gid)
        except PermissionError as exc:
            # Fail closed: never continue a staging deploy with unverified ownership.
            # Unit tests cover this without CAP_CHOWN; real chown still requires root.
            raise SystemExit(
                "refusing staging ownership change: "
                f"chown {path} -> {user} (uid={uid} gid={gid}) not permitted "
                f"({exc}). Run as root or via passwordless sudo; "
                "do not weaken isolation by skipping chown."
            ) from exc

    for path in targets:
        if is_under(path, PRODUCTION_ROOT) or path == PRODUCTION_ROOT:
            raise SystemExit(f"refusing ownership change under production tree: {path}")
        _chown_tree(path)
    print(f"ownership_user={user}")
    print(f"ownership_changed={len(changed)}")
    return changed


def check_staging_env(
    *,
    cwd: Path,
    db_path: str | Path,
    port: str | int | None,
    bind_host: str | None = None,
    unit_name: str | None = None,
    require_staging_root: bool = False,
) -> dict[str, object]:
    assert_staging_cwd(cwd, require_staging_root=require_staging_root)
    resolved_db = assert_staging_db_path(db_path, cwd=cwd)
    resolved_port = assert_staging_port(port)
    resolved_bind = assert_staging_bind_host(bind_host)
    unit = staging_unit_name(unit_name)
    return {
        "cwd": str(_resolve(cwd)),
        "db_path": str(resolved_db),
        "port": resolved_port,
        "bind_host": resolved_bind,
        "unit_name": unit,
        "staging_root": str(STAGING_ROOT),
        "production_root": str(PRODUCTION_ROOT),
        "staging_venv_python": STAGING_VENV_PYTHON,
    }


def _cmd_check(args: argparse.Namespace) -> int:
    require = bool(args.require_staging_root) or os.environ.get("REQUIRE_STAGING_ROOT") == "1"
    info = check_staging_env(
        cwd=Path(args.cwd),
        db_path=args.db_path,
        port=args.port,
        bind_host=args.bind_host,
        unit_name=args.unit_name,
        require_staging_root=require,
    )
    for key, value in info.items():
        print(f"{key}={value}")
    return 0


def _cmd_ownership(args: argparse.Namespace) -> int:
    ensure_staging_ownership(
        Path(args.cwd),
        user=args.user,
        dry_run=bool(args.dry_run),
    )
    return 0


def _cmd_check_notify(args: argparse.Namespace) -> int:
    path = Path(args.env_file)
    if not path.is_file():
        raise SystemExit(f"refusing staging notify: missing env file {path}")
    file_env = parse_env_file(path)
    assert_staging_notify_safe(file_env)
    # After deploy/serve ``set -a; . env``, process env is authoritative — refuse
    # inherited live providers even if the file omitted the key.
    assert_staging_notify_safe(effective_staging_notify_env(file_env))
    # Never print secret values — only confirmation keys.
    print("notify_safe=true")
    print(f"env_file={path}")
    return 0


def _cmd_check_unit(args: argparse.Namespace) -> int:
    path = Path(args.unit_file)
    assert_unit_example_safe(path.read_text(encoding="utf-8"))
    print("unit_safe=true")
    print(f"unit_file={path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Staging vs production isolation guards")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("check-staging", help="Validate staging deploy/serve parameters")
    p.add_argument("--cwd", default=os.getcwd())
    p.add_argument("--db-path", default=os.environ.get("DB_PATH", "data/asa.db"))
    p.add_argument("--port", default=os.environ.get("PORT"))
    p.add_argument("--bind-host", default=os.environ.get("BIND_HOST"))
    p.add_argument("--unit-name", default=os.environ.get("UNIT_NAME", STAGING_UNIT))
    p.add_argument(
        "--require-staging-root",
        action="store_true",
        help=f"Require cwd == {STAGING_ROOT}",
    )
    p.set_defaults(func=_cmd_check)

    n = sub.add_parser(
        "check-notify-safe",
        help="Refuse staging env that can send real SMS.ir / paid notify traffic",
    )
    n.add_argument(
        "--env-file",
        default=".env.staging",
        help="Path to staging env file (values are never printed)",
    )
    n.set_defaults(func=_cmd_check_notify)

    u = sub.add_parser(
        "check-unit-example",
        help="Validate checked-in asa-physio-staging.service.example isolation contract",
    )
    u.add_argument(
        "--unit-file",
        default=str(Path(__file__).resolve().parent / "asa-physio-staging.service.example"),
    )
    u.set_defaults(func=_cmd_check_unit)

    o = sub.add_parser(
        "ensure-staging-ownership",
        help="chown staging data/releases to asa-staging (never production tree)",
    )
    o.add_argument("--cwd", default=os.getcwd())
    o.add_argument("--user", default=os.environ.get("STAGING_USER", STAGING_USER))
    o.add_argument("--dry-run", action="store_true")
    o.set_defaults(func=_cmd_ownership)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
