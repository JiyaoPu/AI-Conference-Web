"""Server-side shared-password gate for the public test site.

* The password is stored only as a salted PBKDF2-SHA256 hash (``--password-hash-file``).
* A successful login sets an HMAC-signed, HttpOnly, SameSite=Strict *session*
  cookie (no Max-Age), so a new browser session asks for the password again.
  Tokens also expire after ``SESSION_SECONDS`` and are invalidated on restart.
* Failed attempts are rate limited per client IP and globally.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from http.cookies import SimpleCookie
from pathlib import Path

COOKIE = "aiconf_session"
SESSION_SECONDS = 12 * 3600
PBKDF2_ROUNDS = 600_000
IP_WINDOW, IP_MAX = 600, 5          # 5 failures per client IP per 10 minutes
GLOBAL_WINDOW, GLOBAL_MAX = 600, 40  # 40 failures overall per 10 minutes


def make_hash(password: str) -> dict:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ROUNDS)
    return {"algorithm": "pbkdf2_sha256", "rounds": PBKDF2_ROUNDS,
            "salt": base64.b64encode(salt).decode(), "hash": base64.b64encode(digest).decode()}


class PasswordGate:
    def __init__(self, hash_file: Path, cookie: str = COOKIE, session_seconds: int = SESSION_SECONDS):
        self.cookie = cookie
        self.session_seconds = session_seconds
        record = json.loads(Path(hash_file).read_text())
        if record.get("algorithm") != "pbkdf2_sha256":
            raise ValueError("unsupported password hash file")
        self.rounds = int(record["rounds"])
        self.salt = base64.b64decode(record["salt"])
        self.digest = base64.b64decode(record["hash"])
        self.secret = secrets.token_bytes(32)
        self.lock = threading.Lock()
        self.failures: dict[str, list[float]] = {}
        self.global_failures: list[float] = []

    # ---- sessions
    def _sign(self, payload: str) -> str:
        return hmac.new(self.secret, payload.encode(), hashlib.sha256).hexdigest()

    def new_token(self) -> str:
        payload = f"{int(time.time()) + self.session_seconds}.{secrets.token_hex(8)}"
        return f"{payload}.{self._sign(payload)}"

    def valid(self, headers) -> bool:
        cookie = SimpleCookie()
        try:
            cookie.load(headers.get("Cookie", ""))
        except Exception:
            return False
        if self.cookie not in cookie:
            return False
        parts = cookie[self.cookie].value.split(".")
        if len(parts) != 3 or not parts[0].isdigit():
            return False
        payload = f"{parts[0]}.{parts[1]}"
        return hmac.compare_digest(parts[2], self._sign(payload)) and int(parts[0]) > time.time()

    # ---- login with rate limiting
    def _prune(self, now: float):
        self.global_failures = [t for t in self.global_failures if now - t < GLOBAL_WINDOW]
        for ip in list(self.failures):
            self.failures[ip] = [t for t in self.failures[ip] if now - t < IP_WINDOW]
            if not self.failures[ip]:
                del self.failures[ip]

    def locked(self, ip: str) -> bool:
        with self.lock:
            self._prune(time.time())
            return len(self.failures.get(ip, [])) >= IP_MAX or len(self.global_failures) >= GLOBAL_MAX

    def check(self, ip: str, password: str) -> str:
        """Return 'ok', 'wrong' or 'locked'."""
        if self.locked(ip):
            return "locked"
        candidate = hashlib.pbkdf2_hmac("sha256", password.encode()[:256], self.salt, self.rounds)
        if hmac.compare_digest(candidate, self.digest):
            return "ok"
        with self.lock:
            now = time.time()
            self.failures.setdefault(ip, []).append(now)
            self.global_failures.append(now)
        return "wrong"


def login_page(message: str = "") -> bytes:
    note = f'<p class="err" role="alert">{message}</p>' if message else ""
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><meta name="theme-color" content="#4f46e5"><title>AI Conference · Sign in</title><style>
*{{box-sizing:border-box}}body{{margin:0;min-height:100vh;display:grid;place-items:center;font-family:Inter,ui-sans-serif,-apple-system,Segoe UI,Roboto,sans-serif;color:#14182b;-webkit-font-smoothing:antialiased;
background:radial-gradient(900px 500px at 85% -10%,rgba(124,58,237,.14),transparent 60%),radial-gradient(800px 500px at -10% 110%,rgba(79,70,229,.12),transparent 60%),#f5f6fa}}
main{{width:min(400px,92vw);background:#fff;border:1px solid #e3e6ee;border-radius:18px;padding:34px 32px 28px;box-shadow:0 2px 4px rgba(16,24,40,.04),0 24px 60px rgba(16,24,40,.10)}}
.brand{{display:flex;align-items:center;gap:12px;margin-bottom:26px}}
.mark{{width:40px;height:40px;border-radius:11px;background:linear-gradient(135deg,#6366f1,#7c3aed);color:#fff;display:grid;place-items:center;font-weight:750;font-size:15px;box-shadow:0 6px 18px rgba(99,102,241,.35)}}
.brand strong{{display:block;font-size:16px;letter-spacing:-.01em}}.brand span{{font-size:12.5px;color:#596076}}
h1{{font-size:22px;letter-spacing:-.02em;margin:0 0 6px}}p{{font-size:13.5px;line-height:1.6;color:#596076;margin:0 0 20px}}
label{{display:block;font-size:13px;font-weight:600;margin-bottom:7px}}input{{width:100%;padding:12px 14px;border:1px solid #d7dbe7;border-radius:10px;font-size:15px;transition:border-color .15s,box-shadow .15s}}
input:focus{{outline:none;border-color:#4f46e5;box-shadow:0 0 0 3px rgba(79,70,229,.2)}}
button{{margin-top:14px;width:100%;padding:12px;border:1px solid #463dd6;border-radius:10px;background:linear-gradient(180deg,#5b52ee,#4f46e5);color:#fff;font-size:14.5px;font-weight:600;cursor:pointer;box-shadow:0 1px 2px rgba(79,70,229,.28)}}
button:hover{{box-shadow:0 6px 18px rgba(79,70,229,.3)}}
.err{{color:#b42318;background:#fdeeee;border-radius:10px;padding:9px 12px}}small{{display:block;margin-top:18px;font-size:12px;color:#858ba0;text-align:center}}
</style></head><body><main><div class="brand"><div class="mark">AI</div><div><strong>AI Conference</strong><span>Hybrid Intelligence Lab · Durham University</span></div></div>
<h1>Sign in to the workspace</h1><p>This test site contains unpublished research. Enter the access password to continue.</p>{note}
<form method="post" action="/__login"><label for="pw">Access password</label><input id="pw" name="password" type="password" autocomplete="current-password" required autofocus>
<button type="submit">Continue</button></form><small>Your session ends when the browser is closed.</small></main></body></html>""".encode()
