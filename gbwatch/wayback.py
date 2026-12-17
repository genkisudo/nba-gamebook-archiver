"""Save Page Now. Failures are logged and never block a local capture.

Credentials are read from IA_ACCESS / IA_SECRET at call time and are not logged.
"""

from __future__ import annotations

import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone

import httpx

from gbwatch.models import WaybackJob
from gbwatch.store import Store, sha256_bytes
from gbwatch.timeutil import format_utc, parse_utc

# Retry a failed save after 45 seconds, then 2, 5 and 10 minutes, then every 20
# minutes. The quick first retry catches a transient Save Page Now error before
# the NBA usually revises the book (about 5-10 minutes). Save Page Now fetches
# the live URL when the job runs, so a retry hours later archives a later book.
# Stop after an hour; a job is never retried on a later day.
RETRY_SECONDS = (45, 120, 300, 600, 1200)
GIVE_UP_AFTER = timedelta(hours=1)
ERROR_BODY_CHARS = 200
# A snapshot taken this long after our fetch that does not match was a retry
# that caught a different file. It is flagged late_retry, not as a plain mismatch.
LATE_SNAPSHOT_AFTER = timedelta(minutes=10)
# A shift can call drain about once a second. Don't hit status that often.
STATUS_POLL_INTERVAL = timedelta(seconds=15)

log = logging.getLogger("gbwatch.wayback")

SAVE_URL = "https://web.archive.org/save"
STATUS_URL = "https://web.archive.org/save/status/{job_id}"


class Wayback:
    def __init__(
        self,
        store: Store,
        client: httpx.Client,
        clock,
        *,
        sleeper=None,
        max_concurrent: int = 10,
    ):
        self.store = store
        self.client = client
        self.clock = clock
        self.sleeper = sleeper or (lambda _seconds: None)
        self.max_concurrent = max_concurrent

    def enabled(self) -> bool:
        return bool(os.environ.get("IA_ACCESS") and os.environ.get("IA_SECRET"))

    def enqueue(self, version_id: int, target_url: str) -> None:
        if not self.enabled():
            log.info("wayback skipped: IA credentials not set")
            return
        self.store.enqueue_wayback(version_id, target_url, created_at=self.clock.now())

    def open_jobs(self) -> list[WaybackJob]:
        """Jobs that are still in flight: waiting to be (re)submitted, or submitted and unverified."""
        return self.store.wayback_by_status("pending") + self.store.wayback_by_status("submitted")

    def give_up_at(self, job: WaybackJob) -> datetime:
        return self._created(job) + GIVE_UP_AFTER

    def _created(self, job: WaybackJob) -> datetime:
        return parse_utc(job.created_utc) if job.created_utc else self.clock.now()

    def drain(self, budget_seconds: float = 2.0, *, submit: bool = True) -> None:
        """Submit and poll queued saves without blocking the watcher for long.

        submit=False only polls and verifies jobs Save Page Now already has, and
        expires jobs past the one-hour limit. It never starts a save, because a
        save fetches the live book URL and a late one can archive a revision.
        """
        if not self.enabled():
            return
        deadline = time.monotonic() + budget_seconds
        now = self.clock.now()
        self._settle_stale(now)
        submitted = self.store.wayback_by_status("submitted")
        slots = self.max_concurrent - len(submitted)
        if submit and slots > 0:
            for job in self.store.wayback_ready(now, slots):
                if time.monotonic() >= deadline:
                    return
                if self._expired(job, "expired before submit"):
                    continue
                if not self._submit(job):
                    break
        for job in self.store.wayback_submitted_due(now):
            if time.monotonic() >= deadline:
                return
            self._poll(job)

    def _settle_stale(self, now: datetime) -> None:
        """Close out jobs at the one-hour limit even when their next try is later.

        A waiting job is failed. A submitted job gets one last status check and
        verification, then fails if it is still not a verified snapshot.
        """
        for job in self.store.wayback_by_status("pending"):
            if now - self._created(job) >= GIVE_UP_AFTER:
                self._expired(job, "expired before submit")
        for job in self.store.wayback_by_status("submitted"):
            if now - self._created(job) >= GIVE_UP_AFTER:
                self._poll(job)
                if job.id in {j.id for j in self.store.wayback_by_status("submitted")}:
                    self._expired(job, "still unverified after 1h")

    def _expired(self, job: WaybackJob, reason: str) -> bool:
        created = self._created(job)
        if self.clock.now() - created < GIVE_UP_AFTER:
            return False
        self.store.update_wayback_job(job.id, status="failed", last_error=reason)
        log.warning("wayback gave up version=%s reason=%s", job.version_id, reason)
        return True

    def _auth(self) -> dict:
        access = os.environ.get("IA_ACCESS") or ""
        secret = os.environ.get("IA_SECRET") or ""
        return {
            "Authorization": f"LOW {access}:{secret}",
            "Accept": "application/json",
        }

    def _submit(self, job: WaybackJob) -> bool:
        """Return False when a 429 says to stop starting new saves."""
        ms = int(self.clock.now().timestamp() * 1000)
        target = f"{job.target_url}?t={ms}"
        try:
            response = self.client.post(
                SAVE_URL,
                headers=self._auth(),
                data={"url": target, "capture_all": "1"},
            )
        except httpx.HTTPError as exc:
            self._defer(job, "network", exc=exc)
            return True
        if response.status_code == 429:
            self._defer(job, "429", response=response)
            return False
        if response.status_code >= 400:
            self._defer(job, f"status {response.status_code}", response=response)
            return True
        try:
            body = response.json()
        except Exception:
            self._defer(job, "bad json", response=response)
            return True
        snapshot = snapshot_url(body)
        job_id = body.get("job_id")
        if snapshot and not job_id:
            self._finish(job, snapshot)
            return True
        if not job_id:
            self._defer(job, "no job_id", response=response)
            return True
        self.store.update_wayback_job(job.id, status="submitted", job_id=str(job_id), last_error=None)
        return True

    def _poll(self, job: WaybackJob) -> None:
        if not job.job_id:
            return
        try:
            response = self.client.get(STATUS_URL.format(job_id=job.job_id), headers=self._auth())
        except httpx.HTTPError as exc:
            self._defer(job, "status network", exc=exc)
            return
        if response.status_code == 429:
            self._defer(job, "status 429", response=response)
            return
        if response.status_code >= 400:
            self._defer(job, f"status {response.status_code}", response=response)
            return
        try:
            body = response.json()
        except Exception:
            self._defer(job, "status bad json", response=response)
            return
        state = str(body.get("status") or "").lower()
        if state in {"pending", "processing"}:
            # _defer is the only other give-up check, and this path never calls it.
            # A job that stays pending would hold a max_concurrent slot forever.
            if self._expired(job, f"status {state} >1h"):
                return
            nxt = self.clock.now() + STATUS_POLL_INTERVAL
            self.store.update_wayback_job(job.id, next_try_utc=format_utc(nxt))
            return
        snapshot = snapshot_url(body)
        if state in {"success", "complete"} or snapshot:
            if snapshot:
                self._finish(job, snapshot)
            else:
                self._defer(job, "success without url", response=response)
            return
        self._defer(job, state or "error", response=response)

    def _finish(self, job: WaybackJob, url: str) -> None:
        """Attach the snapshot only when its archived bytes are this version.

        Save Page Now fetches the live book URL when the job runs, which can
        be hours later. The NBA overwrites that URL, so the capture is proof
        only if it hashes to the copy we stored.
        """
        raw = raw_snapshot_url(url)
        if raw is None:
            self.store.update_wayback_job(
                job.id, status="failed", wayback_url=url, last_error="unverified snapshot url"
            )
            log.warning("wayback snapshot url not verifiable version=%s", job.version_id)
            return
        try:
            response = self.client.get(raw)
        except httpx.HTTPError as exc:
            # Stay submitted and retry the download. A new save would fetch the
            # live URL again and could archive a later book.
            self._defer(job, "verify network", status="submitted", exc=exc)
            return
        if response.status_code != 200:
            self._defer(job, f"verify status {response.status_code}", status="submitted", response=response)
            return
        version = self.store.get_version(job.version_id)
        if sha256_bytes(response.content) != version.sha256:
            late = _snapshot_lag(url, version.fetched_utc) >= LATE_SNAPSHOT_AFTER
            self.store.update_wayback_job(
                job.id,
                status="late_retry" if late else "failed",
                wayback_url=url,
                last_error="late retry: snapshot differs from the stored book" if late else "sha256 mismatch",
            )
            self.store.set_wayback_mismatch_url(job.version_id, url)
            log.warning("wayback snapshot mismatch version=%s late=%s", job.version_id, late)
            return
        self.store.update_wayback_job(job.id, status="done", wayback_url=url, last_error=None)
        self.store.set_wayback_url(job.version_id, url)
        log.info("wayback stored version=%s", job.version_id)

    def _defer(
        self,
        job: WaybackJob,
        reason: str,
        *,
        status: str = "pending",
        response: httpx.Response | None = None,
        exc: BaseException | None = None,
    ) -> None:
        attempts = job.attempts + 1
        created = parse_utc(job.created_utc) if job.created_utc else self.clock.now()
        if self.clock.now() - created >= GIVE_UP_AFTER:
            self.store.update_wayback_job(
                job.id,
                status="failed",
                attempts=attempts,
                last_error=reason[:200],
            )
            self._log_failure(job, attempts, reason, response, exc, outcome="giving up (1h limit)")
            log.warning("wayback gave up version=%s reason=%s", job.version_id, reason)
            return
        delay = RETRY_SECONDS[min(attempts - 1, len(RETRY_SECONDS) - 1)]
        next_try = self.clock.now() + timedelta(seconds=delay)
        self.store.update_wayback_job(
            job.id,
            status=status,
            attempts=attempts,
            next_try_utc=format_utc(next_try),
            last_error=reason[:200],
        )
        self._log_failure(job, attempts, reason, response, exc, outcome=f"retrying in {delay}s")
        # Never sleep here. next_try_utc is what the next drain honors, including 429.

    def _log_failure(
        self,
        job: WaybackJob,
        attempt: int,
        reason: str,
        response: httpx.Response | None,
        exc: BaseException | None,
        *,
        outcome: str,
    ) -> None:
        """Log every failed submit, status or verify attempt, so the whole retry history is in the log."""
        detail = ""
        if exc is not None:
            detail = f" error={type(exc).__name__}: {_clean(str(exc))[:ERROR_BODY_CHARS]}"
        elif response is not None:
            detail = f" http={response.status_code}"
            snippet = _body_snippet(response)
            if snippet:
                detail += f" body={snippet!r}"
        log.warning(
            "wayback attempt failed game=%s version=%s attempt=%s reason=%s%s; %s",
            self._matchup(job),
            job.version_id,
            attempt,
            reason,
            detail,
            outcome,
        )

    def _matchup(self, job: WaybackJob) -> str:
        try:
            game = self.store.get_game(self.store.get_version(job.version_id).game_id)
        except Exception:
            return "?"
        return game.matchup if game is not None else "?"


def _clean(text: str) -> str:
    """One line, with the IA keys masked in case they are ever echoed."""
    text = " ".join(text.split())
    for secret in (os.environ.get("IA_ACCESS"), os.environ.get("IA_SECRET")):
        if secret:
            text = text.replace(secret, "***")
    return text


def _body_snippet(response: httpx.Response) -> str:
    """The first 200 characters of the response body, sanitized. Headers are never included."""
    try:
        text = response.text
    except Exception:
        return ""
    return _clean(text)[:ERROR_BODY_CHARS]


def _snapshot_lag(url: str, fetched_utc: str) -> timedelta:
    """How long after our fetch the snapshot was taken. Zero when the URL has no timestamp."""
    match = re.search(r"/web/(\d{14})", url)
    if not match:
        return timedelta(0)
    taken = datetime.strptime(match.group(1), "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    return taken - parse_utc(fetched_utc)


_RAW_SNAPSHOT = re.compile(r"^(https://web\.archive\.org/web/)(\d+)(/.*)$")


def raw_snapshot_url(url: str) -> str | None:
    """Insert id_ so archive.org returns the captured file, not the replay page."""
    match = _RAW_SNAPSHOT.match(url)
    if not match:
        return None
    return f"{match.group(1)}{match.group(2)}id_{match.group(3)}"


def snapshot_url(body: dict) -> str | None:
    for key in ("wayback_url", "snapshot_url"):
        value = body.get(key)
        if isinstance(value, str) and value.startswith("http"):
            return value
    direct = body.get("url")
    if isinstance(direct, str) and "web.archive.org/web/" in direct:
        return direct
    timestamp = body.get("timestamp")
    original = body.get("original_url") or body.get("original")
    if timestamp and isinstance(original, str) and original.startswith("http"):
        return f"https://web.archive.org/web/{timestamp}/{original}"
    return None
