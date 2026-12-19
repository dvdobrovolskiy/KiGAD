# SPDX-License-Identifier: AGPL-3.0-or-later
"""MCP presence and serialized host work. No CAD, socket or GUI imports."""
from collections import OrderedDict, deque
from contextlib import contextmanager
import secrets
import threading
import time

COLORS = ("#5fcdff", "#ffb755", "#6ae2a1", "#c89bff", "#ff8795", "#e7e577", "#67e4de", "#f79ec7")
LIMIT = 48
INSPECT = 0.095
EDIT = 0.145
GUIDANCE = ("Visual editing is ON. Inspect and edit one object at a time in quick succession. "
            "Use focused structured tools, avoid bulk scripts and add no artificial delays. "
            "Each completed step can remain after an interruption. Reinspect before retrying.")


def label(value):
    if not isinstance(value, str):
        return ""
    return "".join(c for c in value[:48] if c.isalnum() or c in " -_.")[:22].strip()


class Ticket:
    def __init__(self, owner, session, request, key, tool, row):
        self.owner, self.session, self.request = owner, session, request
        self.key, self.tool, self.row = key, tool, row
        self.deadline = time.monotonic() + owner.timeout
        self.cancelled = threading.Event()
        self.started = False
        self.reply_after = 0.0

    def pace(self, duration, *, single):
        """Only defer a single frame when a bound peer is waiting on this document."""
        with self.owner.changed:
            calls = self.owner.calls
            if single and self.started and self.session and len(calls) > 1 and calls[0] is self:
                peer = calls[1]
                document = self.row.get("document")
                if (peer.session and peer.session != self.session and not peer.cancelled.is_set()
                        and document is not None and self.owner.bindings.get(peer.key) == document):
                    self.reply_after = time.monotonic() + duration
                    return
        self.cancelled.wait(duration)

    def progress(self, text, path=(), extent=(0, 0), *, world_path=()):
        with self.owner.changed:
            self.row.update(action=text[:80], path=tuple(path), extent=extent)
            if world_path:
                self.row["motion"] = (self.row.get("document"), time.monotonic(),
                                      tuple(world_path), text[:48])

    def check(self):
        if self.cancelled.is_set():
            raise RuntimeError("Request stopped. Inspect the document before retrying.")

    def invoke(self, fn, post=None):
        """Post only once. An expired callback can never start later. Wait for running work."""
        deadline = time.monotonic() + self.owner.timeout if self.started else self.deadline
        ready, done = threading.Event(), threading.Event()
        result = {}

        def run():
            with self.owner.changed:
                if ready.is_set():
                    return
                ready.set()
                if self.cancelled.is_set() or time.monotonic() >= deadline:
                    result["error"] = TimeoutError("Host step stopped before execution.")
                    done.set()
                    return
                self.started = True
                self.row["state"] = "Working"
            try:
                result["value"] = fn()
            except Exception as exc:
                result["error"] = exc
            finally:
                done.set()

        if post is None:
            run()
        else:
            post(run)
            while not ready.wait(0.05):
                with self.owner.changed:
                    if not ready.is_set() and (self.cancelled.is_set() or time.monotonic() >= deadline):
                        ready.set()
                        raise TimeoutError("Host step stopped before execution.")
        done.wait()
        if "error" in result:
            raise result["error"]
        return result["value"]


class Activity:
    """One bounded FIFO per host, including across listener restarts."""
    def __init__(self, timeout=10):
        self.timeout = timeout
        self.changed = threading.Condition()
        self.sessions = OrderedDict()
        self.calls = deque()
        self.recent = OrderedDict()
        self.bindings = OrderedDict()

    def _row(self, key, text, state):
        old = self.recent.pop(key, None)
        same = next((c.row for c in self.calls if c.key == key), old)
        used = {c.row["color"] for c in self.calls}
        if same:
            color = same["color"]
        else:
            free = set(COLORS) - used
            if not free:
                return None
            color = next((c for c in COLORS if c in free and
                          not any(v["color"] == c for v in self.recent.values())), None)
            if color is None:
                color = next(v["color"] for v in self.recent.values() if v["color"] in free)
                for k, v in list(self.recent.items()):
                    if v["color"] == color:
                        self.recent.pop(k)
        name = key[1] or self.sessions.get(key[0]) or "Agent"
        row = dict(agent=f"{name} · {COLORS.index(color)+1}", color=color, action=text, state=state, path=())
        # A queued follow-up can replace the prior row between display ticks.
        if same and "motion" in same and time.monotonic() - same["motion"][1] < 1.2:
            row["motion"] = same["motion"]
        return row

    def connect(self, name):
        with self.changed:
            sid = secrets.token_hex(16)
            if len(self.sessions) >= 128:
                self.disconnect(next(iter(self.sessions)))
            self.sessions[sid] = label(name) or "Agent"
            key = (sid, "")
            row = self._row(key, "Waiting for first action", "Connected")
            if row:
                self.recent[key] = dict(row, until=time.monotonic()+120)
            return sid

    def valid(self, sid):
        with self.changed:
            return sid is None or sid in self.sessions

    def cancel(self, sid, request=None):
        with self.changed:
            for c in self.calls:
                if sid and c.session == sid and (request is None or c.request == request) and not c.started:
                    c.cancelled.set()
            self.changed.notify_all()

    def disconnect(self, sid):
        with self.changed:
            self.sessions.pop(sid, None)
            for key in list(self.recent):
                if key[0] == sid:
                    self.recent.pop(key)
            self.cancel(sid)

    def stop(self):
        with self.changed:
            self.sessions.clear()
            self.recent.clear()
            self.bindings.clear()
            for c in self.calls:
                c.cancelled.set()
            self.changed.notify_all()

    def rows(self, document=None):
        with self.changed:
            rows = {}
            for c in self.calls:
                rows.setdefault(c.key, dict(c.row))
            for key, row in list(self.recent.items()):
                if row["until"] <= time.monotonic():
                    self.recent.pop(key)
                else:
                    rows.setdefault(key, dict(row))
            return [row for row in rows.values()
                    if document is None or row.get("document", document) == document]

    def bind(self, ticket, identity, refresh=False):
        """Compare opaque host identities. Never expose them in status."""
        with self.changed:
            key = ticket.key
            if not refresh and self.bindings.get(key, identity) != identity:
                raise RuntimeError("Document changed. Read get_context before continuing.")
            ticket.row["document"] = identity
            self.bindings[key] = identity
            self.bindings.move_to_end(key)
            if len(self.bindings) > 256:
                self.bindings.popitem(last=False)

    @contextmanager
    def admit(self, sid, request, alias, tool, busy):
        key = sid, label(alias)
        with self.changed:
            if not self.valid(sid):
                raise RuntimeError("MCP session expired.")
            if busy():
                raise RuntimeError("The chat is busy. Retry when the turn finishes.")
            if len(self.calls) >= len(COLORS):
                raise RuntimeError("MCP queue full. No tool ran.")
            waiting = self.recent.get((sid, ""))
            if waiting and waiting["state"] == "Connected" and key[1]:
                waiting = self.recent.pop((sid, ""))
                waiting["agent"] = key[1] + " · " + str(COLORS.index(waiting["color"])+1)
                self.recent[key] = waiting
            ticket = Ticket(self, sid, request, key, tool, self._row(key, tool.replace("_", " "), "Queued"))
            self.calls.append(ticket)
        state = "Error"
        try:
            with self.changed:
                while self.calls[0] is not ticket:
                    ticket.check()
                    left = ticket.deadline - time.monotonic()
                    if left <= 0:
                        raise TimeoutError("Request expired in queue. No tool ran.")
                    self.changed.wait(left)
                ticket.check()
            yield ticket
            state = ticket.row.get("outcome", "Done")
        finally:
            with self.changed:
                self.calls.remove(ticket)
                if self.valid(sid) and not ticket.cancelled.is_set():
                    self.recent[key] = dict(ticket.row, state=state, until=time.monotonic()+12)
                self.changed.notify_all()
        # Native work and its summary have finished. The next session may now
        # use the host thread while this client waits for its own highlight.
        if ticket.reply_after:
            ticket.cancelled.wait(max(0.0, ticket.reply_after - time.monotonic()))
