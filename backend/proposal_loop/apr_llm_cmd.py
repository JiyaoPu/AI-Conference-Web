#!/usr/bin/env python3
"""No-tools CLI command backend for AutoPaperReview `--command` backed by CalmAbacus.

Usage (passed to APR `--command`):
  python3 -m backend.proposal_loop.apr_llm_cmd --model {model} --system-file {system_file}

Reads the prompt from stdin, loads CALMABACUS_CHAT_API_KEY from configured .env / --env-file
(since APR's command_transport scrubs environment credentials), calls CalmAbacus
streaming chat/completions (`max_tokens=32000`, `reasoning_effort=low`, exponential
backoff retry on HTTP 429/5xx), and prints the model reply to stdout.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _default_env_candidates(explicit: str = "") -> list[Path]:
    out: list[Path] = []
    if explicit:
        out.append(Path(explicit).expanduser())
    for var in ("AICONF_ENV_FILE", "PROPOSAL_ENV_FILE"):
        val = os.environ.get(var, "").strip()
        if val:
            out.append(Path(val).expanduser())
    out.append(REPO_ROOT / ".env")
    ws = os.environ.get("WORKSPACE_ROOT") or os.environ.get("AICONF_RESEARCH_ROOT") or ""
    if ws.strip():
        wp = Path(ws).expanduser()
        out.append(wp / ".env")
        out.append(wp / ".env.dev")
    return out


def load_env_multi(candidates: list[Path]) -> dict[str, str]:
    merged: dict[str, str] = {}
    for path in candidates:
        for k, v in load_env(path).items():
            merged.setdefault(k, v)
    return merged


def load_env(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if not path.is_file():
        return env
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in {"'", '"'}:
            v = v[1:-1]
        env[k] = v
    return env


def map_model(model: str) -> str:
    # Map any APR short aliases or grok model names cleanly to available CalmAbacus models
    low = model.strip().lower()
    if low in {"opus", "claude-opus-5-5"}:
        return "claude-opus-5-5"
    if low in {"sonnet", "claude-sonnet-5-5"}:
        return "claude-sonnet-5-5"
    if low in {"haiku", "claude-haiku-5-5"}:
        return "claude-haiku-5-5"
    if low.startswith("grok"):
        return "claude-sonnet-5-5"
    return model


def call_stream(
    *,
    base_url: str,
    api_key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    reasoning_effort: str = "low",
    max_tokens: int = 32000,
    timeout: int = 300,
    max_retries: int = 6,
) -> str:
    url = base_url.rstrip("/") + "/chat/completions"
    messages = []
    if system_prompt.strip():
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": user_prompt})
    payload = {
        "model": model,
        "stream": True,
        "max_tokens": max_tokens,
        "reasoning_effort": reasoning_effort,
        "messages": messages,
    }
    encoded = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }
    last_err = "unknown error"
    for attempt in range(1, max_retries + 1):
        req = urllib.request.Request(url, data=encoded, headers=headers, method="POST")
        try:
            chunks: list[str] = []
            finish_reason = None
            stream_err = None
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                for raw_line in resp:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    if line.startswith("data:"):
                        data = line[5:].strip()
                        if data == "[DONE]":
                            break
                        try:
                            event = json.loads(data)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(event, dict) and event.get("error"):
                            stream_err = str(event["error"])
                            break
                        choices = event.get("choices") or []
                        if choices:
                            delta = choices[0].get("delta") or {}
                            c = delta.get("content")
                            if isinstance(c, str) and c:
                                chunks.append(c)
                            if choices[0].get("finish_reason"):
                                finish_reason = choices[0]["finish_reason"]
            text = "".join(chunks).strip()
            if stream_err:
                raise RuntimeError(f"stream error: {stream_err}")
            if not text:
                raise RuntimeError(f"empty reply (finish_reason={finish_reason})")
            return text
        except urllib.error.HTTPError as exc:
            body = exc.read(1000).decode("utf-8", errors="replace")
            last_err = f"HTTP {exc.code}: {body}"
            retryable = exc.code in {408, 429, 500, 502, 503, 504} or "concurrency" in body.lower()
            if not retryable or attempt == max_retries:
                raise RuntimeError(last_err) from exc
        except Exception as exc:
            last_err = str(exc)
            if attempt == max_retries:
                raise RuntimeError(last_err) from exc
        delay = min(30, 3 * (2 ** (attempt - 1)))
        time.sleep(delay)
    raise RuntimeError(last_err)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default="claude-opus-5-5")
    parser.add_argument("--system-file", default="")
    parser.add_argument("--reasoning-effort", default="low")
    parser.add_argument("--env-file", default="")
    args = parser.parse_args()

    env = load_env_multi(_default_env_candidates(args.env_file))
    api_key = os.environ.get("CALMABACUS_CHAT_API_KEY") or env.get("CALMABACUS_CHAT_API_KEY") or env.get("AUTOPAPERDRAFT_LLM_API_KEY", "")
    base_url = os.environ.get("AUTOPAPERDRAFT_LLM_BASE_URL") or env.get("AUTOPAPERDRAFT_LLM_BASE_URL", "https://api.calmabacus.com:8443/v1")
    if not api_key:
        print("CALMABACUS_CHAT_API_KEY not found", file=sys.stderr)
        return 2

    system_prompt = ""
    if args.system_file:
        system_prompt = Path(args.system_file).read_text(encoding="utf-8")
    user_prompt = sys.stdin.read()

    reply = call_stream(
        base_url=base_url,
        api_key=api_key,
        model=map_model(args.model),
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        reasoning_effort=args.reasoning_effort,
    )
    sys.stdout.write(reply)
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
