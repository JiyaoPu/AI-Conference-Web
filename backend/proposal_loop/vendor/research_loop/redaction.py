"""Prevent authentication material from reaching logs, UI errors, or exports."""
import re


def redact_secrets(text: str) -> str:
    text = re.sub(r"\bsk-[A-Za-z0-9_-]{12,}", "[REDACTED_API_TOKEN]", text)
    text = re.sub(r"(?i)((?:[A-Z0-9_]*(?:AUTH_TOKEN|MESSAGING_TOKEN|ACCESS_TOKEN|API_KEY|SECRET|PASSWORD))\s*=\s*)([^\s\\\"'`;]+)",
                  r"\1[REDACTED_CREDENTIAL]", text)
    return text
