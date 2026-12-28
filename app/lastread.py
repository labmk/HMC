"""One person's reads of several apps at once, for a feed that may not wait (HMC#737): each app's
answer within the wait it gets, else its last one, while the call goes on and leaves its answer for
the next request. The late app is named in the log."""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait

FIRST = 3.0       # the wait for an app with no last answer to show
AGAIN = 0.8       # and for one that has it
CALL = 15.0       # how long the call itself goes on behind the answer

log = logging.getLogger("hmc.lastread")
_pool = ThreadPoolExecutor(24, thread_name_prefix="lastread")
_flying: dict = {}          # (what, key) -> the call under way: a second request joins it
_LOCK = threading.Lock()


class Reads:
    """`calls` {key: fn} started now; `fn()` gives the parsed answer, or None for a failed one.
    `seen` {key: (unix time, answer)} is the caller's and gets every good answer, late ones too."""

    def __init__(self, what: str, seen: dict, calls: dict, now: float):
        self.what, self.seen, self.now, self.began = what, seen, now, time.monotonic()
        with _LOCK:
            self.known = {k: seen[k] for k in calls if k in seen}
            self.futs: dict[object, Future] = {}
            for k, fn in calls.items():
                fut = _flying.get((what, k))
                if fut is None:
                    fut = _flying[(what, k)] = _pool.submit(self._run, k, fn)
                self.futs[k] = fut

    def _run(self, key, fn):
        try:
            got = fn()
        except Exception:
            got = None
        with _LOCK:
            if got is not None:
                self.seen[key] = (self.now + time.monotonic() - self.began, got)
            _flying.pop((self.what, key), None)
        return got

    def _until(self, end: float, keys: list) -> None:
        wait([self.futs[k] for k in keys], max(0.0, end - time.monotonic()))

    def results(self, keep: float) -> dict:
        """{key: (state, unix time, answer)}: `ok`, `stale` (the last good answer, at most `keep`
        seconds old) or `failed` (None, None)."""
        old = [k for k, (at, _) in self.known.items() if self.now - at <= keep]
        self._until(self.began + AGAIN, old)
        self._until(self.began + FIRST, [k for k in self.futs if k not in old])
        out = {}
        for k, fut in self.futs.items():
            done = fut.done()
            if done and fut.result() is not None:
                out[k] = ("ok", self.now, fut.result())
                continue
            if not done:
                log.warning("%s: %s did not answer in %.1f s", self.what, k[1], time.monotonic() - self.began)
            out[k] = ("stale", *self.known[k]) if k in old else ("failed", None, None)
        return out
