#!/usr/bin/env python3
"""Create a salted PBKDF2-SHA256 hash file for the site password or operator passcode.

Usage:
    python3 scripts/make_password_hash.py .local/secrets/site-password.json
    python3 scripts/make_password_hash.py .local/secrets/operator.json

The password is read interactively (never from argv) and only its hash is stored.
Point AICONF_PASSWORD_HASH_FILE / AICONF_OPERATOR_HASH_FILE at the file.
"""
import getpass
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
import password_gate  # noqa: E402


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    target = Path(sys.argv[1])
    first = getpass.getpass("New password: ")
    if len(first) < 8:
        print("Use at least 8 characters.", file=sys.stderr)
        return 1
    if getpass.getpass("Repeat: ") != first:
        print("Passwords do not match.", file=sys.stderr)
        return 1
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(password_gate.make_hash(first), handle)
    print(f"Wrote {target} (mode 600). Restart the gateway to apply it.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
