# SPDX-License-Identifier: AGPL-3.0-or-later
"""Wall-clock provider deadlines, including streaming heartbeats; no process-global patches."""
from contextlib import contextmanager
import io
import socket
import threading
import time
import urllib.error
import urllib.request

_local = threading.local()


class Stopped(RuntimeError):
    pass


@contextmanager
def budget(seconds, cancel=None):
    previous = getattr(_local, "budget", None)
    _local.budget = (time.monotonic() + seconds, cancel)
    try:
        yield
    finally:
        _local.budget = previous


def check_budget():
    state = getattr(_local, "budget", None)
    if state:
        end, cancel = state
        if cancel is not None and cancel.is_set():
            raise Stopped("Stopped by the user.")
        if time.monotonic() >= end:
            raise TimeoutError("The API request exceeded its total time limit, including streamed keep-alives.")
    return state


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Do not forward provider credentials to an unexpected endpoint.
        raise urllib.error.HTTPError(req.full_url, code, "API redirects are not followed; set the exact API base URL.", headers, fp)


@contextmanager
def urlopen(req, timeout=120, header_timeout=10):
    state = check_budget()
    remaining = state[0] - time.monotonic() if state else timeout
    # Connection/headers have a bounded wait; a stop during this phase can take up to 10 seconds.
    error = None
    try:
        response = urllib.request.build_opener(NoRedirect).open(req, timeout=max(0.05, min(timeout, remaining, header_timeout or timeout)))
    except urllib.error.HTTPError as exc:
        response, error = exc, exc
    done = threading.Event()
    reason = []
    try:
        body = response.fp if error is not None else response
        sock = body.fp.raw._sock
        sock.settimeout(timeout)
    except AttributeError:
        response.close()
        raise RuntimeError("This Python HTTP transport cannot enforce a streaming deadline.") from None
    deadline, cancel = state or (time.monotonic() + timeout, None)

    def monitor():
        while not done.wait(0.05):
            if (cancel is not None and cancel.is_set()) or time.monotonic() >= deadline:
                reason.append("stopped" if cancel is not None and cancel.is_set() else "deadline")
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                return
    watcher = threading.Thread(target=monitor, name="GAD-request-deadline", daemon=True)
    watcher.start()
    try:
        if error is not None:
            raw = response.read(1024 * 1024)
            raise urllib.error.HTTPError(error.url, error.code, error.reason, error.headers, io.BytesIO(raw))
        yield response
    finally:
        done.set()
        response.close()
        watcher.join(timeout=0.2)
        if reason:
            if reason[0] == "stopped": raise Stopped("Stopped by the user.")
            raise TimeoutError("The API request exceeded its total time limit, including streamed keep-alives.")
        check_budget()
