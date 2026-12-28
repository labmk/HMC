"""One line for the local engine (docs/architecture.md, The AI gateway).

Ollama answers one request at a time and keeps few models in memory, so requests of several apps in
the order they came make it read a model from disk between two of them, for longer than either
answer takes. The gateway starts them here instead:

- one chat at a time, on the model that is loaded: another model gets its turn after BATCH chats, or
  when its oldest request waited OVERDUE. A chat's end holds the line for LINGER, since an app that
  reads page after page asks for the next one at once.
- an embedding runs beside a chat only while that chat uses the text model (`home`): both fit in
  memory. Beside a vision model it would push one of the two out.
- a request that did not start within its wait is `Busy`: the app asks again (contract 2.31), and a
  repeat within KEPT keeps the place its first arrival gave it.
"""
from __future__ import annotations

import contextlib
import threading
import time

WAIT = 45              # seconds one HTTP request waits here before it is told to come back
BATCH = 8              # chats on one model before another model's request goes first
OVERDUE = 300          # seconds after which a request goes before the loaded model's
LINGER = 3             # seconds the line stays with a model after its last chat
KEPT = 120             # seconds the arrival of a request that was told Busy is remembered
AFTER = 2              # the Retry-After of a Busy answer


class Busy(Exception):
    def __init__(self, waited: float):
        super().__init__(f"the local model is working for another request, waited {round(waited)} s")
        self.waited, self.after = waited, AFTER


class _Ticket:
    def __init__(self, model: str, chat: bool, home: bool, at: float):
        self.model, self.chat, self.home, self.at = model, chat, home, at


class Lane:
    """The line of one engine."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.cond = threading.Condition()
        self.waiting: list[_Ticket] = []
        self.chat: _Ticket | None = None         # what runs now
        self.embed: _Ticket | None = None
        self.last: _Ticket | None = None         # the chat that ran last: its model is loaded
        self.ended = 0.0
        self.streak = 0                          # chats in a row on `last`'s model
        self.arrived: dict = {}                  # key: (first arrival, told Busy at)

    def _due(self, now: float) -> _Ticket | None:
        """The chat whose turn it is, whether or not it can start yet."""
        chats = sorted((t for t in self.waiting if t.chat), key=lambda t: t.at)
        if not chats or self.last is None:
            return chats[0] if chats else None
        same = next((t for t in chats if t.model == self.last.model), None)
        other = next((t for t in chats if t.model != self.last.model), None)
        if other and (self.streak >= BATCH or now - other.at >= OVERDUE):
            return other
        if same:
            return same
        return other if now - self.ended >= LINGER else None

    def _may(self, t: _Ticket, now: float) -> bool:
        if t.chat:
            return (self.chat is None and (self.embed is None or t.home) and self._due(now) is t
                    and (t.home or not self._embed_first(t, now)))
        if self.embed is not None or t is not min((w for w in self.waiting if not w.chat), key=lambda w: w.at):
            return False
        if self.chat is not None:
            return self.chat.home
        due = self._due(now)
        if due is None:              # nothing asks, but a vision model may be between two pages
            return self.last is None or self.last.home or now - self.ended >= LINGER
        return due.home or self._embed_first(due, now)

    def _embed_first(self, chat: _Ticket, now: float) -> bool:
        """Whether a waiting embedding goes before `chat`, a chat on another model than the text one."""
        e = min((w for w in self.waiting if not w.chat), key=lambda w: w.at, default=None)
        if e is None or (now - chat.at >= OVERDUE and chat.at <= e.at):
            return False
        done = self.last is not None and self.last.model == chat.model and self.streak >= BATCH
        return done or now - e.at >= OVERDUE

    @contextlib.contextmanager
    def turn(self, model: str, chat: bool, home: bool, key, wait: float = WAIT):
        """Holds the engine for one request; yields the seconds since the request first came."""
        with self.cond:
            now = self.clock()
            for k in [k for k, (_, seen) in self.arrived.items() if now - seen > KEPT]:
                del self.arrived[k]
            t = _Ticket(model, chat, home, self.arrived.pop(key, (now,))[0])
            self.waiting.append(t)
            end = now + wait
            try:
                while not self._may(t, now):
                    if now >= end:
                        self.arrived[key] = (t.at, now)
                        raise Busy(now - t.at)
                    # a second: the linger and the overdue limit pass without anyone notifying
                    self.cond.wait(min(1.0, end - now))
                    now = self.clock()
            finally:
                self.waiting.remove(t)
                self.cond.notify_all()
            if chat:
                self.streak = self.streak + 1 if self.last and self.last.model == model else 1
                self.chat = self.last = t
            else:
                self.embed = t
                if self.last and not self.last.home:
                    self.streak = 0              # that model may have left the memory: a new batch
        try:
            yield now - t.at
        finally:
            with self.cond:
                if chat:
                    self.chat, self.ended = None, self.clock()
                else:
                    self.embed = None
                self.cond.notify_all()


_lanes: dict[str, Lane] = {}
_lock = threading.Lock()


def of(endpoint: str) -> Lane:
    with _lock:
        return _lanes.setdefault(endpoint.rstrip("/"), Lane())
