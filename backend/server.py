#!/usr/bin/env python3
"""AI Conference gateway: serves the web workspace and its API on loopback.

Read-only research API:

* ``GET /api/live/catalog``              -> project snapshot built by ``catalog.py``
* ``GET /api/live/artifacts/<key>``      -> one allowlisted, hash-checked artifact
* ``GET /api/live/latex/<project>/<v>``  -> retained LaTeX sources of one version
* ``GET /api/capabilities``              -> service limits and APR rubric metadata
* ``GET /`` and other SPA paths          -> the Vite build (``dist/``)

Optional, enabled only with an operator passcode (``--operator-hash-file``):
Research Commands that are executed by PiWeb agents (``commands.py``), plus a
server-sent event stream (``/api/stream``). The only write routes are those
commands and the password forms. Configuration: ``settings.py`` / ``.env``.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import logging
import mimetypes
import re
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlencode, urlsplit

import settings  # loads .env first
import commands as commands_mod
import password_gate
import proposals as proposals_mod
import research

HOST = "127.0.0.1"  # always loopback; publish through a tunnel or reverse proxy
REFRESH_SECONDS = 30
_HOSTNAME = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")

_CATALOG_IMPORT_ERROR: BaseException | None = None
try:
    import yaml
except ImportError as exc:  # pragma: no cover - exercised only on a bare interpreter
    yaml = None
    _YAML_IMPORT_ERROR: BaseException | None = exc
else:
    _YAML_IMPORT_ERROR = None

try:
    if yaml is None:
        raise RuntimeError("PyYAML is not importable by this interpreter")
    from catalog import Catalog  # type: ignore
except Exception as exc:  # pragma: no cover - keeps static serving diagnosable
    Catalog = None  # type: ignore
    _CATALOG_IMPORT_ERROR = exc

_YAML_ERROR = getattr(yaml, "YAMLError", Exception) if yaml is not None else Exception
_ARTIFACT_KEY = re.compile(r"^[0-9a-f]{24}$")
_LATEX_ROUTE = re.compile(r"/api/live/latex/([A-Za-z0-9._-]{1,80})/([A-Za-z0-9._-]{1,80})(/file)?")
_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "font-src 'self' data:; "
    "connect-src 'self'; "
    "media-src 'self' blob:; "
    "frame-src 'self' blob:; "
    "worker-src 'self' blob:; "
    "object-src 'none'; "
    "manifest-src 'self'; "
    # Same-origin framing is needed for the in-app PDF viewer; other origins stay blocked.
    "frame-ancestors 'self'; "
    "base-uri 'self'; "
    "form-action 'self'"
)

# Canonical APR order (``SarDimension``), with the reader-facing labels from
# ``autopaperreview.readability``.  The names themselves are verified against
# the live rubric source when capabilities are requested; these constants are
# only the fallback ordering/labels for that verified set.
_APR_DIMENSION_ORDER = (
    "originality",
    "importance_of_research_question",
    "claims_supported",
    "experimental_soundness",
    "writing_clarity",
    "community_value",
    "prior_work_contextualization",
)
_APR_DIMENSION_LABELS = {
    "originality": "Originality",
    "importance_of_research_question": "Importance of the research question",
    "claims_supported": "Whether claims are supported",
    "experimental_soundness": "Experimental soundness",
    "writing_clarity": "Writing clarity",
    "community_value": "Community value",
    "prior_work_contextualization": "Contextualization of prior work",
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _rubric_source() -> Path | None:
    """APR ``rubrics.py`` from AICONF_APR_RUBRIC or the installed autopaperreview package."""
    path = settings.apr_rubric_file()
    try:
        return path.resolve() if path is not None and path.is_file() else None
    except OSError:
        return None


def _public_source(path: Path | None) -> str | None:
    """Return a short label, never an absolute host path."""
    if path is None:
        return None
    parts = path.parts
    return str(Path(*parts[-3:])) if len(parts) >= 3 else path.name


def _load_apr_rubric() -> dict:
    """Read the actual seven SAR axes/bands from the pinned APR source."""
    source = _rubric_source()
    if source is None:
        return {
            "available": False,
            "dimensions": [],
            "reason": "APR rubric source is not present in this release.",
        }
    try:
        spec = importlib.util.spec_from_file_location("_apd_apr_workspace_rubrics", source)
        if spec is None or spec.loader is None:
            raise RuntimeError("rubric module could not be loaded")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        clauses = getattr(module, "CLAUSES", {})
        names = {record[0] for record in clauses.values() if isinstance(record, (tuple, list)) and record}
        if names != set(_APR_DIMENSION_ORDER):
            raise RuntimeError("APR rubric does not expose the canonical seven dimensions")
        bands = [float(value) for value in getattr(module, "DIMENSION_BANDS", ())]
        if not bands:
            bands = sorted({float(record[1]) for record in clauses.values()})
        dimensions = []
        for name in _APR_DIMENSION_ORDER:
            dimensions.append(
                {
                    "name": name,
                    "label": _APR_DIMENSION_LABELS[name],
                    "bands": bands,
                }
            )
        return {
            "available": True,
            "rubricId": getattr(module, "RUBRIC_ID", None),
            "coefficientSet": getattr(module, "COEFFICIENT_SET", None),
            "fusionCoefficientSet": getattr(module, "FUSION_COEFFICIENT_SET", None),
            "scoreScale": "anchored 2/4/6/8/10 bands; dashboard reports the arithmetic mean of valid scores",
            "dimensions": dimensions,
            "source": _public_source(source),
        }
    except Exception as exc:  # pragma: no cover - defensive for future source layouts
        logging.getLogger(__name__).warning("APR rubric could not be inspected: %s", exc)
        return {
            "available": False,
            "dimensions": [],
            "reason": "APR rubric metadata could not be inspected.",
            "source": _public_source(source),
        }


class Store:
    """Cached dashboard Catalog plus the gateway's static build directory."""

    def __init__(self, root=None, static_root=None, catalog_class=None):
        if _CATALOG_IMPORT_ERROR is not None or Catalog is None:
            raise RuntimeError(
                "Dashboard adapter unavailable; install PyYAML or run this server "
                "with the existing release virtualenv"
            ) from _CATALOG_IMPORT_ERROR
        self.catalog = (catalog_class or Catalog)(root if root is not None else settings.research_root())
        self.static_root = Path(static_root if static_root is not None else settings.dist_dir()).resolve()
        self.lock = threading.Lock()
        self.updated = 0.0
        self.snapshot = None
        self.sources = {}

    def invalidate(self):
        """Force the next read to rebuild (new research records were detected)."""
        with self.lock:
            self.updated = 0.0

    def get(self):
        with self.lock:
            if self.snapshot is None or time.monotonic() - self.updated > REFRESH_SECONDS:
                # Catalog.build() re-populates the exact artifact allowlist;
                # enrichment registers its extra read-only files afterwards.
                snapshot = self.catalog.build()
                try:
                    self.sources = research.enrich(self.catalog, snapshot, self.catalog.root)
                except Exception:  # keep the verified dashboard view available
                    logging.getLogger(__name__).exception("Real-project enrichment failed")
                    self.sources = {}
                    snapshot.setdefault("warnings", []).append(
                        "Real-project records (experiments, LaTeX, review bindings) could not be read.")
                self.snapshot = _rewrite_artifact_urls(snapshot)
                self.updated = time.monotonic()
            return self.snapshot

    def latex(self, project: str, version: str):
        """List retained LaTeX files for one registered version."""
        self.get()
        with self.lock:
            sets = self.sources.get((project, version))
        if sets is None:
            raise KeyError(version)
        out = []
        for number, source in enumerate(sets):
            files = [
                {"name": name, "size": entry["size"], "sha256": entry["sha256"],
                 "url": f"/api/live/latex/{project}/{version}/file?" + urlencode({"set": number, "name": name})}
                for name, entry in source.index().items()
            ]
            out.append({**source.describe(self.catalog.root), "files": files})
        return {"project": project, "version": version, "sets": out}

    def latex_file(self, project: str, version: str, number: int, name: str) -> bytes:
        self.get()
        with self.lock:
            sets = self.sources.get((project, version))
        if sets is None or not 0 <= number < len(sets):
            raise KeyError(version)
        return sets[number].read(name)

    def artifact(self, key: str):
        """Resolve one opaque key using the dashboard's exact allowlist rules."""
        if not _ARTIFACT_KEY.fullmatch(key):
            raise KeyError(key)
        self.get()
        with self.lock:
            entry = self.catalog.assets.get(key)
        if not entry:
            raise KeyError(key)
        file, kind, expected_hash = entry

        # Recheck the root after resolve(), which follows symlinks.
        file = file.resolve()
        if not file.is_relative_to(self.catalog.root) or not file.is_file():
            raise KeyError(key)
        if file.name == "paper.yaml":
            if yaml is None:
                raise RuntimeError("PyYAML is required for the paper metadata projection")
            raw = yaml.safe_load(file.read_text()) or {}
            if not isinstance(raw, dict):
                raw = {}
            content = yaml.safe_dump(
                {name: raw.get(name) for name in ("title", "contributions")},
                allow_unicode=True,
            ).encode()
            return content, "text/plain; charset=utf-8"
        content = file.read_bytes()
        if kind == "pdf" and hashlib.sha256(content).hexdigest() != expected_hash:
            raise ValueError("PDF changed since the catalog snapshot")
        mime = "application/pdf" if kind == "pdf" else "text/plain; charset=utf-8"
        return content, mime


def _rewrite_artifact_urls(value):
    """Point catalog artifacts at this gateway's live artifact route."""
    if isinstance(value, dict):
        return {
            key: (
                item.replace("/api/artifacts/", "/api/live/artifacts/")
                if key == "url" and isinstance(item, str)
                else _rewrite_artifact_urls(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_rewrite_artifact_urls(item) for item in value]
    return value


def _project_summary(project: dict) -> dict:
    latest = project.get("latestReview") or {}
    return {
        "id": project.get("id"),
        "name": project.get("name"),
        "title": project.get("title"),
        "versionCount": project.get("versionCount", 0),
        "reviewCount": len(project.get("reviews") or []),
        "latestReview": (
            {
                "version": latest.get("version"),
                "date": latest.get("date"),
                "score": latest.get("score"),
            }
            if latest
            else None
        ),
    }


def capabilities(store: Store) -> dict:
    """Describe only read-only capabilities and live evidence availability."""
    catalog_info = {
        "available": False,
        "endpoint": "/api/live/catalog",
        "generatedAt": None,
        "projects": [],
        "warningCount": 0,
    }
    try:
        snapshot = store.get()
        catalog_info.update(
            {
                "available": True,
                "generatedAt": snapshot.get("generatedAt"),
                "projects": [_project_summary(p) for p in snapshot.get("projects") or []],
                "warningCount": len(snapshot.get("warnings") or []),
            }
        )
    except Exception as exc:  # pragma: no cover - exercised by missing evidence setups
        logging.getLogger(__name__).warning("Catalog unavailable: %s", exc)

    return {
        "schemaVersion": 1,
        "service": {
            "name": "APD/APR read-only live gateway",
            "generatedAt": _utc_now(),
            "readOnly": True,
        },
        "access": {
            "bind": "127.0.0.1",
            "loopbackHostRequired": True,
            "cors": False,
            "credentials": False,
            "writes": False,
            "agentCalls": False,
            "arbitraryPaths": False,
        },
        "endpoints": {
            "catalog": "/api/live/catalog",
            "artifactTemplate": "/api/live/artifacts/<key>",
            "capabilities": "/api/capabilities",
            "static": "/",
        },
        "catalog": catalog_info,
        "apr": _load_apr_rubric(),
        "artifactRules": {
            "opaqueKeysOnly": True,
            "rootAllowlist": True,
            "symlinkRecheck": True,
            "pdfSha256AtSnapshot": True,
            "paperYamlProjection": ["title", "contributions"],
        },
    }


def _content_type(path: Path) -> str:
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    if (
        mime.startswith("text/")
        or mime in {"application/javascript", "application/json", "image/svg+xml"}
    ):
        return mime + "; charset=utf-8"
    return mime


class AccessVerifier:
    """Verify Cloudflare Access JWTs (RS256, audience, issuer, expiry).

    Used on the public-facing port so real research records are only served to
    requests that passed the configured Access policy.  Header presence alone
    is never trusted.
    """

    def __init__(self, team: str, audience: str):
        if not re.fullmatch(r"[a-z0-9-]{1,63}", team) or not re.fullmatch(r"[0-9a-f]{64}", audience):
            raise ValueError("Access team must be a team subdomain and audience a 64-hex AUD tag")
        import jwt  # PyJWT, present in system Python and the release venv

        self._jwt = jwt
        self.issuer = f"https://{team}.cloudflareaccess.com"
        self.audience = audience
        certs = self.issuer + "/cdn-cgi/access/certs"
        try:
            self._keys = jwt.PyJWKClient(certs, cache_keys=True, lifespan=3600)
        except TypeError:  # PyJWT < 2.6 (system Python) has no key-set lifespan option
            self._keys = jwt.PyJWKClient(certs, cache_keys=True)

    def verify(self, headers) -> bool:
        token = headers.get("Cf-Access-Jwt-Assertion")
        if not token:
            from http.cookies import SimpleCookie

            cookie = SimpleCookie()
            try:
                cookie.load(headers.get("Cookie", ""))
            except Exception:
                return False
            token = cookie["CF_Authorization"].value if "CF_Authorization" in cookie else None
        if not token:
            return False
        try:
            key = self._keys.get_signing_key_from_jwt(token).key
            self._jwt.decode(token, key, algorithms=["RS256"], audience=self.audience, issuer=self.issuer,
                             options={"require": ["exp", "iat", "aud", "iss"]})
            return True
        except Exception:
            return False


def handler_for(store: Store, static_root: Path | str | None = None, access: AccessVerifier | None = None,
                public_host: str | None = None, gate: "password_gate.PasswordGate | None" = None,
                commands: "commands_mod.CommandStore | None" = None,
                operator: "password_gate.PasswordGate | None" = None,
                watch: dict | None = None,
                proposals: "proposals_mod.ProposalProxy | None" = None):
    watch = watch or {}
    static_root = Path(static_root if static_root is not None else store.static_root).resolve()

    class Handler(BaseHTTPRequestHandler):
        server_version = "APD-APR-Workspace/1.0"
        sys_version = ""
        _head_only = False

        def log_message(self, fmt, *args):  # keep default access logging, without secrets
            super().log_message(fmt, *args)

        def send(self, status, content=b"", mime="application/json; charset=utf-8", extra=None):
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("Content-Security-Policy", _CSP)
            for name, value in (extra or {}).items():
                self.send_header(name, value)
            self.end_headers()
            if not self._head_only and content:
                self.wfile.write(content)

        def json(self, status, value):
            return self.send(
                status,
                json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode(),
            )

        def host_allowed(self):
            raw = self.headers.get("Host", "")
            if not raw:
                return False
            try:
                hostname = urlsplit("//" + raw).hostname
            except ValueError:
                return False
            return hostname in {"127.0.0.1", "localhost", "::1"} or (public_host is not None and hostname == public_host)

        def do_HEAD(self):
            self._head_only = True
            try:
                self.do_GET()
            finally:
                self._head_only = False

        def do_GET(self):
            if not self.host_allowed():
                return self.json(403, {"error": "Loopback host required"})
            path = unquote(urlsplit(self.path).path)
            if access is not None and (path == "/api" or path.startswith("/api/")) and not access.verify(self.headers):
                return self.json(401, {"error": "Cloudflare Access login required for real research records."})
            if gate is not None:
                if path == "/__logout":
                    return self.send(303, b"", "text/plain", {"Location": "/", "Set-Cookie": self._cookie("", expire=True)})
                if not gate.valid(self.headers):
                    if path == "/api" or path.startswith("/api/"):
                        return self.json(401, {"error": "Password required. Reload the page to sign in."})
                    return self.send(401, password_gate.login_page(), "text/html; charset=utf-8")
            try:
                if path == "/api/stream":
                    return self.stream(parse_qs(urlsplit(self.path).query).get("project", [""])[0])
                if path == "/api/operator":
                    return self.json(200, {"configured": operator is not None and commands is not None,
                                           "authorized": self.operator_ok(),
                                           "proposalLoop": bool(proposals is not None and proposals.enabled)})
                if path == "/api/commands" or path.startswith("/api/commands/"):
                    return self.commands_get(path)
                if path == "/api/proposals" or path.startswith("/api/proposals/"):
                    return self.proposals_get(path)
                if path == "/api/capabilities":
                    return self.json(200, capabilities(store))
                if path == "/api/live/catalog":
                    return self.json(200, store.get())
                if path.startswith("/api/live/artifacts/"):
                    key = path.removeprefix("/api/live/artifacts/")
                    try:
                        content, mime = store.artifact(key)
                    except KeyError:
                        return self.json(404, {"error": "Artifact unavailable"})
                    except ValueError:
                        return self.json(
                            409, {"error": "PDF changed since snapshot. Refresh the catalog."}
                        )
                    return self.send(200, content, mime)
                latex = _LATEX_ROUTE.fullmatch(path)
                if latex:
                    project, version, leaf = latex.groups()
                    try:
                        if not leaf:
                            return self.json(200, store.latex(project, version))
                        query = parse_qs(urlsplit(self.path).query)
                        number = int((query.get("set") or ["-1"])[0])
                        name = (query.get("name") or [""])[0]
                        return self.send(200, store.latex_file(project, version, number, name),
                                         "text/plain; charset=utf-8")
                    except (KeyError, ValueError) as exc:
                        if isinstance(exc, ValueError) and "changed" in str(exc):
                            return self.json(409, {"error": "Source changed since it was indexed. Refresh."})
                        return self.json(404, {"error": "LaTeX source unavailable"})
                if path == "/api" or path.startswith("/api/"):
                    return self.json(404, {"error": "Not found"})
                return self.static(path)
            except (OSError, RuntimeError):
                logging.getLogger(__name__).exception("Read-only request failed")
                return self.json(503, {"error": "Research source unavailable; try refreshing."})
            except _YAML_ERROR:
                logging.getLogger(__name__).exception("YAML source could not be read")
                return self.json(503, {"error": "Research source unavailable; try refreshing."})

        def static(self, path):
            rel = path.lstrip("/")
            if "\x00" in rel or ".." in Path(rel).parts:
                return self.json(404, {"error": "Not found"})
            target = (static_root / rel).resolve()
            if target.is_relative_to(static_root) and target.is_file():
                return self.send(200, target.read_bytes(), _content_type(target))

            # SPA fallback for client-side routes, but not for missing assets or
            # unknown API-looking paths.  An extensionless route is always HTML.
            wants_html = "text/html" in self.headers.get("Accept", "") or not Path(path).suffix
            # Resolve the fallback and recheck its root too: a symlinked
            # index.html must not become a read primitive for outside files.
            index = (static_root / "index.html").resolve()
            index_ok = index.is_relative_to(static_root) and index.is_file()
            if wants_html and index_ok:
                return self.send(200, index.read_bytes(), "text/html; charset=utf-8")
            if not index_ok:
                return self.json(503, {"error": "Frontend build unavailable"})
            return self.json(404, {"error": "Not found"})

        def reject_write(self):
            return self.json(405, {"error": "Read-only gateway"})

        def _client_ip(self):
            # Requests arrive through the same-host Cloudflare tunnel, which sets this header.
            return self.headers.get("CF-Connecting-IP") or self.client_address[0]

        def _cookie(self, value, expire=False, name=None):
            secure = "; Secure" if public_host is not None and urlsplit("//" + self.headers.get("Host", "")).hostname == public_host else ""
            tail = "; Max-Age=0" if expire else ""
            return f"{name or password_gate.COOKIE}={value}; Path=/; HttpOnly; SameSite=Strict{secure}{tail}"

        # ------------------------------------------------------------ research commands
        def operator_ok(self):
            return operator is not None and operator.valid(self.headers)

        def commands_get(self, path):
            if commands is None:
                return self.json(503, {"error": "Research commands are not enabled on this gateway"})
            query = parse_qs(urlsplit(self.path).query)
            try:
                if path == "/api/commands":
                    return self.json(200, {"commands": commands.list(query.get("project", [""])[0])})
                parts = path.split("/")  # ['', 'api', 'commands', cid, ...]
                cid = parts[3] if len(parts) > 3 else ""
                if len(parts) == 4:
                    return self.json(200, commands.view(cid, detail=True))
                if len(parts) == 5 and parts[4] == "artifact":
                    content, mime = commands.artifact(cid, query.get("name", [""])[0])
                    return self.send(200, content, mime)
            except commands_mod.CommandError as exc:
                return self.json(exc.status, {"error": str(exc)})
            return self.json(404, {"error": "Not found"})

        def proposals_get(self, path):
            if proposals is None or not proposals.enabled:
                return self.json(503, {"error": "Proposal Loop service is not enabled on this gateway"})
            query = parse_qs(urlsplit(self.path).query)
            project_id = (query.get("project") or [""])[0]
            parts = [p for p in path.strip("/").split("/") if p]
            try:
                if parts == ["api", "proposals"]:
                    status, body, mime = proposals.list_proposals(project_id)
                    return self.send(status, body, mime)
                if len(parts) == 3 and parts[:2] == ["api", "proposals"]:
                    status, body, mime = proposals.get_proposal(project_id, parts[2])
                    return self.send(status, body, mime)
                if len(parts) == 4 and parts[:2] == ["api", "proposals"] and parts[3] == "original":
                    status, body, mime = proposals.get_original(project_id, parts[2])
                    return self.send(status, body, mime)
                if len(parts) == 5 and parts[:2] == ["api", "proposals"] and parts[3] == "page":
                    status, body, mime = proposals.get_page(project_id, parts[2], parts[4])
                    return self.send(status, body, mime)
            except proposals_mod.ProposalProxyError as exc:
                return self.json(exc.status, {"error": str(exc)})
            return self.json(404, {"error": "Not found"})

        def proposals_post(self, path):
            if self.headers.get("X-AIConf-Request") != "1":
                raise proposals_mod.ProposalProxyError(403, "Missing request header")
            origin = self.headers.get("Origin")
            if origin and urlsplit(origin).hostname != urlsplit("//" + self.headers.get("Host", "")).hostname:
                raise proposals_mod.ProposalProxyError(403, "Cross-origin request refused")
            if proposals is None or not proposals.enabled:
                raise proposals_mod.ProposalProxyError(503, "Proposal Loop service is not enabled on this gateway")
            if operator is not None and not self.operator_ok():
                raise proposals_mod.ProposalProxyError(403, "Operator authorization required to modify proposals")
            query = parse_qs(urlsplit(self.path).query)
            try:
                body = self.read_json(limit=20_000_000)
            except commands_mod.CommandError as exc:
                raise proposals_mod.ProposalProxyError(exc.status, str(exc)) from exc
            project_id = (query.get("project") or [str(body.get("project") or "")])[0]
            parts = [p for p in path.strip("/").split("/") if p]
            if parts == ["api", "proposals"]:
                status, resp_body, mime = proposals.create_proposal(project_id, body)
                if 200 <= status < 300:
                    store.invalidate()
                return self.send(status, resp_body, mime)
            if len(parts) == 4 and parts[:2] == ["api", "proposals"] and parts[3] == "decision":
                status, resp_body, mime = proposals.apply_decision(project_id, parts[2], body)
                if 200 <= status < 300:
                    store.invalidate()
                return self.send(status, resp_body, mime)
            raise proposals_mod.ProposalProxyError(404, "Not found")

        def stream(self, project):
            """Server-sent events: command updates and research-record changes for one project."""
            if commands is None or project not in watch:
                return self.json(404, {"error": "Unknown project stream"})
            self.send_response(200)
            for name, value in (("Content-Type", "text/event-stream; charset=utf-8"), ("Cache-Control", "no-store"),
                                ("X-Accel-Buffering", "no"), ("X-Content-Type-Options", "nosniff"),
                                ("Content-Security-Policy", _CSP)):
                self.send_header(name, value)
            self.end_headers()
            last_commands = last_print = None
            last_beat = last_print_check = 0.0
            deadline = time.monotonic() + 600  # the browser reconnects automatically
            try:
                self.wfile.write(b"retry: 3000\n\n")
                while time.monotonic() < deadline:
                    now = time.monotonic()
                    payload = json.dumps(commands.list(project), ensure_ascii=False, separators=(",", ":"))
                    if payload != last_commands:
                        self.wfile.write(f"event: commands\ndata: {payload}\n\n".encode())
                        last_commands = payload
                    if now - last_print_check >= 4:
                        last_print_check = now
                        current = watch[project]()
                        if last_print is not None and current != last_print:
                            store.invalidate()
                            self.wfile.write(f"event: records\ndata: {json.dumps({'at': _utc_now()})}\n\n".encode())
                        last_print = current
                    if now - last_beat >= 15:
                        self.wfile.write(b": keep-alive\n\n")
                        last_beat = now
                    time.sleep(1.5)
            except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
                pass
            self.close_connection = True

        def read_json(self, limit=16384):
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if not 0 <= length <= limit:
                raise commands_mod.CommandError(413, "Request too large")
            if (self.headers.get("Content-Type") or "").split(";")[0].strip() != "application/json":
                raise commands_mod.CommandError(415, "JSON required")
            try:
                value = json.loads(self.rfile.read(length) or b"{}")
            except ValueError as exc:
                raise commands_mod.CommandError(400, "Invalid JSON") from exc
            if not isinstance(value, dict):
                raise commands_mod.CommandError(400, "Invalid JSON")
            return value

        def execution_blocked(self, project_id):
            for project in store.get().get("projects", []):
                if project.get("id") != project_id:
                    continue
                if project.get("status") == "Paused":
                    return f"Execution is blocked: {project.get('statusNote')}. Planning commands remain available."
                running = (project.get("real") or {}).get("runningJobs") or []
                if running:
                    return ("Execution is blocked while APD/APR jobs are recorded as running: "
                            + ", ".join(j["request"] for j in running))
                return None
            return "Project records are unavailable"

        def commands_post(self, path):
            # Same-origin JSON only (SameSite=Strict cookies plus an explicit header against CSRF).
            if self.headers.get("X-AIConf-Request") != "1":
                raise commands_mod.CommandError(403, "Missing request header")
            origin = self.headers.get("Origin")
            if origin and urlsplit(origin).hostname != urlsplit("//" + self.headers.get("Host", "")).hostname:
                raise commands_mod.CommandError(403, "Cross-origin request refused")
            body = self.read_json()
            if path == "/api/operator/login":
                if operator is None or commands is None:
                    raise commands_mod.CommandError(503, "Research commands are not enabled on this gateway")
                result = operator.check("op:" + self._client_ip(), str(body.get("passcode") or ""))
                if result != "ok":
                    raise commands_mod.CommandError(429 if result == "locked" else 401,
                                                    "Too many attempts" if result == "locked" else "Incorrect operator passcode")
                return self.send(200, b'{"authorized":true}', "application/json",
                                 {"Set-Cookie": self._cookie(operator.new_token(), name=operator.cookie)})
            if commands is None:
                raise commands_mod.CommandError(503, "Research commands are not enabled on this gateway")
            if not self.operator_ok():
                raise commands_mod.CommandError(403, "Operator authorization required to run research commands")
            if path == "/api/commands":
                expected_handoff = body.get("handoff") if isinstance(body.get("handoff"), dict) else None
                require_handoff = bool(body.get("require_handoff"))
                return self.json(201, commands.create(str(body.get("project") or ""), str(body.get("stage") or ""),
                                                      str(body.get("text") or ""), expected_handoff=expected_handoff,
                                                      require_handoff=require_handoff))
            parts = path.split("/")
            if len(parts) == 5:
                cid, action = parts[3], parts[4]
                if action == "decision":
                    record = commands.view(cid)
                    approve = body.get("decision") == "approve"
                    blocked = self.execution_blocked(record["project"]) if approve else None
                    return self.json(200, commands.decide(cid, approve, str(body.get("note") or ""), blocked))
                if action == "reply":
                    return self.json(200, commands.reply(cid, str(body.get("message") or "")))
                if action == "cancel":
                    return self.json(200, commands.cancel(cid))
            raise commands_mod.CommandError(404, "Not found")

        def do_POST(self):
            path = urlsplit(self.path).path
            if path == "/api/proposals" or path.startswith("/api/proposals/"):
                if not self.host_allowed():
                    return self.json(403, {"error": "Loopback host required"})
                if access is not None and not access.verify(self.headers):
                    return self.json(401, {"error": "Cloudflare Access login required"})
                if gate is not None and not gate.valid(self.headers):
                    return self.json(401, {"error": "Password required. Reload the page to sign in."})
                try:
                    return self.proposals_post(path)
                except proposals_mod.ProposalProxyError as exc:
                    return self.json(exc.status, {"error": str(exc)})
            if path == "/api/operator/login" or path == "/api/commands" or path.startswith("/api/commands/"):
                if not self.host_allowed():
                    return self.json(403, {"error": "Loopback host required"})
                if access is not None and not access.verify(self.headers):
                    return self.json(401, {"error": "Cloudflare Access login required"})
                if gate is not None and not gate.valid(self.headers):
                    return self.json(401, {"error": "Password required. Reload the page to sign in."})
                try:
                    return self.commands_post(path)
                except commands_mod.CommandError as exc:
                    return self.json(exc.status, {"error": str(exc)})
                except commands_mod.PiWebError as exc:
                    return self.json(502, {"error": str(exc)})
            # The password form: changes no data.
            if gate is None or path != "/__login":
                return self.reject_write()
            if not self.host_allowed():
                return self.json(403, {"error": "Loopback host required"})
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if not 0 <= length <= 1024:
                return self.json(413, {"error": "Request too large"})
            form = parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
            result = gate.check(self._client_ip(), (form.get("password") or [""])[0])
            if result == "ok":
                return self.send(303, b"", "text/plain", {"Location": "/", "Set-Cookie": self._cookie(gate.new_token())})
            message = ("Too many attempts. Try again in a few minutes." if result == "locked"
                       else "Incorrect password.")
            return self.send(429 if result == "locked" else 401, password_gate.login_page(message),
                             "text/html; charset=utf-8")

        do_PUT = reject_write
        do_PATCH = reject_write
        do_DELETE = reject_write
        do_OPTIONS = reject_write

    return Handler


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=settings.port(), help="loopback port [AICONF_PORT, 18436]")
    parser.add_argument("--root", type=Path, default=settings.research_root(),
                        help="research records root [AICONF_RESEARCH_ROOT]")
    parser.add_argument("--dist", type=Path, default=settings.dist_dir(), help="Vite build directory [AICONF_DIST]")
    parser.add_argument("--public-host", default=settings.public_host(),
                        help="also accept this hostname (tunnel / reverse proxy) [AICONF_PUBLIC_HOST]; "
                             "requires a password or Cloudflare Access")
    parser.add_argument("--access-team", default=settings.env("AICONF_ACCESS_TEAM") or None,
                        help="Cloudflare Access team subdomain [AICONF_ACCESS_TEAM]")
    parser.add_argument("--access-aud", default=settings.env("AICONF_ACCESS_AUD") or None,
                        help="Cloudflare Access application AUD tag [AICONF_ACCESS_AUD]")
    parser.add_argument("--operator-hash-file", type=Path, default=settings.operator_hash_file(),
                        help="enable Research Commands; operator passcode hash [AICONF_OPERATOR_HASH_FILE]")
    parser.add_argument("--password-hash-file", type=Path, default=settings.password_hash_file(),
                        help="shared site password hash, required for every request [AICONF_PASSWORD_HASH_FILE]")
    args = parser.parse_args(argv)
    for name in ("password_hash_file", "operator_hash_file"):
        if getattr(args, name) is not None and str(getattr(args, name)) in ("", "."):
            setattr(args, name, None)  # an empty value means "not configured"
    if args.public_host:
        args.public_host = args.public_host.strip().lower()
        if not _HOSTNAME.fullmatch(args.public_host):
            parser.error("--public-host must be a plain DNS hostname, e.g. workspace.example.org")

    access = gate = None
    if args.access_team or args.access_aud:
        if not (args.access_team and args.access_aud):
            parser.error("Cloudflare Access needs both --access-team and --access-aud")
        try:
            access = AccessVerifier(args.access_team, args.access_aud)
        except (ValueError, ImportError) as exc:
            parser.error(str(exc))
    if args.password_hash_file:
        try:
            gate = password_gate.PasswordGate(args.password_hash_file)
        except (OSError, ValueError, KeyError) as exc:
            parser.error(f"password hash file unusable: {exc}")
    if args.public_host and access is None and gate is None:
        # Real research records are never served through a public route
        # without authentication.
        parser.error("--public-host requires --password-hash-file or Cloudflare Access settings")

    try:
        store = Store(args.root, args.dist)
    except RuntimeError as exc:
        print(f"Gateway cannot start: {exc}", file=sys.stderr)
        print("Install the backend requirements: python3 -m pip install -r backend/requirements.txt",
              file=sys.stderr)
        return 1

    commands = operator = None
    watch = {}
    if args.operator_hash_file:
        try:
            operator = password_gate.PasswordGate(args.operator_hash_file, cookie="aiconf_operator",
                                                  session_seconds=8 * 3600)
        except (OSError, ValueError, KeyError) as exc:
            parser.error(f"operator hash file unusable: {exc}")
        config = {pid: cfg for pid, cfg in settings.project_map().items() if cfg.get("workspace")}
        commands = commands_mod.CommandStore(config, store.get, root=store.catalog.root)
        jobs_db = settings.jobs_db()
        for pid, cfg in config.items():
            extra = [store.catalog.root / p for p in cfg.get("watch", [])]
            watch[pid] = (lambda cfg=cfg, extra=extra: commands_mod.fingerprint(
                store.catalog.root, cfg["workspace"], extra, jobs_db))

    proposal_proxy = (
        proposals_mod.ProposalProxy(root=store.catalog.root)
        if settings.proposal_service_url()
        else None
    )

    server = ThreadingHTTPServer((HOST, args.port), handler_for(store, access=access, public_host=args.public_host, gate=gate,
                                                               commands=commands, operator=operator, watch=watch,
                                                               proposals=proposal_proxy))
    server.daemon_threads = True
    print(f"AI Conference gateway: http://{HOST}:{args.port}", flush=True)
    print(f"Frontend build: {store.static_root}", flush=True)
    print(f"Real projects configured: {len(settings.projects())} · research commands: "
          f"{'enabled' if commands else 'disabled'} · proposal loop: "
          f"{'enabled' if proposal_proxy else 'disabled'} · site password: {'on' if gate else 'off'}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
