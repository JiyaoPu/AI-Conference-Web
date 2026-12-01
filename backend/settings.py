"""Runtime configuration for the AI Conference gateway.

Every deployment-specific value comes from environment variables, optionally
loaded from a ``.env`` file at the repository root (see ``.env.example``).
Values already present in the environment win over the file. Nothing in this
repository contains credentials, server paths or research data.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

BACKEND = Path(__file__).resolve().parent
REPO = BACKEND.parent


def load_env_file(path: Path = REPO / ".env") -> None:
    """Minimal KEY=VALUE loader (no dependency). Existing variables are kept."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip().removeprefix("export ").strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        os.environ.setdefault(key, value)


load_env_file()


def _path(name: str, default: Path | None) -> Path | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    path = Path(os.path.expanduser(raw))
    return path if path.is_absolute() else (REPO / path)


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip() or default


# ---------------------------------------------------------------- gateway
def port() -> int:
    return int(env("AICONF_PORT", "18436"))


def public_host() -> str | None:
    return env("AICONF_PUBLIC_HOST") or None


def dist_dir() -> Path:
    return _path("AICONF_DIST", REPO / "dist")


def password_hash_file() -> Path | None:
    return _path("AICONF_PASSWORD_HASH_FILE", None)


def operator_hash_file() -> Path | None:
    return _path("AICONF_OPERATOR_HASH_FILE", None)


def state_dir() -> Path:
    return _path("AICONF_STATE_DIR", REPO / ".local" / "state")


# ---------------------------------------------------------------- research records
def research_root() -> Path:
    """Directory that contains (or is the parent of) all research records.

    Artifact downloads are restricted to files inside this directory.
    The default is an empty local folder, which yields a Demo-only workspace.
    """
    return _path("AICONF_RESEARCH_ROOT", REPO / ".local" / "research-root")


def projects_config() -> Path:
    return _path("AICONF_PROJECTS_CONFIG", REPO / "config" / "projects.json")


def jobs_db() -> Path:
    """APD/APR job database (SQLite, opened read-only); relative paths are under the research root."""
    raw = env("AICONF_JOBS_DB", "apd-apr/state/jobs/jobs.sqlite3")
    path = Path(os.path.expanduser(raw))
    return path if path.is_absolute() else research_root() / path


def projects() -> list[dict]:
    """Registered real projects. A missing file means no real projects (Demo only)."""
    try:
        data = json.loads(projects_config().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items = data.get("projects", data) if isinstance(data, dict) else data
    return [p for p in items if isinstance(p, dict) and p.get("id")]


def project_map() -> dict[str, dict]:
    return {p["id"]: p for p in projects()}


# ---------------------------------------------------------------- APR rubric
def apr_rubric_file() -> Path | None:
    """APR ``rubrics.py``: explicit path, or the installed ``autopaperreview`` package."""
    explicit = _path("AICONF_APR_RUBRIC", None)
    if explicit is not None:
        return explicit if explicit.is_file() else None
    try:
        import importlib.util

        spec = importlib.util.find_spec("autopaperreview.rubrics")
    except (ImportError, ValueError):
        return None
    return Path(spec.origin) if spec and spec.origin else None


# ---------------------------------------------------------------- PiWeb
def piweb_url() -> str:
    return env("AICONF_PIWEB_URL", "http://127.0.0.1:8504")


def piweb_sessions() -> Path:
    return _path("AICONF_PIWEB_SESSIONS", Path.home() / ".pi" / "agent" / "sessions")


def proposal_service_url() -> str | None:
    raw = env("AICONF_PROPOSAL_SERVICE_URL", "")
    return raw.rstrip("/") if raw else None
