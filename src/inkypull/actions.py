"""What buttons do: the configured `Action`s, run off the GPIO thread one at a time."""

from __future__ import annotations

import logging
import subprocess
import threading
from collections import deque
from typing import Protocol

import httpx

from .config import Action

log = logging.getLogger(__name__)


class Target(Protocol):
    """The parts of `Frame` actions can drive."""

    url: str

    def request_refresh(self) -> None: ...
    def poll_soon(self) -> None: ...
    def show_status(self) -> None: ...
    def set_url(self, url: str) -> None: ...


class ActionRunner:
    """Runs actions one at a time, in order, on a daemon thread.

    Daemon, so an action that hangs (a slow endpoint, a stuck command) can't keep the
    process from exiting: `close` waits for it only `close_timeout` seconds.
    """

    def __init__(self, target: Target, client: httpx.Client, close_timeout: float = 5.0):
        self._target = target
        self._client = client
        self.close_timeout = close_timeout
        self._cond = threading.Condition()
        self._queue: deque[tuple[Action, str]] = deque()
        self._running: str | None = None  # what's running now, for the log
        self._closed = False
        self._thread = threading.Thread(target=self._loop, name="inkypull-action", daemon=True)
        self._thread.start()

    def submit(self, action: Action, label: str = "") -> None:
        with self._cond:
            if self._closed:
                log.debug("closed; ignoring %s", label or action.kind)
                return
            self._queue.append((action, label or "button"))
            self._cond.notify_all()

    def wait_idle(self, timeout: float | None = None) -> bool:
        """Block until nothing is queued or running. False on timeout."""
        with self._cond:
            return self._cond.wait_for(lambda: not self._queue and self._running is None, timeout)

    def close(self, timeout: float | None = None) -> None:
        """Drop queued actions, and wait up to `timeout` (default `close_timeout`) seconds
        for a running one."""
        timeout = self.close_timeout if timeout is None else timeout
        with self._cond:
            self._closed = True
            if self._queue:
                log.info("dropping %d queued action(s)", len(self._queue))
                self._queue.clear()
            self._cond.notify_all()
            if not self._cond.wait_for(lambda: self._running is None, timeout):
                log.info("%s still running; not waiting for it", self._running)

    def _loop(self) -> None:
        while True:
            with self._cond:
                self._cond.wait_for(lambda: self._queue or self._closed)
                if not self._queue:
                    return
                action, label = self._queue.popleft()
                self._running = f"{label}: {action.kind} action"
            try:
                self._run_logged(action, label)
            finally:
                with self._cond:
                    self._running = None
                    self._cond.notify_all()

    def _run_logged(self, action: Action, label: str) -> None:
        try:
            self.run(action)
        except Exception as e:
            log.error("%s: %s action failed: %s", label or "button", action.kind, e)

    def run(self, action: Action) -> None:
        """Run one action now, raising on failure."""
        t = self._target
        match action.kind:
            case "refresh":
                t.request_refresh()
            case "status":
                t.show_status()
            case "none":
                pass
            case "cycle":
                urls = action.urls
                i = urls.index(t.url) if t.url in urls else -1
                t.set_url(urls[(i + 1) % len(urls)])
            case "http":
                response = self._client.request(
                    action.method,
                    action.url,
                    json=action.json,
                    headers=action.headers,
                    timeout=action.timeout,
                )
                response.raise_for_status()
                log.info("%s %s → %d", action.method, action.url, response.status_code)
            case "command":
                result = subprocess.run(
                    list(action.run), timeout=action.timeout, capture_output=True, text=True
                )
                if result.returncode != 0:
                    raise RuntimeError(
                        f"{action.run[0]} exited {result.returncode}: {result.stderr.strip()}"
                    )
            case _:
                raise ValueError(f"unknown action {action.kind!r}")
        if action.then == "refresh":
            # Not forced: the server may still be re-rendering, and redrawing the old image
            # would cost a full panel refresh for nothing. The image is shown once it changes.
            t.poll_soon()
