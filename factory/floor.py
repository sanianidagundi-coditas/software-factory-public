"""Live reporting to the buildathon's Factory Floor screen.

Protocol (reporting guide): POST small JSON events to <server>/v1/events with a Bearer team token.
- at the start: a `pipeline` event with our stage names, in order
- every 60 s: a `heartbeat` (3 minutes of silence shows the team as STALLED), plus an extra message
  straight away when the stage or status changes
- at the end: `done` (compulsory; the finish time is the first `done` received)

All sending happens on one background thread, so heartbeats keep going while an agent call blocks the
pipeline for minutes. Reporting never raises: every error is caught and logged once per kind.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable

STAGES = ["preflight", "scout", "baseline", "plan", "design", "build", "fix", "review", "pull-request",
          "replan", "final-review", "report"]

MAX_TEXT = 200
MAX_LINKS = 5
MAX_BODY = 32_000
# Python's default "Python-urllib/x.y" agent is refused by common bot filters (HTTP 403, "error code: 1010").
USER_AGENT = "software-factory/1.0"


def endpoint(url: str) -> str:
    url = url.strip().rstrip("/")
    return url if url.endswith("/v1/events") else url + "/v1/events"


def https_repo_url(remote: str) -> str:
    """git@github.com:org/repo.git or https://github.com/org/repo.git -> https://github.com/org/repo."""
    remote = remote.strip()
    m = re.match(r"^git@([^:]+):(.+?)(?:\.git)?$", remote)
    if m:
        return f"https://{m.group(1)}/{m.group(2)}"
    m = re.match(r"^https?://(?:[^@/]+@)?(.+?)(?:\.git)?$", remote)  # drop any credentials
    return f"https://{m.group(1)}" if m else ""


class Floor:
    def __init__(self, url: str = "", token: str = "", *, log: Callable[[str], None] = print,
                 usage: Callable[[], dict] | None = None, interval_s: float = 60.0,
                 min_gap_s: float = 3.0, timeout_s: float = 5.0, done_tries: int = 3):
        self.url = endpoint(url) if url else ""
        self._token = token
        self.enabled = bool(url and token)
        self.log = log
        self._usage = usage or (lambda: {})
        self.interval = interval_s
        self.min_gap = min_gap_s
        self.timeout = timeout_s
        self.done_tries = done_tries

        self._lock = threading.Lock()  # guards the snapshot
        self._send_lock = threading.Lock()  # one request at a time, in order
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._snap: dict[str, Any] = {"stage": STAGES[0], "status": "working", "now": "Starting",
                                      "agents_active": 0, "human_interventions": 0}
        self._links: dict[str, str] = {}
        self._pending: str | None = None  # "stage_change" | "heartbeat" waiting to be sent
        self._last_send = 0.0
        self._unauthorized = False
        self._done = False
        self._logged: set[str] = set()
        self.sent = 0

    @classmethod
    def from_env(cls, url: str | None = None, **kw) -> "Floor":
        floor = cls(url or os.environ.get("FACTORY_FLOOR_URL", ""), os.environ.get("FACTORY_TOKEN", ""), **kw)
        if floor.enabled:
            floor.log(f"floor reporting on: {floor.url}")
        else:
            floor.log("floor reporting off (set FACTORY_FLOOR_URL and FACTORY_TOKEN to turn it on)")
        return floor

    # ------------------------------------------------------------ lifecycle
    def start(self, stages: list[str] = STAGES) -> None:
        if not self.enabled:
            return
        with self._lock:
            body = {"type": "pipeline", "stages": list(stages), **self._snapshot_locked()}
        self._post(body)
        self._thread = threading.Thread(target=self._loop, name="floor-heartbeat", daemon=True)
        self._thread.start()

    def done(self, message: str, links: dict[str, str] | None = None) -> None:
        """Stop the heartbeat thread and send `done`. Only the first call sends anything."""
        if self._done:
            return
        self._done = True
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=self.timeout + 2)
        if not self.enabled:
            return
        for name, url in (links or {}).items():
            self.add_link(name, url)
        with self._lock:
            self._snap["status"] = "done"
            self._snap["agents_active"] = 0
            body = {"type": "done", "message": message[:MAX_TEXT], **self._snapshot_locked()}
        for attempt in range(1, self.done_tries + 1):
            if self._post(body, force=True):
                self.log(f"floor: done sent ({message[:80]})")
                return
            if attempt < self.done_tries:
                time.sleep(1)
        self.log("floor: could not deliver `done`; it is compulsory, send it by hand if the server is back")

    def stuck(self, message: str) -> None:
        """The run did NOT finish (crash, broken setup, regression we could not undo). Never sends `done`:
        the organisers take the finish time from the first `done`, and a restart could not take it back.
        Stops the heartbeat and sends a last `blocked` heartbeat so the board shows why."""
        if self._done:
            return
        self._done = True
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=self.timeout + 2)
        if not self.enabled:
            return
        with self._lock:
            self._snap["status"] = "blocked"
            self._snap["agents_active"] = 0
            self._snap["now"] = f"STUCK: {message}"[:MAX_TEXT]
            body = {"type": "heartbeat", **self._snapshot_locked()}
        for attempt in range(1, self.done_tries + 1):
            if self._post(body, force=True):
                self.log(f"floor: stuck sent, `done` NOT sent ({message[:80]})")
                return
            if attempt < self.done_tries:
                time.sleep(1)
        self.log("floor: could not deliver the `blocked` heartbeat; `done` was NOT sent")

    # -------------------------------------------------------------- updates
    def set(self, *, stage: str | None = None, status: str | None = None, now: str | None = None) -> None:
        with self._lock:
            kind = None
            if stage and stage != self._snap["stage"]:
                self._snap["stage"] = stage
                kind = "stage_change"
            if status and status != self._snap["status"]:
                self._snap["status"] = status
                kind = kind or "heartbeat"
            if now is not None and now[:MAX_TEXT] != self._snap["now"]:
                self._snap["now"] = now[:MAX_TEXT]
                kind = kind or "heartbeat"  # a new step inside the stage
            if kind and not self._done:
                self._pending = "stage_change" if "stage_change" in (kind, self._pending) else kind
        if kind:
            self._wake.set()

    def _beat(self) -> None:
        """Every step queues a heartbeat; min_gap merges bursts, so the latest state goes out."""
        with self._lock:
            if not self._done:
                self._pending = self._pending or "heartbeat"
        self._wake.set()

    def progress(self, done: int, total: int) -> None:
        with self._lock:
            changed = self._snap.get("progress") != {"done": done, "total": total}
            self._snap["progress"] = {"done": done, "total": total}
        if changed:
            self._beat()

    def tests(self, passed: int | None, failed: int | None) -> None:
        t = {k: v for k, v in (("passed", passed), ("failed", failed)) if v is not None}
        if t:
            with self._lock:
                self._snap["tests"] = t
            self._beat()

    def human_intervention(self) -> None:
        with self._lock:
            self._snap["human_interventions"] += 1
        self._beat()

    def agent_started(self) -> None:
        with self._lock:
            self._snap["agents_active"] += 1
        self._beat()

    def agent_finished(self) -> None:
        with self._lock:
            self._snap["agents_active"] = max(0, self._snap["agents_active"] - 1)
        self._beat()

    def add_link(self, name: str, url: str) -> None:
        if not url.startswith(("http://", "https://")):
            return
        with self._lock:
            self._links.pop(name, None)
            self._links[name] = url
            # Keep `repo` plus the most recent others.
            while len(self._links) > MAX_LINKS:
                oldest = next(k for k in self._links if k != "repo")
                del self._links[oldest]

    def artifact(self, message: str, link: str = "") -> None:
        """One event for something delivered (a merged PR)."""
        if not self.enabled or self._done:
            return
        with self._lock:
            body = {"type": "artifact", "message": message[:MAX_TEXT], **self._snapshot_locked()}
        if link:
            body["links"] = {**body.get("links", {}), "artifact": link}
            if len(body["links"]) > MAX_LINKS:
                body["links"].pop(next(k for k in body["links"] if k not in ("repo", "artifact")))
        self._post(body)

    # ------------------------------------------------------------- internals
    def _snapshot_locked(self) -> dict[str, Any]:
        snap = dict(self._snap)
        if self._links:
            snap["links"] = dict(self._links)
        try:
            usage = self._usage()
        except Exception:
            usage = {}
        if usage:
            snap["usage"] = usage
        return snap

    def _loop(self) -> None:
        next_beat = time.monotonic() + self.interval
        while not self._stop.is_set():
            now = time.monotonic()
            with self._lock:
                pending = self._pending
            if pending and now - self._last_send >= self.min_gap:
                self._send_current(pending)
                next_beat = time.monotonic() + self.interval
            elif now >= next_beat:
                self._send_current("heartbeat")
                next_beat = time.monotonic() + self.interval
            wait = next_beat - time.monotonic()
            if pending:
                wait = min(wait, max(0.0, self._last_send + self.min_gap - time.monotonic()))
            self._wake.wait(timeout=max(0.01, wait))
            self._wake.clear()

    def _send_current(self, kind: str) -> None:
        with self._lock:
            self._pending = None
            body = {"type": kind, **self._snapshot_locked()}
        self._post(body)

    def _post(self, body: dict, *, force: bool = False) -> bool:
        """Send one event. Never raises. Returns True on 2xx."""
        if not self.enabled or (self._unauthorized and not force):
            return False
        try:
            data = json.dumps(body).encode("utf-8")
            if len(data) > MAX_BODY:
                body.pop("usage", None)
                data = json.dumps(body).encode("utf-8")
            req = urllib.request.Request(self.url, data=data, method="POST", headers={
                "Authorization": f"Bearer {self._token}", "Content-Type": "application/json",
                "User-Agent": USER_AGENT})
            with self._send_lock:
                self._last_send = time.monotonic()
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    resp.read()
            self.sent += 1
            if body.get("type") != "done":  # done() logs its own line
                self.log(self._describe(body))
            return True
        except urllib.error.HTTPError as e:
            self._http_error(e)
        except Exception as e:  # unreachable, timeout, DNS, anything: never crash the factory
            self._once(f"net:{type(e).__name__}", f"floor: send failed ({type(e).__name__}: {str(e)[:150]})")
        return False

    @staticmethod
    def _describe(body: dict) -> str:
        """One terminal line per event delivered, so the run shows what the screen shows."""
        parts = [f"floor: {body.get('type')} sent", f"stage={body.get('stage')}", f"status={body.get('status')}"]
        if p := body.get("progress"):
            parts.append(f"tasks {p.get('done')}/{p.get('total')}")
        if t := body.get("tests"):
            parts.append(f"tests {t.get('passed', '?')} passed/{t.get('failed', '?')} failed")
        if body.get("agents_active"):
            parts.append(f"agents {body['agents_active']}")
        if now := body.get("message") or body.get("now"):
            parts.append(f"| {now[:80]}")
        return " ".join(parts)

    def _http_error(self, e: urllib.error.HTTPError) -> None:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:300]
            problems = json.loads(detail).get("problems")
            if problems:
                detail = json.dumps(problems)[:300]
        except Exception:
            pass
        if e.code == 401:
            self._unauthorized = True
            self.log("floor: 401, team token missing or wrong; reporting paused (done is still tried)")
        elif e.code == 429:
            self._once("429", "floor: 429, over 30 messages a minute; skipped one")
        else:
            self._once(f"http:{e.code}:{detail[:60]}", f"floor: HTTP {e.code} {detail}")

    def _once(self, key: str, message: str) -> None:
        if key not in self._logged:
            self._logged.add(key)
            self.log(message)
