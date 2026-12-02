"""Read a JSON response with real byte progress and responsive cancellation."""
import json
import queue
import socket
import threading
import time
import urllib.request
import urllib.error


def model_json(request, timeout, progress, control):
    messages = queue.Queue(maxsize=64)
    stopped = threading.Event()
    response_holder = []
    def send(item):
        while not stopped.is_set():
            try:
                messages.put(item, timeout=.1)
                return
            except queue.Full:
                pass
    def read():
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                response_holder.append(response)
                while not stopped.is_set():
                    data = response.read1(65536)
                    send(data)
                    if not data: break
        except Exception as error:
            send(error)
    thread = threading.Thread(target=read, daemon=True)
    thread.start()
    chunks, size, last = [], 0, time.monotonic()
    try:
        while True:
            control()
            try: item = messages.get(timeout=.1)
            except queue.Empty:
                if time.monotonic() - last > timeout:
                    raise TimeoutError("Model HTTP transport made no output progress")
                continue
            if isinstance(item, Exception): raise item
            if not item: break
            last = time.monotonic()
            progress()
            chunks.append(item); size += len(item)
            if size > 32_000_000: raise ValueError("Model response exceeded 32 MB")
        body = json.loads(b"".join(chunks))
        if body.get("error"):
            error = str(body["error"])
            if "TimeoutError" in error or "inactivity" in error: raise TimeoutError(error)
            if body.get("http_status"):
                raise urllib.error.HTTPError(request.full_url, int(body["http_status"]), error, {}, None)
            raise RuntimeError(error)
        return body
    finally:
        stopped.set()
        # Interrupt an owned blocked socket without waiting for its idle timer.
        for response in response_holder:
            try: response.fp.raw._sock.shutdown(socket.SHUT_RDWR)
            except (AttributeError, OSError): pass
        thread.join(timeout=1)
