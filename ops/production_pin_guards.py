"""Guards for the RC-3 pinned Production deploy (SCRIPT_SHA tooling only).

These helpers are extracted into the external pin bundle and must not depend on
application-tree files at APP_SHA.

Two separate fail-closed surfaces (do not conflate them):

1) **Live systemd service** (``assert-sms`` / ``assert_live_service_settings``)
   Validates the *running* unit + EnvironmentFile effective env. Expected values
   match production go-live semantics in ``docs/SMS-PRODUCTION.md`` and
   ``api/config.Settings`` production rules:

   - ``SMS_PROVIDER=smsir`` — live patient/clinic SMS path (``file`` boots refuse)
   - ``REMINDER_BACKGROUND=1`` — ``reminders.loop`` in FastAPI lifespan
   - ``NOTIFY_PROVIDER`` ∈ ``{webhook, smsir}`` — clinic booking alerts.
     ``webhook`` remains a production-legal sink; ``smsir`` is the go-live clinic
     alert path. ``file`` and ``telegram`` are refused (boot/config semantics).

   Pin deploy must **not** rewrite these parent/systemd values.

   Live inspection is **read-only**: open the unit/EnvironmentFile when permitted,
   otherwise ``sudo -n cat -- <path>`` (no ``chmod``/``chown``, no service edits).
   Only non-secret policy keys are printed; secret values must never be logged.

2) **Migration child** (``PIN_MIGRATE_SAFE_ENV`` / deploy ``env … python3 -m api.db``)
   Isolated subprocess overlays only — never written back to unit/``.env``:

   - ``NOTIFY_PROVIDER=webhook``
   - ``SMS_PROVIDER=webhook``
   - ``REMINDER_BACKGROUND=0``

   Keeps ``Settings()`` import during migrate free of go-live side effects
   (e.g. telegram rejection) without changing the live service.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ElevatedReader = Callable[[Path], str]
HttpGetter = Callable[[str], tuple[int, str]]

# Exit codes for wait-live-health (keep distinct for deploy/rollback messaging).
EXIT_OK = 0
EXIT_READYZ = 2
EXIT_MIGRATIONS = 3
EXIT_HEALTHZ = 4
EXIT_BOOKING = 5
# rollback.sh: code install succeeded but post-restart health timed out.
EXIT_ROLLBACK_HEALTH = 10

DEFAULT_HEALTH_ATTEMPTS = 40
DEFAULT_HEALTH_INTERVAL_S = 0.5

# Pin stage dirs live only under APP_REPO/data/.pin-stage-<release-id>/
PIN_STAGE_NAME_PREFIX = ".pin-stage-"
# REL from deploy: <UTC stamp>-<git short sha>, e.g. 20261208T070314Z-7db56b6
RELEASE_ID_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{7,40}$")

# Live systemd / EnvironmentFile effective values for Production pin preflight.
REQUIRED_LIVE_SERVICE = {
    "SMS_PROVIDER": "smsir",
    "REMINDER_BACKGROUND": "1",
}
# Dedicated SMS.ir service line (panel lineNumber). Public identifier, not a secret.
# Must match Production ``SMS_SENDER``; previous lines must not remain active.
EXPECTED_LIVE_SMS_SENDER = "9981800104"
# Exact allowlist for clinic notify on the live service (not the migrate child).
ALLOWED_LIVE_NOTIFY_PROVIDERS = frozenset({"webhook", "smsir"})
FORBIDDEN_LIVE_NOTIFY_PROVIDERS = frozenset({"file", "telegram"})

# Child-process overlays for `python -m api.db` during pin deploy only.
PIN_MIGRATE_SAFE_ENV = {
    "NOTIFY_PROVIDER": "webhook",
    "SMS_PROVIDER": "webhook",
    "REMINDER_BACKGROUND": "0",
}

# Back-compat alias used by older comments/tests referring to migrate-child safety.
REQUIRED_SMS = dict(PIN_MIGRATE_SAFE_ENV)

RELEASE_REQUIRED_DIRS = ("api", "migrations", "public")
RELEASE_REQUIRED_FILES = (
    "build_static.py",
    "GIT_SHA",
    "SCRIPT_SOURCE_SHA",
    "SCHEMA_MIGRATIONS",
)
INSTALL_DIRS = RELEASE_REQUIRED_DIRS
INSTALL_FILES = ("build_static.py",)
DEFAULT_EXPECTED_SCHEMA = 23
RC1_FORBIDDEN_SHA = "39bfa4d3ca4f9ab62086f66e4f5f6cd619af3635"
# Byte-identical install compares ignore these; rsync install also excludes them.
INSTALL_NOISE_DIR_NAMES = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})
INSTALL_NOISE_SUFFIXES = frozenset({".pyc", ".pyo", ".pyd"})

BACKUP_BUNDLE_PREFIX = "asa-"
BACKUP_OK_MARKER = "OK"
BACKUP_MANIFEST = "manifest.json"
BACKUP_DB_GZ = "database.sqlite.gz"

_ENV_ASSIGN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_UNIT_ENV = re.compile(r"^Environment=(.+)$")
_UNIT_ENVFILE = re.compile(r"^EnvironmentFile=(-?)(.+)$")

# Keys that assert-sms / live proof may print. Everything else in env files is secret.
# SMS_SENDER is the public service line number (safe to print); never print API keys.
LIVE_POLICY_PRINT_KEYS = (
    "SMS_PROVIDER",
    "NOTIFY_PROVIDER",
    "REMINDER_BACKGROUND",
    "SMS_SENDER",
)


def _strip_unit_value(raw: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _sudo_cat_readonly(path: Path) -> str:
    """Read ``path`` via non-interactive sudo cat. Never chmod/chown; never mutates the file."""
    proc = subprocess.run(
        ["sudo", "-n", "cat", "--", str(path)],
        check=False,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise PermissionError(
            f"cannot read {path} with required access "
            f"(sudo -n cat failed; do not chmod/chown the file): {detail or proc.returncode}"
        )
    return proc.stdout


def read_text_readonly(
    path: Path,
    *,
    elevated_reader: ElevatedReader | None = None,
) -> str:
    """Read unit/env text for live inspection without changing ownership or mode.

    Tries a normal open first. On ``PermissionError``, uses ``elevated_reader`` or
    ``sudo -n cat`` so root-owned EnvironmentFiles (e.g. runtime overrides) can be
    inspected. Never calls chmod/chown and never rewrites the file.
    """
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except PermissionError:
        reader = elevated_reader or _sudo_cat_readonly
        return reader(path)


def parse_env_file(
    path: Path,
    *,
    elevated_reader: ElevatedReader | None = None,
) -> dict[str, str]:
    """Parse KEY=VALUE lines; ignore comments/blank. Values are not logged by callers."""
    out: dict[str, str] = {}
    text = read_text_readonly(path, elevated_reader=elevated_reader)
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


def parse_unit_file(
    path: Path,
    *,
    elevated_reader: ElevatedReader | None = None,
) -> tuple[list[tuple[bool, Path]], list[str]]:
    """Return (EnvironmentFile entries, Environment= assignment strings) from a unit file."""
    env_files: list[tuple[bool, Path]] = []
    env_assigns: list[str] = []
    text = read_text_readonly(path, elevated_reader=elevated_reader)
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


def resolve_effective_env(
    unit_paths: list[Path],
    *,
    elevated_reader: ElevatedReader | None = None,
) -> dict[str, str]:
    """Resolve effective env from unit + drop-ins: EnvironmentFile then Environment= (order preserved).

    Read-only: never chmod/chown files and never mutate systemd unit settings.
    """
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
        env_files, env_assigns = parse_unit_file(path, elevated_reader=elevated_reader)
        for optional, file_path in env_files:
            if not file_path.is_file():
                if optional:
                    continue
                raise FileNotFoundError(f"EnvironmentFile missing: {file_path}")
            env.update(parse_env_file(file_path, elevated_reader=elevated_reader))
        apply_environment_assignments(env, env_assigns)
    return env


def assert_live_service_settings(env: dict[str, str]) -> dict[str, str]:
    """Fail closed unless live systemd SMS/notify/reminder match Production policy.

    Validates the public SMS.ir service line (``SMS_SENDER``) against
    ``EXPECTED_LIVE_SMS_SENDER``. Does not validate or require secrets (API keys,
    admin phones). Callers must never print secret values from ``env``.
    """
    proven: dict[str, str] = {}
    missing: list[str] = []
    wrong: list[str] = []

    for key, expected in REQUIRED_LIVE_SERVICE.items():
        if key not in env:
            missing.append(key)
            continue
        actual = env[key]
        if actual != expected:
            wrong.append(f"{key}={actual!r} (required {expected!r})")
            continue
        proven[key] = actual

    if "NOTIFY_PROVIDER" not in env:
        missing.append("NOTIFY_PROVIDER")
    else:
        notify = env["NOTIFY_PROVIDER"]
        if notify in FORBIDDEN_LIVE_NOTIFY_PROVIDERS or notify not in ALLOWED_LIVE_NOTIFY_PROVIDERS:
            wrong.append(
                f"NOTIFY_PROVIDER={notify!r} "
                f"(allowed {sorted(ALLOWED_LIVE_NOTIFY_PROVIDERS)}; "
                f"forbidden {sorted(FORBIDDEN_LIVE_NOTIFY_PROVIDERS)})"
            )
        else:
            proven["NOTIFY_PROVIDER"] = notify

    if "SMS_SENDER" not in env:
        missing.append("SMS_SENDER")
    else:
        sender = (env["SMS_SENDER"] or "").strip()
        if sender != EXPECTED_LIVE_SMS_SENDER:
            wrong.append(
                f"SMS_SENDER={sender!r} (required service line {EXPECTED_LIVE_SMS_SENDER!r})"
            )
        else:
            proven["SMS_SENDER"] = sender

    if missing or wrong:
        parts: list[str] = []
        if missing:
            parts.append("missing: " + ", ".join(missing))
        if wrong:
            parts.append("mismatch: " + "; ".join(wrong))
        raise RuntimeError(
            "cannot prove live-service SMS/notify/reminder policy from unit+EnvironmentFile "
            + "("
            + "; ".join(parts)
            + ")"
        )
    return proven


def assert_migrate_safe_env(env: dict[str, str]) -> dict[str, str]:
    """Fail closed unless migrate-child overlays match PIN_MIGRATE_SAFE_ENV exactly."""
    proven: dict[str, str] = {}
    missing: list[str] = []
    wrong: list[str] = []
    for key, expected in PIN_MIGRATE_SAFE_ENV.items():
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
            "cannot prove migrate-child SMS/notify/reminder safety " + "(" + "; ".join(parts) + ")"
        )
    return proven


def assert_safe_sms_settings(env: dict[str, str]) -> dict[str, str]:
    """Deprecated name: live-service policy (prefer ``assert_live_service_settings``)."""
    return assert_live_service_settings(env)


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


def read_release_schema_migrations(reldir: Path) -> int:
    """Return SCHEMA_MIGRATIONS marker from a release snapshot."""
    marker = reldir / "SCHEMA_MIGRATIONS"
    if not marker.is_file():
        raise FileNotFoundError(
            f"release {reldir} missing SCHEMA_MIGRATIONS — refuse rollback without schema proof"
        )
    raw = marker.read_text(encoding="utf-8").strip()
    if not raw.isdigit():
        raise RuntimeError(f"invalid SCHEMA_MIGRATIONS in {reldir}: {raw!r}")
    return int(raw)


def read_release_git_sha(reldir: Path) -> str:
    path = reldir / "GIT_SHA"
    if not path.is_file():
        raise FileNotFoundError(f"release {reldir} missing GIT_SHA")
    return path.read_text(encoding="utf-8").strip()


def assert_rollback_release_compatible(
    reldir: Path,
    *,
    expected_schema: int = DEFAULT_EXPECTED_SCHEMA,
    forbid_git_sha: str | None = RC1_FORBIDDEN_SHA,
) -> dict[str, str | int]:
    """Fail closed unless release is marked for the expected schema and not a forbidden pin."""
    verify_release_snapshot(reldir)
    schema = read_release_schema_migrations(reldir)
    if schema != expected_schema:
        raise RuntimeError(
            f"release {reldir.name} SCHEMA_MIGRATIONS={schema} "
            f"(required {expected_schema}) — refusing incompatible code rollback"
        )
    git_sha = read_release_git_sha(reldir)
    if forbid_git_sha and (git_sha == forbid_git_sha or git_sha.startswith(forbid_git_sha[:12])):
        raise RuntimeError(
            f"release {reldir.name} GIT_SHA={git_sha} is forbidden for schema-"
            f"{expected_schema} rollback (RC-1 pin)"
        )
    return {"release": reldir.name, "schema": schema, "git_sha": git_sha}


def _file_sha256(path: Path) -> str:
    import hashlib

    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def is_install_noise(rel: Path) -> bool:
    """Return True for Python caches/temp artifacts that must not fail verify/rollback."""
    if any(part in INSTALL_NOISE_DIR_NAMES for part in rel.parts):
        return True
    name = rel.name
    if name.endswith("~") or name.startswith(".#") or name.endswith(".tmp"):
        return True
    return rel.suffix.lower() in INSTALL_NOISE_SUFFIXES


def iter_install_files(root: Path, *, include_noise: bool = False) -> list[Path]:
    """Relative file paths under the install payload (deterministic order)."""
    out: list[Path] = []
    for name in INSTALL_DIRS:
        base = root / name
        if not base.is_dir():
            raise FileNotFoundError(f"missing install dir: {base}")
        for path in sorted(base.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(root)
            if not include_noise and is_install_noise(rel):
                continue
            out.append(rel)
    for name in INSTALL_FILES:
        path = root / name
        if not path.is_file():
            raise FileNotFoundError(f"missing install file: {path}")
        out.append(path.relative_to(root))
    return out


def list_unexpected_live_files(live_root: Path, release_root: Path) -> list[str]:
    """Non-noise live install files that are not part of the release payload."""
    live_root = live_root.resolve()
    release_root = release_root.resolve()
    rel_set = {p.as_posix() for p in iter_install_files(release_root)}
    extras: list[str] = []
    for rel in iter_install_files(live_root):
        key = rel.as_posix()
        if key not in rel_set:
            extras.append(key)
    return extras


def verify_live_matches_release(live_root: Path, reldir: Path) -> int:
    """Require live install paths to match the release snapshot byte-for-byte.

    ``__pycache__`` / ``*.pyc`` and similar noise may exist only on live and are ignored.
    Real unexpected files (non-noise extras) fail closed — callers must preserve them
    explicitly before an ``rsync --delete`` install; they are never deleted silently.
    """
    verify_release_snapshot(reldir)
    live_root = live_root.resolve()
    reldir = reldir.resolve()
    expected = iter_install_files(reldir)
    live_set = {p.as_posix() for p in iter_install_files(live_root)}
    rel_set = {p.as_posix() for p in expected}
    missing = sorted(rel_set - live_set)
    extra = sorted(live_set - rel_set)
    if missing or extra:
        raise RuntimeError(
            f"live install path set differs from release: missing={missing[:20]} extra={extra[:20]}"
        )
    mismatched: list[str] = []
    for rel in expected:
        live_path = live_root / rel
        rel_path = reldir / rel
        if _file_sha256(live_path) != _file_sha256(rel_path):
            mismatched.append(rel.as_posix())
            if len(mismatched) >= 20:
                break
    if mismatched:
        raise RuntimeError(f"live files differ from release: {mismatched}")
    return len(expected)


def write_live_pre_snapshot_markers(
    reldir: Path,
    *,
    git_sha: str,
    script_source_sha: str,
    schema_migrations: int,
    dirty_count: int,
    dirty_status: str,
) -> None:
    """Write validation markers for a live pre-RC3 rollback snapshot (no live mutate)."""
    if not git_sha.strip():
        raise ValueError("git_sha required")
    if schema_migrations < 1:
        raise ValueError("schema_migrations must be positive")
    reldir.mkdir(parents=True, exist_ok=True)
    (reldir / "GIT_SHA").write_text(git_sha.strip() + "\n", encoding="utf-8")
    (reldir / "SCRIPT_SOURCE_SHA").write_text(script_source_sha.strip() + "\n", encoding="utf-8")
    (reldir / "SCHEMA_MIGRATIONS").write_text(f"{schema_migrations}\n", encoding="utf-8")
    (reldir / "HEAD_SHA").write_text(git_sha.strip() + "\n", encoding="utf-8")
    (reldir / "DIRTY_COUNT").write_text(f"{dirty_count}\n", encoding="utf-8")
    (reldir / "DIRTY_STATUS").write_text(dirty_status.rstrip() + "\n", encoding="utf-8")
    (reldir / "SOURCE").write_text("live-pre-rc3\n", encoding="utf-8")
    (reldir / "INITIAL_ROLLBACK_TARGET").write_text("1\n", encoding="utf-8")


def assert_live_pre_snapshot(
    reldir: Path,
    *,
    expected_schema: int = DEFAULT_EXPECTED_SCHEMA,
) -> dict[str, str | int]:
    """Validate a live pre-install snapshot usable as schema-compatible rollback."""
    verify_release_snapshot(reldir)
    schema = read_release_schema_migrations(reldir)
    if schema != expected_schema:
        raise RuntimeError(
            f"pre-snapshot {reldir.name} SCHEMA_MIGRATIONS={schema} "
            f"(required {expected_schema} for initial Production rollback)"
        )
    source = (
        (reldir / "SOURCE").read_text(encoding="utf-8").strip()
        if (reldir / "SOURCE").is_file()
        else ""
    )
    if source != "live-pre-rc3":
        raise RuntimeError(f"pre-snapshot {reldir.name} missing SOURCE=live-pre-rc3")
    if not (reldir / "INITIAL_ROLLBACK_TARGET").is_file():
        raise RuntimeError(f"pre-snapshot {reldir.name} missing INITIAL_ROLLBACK_TARGET")
    git_sha = read_release_git_sha(reldir)
    dirty = (
        (reldir / "DIRTY_COUNT").read_text(encoding="utf-8").strip()
        if (reldir / "DIRTY_COUNT").is_file()
        else ""
    )
    return {"release": reldir.name, "schema": schema, "git_sha": git_sha, "dirty_count": dirty}


def migrate_safe_environ(base: dict[str, str] | None = None) -> dict[str, str]:
    """Return env for a pin-migrate subprocess: base copy + webhook/0 overlays.

    Does not mutate ``base`` or any on-disk env file.
    """
    out = dict(base or {})
    out.update(PIN_MIGRATE_SAFE_ENV)
    return out


def select_latest_ok_backup_bundle(backup_dir: Path) -> Path:
    """Pick newest ``asa-<stamp>`` directory that has OK + manifest (new format).

    Ignores legacy ``asa-*.db.gz`` files and ``.partial-`` / ``.failed-`` dirs.
    Does not mutate or delete anything.
    """
    if not backup_dir.is_dir():
        raise FileNotFoundError(f"backup dir missing: {backup_dir}")
    candidates: list[Path] = []
    for path in backup_dir.iterdir():
        if not path.is_dir():
            continue
        name = path.name
        if not name.startswith(BACKUP_BUNDLE_PREFIX):
            continue
        if not (path / BACKUP_OK_MARKER).is_file():
            continue
        if not (path / BACKUP_MANIFEST).is_file():
            continue
        candidates.append(path)
    if not candidates:
        raise FileNotFoundError(
            f"no complete OK backup bundle under {backup_dir} "
            f"(expected {BACKUP_BUNDLE_PREFIX}<stamp>/ with {BACKUP_OK_MARKER})"
        )
    return sorted(candidates, key=lambda p: p.name, reverse=True)[0]


def http_get(url: str, *, timeout_s: float = 2.0) -> tuple[int, str]:
    """GET ``url``; return ``(status_code, body_text)``. Network errors → status 0."""
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 — loopback health only
            body = resp.read().decode("utf-8", errors="replace")
            return int(resp.status), body
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            body = ""
        return int(exc.code), body
    except Exception:  # noqa: BLE001 — connection refused / timeout while booting
        return 0, ""


@dataclass(frozen=True)
class LiveHealthResult:
    ok: bool
    attempts_used: int
    failed_check: str | None
    readyz_ok: bool
    migrations_ok: bool
    healthz_ok: bool
    booking_ok: bool
    migrations_seen: int | None
    exit_code: int


def wait_live_health(
    *,
    base_url: str,
    attempts: int = DEFAULT_HEALTH_ATTEMPTS,
    interval_s: float = DEFAULT_HEALTH_INTERVAL_S,
    expected_migrations: int | None = 23,
    require_booking: bool = False,
    getter: HttpGetter | None = None,
    sleeper: Callable[[float], None] | None = None,
) -> LiveHealthResult:
    """Poll live health endpoints with retry; report each check independently.

    Fail-closed: returns ``ok=False`` if any required check never passes within
    ``attempts``. Does not mutate service config. Never logs response bodies that
    might contain secrets — only structured status fields.
    """
    if attempts < 1:
        raise ValueError("attempts must be >= 1")
    if interval_s < 0:
        raise ValueError("interval_s must be >= 0")
    base = base_url.rstrip("/")
    get = getter or http_get
    sleep = sleeper or time.sleep

    last_readyz = False
    last_migrations = expected_migrations is None
    last_healthz = False
    last_booking = not require_booking
    migrations_seen: int | None = None
    failed: str | None = None
    used = 0

    for attempt in range(1, attempts + 1):
        used = attempt
        # --- readyz ---
        code, body = get(f"{base}/api/readyz")
        readyz_ok = False
        migrations_ok = expected_migrations is None
        if code == 200:
            try:
                data: dict[str, Any] = json.loads(body) if body else {}
            except json.JSONDecodeError:
                data = {}
            readyz_ok = data.get("ok") is True
            if expected_migrations is not None:
                raw_m = None
                db = data.get("db")
                if isinstance(db, dict):
                    raw_m = db.get("migrations")
                if raw_m is None:
                    raw_m = data.get("migrations")
                try:
                    migrations_seen = int(raw_m) if raw_m is not None else None
                except (TypeError, ValueError):
                    migrations_seen = None
                migrations_ok = migrations_seen == expected_migrations
        last_readyz = readyz_ok
        last_migrations = migrations_ok
        print(
            f"health_attempt={attempt}/{attempts} check=readyz "
            f"http={code} ok={str(readyz_ok).lower()} "
            f"migrations_ok={str(migrations_ok).lower()}"
            + (f" migrations={migrations_seen}" if migrations_seen is not None else "")
        )

        if not readyz_ok:
            failed = "readyz"
            if attempt < attempts:
                sleep(interval_s)
            continue
        if expected_migrations is not None and not migrations_ok:
            failed = "migrations"
            if attempt < attempts:
                sleep(interval_s)
            continue

        # --- healthz ---
        h_code, _h_body = get(f"{base}/api/healthz")
        healthz_ok = h_code == 200
        last_healthz = healthz_ok
        print(
            f"health_attempt={attempt}/{attempts} check=healthz "
            f"http={h_code} ok={str(healthz_ok).lower()}"
        )
        if not healthz_ok:
            failed = "healthz"
            if attempt < attempts:
                sleep(interval_s)
            continue

        # --- booking (optional; deploy requires it) ---
        if require_booking:
            b_code, _b_body = get(f"{base}/booking")
            booking_ok = b_code == 200
            last_booking = booking_ok
            print(
                f"health_attempt={attempt}/{attempts} check=booking "
                f"http={b_code} ok={str(booking_ok).lower()}"
            )
            if not booking_ok:
                failed = "booking"
                if attempt < attempts:
                    sleep(interval_s)
                continue
        else:
            last_booking = True
            print(f"health_attempt={attempt}/{attempts} check=booking skipped=true")

        print(
            "health_ok=true "
            f"attempts_used={used} "
            f"readyz=true migrations=true healthz=true "
            f"booking={'true' if require_booking else 'skipped'}"
        )
        return LiveHealthResult(
            ok=True,
            attempts_used=used,
            failed_check=None,
            readyz_ok=True,
            migrations_ok=True,
            healthz_ok=True,
            booking_ok=True if require_booking else True,
            migrations_seen=migrations_seen,
            exit_code=EXIT_OK,
        )

    exit_map = {
        "readyz": EXIT_READYZ,
        "migrations": EXIT_MIGRATIONS,
        "healthz": EXIT_HEALTHZ,
        "booking": EXIT_BOOKING,
    }
    failed = failed or "readyz"
    print(
        "health_ok=false "
        f"failed_check={failed} "
        f"attempts_used={used} "
        f"readyz={str(last_readyz).lower()} "
        f"migrations={str(last_migrations).lower()} "
        f"healthz={str(last_healthz).lower()} "
        f"booking={str(last_booking).lower()}"
    )
    return LiveHealthResult(
        ok=False,
        attempts_used=used,
        failed_check=failed,
        readyz_ok=last_readyz,
        migrations_ok=last_migrations,
        healthz_ok=last_healthz,
        booking_ok=last_booking,
        migrations_seen=migrations_seen,
        exit_code=exit_map.get(failed, EXIT_READYZ),
    )


def validate_release_id(release_id: str) -> str:
    """Fail closed unless ``release_id`` matches the pin deploy REL format."""
    if not isinstance(release_id, str) or not release_id:
        raise ValueError("release id must be a non-empty string")
    if (
        ".." in release_id
        or "/" in release_id
        or "\\" in release_id
        or release_id.startswith(".")
        or release_id.endswith(".")
    ):
        raise ValueError(f"release id contains unsafe path characters: {release_id!r}")
    if not RELEASE_ID_RE.fullmatch(release_id):
        raise ValueError(
            f"invalid release id {release_id!r} "
            "(expected <YYYYMMDDTHHMMSSZ>-<git-sha>, e.g. 20261208T070314Z-7db56b6)"
        )
    return release_id


def pin_stage_relpath(release_id: str) -> str:
    """Return the only allowed relative stage path for this release id."""
    rid = validate_release_id(release_id)
    return f"data/{PIN_STAGE_NAME_PREFIX}{rid}"


def _refuse_if_symlink(path: Path, *, label: str) -> None:
    if path.exists() or path.is_symlink():
        if path.is_symlink():
            raise RuntimeError(f"{label} must not be a symlink: {path}")


def _assert_ancestors_not_symlinks(path: Path, *, stop_at: Path) -> None:
    """Refuse if ``path`` or any ancestor down to ``stop_at`` is a symlink."""
    stop_at = stop_at.resolve(strict=False)
    cur = path
    while True:
        _refuse_if_symlink(cur, label="path component")
        if cur.resolve(strict=False) == stop_at:
            break
        if cur.parent == cur:
            raise RuntimeError(f"path escaped stop_at while checking symlinks: {path}")
        cur = cur.parent


def assert_safe_pin_stage(
    app_repo: Path,
    stage: str | Path,
    *,
    release_id: str,
    must_exist: bool = False,
) -> Path:
    """Validate that ``stage`` is the pin stage dir for this op under ``app_repo/data``.

    Enforces:
    - release id format
    - no absolute / ``..`` / mismatched path (only ``data/.pin-stage-<id>``)
    - ``app_repo``, ``data``, and stage (if present) are not symlinks
    - resolved stage path is exactly ``<app_repo>/data/.pin-stage-<id>``
    """
    rid = validate_release_id(release_id)
    app_repo = Path(app_repo)
    if not app_repo.is_absolute():
        app_repo = app_repo.resolve(strict=False)
    _refuse_if_symlink(app_repo, label="APP_REPO")
    if not app_repo.is_dir():
        raise FileNotFoundError(f"APP_REPO is not a directory: {app_repo}")

    expected_rel = pin_stage_relpath(rid)
    expected = (app_repo / expected_rel).resolve(strict=False)

    raw = Path(stage)
    # Reject absolute inputs that are not exactly the expected path, and any ".." .
    stage_s = os.fspath(stage)
    if ".." in Path(stage_s).parts:
        raise ValueError(f"STAGE path must not contain '..': {stage_s!r}")
    if raw.is_absolute():
        candidate = raw.resolve(strict=False)
    else:
        candidate = (app_repo / raw).resolve(strict=False)

    if candidate != expected:
        raise ValueError(
            f"STAGE path refused: got {candidate} expected exactly {expected} (release_id={rid!r})"
        )

    data_dir = app_repo / "data"
    _refuse_if_symlink(data_dir, label="APP_REPO/data")
    _assert_ancestors_not_symlinks(expected, stop_at=app_repo)

    if data_dir.is_symlink():
        raise RuntimeError(f"APP_REPO/data must not be a symlink: {data_dir}")

    if expected.exists() or expected.is_symlink():
        _refuse_if_symlink(expected, label="STAGE")
        if not expected.is_dir():
            raise RuntimeError(f"STAGE exists but is not a directory: {expected}")
        resolved = expected.resolve(strict=True)
        data_real = data_dir.resolve(strict=True)
        if not str(resolved).startswith(str(data_real) + os.sep):
            raise RuntimeError(f"STAGE real path escapes APP_REPO/data: {resolved}")
        if resolved.name != f"{PIN_STAGE_NAME_PREFIX}{rid}":
            raise RuntimeError(f"STAGE basename mismatch: {resolved.name}")
        if resolved != expected:
            raise RuntimeError(f"STAGE resolve mismatch: {resolved} vs {expected}")
    elif must_exist:
        raise FileNotFoundError(f"STAGE missing: {expected}")

    return expected


def remove_safe_pin_stage(
    app_repo: Path,
    stage: str | Path,
    *,
    release_id: str,
) -> bool:
    """Remove the validated pin stage directory only. Returns True if removed.

    Never deletes when validation fails. Missing stage → False (no error).
    """
    import shutil

    path = assert_safe_pin_stage(app_repo, stage, release_id=release_id, must_exist=False)
    if not path.exists():
        return False
    # Re-validate immediately before delete.
    path = assert_safe_pin_stage(app_repo, stage, release_id=release_id, must_exist=True)
    shutil.rmtree(path)
    return True


def assert_backup_db_counts(
    bundle: Path,
    *,
    patients: int,
    appointments: int,
    treatment_sessions: int,
    schema_migrations: int,
) -> None:
    """Gunzip bundle DB and require live pre-counts to match (no restore/write).

    Counts clinical ``treatment_sessions`` (``0005_clinical_records.sql``),
    not the auth ``sessions`` table from ``0001_init.sql``.
    """
    import gzip
    import sqlite3
    import tempfile

    db_gz = bundle / BACKUP_DB_GZ
    if not db_gz.is_file():
        raise FileNotFoundError(f"missing {BACKUP_DB_GZ} in {bundle}")
    with tempfile.TemporaryDirectory(prefix="asa-pin-bak-counts-") as tmp:
        db_path = Path(tmp) / "check.sqlite"
        with gzip.open(db_gz, "rb") as src, open(db_path, "wb") as dst:
            dst.write(src.read())
        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            if not row or row[0] != "ok":
                raise RuntimeError(f"backup integrity_check failed: {row}")
            got = {
                "patients": conn.execute("SELECT COUNT(*) FROM patients").fetchone()[0],
                "appointments": conn.execute("SELECT COUNT(*) FROM appointments").fetchone()[0],
                "treatment_sessions": conn.execute(
                    "SELECT COUNT(*) FROM treatment_sessions"
                ).fetchone()[0],
                "schema_migrations": conn.execute(
                    "SELECT COUNT(*) FROM schema_migrations"
                ).fetchone()[0],
            }
        finally:
            conn.close()
    expected = {
        "patients": patients,
        "appointments": appointments,
        "treatment_sessions": treatment_sessions,
        "schema_migrations": schema_migrations,
    }
    if got != expected:
        raise RuntimeError(f"backup counts mismatch: got={got} expected={expected}")


# Post-migrate fail-closed check for RC-3 visit-documents (migration 0023).
APPOINTMENT_DOCUMENTS_TABLE = "appointment_documents"
APPOINTMENT_DOCUMENTS_MIGRATION_BASENAME = "0023_appointment_documents.sql"
_CREATE_TABLE_HEAD_RE = re.compile(
    r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([\"`\[]?\w+[\"`\]]?)\s*\(",
    re.IGNORECASE | re.DOTALL,
)
_TABLE_CONSTRAINT_HEAD_RE = re.compile(
    r"^(?:CONSTRAINT\b|CHECK\b|PRIMARY\s+KEY\b|FOREIGN\s+KEY\b|UNIQUE\b)",
    re.IGNORECASE,
)


def _unquote_ident(name: str) -> str:
    name = name.strip()
    if len(name) >= 2 and name[0] == name[-1] and name[0] in "\"`[]":
        return name[1:-1]
    return name


def parse_create_table_column_names(sql_text: str, table_name: str) -> tuple[str, ...]:
    """Extract column names from a ``CREATE TABLE`` body (migration SQL).

    Table-level ``CHECK`` / ``CONSTRAINT`` / key clauses are skipped. Nested
    parentheses (e.g. ``DEFAULT (strftime(...))``, ``CHECK (...)``) are respected
    when splitting column definitions.
    """
    wanted = table_name.strip().lower()
    if not wanted:
        raise ValueError("table_name must be non-empty")

    search_from = 0
    while True:
        match = _CREATE_TABLE_HEAD_RE.search(sql_text, search_from)
        if match is None:
            raise ValueError(f"CREATE TABLE {table_name} not found in migration SQL")
        found = _unquote_ident(match.group(1)).lower()
        body_start = match.end()
        if found != wanted:
            search_from = body_start
            continue
        depth = 1
        i = body_start
        while i < len(sql_text) and depth > 0:
            ch = sql_text[i]
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            i += 1
        if depth != 0:
            raise ValueError(f"unbalanced parentheses in CREATE TABLE {table_name}")
        body = sql_text[body_start : i - 1]
        break

    columns: list[str] = []
    token: list[str] = []
    depth = 0
    for ch in body:
        if ch == "(":
            depth += 1
            token.append(ch)
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            token.append(ch)
            continue
        if ch == "," and depth == 0:
            part = "".join(token).strip()
            token = []
            if not part:
                continue
            if _TABLE_CONSTRAINT_HEAD_RE.match(part):
                continue
            first = part.split(None, 1)[0]
            columns.append(_unquote_ident(first))
            continue
        token.append(ch)
    tail = "".join(token).strip()
    if tail and not _TABLE_CONSTRAINT_HEAD_RE.match(tail):
        first = tail.split(None, 1)[0]
        columns.append(_unquote_ident(first))

    if not columns:
        raise ValueError(f"no columns parsed from CREATE TABLE {table_name}")
    return tuple(columns)


def expected_appointment_documents_columns(migration_sql: Path | str) -> tuple[str, ...]:
    """Column names required by migration ``0023_appointment_documents.sql``."""
    path = Path(migration_sql)
    if path.name != APPOINTMENT_DOCUMENTS_MIGRATION_BASENAME:
        raise ValueError(
            f"expected migration basename {APPOINTMENT_DOCUMENTS_MIGRATION_BASENAME}, "
            f"got {path.name!r}"
        )
    text = path.read_text(encoding="utf-8")
    return parse_create_table_column_names(text, APPOINTMENT_DOCUMENTS_TABLE)


def assert_appointment_documents_ready(
    db_path: Path | str,
    migration_sql: Path | str,
) -> dict[str, Any]:
    """Fail-closed post-migrate check for ``appointment_documents`` (RC-3).

    Requires:
    - table present in ``sqlite_master``
    - live columns match names parsed from migration 0023 (no guessed schema)
    - ``SELECT`` against the table succeeds (readability)

    Does not write, migrate, or restore the database.
    """
    import sqlite3

    db = Path(db_path)
    mig = Path(migration_sql)
    if not db.is_file():
        raise FileNotFoundError(f"database not found: {db}")
    if not mig.is_file():
        raise FileNotFoundError(f"migration SQL not found: {mig}")

    expected = expected_appointment_documents_columns(mig)
    conn = sqlite3.connect(str(db))
    try:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (APPOINTMENT_DOCUMENTS_TABLE,),
        ).fetchone()
        if not row:
            raise RuntimeError(
                f"appointment_documents missing from sqlite_master after migrate "
                f"(expected table from {mig.name})"
            )

        live_cols = [
            r[1]
            for r in conn.execute(
                f"PRAGMA table_info({APPOINTMENT_DOCUMENTS_TABLE})"
            ).fetchall()
        ]
        live_set = set(live_cols)
        missing = [c for c in expected if c not in live_set]
        if missing:
            raise RuntimeError(
                "appointment_documents missing required columns from "
                f"{mig.name}: {missing}; live={live_cols}"
            )
        extra = [c for c in live_cols if c not in expected]
        if extra:
            raise RuntimeError(
                "appointment_documents has unexpected columns not in "
                f"{mig.name}: {extra}; expected={list(expected)}"
            )

        # Readability probe — must not raise; row count may be zero.
        count = conn.execute(
            f"SELECT COUNT(*) FROM {APPOINTMENT_DOCUMENTS_TABLE}"
        ).fetchone()[0]
        if not isinstance(count, int) or count < 0:
            raise RuntimeError(
                f"appointment_documents SELECT COUNT(*) returned invalid value: {count!r}"
            )
    finally:
        conn.close()

    return {
        "table": APPOINTMENT_DOCUMENTS_TABLE,
        "columns": list(expected),
        "row_count": count,
        "migration": mig.name,
    }


def _cmd_assert_sms(args: argparse.Namespace) -> int:
    """CLI name kept for deploy script compatibility; validates *live* service policy."""
    paths = [Path(args.fragment)]
    for drop in args.drop_in or []:
        paths.append(Path(drop))
    env = resolve_effective_env(paths)
    proven = assert_live_service_settings(env)
    # Print only non-secret policy keys we verified (never API keys / phones / secrets).
    for key in LIVE_POLICY_PRINT_KEYS:
        print(f"proven_live_{key}={proven[key]}")
    return 0


def _cmd_verify_release(args: argparse.Namespace) -> int:
    verify_release_snapshot(Path(args.reldir))
    print(f"release_verified={args.reldir}")
    return 0


def _cmd_assert_rollback_release(args: argparse.Namespace) -> int:
    info = assert_rollback_release_compatible(
        Path(args.reldir),
        expected_schema=args.expected_schema,
        forbid_git_sha=args.forbid_git_sha or None,
    )
    print(f"rollback_release_ok={info['release']}")
    print(f"schema={info['schema']}")
    print(f"git_sha={info['git_sha']}")
    return 0


def _cmd_verify_live_install(args: argparse.Namespace) -> int:
    n = verify_live_matches_release(Path(args.live_root), Path(args.reldir))
    print(f"live_matches_release files={n}")
    return 0


def _cmd_list_unexpected_live_files(args: argparse.Namespace) -> int:
    extras = list_unexpected_live_files(Path(args.live_root), Path(args.release_root))
    for rel in extras:
        print(rel)
    print(f"unexpected_count={len(extras)}")
    return 0


def _cmd_write_live_pre_snapshot_markers(args: argparse.Namespace) -> int:
    write_live_pre_snapshot_markers(
        Path(args.reldir),
        git_sha=args.git_sha,
        script_source_sha=args.script_source_sha,
        schema_migrations=args.schema_migrations,
        dirty_count=args.dirty_count,
        dirty_status=args.dirty_status,
    )
    print(f"pre_snapshot_markers_written={args.reldir}")
    return 0


def _cmd_assert_live_pre_snapshot(args: argparse.Namespace) -> int:
    info = assert_live_pre_snapshot(
        Path(args.reldir),
        expected_schema=args.expected_schema,
    )
    print(f"pre_snapshot_ok={info['release']}")
    print(f"schema={info['schema']}")
    print(f"git_sha={info['git_sha']}")
    print(f"dirty_count={info['dirty_count']}")
    return 0


def _cmd_select_backup(args: argparse.Namespace) -> int:
    bundle = select_latest_ok_backup_bundle(Path(args.backup_dir))
    print(bundle)
    return 0


def _cmd_assert_backup_counts(args: argparse.Namespace) -> int:
    assert_backup_db_counts(
        Path(args.bundle),
        patients=args.patients,
        appointments=args.appointments,
        treatment_sessions=args.treatment_sessions,
        schema_migrations=args.schema_migrations,
    )
    print("backup_counts_match")
    return 0


def _cmd_assert_appointment_documents(args: argparse.Namespace) -> int:
    result = assert_appointment_documents_ready(
        Path(args.db_path),
        Path(args.migration),
    )
    print(
        "appointment_documents_ok "
        f"table={result['table']} "
        f"columns={len(result['columns'])} "
        f"row_count={result['row_count']} "
        f"migration={result['migration']}"
    )
    return 0


def _cmd_wait_live_health(args: argparse.Namespace) -> int:
    base = args.base_url
    if not base:
        base = f"http://127.0.0.1:{args.port}"
    expected: int | None
    if args.skip_migrations_check:
        expected = None
    else:
        expected = args.expected_migrations
    result = wait_live_health(
        base_url=base,
        attempts=args.attempts,
        interval_s=args.interval,
        expected_migrations=expected,
        require_booking=bool(args.require_booking),
    )
    return int(result.exit_code)


def _cmd_assert_release_id(args: argparse.Namespace) -> int:
    rid = validate_release_id(args.release_id)
    print(f"release_id_ok={rid}")
    print(f"pin_stage_relpath={pin_stage_relpath(rid)}")
    return 0


def _cmd_assert_safe_stage(args: argparse.Namespace) -> int:
    path = assert_safe_pin_stage(
        Path(args.app_repo),
        args.stage,
        release_id=args.release_id,
        must_exist=bool(args.must_exist),
    )
    print(f"stage_ok={path}")
    return 0


def _cmd_remove_safe_stage(args: argparse.Namespace) -> int:
    removed = remove_safe_pin_stage(
        Path(args.app_repo),
        args.stage,
        release_id=args.release_id,
    )
    print(f"stage_removed={str(removed).lower()}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RC-3 production pin deploy guards")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_sms = sub.add_parser(
        "assert-sms",
        help="Prove live-service SMS/notify/reminder policy from unit+EnvironmentFile "
        "(not migrate-child overlays)",
    )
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

    p_rb = sub.add_parser(
        "assert-rollback-release",
        help="Require SCHEMA_MIGRATIONS marker + refuse forbidden GIT_SHA (e.g. RC-1)",
    )
    p_rb.add_argument("reldir", help="Path to releases/<id>")
    p_rb.add_argument(
        "--expected-schema",
        type=int,
        default=DEFAULT_EXPECTED_SCHEMA,
        help="Required SCHEMA_MIGRATIONS value (default 23)",
    )
    p_rb.add_argument(
        "--forbid-git-sha",
        default=RC1_FORBIDDEN_SHA,
        help="Refuse this GIT_SHA prefix/exact (empty to disable)",
    )
    p_rb.set_defaults(func=_cmd_assert_rollback_release)

    p_live = sub.add_parser(
        "verify-live-install",
        help="Require live api/migrations/public/build_static.py match a release snapshot",
    )
    p_live.add_argument("live_root", help="Application WorkingDirectory (e.g. /opt/asa-physio)")
    p_live.add_argument("reldir", help="Path to releases/<id>")
    p_live.set_defaults(func=_cmd_verify_live_install)

    p_ex = sub.add_parser(
        "list-unexpected-live-files",
        help="Print non-noise live install files absent from a release/stage tree",
    )
    p_ex.add_argument("live_root", help="Application WorkingDirectory")
    p_ex.add_argument("release_root", help="Stage or releases/<id> directory")
    p_ex.set_defaults(func=_cmd_list_unexpected_live_files)

    p_pre = sub.add_parser(
        "write-live-pre-snapshot-markers",
        help="Write SCHEMA/HEAD/DIRTY markers for a live pre-RC3 rollback snapshot",
    )
    p_pre.add_argument("reldir", help="Destination releases/<id> directory")
    p_pre.add_argument("--git-sha", required=True)
    p_pre.add_argument("--script-source-sha", required=True)
    p_pre.add_argument("--schema-migrations", type=int, required=True)
    p_pre.add_argument("--dirty-count", type=int, required=True)
    p_pre.add_argument(
        "--dirty-status",
        required=True,
        help="Literal dirty|clean or short status summary (no secrets)",
    )
    p_pre.set_defaults(func=_cmd_write_live_pre_snapshot_markers)

    p_pre_ok = sub.add_parser(
        "assert-live-pre-snapshot",
        help="Validate live pre-RC3 snapshot markers + SCHEMA_MIGRATIONS",
    )
    p_pre_ok.add_argument("reldir", help="Path to releases/<id>")
    p_pre_ok.add_argument(
        "--expected-schema",
        type=int,
        default=DEFAULT_EXPECTED_SCHEMA,
    )
    p_pre_ok.set_defaults(func=_cmd_assert_live_pre_snapshot)

    p_bak = sub.add_parser(
        "select-backup",
        help="Print newest complete asa-<stamp> backup bundle path (OK+manifest)",
    )
    p_bak.add_argument("backup_dir", help="Backup directory (e.g. data/backups)")
    p_bak.set_defaults(func=_cmd_select_backup)

    p_cnt = sub.add_parser(
        "assert-backup-counts",
        help="Require gunzipped backup DB counts to match live pre-counts",
    )
    p_cnt.add_argument("bundle", help="Path to asa-<stamp> bundle directory")
    p_cnt.add_argument("--patients", type=int, required=True)
    p_cnt.add_argument("--appointments", type=int, required=True)
    p_cnt.add_argument(
        "--treatment-sessions",
        type=int,
        required=True,
        dest="treatment_sessions",
        help="Expected COUNT(*) FROM treatment_sessions",
    )
    p_cnt.add_argument("--schema-migrations", type=int, required=True)
    p_cnt.set_defaults(func=_cmd_assert_backup_counts)

    p_adoc = sub.add_parser(
        "assert-appointment-documents",
        help="Fail-closed: appointment_documents exists with columns from migration 0023",
    )
    p_adoc.add_argument("--db-path", required=True, help="SQLite database path")
    p_adoc.add_argument(
        "--migration",
        required=True,
        help="Path to migrations/0023_appointment_documents.sql",
    )
    p_adoc.set_defaults(func=_cmd_assert_appointment_documents)

    p_wait = sub.add_parser(
        "wait-live-health",
        help="Retry readyz/healthz/(optional booking) after restart; fail-closed on timeout",
    )
    p_wait.add_argument(
        "--port",
        type=int,
        default=8080,
        help="Loopback port (used when --base-url omitted)",
    )
    p_wait.add_argument(
        "--base-url",
        default="",
        help="Override base URL (e.g. http://127.0.0.1:8080)",
    )
    p_wait.add_argument(
        "--attempts",
        type=int,
        default=DEFAULT_HEALTH_ATTEMPTS,
        help=f"Max poll attempts (default {DEFAULT_HEALTH_ATTEMPTS})",
    )
    p_wait.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_HEALTH_INTERVAL_S,
        help=f"Seconds between attempts (default {DEFAULT_HEALTH_INTERVAL_S})",
    )
    p_wait.add_argument(
        "--expected-migrations",
        type=int,
        default=DEFAULT_EXPECTED_SCHEMA,
        help="Require readyz db.migrations == this value",
    )
    p_wait.add_argument(
        "--skip-migrations-check",
        action="store_true",
        help="Do not require a specific migrations count",
    )
    p_wait.add_argument(
        "--require-booking",
        action="store_true",
        help="Also require GET /booking == 200 (deploy path)",
    )
    p_wait.set_defaults(func=_cmd_wait_live_health)

    p_rid = sub.add_parser(
        "assert-release-id",
        help="Validate pin deploy REL / release id format (fail closed)",
    )
    p_rid.add_argument("release_id", help="Release id (e.g. 20261208T070314Z-7db56b6)")
    p_rid.set_defaults(func=_cmd_assert_release_id)

    p_stage = sub.add_parser(
        "assert-safe-stage",
        help="Refuse unsafe pin STAGE paths (traversal, absolute mismatch, symlinks)",
    )
    p_stage.add_argument("--app-repo", required=True, help="APP_REPO absolute path")
    p_stage.add_argument("--stage", required=True, help="STAGE path (relative or absolute)")
    p_stage.add_argument("--release-id", required=True, help="REL for this deploy op")
    p_stage.add_argument(
        "--must-exist",
        action="store_true",
        help="Require the stage directory to already exist",
    )
    p_stage.set_defaults(func=_cmd_assert_safe_stage)

    p_rm = sub.add_parser(
        "remove-safe-stage",
        help="Delete only a validated pin STAGE under APP_REPO/data (never bare rm -rf)",
    )
    p_rm.add_argument("--app-repo", required=True, help="APP_REPO absolute path")
    p_rm.add_argument("--stage", required=True, help="STAGE path (relative or absolute)")
    p_rm.add_argument("--release-id", required=True, help="REL for this deploy op")
    p_rm.set_defaults(func=_cmd_remove_safe_stage)

    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"✘ {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
