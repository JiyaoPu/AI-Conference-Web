"""Content-free progress leases. Heartbeats alone never renew model progress."""
from contextlib import contextmanager
import os
from pathlib import Path
import time
import uuid
try:
    import psutil
except ImportError:  # pragma: no cover - optional for proposal-only deployments
    psutil = None


def active_models(run):
    if psutil is None:
        return False
    now = time.time()
    for item in run.get("model_activity", {}).values():
        if now - item["last_progress_at"] > item["idle_seconds"] + 2:
            continue
        try:
            if abs(psutil.Process(item["pid"]).create_time() - item["created"]) < .01:
                return True
        except psutil.NoSuchProcess:
            pass
    return False


@contextmanager
def model_activity(service, identifier, idle_seconds):
    key = uuid.uuid4().hex
    identity = {"pid": os.getpid(), "created": psutil.Process().create_time()}
    def publish():
        item = {**identity, "active": True, "last_progress_at": time.time(), "idle_seconds": idle_seconds}
        service.store.mutate(identifier, lambda state: state.setdefault("model_activity", {}).update({key: item}))
        # The separate MCP supervisor can observe progress without reading tokens.
        path = os.environ.get("RESEARCH_LOOP_ACTIVITY_FILE")
        if path:
            from .service import atomic_json
            atomic_json(Path(path), item)
    publish()
    try:
        yield publish
    finally:
        service.store.mutate(identifier, lambda state: state.setdefault("model_activity", {}).pop(key, None))
        path = os.environ.get("RESEARCH_LOOP_ACTIVITY_FILE")
        if path:
            from .service import atomic_json
            atomic_json(Path(path), {**identity, "active": False})


def check_inflight(service, identifier):
    """Keep explicit pause/cancel/shutdown; enforce time budgets at boundaries."""
    from .agents import Interrupted
    try:
        service.check_control(identifier)
    except Interrupted as error:
        if str(error) != "budget":
            raise


def file_activity(path):
    from .service import read_json
    item = read_json(path, {})
    if not item or item.get("active") is False or time.time() - item.get("last_progress_at", 0) > item.get("idle_seconds", 0) + 2:
        return False
    try:
        return abs(psutil.Process(item["pid"]).create_time() - item["created"]) < .01
    except (psutil.NoSuchProcess, KeyError):
        return False
