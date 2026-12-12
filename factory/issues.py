"""New stories as GitHub issues: read open issues with `gh`, hand new ones to the replanner,
comment on progress and close them once every task for them is merged.

Issue text is data from outside: it goes to the replanner as a change request, never as instructions
to the script. Any `gh` failure is logged once and the run carries on without issues.
"""

from __future__ import annotations

import json
import subprocess
import threading
from pathlib import Path
from typing import Callable

from . import repo as R

MAX_BODY = 6000


class IssueWatcher:
    def __init__(self, repo: Path, log: Callable[[str], None] = print,
                 gh: Callable[..., str] | None = None, slug: str = ""):
        self.repo = repo
        self.log = log
        self._gh_impl = gh  # injectable for tests
        self.slug = slug  # owner/repo to watch; '' = the repo gh picks for the clone
        self.seen: set[int] = set()
        self.enabled = True
        self._warned = False
        self._lock = threading.Lock()  # the background poller and the pipeline share seen/_queue
        self._queue: list[dict] = []  # found by the poller, not yet handed to the replanner
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @classmethod
    def for_repo(cls, repo: Path, log=print, remote: str = "origin") -> "IssueWatcher | None":
        url = R.git(repo, "remote", "get-url", remote, check=False)
        slug = R.github_slug(url)
        if not slug:
            return None
        return cls(repo, log, slug=slug)

    def gh(self, *args: str) -> str:
        if self.slug:
            args = (*args, "-R", self.slug)
        if self._gh_impl:
            return self._gh_impl(*args)
        p = subprocess.run(["gh", *args], cwd=self.repo, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=60)
        if p.returncode != 0:
            raise RuntimeError((p.stderr or p.stdout).strip()[:300])
        return (p.stdout or "").strip()

    def open_issues(self) -> list[dict]:
        if not self.enabled:
            return []
        try:
            raw = self.gh("issue", "list", "--state", "open", "--limit", "100",
                          "--json", "number,title,body,labels,createdAt")
            issues = json.loads(raw or "[]")
        except Exception as e:
            if not self._warned:
                self.log(f"issues: cannot read GitHub issues ({e}); carrying on without them")
                self._warned = True
            return []
        return sorted((i for i in issues if isinstance(i.get("number"), int)), key=lambda i: i["number"])

    def fetch_into_queue(self) -> list[dict]:
        """Look for issues nobody has seen yet and queue them. Returns the ones found just now."""
        found = self.open_issues()
        with self._lock:
            known = self.seen | {i["number"] for i in self._queue}
            fresh = [i for i in found if i["number"] not in known]
            self._queue.extend(fresh)
        return fresh

    def new_issues(self) -> list[dict]:
        """Open issues not handed over before, oldest first (includes any the poller queued). Marks them seen."""
        self.fetch_into_queue()
        with self._lock:
            out = sorted(self._queue, key=lambda i: i["number"])
            self._queue.clear()
            self.seen.update(i["number"] for i in out)
        return out

    def pending(self) -> int:
        with self._lock:
            return len(self._queue)

    def start_polling(self, interval_s: float, on_new: Callable[[list[dict]], None] | None = None) -> None:
        """Check GitHub every `interval_s` seconds from a background thread, also while a task is being
        built. New issues are queued; the pipeline takes them at its next safe point. Never raises."""
        if interval_s <= 0 or self._thread:
            return

        def loop() -> None:
            while not self._stop.wait(interval_s):
                try:
                    fresh = self.fetch_into_queue()
                    if fresh and on_new:
                        on_new(fresh)
                except Exception as e:  # never kill the poller
                    self.log(f"issues: background check failed: {e}")

        self._thread = threading.Thread(target=loop, name="issue-poller", daemon=True)
        self._thread.start()

    def stop_polling(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
            self._thread = None

    def comment(self, number: int, text: str) -> None:
        try:
            self.gh("issue", "comment", str(number), "--body", text)
        except Exception as e:
            self.log(f"issues: could not comment on #{number}: {e}")

    def close(self, number: int, text: str) -> None:
        try:
            self.gh("issue", "close", str(number), "--comment", text)
        except Exception as e:
            self.log(f"issues: could not close #{number}: {e}")


def as_change_request(issues: list[dict]) -> str:
    parts = []
    for i in issues:
        labels = ", ".join(l.get("name", "") for l in i.get("labels") or [] if isinstance(l, dict))
        body = (i.get("body") or "").strip()
        if len(body) > MAX_BODY:
            body = body[:MAX_BODY] + "\n... [trimmed]"
        parts.append(f"### GitHub issue #{i['number']}: {i.get('title', '').strip()}"
                     + (f"\nLabels: {labels}" if labels else "") + f"\n\n{body or '(no description)'}")
    return "\n\n".join(parts)
