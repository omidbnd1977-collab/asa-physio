"""Guards for the RC-1 pinned Production deploy (SCRIPT_SHA tooling only).

These helpers are extracted into the external pin bundle and must not depend on
application-tree files at APP_SHA.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

REQUIRED_SMS = {
    "SMS_PROVIDER": "webhook",
    "NOTIFY_PROVIDER": "webhook",
    "REMINDER_BACKGROUND": "0",
}

RELEASE_REQUIRED_DIRS = ("api", "migrations", "public")
RELEASE_REQUIRED_FILES = ("build_static.py", "GIT_SHA", "SCRIPT_SOURCE_SHA")

_ENV_ASSIGN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_UNIT_ENV = re.compile(r"^Environment=(.+)$")
_UNIT_ENVFILE = re.compile(r"^EnvironmentFile=(-?)(.+)$")


def _strip_unit_value(raw: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE lines; ignore comments/blank. Values are not logged by callers."""
    out: dict[str, str] = {}
    text = path.read_text(encoding="utf-8", errors="replace")
    for line in text.splitlines():
        raw = line.strip()
        if not raw or raw.startswith("#"):
            continue
        if raw.startswith("export "):
            raw = raw[len("export ") :].strip()
        m = _ENV_ASSIGN.match(raw)
        if not m:
            continue
        out[m.group(1)] = m.group(2)
    return out


def parse_unit_file(path: Path) -> tuple[list[tuple[bool, Path]], list[str]]:
    """Return (EnvironmentFile entries, Environment= assignment strings) from a unit file."""
    env_files: list[tuple[bool, Path]] = []
    env_assigns: list[str] = []
    text = path.read_text(encoding="utf-8", errors="replace")
    for line in text.splitlines():
        raw = line.strip()
        if not raw or raw.startswith("#") or raw.startswith(";"):
            continue
        m_file = _UNIT_ENVFILE.match(raw)
        if m_file:
            optional = m_file.group(1) == "-"
            env_files.append((optional, Path(m_file.group(2))))
            continue
        m_env = _UNIT_ENV.match(raw)
        if m_env:
            env_assigns.append(_strip_unit_value(m_env.group(1)))
    return env_files, env_assigns


def apply_environment_assignments(env: dict[str, str], assignments: list[str]) -> None:
    """Apply systemd Environment= words (VAR=value), last write wins."""
    for item in assignments:
        # systemd allows multiple VAR=value in one Environment= line (space-separated)
        # Values with spaces must be quoted in the unit; our parser already stripped outer quotes
        # for the whole Environment= payload when it was a single quoted string. Split carefully:
        parts: list[str] = []
        buf: list[str] = []
        in_quote: str | None = None
        for ch in item:
            if in_quote:
                if ch == in_quote:
                    in_quote = None
                else:
                    buf.append(ch)
                continue
            if ch in "\"'":
                in_quote = ch
                continue
            if ch.isspace():
                if buf:
                    parts.append("".join(buf))
                    buf = []
                continue
            buf.append(ch)
        if buf:
            parts.append("".join(buf))
        for part in parts:
            m = _ENV_ASSIGN.match(part)
            if not m:
                continue
            env[m.group(1)] = m.group(2)


def resolve_effective_env(unit_paths: list[Path]) -> dict[str, str]:
    """Resolve effective env from unit + drop-ins: EnvironmentFile then Environment= (order preserved)."""
    if not unit_paths:
        raise ValueError("no unit paths provided")
    for path in unit_paths:
        if not path.is_file():
            raise FileNotFoundError(f"unit file missing: {path}")

    # Collect in systemd order: each file contributes EnvironmentFile loads then Environment=
    # across the whole merge: first all files' EnvironmentFiles in order, interleaved with
    # Environment= as they appear per-file is closer to systemd (per-file: files then env).
    env: dict[str, str] = {}
    for path in unit_paths:
        env_files, env_assigns = parse_unit_file(path)
        for optional, file_path in env_files:
            if not file_path.is_file():
                if optional:
                    continue
                raise FileNotFoundError(f"EnvironmentFile missing: {file_path}")
            env.update(parse_env_file(file_path))
        apply_environment_assignments(env, env_assigns)
    return env


def assert_safe_sms_settings(env: dict[str, str]) -> dict[str, str]:
    """Fail closed unless required SMS/notify/reminder safety keys match exactly."""
    proven: dict[str, str] = {}
    missing: list[str] = []
    wrong: list[str] = []
    for key, expected in REQUIRED_SMS.items():
        if key not in env:
            missing.append(key)
            continue
        actual = env[key]
        if actual != expected:
            wrong.append(f"{key}={actual!r} (required {expected!r})")
            continue
        proven[key] = actual
    if missing or wrong:
        parts: list[str] = []
        if missing:
            parts.append("missing: " + ", ".join(missing))
        if wrong:
            parts.append("mismatch: " + "; ".join(wrong))
        raise RuntimeError(
            "cannot prove SMS/Reminder safety from unit+EnvironmentFile "
            + "("
            + "; ".join(parts)
            + ")"
        )
    return proven


def verify_release_snapshot(reldir: Path) -> None:
    """Ensure release snapshot has the files rollback needs; fail on any gap."""
    if not reldir.is_dir():
        raise FileNotFoundError(f"release dir missing: {reldir}")
    for name in RELEASE_REQUIRED_DIRS:
        path = reldir / name
        if not path.is_dir():
            raise FileNotFoundError(f"release incomplete: missing directory {name}")
        if not any(path.iterdir()):
            raise RuntimeError(f"release incomplete: directory {name} is empty")
    for name in RELEASE_REQUIRED_FILES:
        path = reldir / name
        if not path.is_file():
            raise FileNotFoundError(f"release incomplete: missing file {name}")
        if path.stat().st_size <= 0:
            raise RuntimeError(f"release incomplete: empty file {name}")


def _cmd_assert_sms(args: argparse.Namespace) -> int:
    paths = [Path(args.fragment)]
    for drop in args.drop_in or []:
        paths.append(Path(drop))
    env = resolve_effective_env(paths)
    proven = assert_safe_sms_settings(env)
    # Print only non-secret safety keys we verified.
    for key in ("SMS_PROVIDER", "NOTIFY_PROVIDER", "REMINDER_BACKGROUND"):
        print(f"proven_{key}={proven[key]}")
    return 0


def _cmd_verify_release(args: argparse.Namespace) -> int:
    verify_release_snapshot(Path(args.reldir))
    print(f"release_verified={args.reldir}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RC-1 production pin deploy guards")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_sms = sub.add_parser("assert-sms", help="Prove SMS/notify/reminder safety from unit files")
    p_sms.add_argument("--fragment", required=True, help="systemd FragmentPath")
    p_sms.add_argument(
        "--drop-in",
        action="append",
        default=[],
        help="Drop-in unit path (repeatable); order matters",
    )
    p_sms.set_defaults(func=_cmd_assert_sms)

    p_rel = sub.add_parser("verify-release", help="Verify release snapshot completeness")
    p_rel.add_argument("reldir", help="Path to releases/<id>")
    p_rel.set_defaults(func=_cmd_verify_release)

    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"✘ {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
