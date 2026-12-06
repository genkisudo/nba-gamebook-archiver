"""Publish to the gamebooks branch while a shift is still running.

A shift can run for five hours, and the end-of-shift Publish step is the only
other time the branch changes. Without this, a book captured at 03:10 is not
visible to anyone reading the branch until the shift ends. Here the shift
publishes shortly after anything worth reading changes (a stored book, an
archive.org or Wayback status, an alert), batching changes that arrive within
the debounce. The end-of-shift Publish step still runs and publishes whatever
is left.

The publish itself is `persist.publish_data` (fetch, rebase and retry on a
non-fast-forward, never a force push) run on a worker thread from a snapshot of
the data directory, so a slow push never delays a poll. A failure is logged and
retried later; capturing continues. The concurrency group in watch.yml means
only one shift writes the branch at a time.
"""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import tempfile
import threading
from datetime import datetime, timedelta
from pathlib import Path

from gbwatch import persist
from gbwatch.store import Store

log = logging.getLogger("gbwatch.livepublish")

DEBOUNCE = timedelta(seconds=60)
RETRY_AFTER_FAILURE = timedelta(minutes=2)
JOIN_TIMEOUT_SECONDS = 180.0


def snapshot_data(source: Path, dest: Path) -> None:
    """Copy `source` to `dest` without touching it. PDFs are hard-linked (never rewritten)."""
    dest.mkdir(parents=True, exist_ok=True)
    for path in source.rglob("*"):
        rel = path.relative_to(source)
        if not path.is_file() or any(part.startswith(".") for part in rel.parts):
            continue
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if path.name == "gbwatch.sqlite":
            src = sqlite3.connect(path)
            out = sqlite3.connect(target)
            try:
                src.backup(out)
            finally:
                out.close()
                src.close()
        elif path.suffix.lower() == ".pdf":
            try:
                os.link(path, target)
            except OSError:
                shutil.copy2(path, target)
        else:
            shutil.copy2(path, target)


class LivePublisher:
    def __init__(
        self,
        repo: Path,
        data_dir: Path,
        *,
        debounce: timedelta = DEBOUNCE,
        publish=persist.publish_data,
        write_manifests=persist.write_manifests,
    ):
        self.repo = repo
        self.data_dir = data_dir
        self.debounce = debounce
        self._publish = publish
        self._write_manifests = write_manifests
        self._published: tuple | None = None
        self._dirty_since: datetime | None = None
        self._next_allowed: datetime | None = None
        self._thread: threading.Thread | None = None
        self._attempt_fingerprint: tuple | None = None
        self._ok: bool | None = None
        self.published_count = 0

    @classmethod
    def for_data_dir(cls, repo: Path, data_dir: Path) -> "LivePublisher | None":
        """Enabled only after `gbwatch restore` (the marker) and unless GBWATCH_LIVE_PUBLISH=0."""
        if os.environ.get("GBWATCH_LIVE_PUBLISH", "1").strip() == "0":
            return None
        if not (data_dir / persist._RESTORE_MARKER).is_file():
            return None
        return cls(repo, data_dir)

    def poll(self, store: Store, now: datetime) -> None:
        """Call once per loop. Cheap unless something changed. Never raises."""
        try:
            self._poll(store, now)
        except Exception:
            log.exception("live publish check failed")

    def _poll(self, store: Store, now: datetime) -> None:
        fingerprint = store.progress_fingerprint()
        if self._published is None:
            self._published = fingerprint
        self._finish_if_done(fingerprint, now)
        if fingerprint == self._published:
            self._dirty_since = None
            return
        if self._dirty_since is None:
            self._dirty_since = now
        if self._thread is not None:
            return
        if now - self._dirty_since < self.debounce:
            return
        if self._next_allowed is not None and now < self._next_allowed:
            return
        self._start(store, fingerprint)

    def _finish_if_done(self, fingerprint: tuple, now: datetime) -> None:
        thread = self._thread
        if thread is None or thread.is_alive():
            return
        self._thread = None
        if self._ok:
            self._published = self._attempt_fingerprint
            self.published_count += 1
            # Anything that changed while the push ran starts a new debounce.
            self._dirty_since = now if fingerprint != self._published else None
        else:
            self._next_allowed = now + RETRY_AFTER_FAILURE

    def _start(self, store: Store, fingerprint: tuple) -> None:
        self._write_manifests(store)
        snapshot = Path(tempfile.mkdtemp(prefix="gbwatch-live-"))
        try:
            snapshot_data(self.data_dir, snapshot)
            (snapshot / persist._RESTORE_MARKER).write_text("ok\n", encoding="utf-8")
        except Exception:
            shutil.rmtree(snapshot, ignore_errors=True)
            raise
        self._attempt_fingerprint = fingerprint
        self._ok = None
        self._thread = threading.Thread(target=self._run, args=(snapshot,), name="gbwatch-publish", daemon=True)
        self._thread.start()

    def _run(self, snapshot: Path) -> None:
        try:
            self._publish(self.repo, snapshot)
            self._ok = True
            log.info("live publish done")
        except Exception as exc:
            self._ok = False
            log.warning("live publish failed: %s; capturing continues", persist._scrub(str(exc))[:300])
        finally:
            shutil.rmtree(snapshot, ignore_errors=True)

    def close(self) -> None:
        """Wait for an in-flight publish so the end-of-shift Publish step does not race it."""
        thread = self._thread
        if thread is not None:
            thread.join(JOIN_TIMEOUT_SECONDS)
