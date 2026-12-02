"""Explicit per-role models, with no implicit provider default or downgrade."""
from __future__ import annotations

SONNET = "claude-sonnet-5-5"
OPUS = "claude-opus-5-5"
# Curated capability floor, not a lexical/numeric comparison of model names.
APPROVED_MODELS = frozenset({SONNET, OPUS})
DEFAULT_ROLE_MODELS = {
    "planning": SONNET,
    "experiment": SONNET,
    "writer": SONNET,
    "reviewer": OPUS,
    "rescue": OPUS,
    "auxiliary": SONNET,
    "benchmark_solver": SONNET,
}
DEFAULT_ROLE_EFFORTS={role:"high" if role=="rescue" else "medium" for role in DEFAULT_ROLE_MODELS}


def validate_efforts(overrides=None):
    if overrides is not None and not isinstance(overrides,dict):raise ValueError("role_efforts must be an object")
    efforts={**DEFAULT_ROLE_EFFORTS,**(overrides or {})}
    if set(efforts)!=set(DEFAULT_ROLE_MODELS) or any(not isinstance(v,str) or v not in {"low","medium","high"} for v in efforts.values()):
        raise ValueError("Unknown role or unsupported effort budget")
    return efforts


def effort_for(run,role):return validate_efforts(run["config"].get("role_efforts"))[role]


def validate_routes(overrides=None):
    if overrides is not None and not isinstance(overrides, dict):
        raise ValueError("role_models must be an object")
    routes = {**DEFAULT_ROLE_MODELS, **(overrides or {})}
    if set(routes) != set(DEFAULT_ROLE_MODELS):
        raise ValueError("Unknown model role")
    for role, model in routes.items():
        if not isinstance(model, str) or model not in APPROVED_MODELS:
            raise ValueError(f"{role} requires an approved model at least Sonnet 5.5; no aliases or fallback")
    if routes["writer"] == routes["reviewer"]:
        raise ValueError("Paper writer and reviewer must use different model IDs")
    return routes


def role_for_messages(messages):
    """Known APD transport roles, using system instructions only (never user text)."""
    systems = [m.get("content", "") for m in messages if m.get("role") == "system"]
    text = "\n".join(s for s in systems if isinstance(s, str))
    if any(s.startswith("You are APR role "+role+" reviewing a scientific ") for s in systems if isinstance(s,str) for role in ("M8","M3","M7")):
        return "reviewer"
    if any(prefix in text for prefix in (
        "You are the CVPR first-read reviewer.", "You are the CVPR grounded SAR reviewer.",
        "You are the CVPR contribution auditor.", "You are a skeptical conference reviewer.",
        "You are a whole-manuscript evidence reviewer.", "You audit source entailment, not writing style.",
    )):
        return "reviewer"
    if "Return executable numerical plugin code and protocol" in text:
        return "experiment"
    if any(prefix in text for prefix in (
        "You are a scientific manuscript author", "You smooth transitions", "You write one scholarly paragraph",
    )) or "CONTRACT_JSON" in text:
        return "writer"
    return "auxiliary"


def model_for(run, role):
    routes = validate_routes(run["config"].get("role_models"))
    if role not in routes:
        raise ValueError("Unknown model role: " + role)
    return routes[role]


def attest_usage(body, requested):
    """Check actual CLI metadata, never the model's self-reported name in prose."""
    models = set((body.get("modelUsage") or {}).keys())
    if requested not in models or not models <= APPROVED_MODELS:
        raise ValueError(f"Model provenance mismatch: requested={requested}, actual={sorted(models)}")
    return sorted(models)


def transport_policy(config):
    """One retry owner; inner SDK retries are disabled on both entry points."""
    timeout = config.get("model_timeout_seconds", 240)
    attempts = config.get("model_transport_attempts", 2)
    stage = config.get("stage_timeout_seconds", 1800)
    if type(timeout) is not int or not 1 <= timeout <= 600:
        raise ValueError("model_timeout_seconds must be 1..600")
    if type(attempts) is not int or not 1 <= attempts <= 3:
        raise ValueError("model_transport_attempts must be 1..3")
    if type(stage) is not int or stage < timeout:
        raise ValueError("Stage deadline must cover one model request")
    return {"model_timeout_seconds": timeout, "model_transport_attempts": attempts,
            "stage_timeout_seconds": stage, "http_timeout_seconds": timeout + 10,
            "gateway_timeout_seconds": timeout * attempts + sum(2 ** i for i in range(attempts - 1)) + 30}


def retryable_transport(error):
    import urllib.error
    if error.__cause__ is not None and error.__cause__ is not error:
        return retryable_transport(error.__cause__)
    if isinstance(error, urllib.error.HTTPError):
        return error.code in {408, 429, 500, 502, 503, 504}
    return isinstance(error, (TimeoutError, ConnectionError, urllib.error.URLError))


def paper_policy(config):
    """Freeze policy independently of mutable Pi global defaults."""
    return {"version": 3, "timeout_policy": "output_inactivity", "total_budget_policy": "between_calls_and_attempts", "role_models": validate_routes(config.get("role_models")),
            "role_efforts": validate_efforts(config.get("role_efforts")), **transport_policy(config)}
