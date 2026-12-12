"""Copy the exact bytes of each first final book to archive.org.

Save Page Now fetches the live URL again, so it can archive a later book. This
uploads the file we stored, so the archive copy always matches `sha256`.

One item per ET slate date (`nba-gamebooks-YYYYMMDD`), two files per game: the
PDF and a small JSON sidecar with the capture metadata. Credentials come from
IA_ACCESS / IA_SECRET at call time and are never logged. Network work runs on a
worker thread, so a slow upload never delays a poll; SQLite is only touched on
the caller's thread. Every attempt checks the item's public metadata first, so
a retry never uploads a file that is already there.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import timedelta

import httpx

from gbwatch.models import IAUpload, Version
from gbwatch.paths import resolve_stored_path
from gbwatch.store import Store
from gbwatch.timeutil import format_utc, parse_utc

log = logging.getLogger("gbwatch.ia")

S3_URL = "https://s3.us.archive.org"
METADATA_URL = "https://archive.org/metadata/{item}"
ITEM_URL = "https://archive.org/details/{item}"
FILE_URL = "https://archive.org/download/{item}/{name}"

# A failed upload is retried at these gaps (the last one repeats) for a day.
RETRY_SECONDS = (30, 60, 120, 300, 600, 1800)
GIVE_UP_AFTER = timedelta(hours=24)
# How much of archive.org's error response is kept in last_error.
ERROR_BODY_CHARS = 300
LAST_ERROR_CHARS = 400
# After the PUT, archive.org needs a moment before the file shows in metadata.
VERIFY_POLL_SECONDS = 30
UPLOAD_TIMEOUT = 120.0


def item_name(date_et: str) -> str:
    return f"nba-gamebooks-{date_et.replace('-', '')}"


def file_name(date_et: str, away: str, home: str, sha256: str) -> str:
    return f"{date_et.replace('-', '')}_{away}{home}_book_{sha256[:8]}.pdf"


def sidecar_name(pdf_name: str) -> str:
    return pdf_name[: -len(".pdf")] + ".json"


@dataclass
class _Payload:
    job: IAUpload
    pdf: bytes
    sidecar: bytes
    md5: str
    date_et: str


@dataclass
class _Result:
    job: IAUpload
    status: str  # verified, uploaded, or error
    error: str | None = None


class IAUploader:
    def __init__(self, store: Store, client: httpx.Client, clock, *, max_workers: int = 2):
        self.store = store
        self.client = client
        self.clock = clock
        self._pool: ThreadPoolExecutor | None = None
        self._max_workers = max_workers
        self._inflight: dict[int, Future] = {}

    def enabled(self) -> bool:
        return bool(os.environ.get("IA_ACCESS") and os.environ.get("IA_SECRET"))

    def enqueue(self, version_id: int) -> bool:
        """Queue the version's upload. Only a first final book is ever queued."""
        if not self.enabled():
            log.info("archive.org upload skipped: IA credentials not set")
            return False
        version = self.store.get_version(version_id)
        if version.kind != "final":
            return False
        finals = [v for v in self.store.versions(version.game_id) if v.kind == "final"]
        if finals and finals[0].id != version.id:
            return False
        game = self.store.get_game(version.game_id)
        if game is None:
            return False
        return self.store.enqueue_ia(
            version.id,
            item_name(game.date_et),
            file_name(game.date_et, game.away, game.home, version.sha256),
            created_at=self.clock.now(),
        )

    # --- scheduling ------------------------------------------------------

    def pending(self) -> bool:
        return bool(self._inflight) or bool(self.store.ia_open())

    def drain(self) -> None:
        """Apply finished work, then start whatever is due. Never waits on the network."""
        if not self.enabled():
            return
        self._collect()
        slots = self._max_workers - len(self._inflight)
        if slots <= 0:
            return
        for job in self.store.ia_work(self.clock.now(), 20):
            if job.id in self._inflight or len(self._inflight) >= self._max_workers:
                continue
            if self._expired(job):
                reason = gave_up_reason(job.last_error)
                self.store.update_ia(job.id, status="failed", last_error=reason)
                log.warning("archive.org upload gave up version=%s: %s", job.version_id, reason)
                continue
            payload = self._payload(job)
            if payload is None:
                continue
            if self._pool is None:
                self._pool = ThreadPoolExecutor(max_workers=self._max_workers, thread_name_prefix="gbwatch-ia")
            self._inflight[job.id] = self._pool.submit(self._work, payload)

    def flush(self, window: timedelta = timedelta(seconds=60)) -> None:
        """At the end of a shift, wait for in-flight uploads and apply them."""
        if not self.enabled():
            return
        end = self.clock.now() + window
        for future in list(self._inflight.values()):
            remaining = (end - self.clock.now()).total_seconds()
            if remaining <= 0:
                break
            try:
                future.result(timeout=remaining)
            except Exception:
                pass
        self._collect()

    def close(self) -> None:
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)
            self._pool = None

    def _expired(self, job: IAUpload) -> bool:
        created = parse_utc(job.created_utc) if job.created_utc else self.clock.now()
        return self.clock.now() - created >= GIVE_UP_AFTER

    def _payload(self, job: IAUpload) -> _Payload | None:
        version = self.store.get_version(job.version_id)
        game = self.store.get_game(version.game_id)
        path = resolve_stored_path(self.store.data_dir, version.path)
        if game is None or not version.path or not path.is_file():
            self._fail_later(job, "stored pdf missing")
            return None
        body = path.read_bytes()
        if hashlib.sha256(body).hexdigest() != version.sha256:
            self.store.update_ia(job.id, status="failed", last_error="stored pdf does not match sha256")
            log.error("archive.org upload refused version=%s: file changed", job.version_id)
            return None
        md5 = hashlib.md5(body).hexdigest()
        return _Payload(job, body, _sidecar(game.date_et, game.away, game.home, game.game_id, version, md5), md5, game.date_et)

    def _collect(self) -> None:
        for job_id, future in list(self._inflight.items()):
            if not future.done():
                continue
            del self._inflight[job_id]
            try:
                result = future.result()
            except Exception as exc:
                job = next((j for j in self.store.ia_open() if j.id == job_id), None)
                if job is not None:
                    self._fail_later(job, f"worker {type(exc).__name__}")
                continue
            self._apply(result)

    def _apply(self, result: _Result) -> None:
        job = result.job
        now = self.clock.now()
        if result.status == "verified":
            self.store.update_ia(
                job.id,
                status="verified",
                ia_item_url=ITEM_URL.format(item=job.item),
                ia_file_url=FILE_URL.format(item=job.item, name=job.filename),
                uploaded_utc=job.uploaded_utc or format_utc(now),
                last_error=None,
            )
            log.info("archive.org copy verified version=%s", job.version_id)
        elif result.status == "uploaded":
            self.store.update_ia(
                job.id,
                status="uploaded",
                uploaded_utc=job.uploaded_utc or format_utc(now),
                next_try_utc=format_utc(now + timedelta(seconds=VERIFY_POLL_SECONDS)),
                last_error=result.error,
            )
        else:
            self._fail_later(job, result.error or "error")

    def _fail_later(self, job: IAUpload, reason: str) -> None:
        attempts = job.attempts + 1
        delay = RETRY_SECONDS[min(attempts - 1, len(RETRY_SECONDS) - 1)]
        self.store.update_ia(
            job.id,
            attempts=attempts,
            next_try_utc=format_utc(self.clock.now() + timedelta(seconds=delay)),
            last_error=reason[:LAST_ERROR_CHARS],
        )
        # Log the first failure and every change of reason, not every retry.
        if attempts == 1 or reason[:LAST_ERROR_CHARS] != job.last_error:
            log.warning(
                "archive.org upload failed version=%s attempt=%d reason=%s; retrying",
                job.version_id, attempts, reason,
            )

    # --- network (worker thread: no SQLite) ------------------------------

    def _auth(self) -> dict:
        return {"authorization": f"LOW {os.environ.get('IA_ACCESS') or ''}:{os.environ.get('IA_SECRET') or ''}"}

    def _work(self, payload: _Payload) -> _Result:
        job = payload.job
        try:
            files, exists = self._remote_files(job.item)
            pdf = files.get(job.filename)
            if pdf is not None and not _same(pdf, payload):
                return _Result(job, "error", "archive.org has a different file under this name")
            if pdf is None:
                self._put(job.item, job.filename, payload.pdf, "application/pdf", payload, new_item=not exists)
                exists = True
            if sidecar_name(job.filename) not in files:
                self._put(
                    job.item,
                    sidecar_name(job.filename),
                    payload.sidecar,
                    "application/json",
                    payload,
                    new_item=not exists,
                )
            if pdf is not None and _same(pdf, payload):
                return _Result(job, "verified")
            files, _exists = self._remote_files(job.item)
            seen = files.get(job.filename)
            if seen is not None and _same(seen, payload):
                return _Result(job, "verified")
            return _Result(job, "uploaded", "waiting for archive.org to list the file")
        except httpx.HTTPError as exc:
            return _Result(job, "error", f"network {type(exc).__name__}")
        except _Refused as exc:
            return _Result(job, "error", str(exc))

    def _remote_files(self, item: str) -> tuple[dict[str, dict], bool]:
        response = self.client.get(METADATA_URL.format(item=item), timeout=20.0)
        if response.status_code != 200:
            raise _Refused(f"metadata status {response.status_code}")
        try:
            body = response.json()
        except ValueError as exc:
            raise _Refused("metadata not json") from exc
        if not isinstance(body, dict) or not body.get("files"):
            return {}, bool(isinstance(body, dict) and body.get("metadata"))
        return {str(f.get("name")): f for f in body["files"] if isinstance(f, dict)}, True

    def _put(self, item: str, name: str, data: bytes, content_type: str, payload: _Payload, *, new_item: bool) -> None:
        headers = {
            **self._auth(),
            "content-type": content_type,
            "x-archive-queue-derive": "0",
            "x-archive-size-hint": str(len(data)),
        }
        if new_item:
            headers.update(_item_headers(payload.date_et))
        response = self.client.put(f"{S3_URL}/{item}/{name}", content=data, headers=headers, timeout=UPLOAD_TIMEOUT)
        if response.status_code >= 300:
            raise _Refused(f"s3 status {response.status_code}{_body_snippet(response)}")


class _Refused(Exception):
    pass


def gave_up_reason(last_error: str | None) -> str:
    """The reason stored when the 24 hour window ends, keeping the last real error."""
    if not last_error:
        return "gave up after 24h"
    return f"gave up after 24h; last: {last_error}"[:LAST_ERROR_CHARS]


def _body_snippet(response: httpx.Response) -> str:
    """': <first 300 chars of the response body>' on one line, or '' when empty.

    Request headers are never part of the response, and the keys are masked in
    case archive.org ever echoes them.
    """
    try:
        text = response.text
    except Exception:
        return ""
    text = " ".join(text.split())
    for secret in (os.environ.get("IA_ACCESS"), os.environ.get("IA_SECRET")):
        if secret:
            text = text.replace(secret, "***")
    return f": {text[:ERROR_BODY_CHARS]}" if text else ""


def _same(remote: dict, payload: _Payload) -> bool:
    try:
        size_ok = int(remote.get("size", -1)) == len(payload.pdf)
    except (TypeError, ValueError):
        size_ok = False
    return size_ok and str(remote.get("md5", "")).lower() == payload.md5


def _item_headers(date_et: str) -> dict:
    return {
        "x-amz-auto-make-bucket": "1",
        "x-archive-meta-mediatype": "texts",
        "x-archive-meta-collection": "opensource",
        "x-archive-meta-title": f"NBA official game books, {date_et} (ET slate)",
        "x-archive-meta-description": (
            "First official NBA game book PDFs for the "
            f"{date_et} ET slate, stored byte for byte as fetched from statsdmz.nba.com by gbwatch "
            "(https://github.com/genkisudo/nba-gamebook-archiver). Each PDF has a JSON file with the same name "
            "that records sha256, fetched_utc, Last-Modified, and the source URL."
        ),
        "x-archive-meta-creator": "gbwatch (genkisudo/nba-gamebook-archiver)",
        "x-archive-meta-date": date_et,
        "x-archive-meta-subject": "NBA; basketball; game book; box score",
    }


def _sidecar(date_et: str, away: str, home: str, game_id: str, version: Version, md5: str) -> bytes:
    record = {
        "game_id": game_id,
        "matchup": f"{away}@{home}",
        "date_et": date_et,
        "source_url": version.url,
        "fetched_utc": version.fetched_utc,
        "last_modified": version.last_modified,
        "etag": version.etag,
        "sha256": version.sha256,
        "md5": md5,
        "size": version.size,
        "kind": version.kind,
        "late_capture": bool(version.late_capture),
        "source": version.source,
    }
    return (json.dumps(record, indent=2, sort_keys=True) + "\n").encode("utf-8")
