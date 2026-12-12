import hashlib
import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from gbwatch.cli import main
from gbwatch.ia_upload import IAUploader, file_name, item_name, sidecar_name
from gbwatch.ingest import ingest_bytes
from gbwatch.models import Game
from gbwatch.persist import write_manifests
from gbwatch.schedule import book_url
from gbwatch.store import Store

FIXTURES = Path(__file__).resolve().parent / "fixtures"
PDF = (FIXTURES / "MEMCLE_final.pdf").read_bytes()
WHEN = datetime(2026, 11, 19, 3, 11, 41, tzinfo=timezone.utc)
ACCESS = "ACCESSKEYVALUE"
SECRET = "SUPERSECRETVALUE"
SHA = hashlib.sha256(PDF).hexdigest()
MD5 = hashlib.md5(PDF).hexdigest()
ITEM = "nba-gamebooks-20261118"
NAME = f"20261118_MEMCLE_book_{SHA[:8]}.pdf"


class Clock:
    def __init__(self):
        self.at = WHEN

    def now(self):
        return self.at

    def advance(self, seconds):
        self.at += timedelta(seconds=seconds)


class FakeIA:
    """archive.org: S3 PUTs plus the public metadata listing."""

    def __init__(self, *, listing_lag=0, fail_puts=0):
        self.items: dict[str, dict[str, bytes]] = {}
        self.visible: dict[str, dict[str, bytes]] = {}
        self.puts: list[httpx.Request] = []
        self.listing_lag = listing_lag
        self.fail_puts = fail_puts
        self.metadata_calls = 0
        self.gate: threading.Event | None = None

    def publish(self):
        self.visible = {item: dict(files) for item, files in self.items.items()}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.host == "archive.org" and url.path.startswith("/metadata/"):
            self.metadata_calls += 1
            files = self.visible.get(url.path.rsplit("/", 1)[1], {})
            if not files:
                return httpx.Response(200, json={})
            return httpx.Response(
                200,
                json={
                    "metadata": {"identifier": "x"},
                    "files": [
                        {"name": n, "size": str(len(b)), "md5": hashlib.md5(b).hexdigest()}
                        for n, b in files.items()
                    ],
                },
            )
        assert url.host == "s3.us.archive.org" and request.method == "PUT"
        if self.gate is not None:
            self.gate.wait(5)
        self.puts.append(request)
        if self.fail_puts:
            self.fail_puts -= 1
            return httpx.Response(503, text="slow down")
        _, item, name = url.path.split("/", 2)
        self.items.setdefault(item, {})[name] = request.content
        if not self.listing_lag:
            self.publish()
        return httpx.Response(200)


def _setup(tmp_path, fake, monkeypatch, *, creds=True):
    if creds:
        monkeypatch.setenv("IA_ACCESS", ACCESS)
        monkeypatch.setenv("IA_SECRET", SECRET)
    else:
        monkeypatch.delenv("IA_ACCESS", raising=False)
        monkeypatch.delenv("IA_SECRET", raising=False)
    store = Store(tmp_path)
    game = Game(
        game_id="0022600258",
        date_et="2026-11-18",
        away="MEM",
        home="CLE",
        slug="mem-vs-cle-0022600258",
        book_url=book_url(datetime(2026, 11, 18).date(), "MEM", "CLE"),
        tip_utc=datetime(2026, 11, 19, 0, 0, tzinfo=timezone.utc),
        state="FINAL_SEEN",
        game_status=3,
        game_status_text="Final",
    )
    store.save_game(game)
    ingest_bytes(
        store,
        game,
        PDF,
        url=game.book_url,
        fetched_at=WHEN,
        source="live",
        last_modified="Thu, 19 Nov 2026 03:11:56 GMT",
        etag='"abc"',
        size=len(PDF),
        now=WHEN,
    )
    clock = Clock()
    client = httpx.Client(transport=httpx.MockTransport(fake))
    return store, game, clock, IAUploader(store, client, clock)


def _run(uploader, store):
    uploader.drain()
    uploader.flush(timedelta(seconds=5))
    return store.all_ia_uploads()[0]


def test_first_final_is_uploaded_verified_and_recorded(tmp_path, monkeypatch, caplog):
    caplog.set_level("INFO")
    fake = FakeIA()
    store, game, clock, uploader = _setup(tmp_path, fake, monkeypatch)
    version = store.versions(game.game_id)[0]
    assert version.kind == "final"
    assert uploader.enqueue(version.id)
    job = _run(uploader, store)
    assert job.status == "verified"
    assert (job.item, job.filename) == (ITEM, NAME) == (item_name("2026-11-18"), file_name("2026-11-18", "MEM", "CLE", SHA))
    assert job.ia_item_url == f"https://archive.org/details/{ITEM}"
    assert job.ia_file_url == f"https://archive.org/download/{ITEM}/{NAME}"
    assert job.uploaded_utc == "2026-11-19T03:11:41Z"
    assert fake.items[ITEM][NAME] == PDF
    sidecar = json.loads(fake.items[ITEM][sidecar_name(NAME)])
    assert sidecar["sha256"] == SHA and sidecar["md5"] == MD5
    assert sidecar["fetched_utc"] == "2026-11-19T03:11:41Z"
    assert sidecar["last_modified"] == "Thu, 19 Nov 2026 03:11:56 GMT"
    assert sidecar["source_url"] == game.book_url
    first = fake.puts[0]
    assert first.headers["authorization"] == f"LOW {ACCESS}:{SECRET}"
    assert first.headers["x-amz-auto-make-bucket"] == "1"
    assert first.headers["x-archive-meta-mediatype"] == "texts"
    assert first.headers["x-archive-queue-derive"] == "0"
    # Item metadata goes on the PUT that creates the item only.
    assert "x-amz-auto-make-bucket" not in fake.puts[1].headers
    assert SECRET not in caplog.text and ACCESS not in caplog.text
    assert SECRET not in json.dumps(sidecar)


def test_retry_after_success_does_not_upload_again(tmp_path, monkeypatch):
    fake = FakeIA()
    store, game, clock, uploader = _setup(tmp_path, fake, monkeypatch)
    version = store.versions(game.game_id)[0]
    uploader.enqueue(version.id)
    job = _run(uploader, store)
    assert len(fake.puts) == 2
    store.update_ia(job.id, status="pending", next_try_utc=None, ia_file_url=None)
    assert _run(uploader, store).status == "verified"
    assert len(fake.puts) == 2
    assert uploader.enqueue(version.id) is False


def test_only_the_first_final_is_queued_and_missing_credentials_skip(tmp_path, monkeypatch):
    store, game, clock, uploader = _setup(tmp_path, FakeIA(), monkeypatch, creds=False)
    version = store.versions(game.game_id)[0]
    assert uploader.enqueue(version.id) is False
    assert store.all_ia_uploads() == []
    uploader.drain()
    uploader.flush()
    monkeypatch.setenv("IA_ACCESS", ACCESS)
    monkeypatch.setenv("IA_SECRET", SECRET)
    later = store.insert_version(
        game_id=game.game_id, url=game.book_url, fetched_utc="2026-11-19T04:00:00Z",
        sha256="b" * 64, kind="final", path="/tmp/later.pdf", source="live",
    )
    assert uploader.enqueue(later.id) is False
    assert uploader.enqueue(version.id) is True


def test_failed_put_is_retried_with_backoff_without_duplicates(tmp_path, monkeypatch):
    fake = FakeIA(fail_puts=1)
    store, game, clock, uploader = _setup(tmp_path, fake, monkeypatch)
    uploader.enqueue(store.versions(game.game_id)[0].id)
    job = _run(uploader, store)
    assert job.status == "pending" and job.attempts == 1
    assert job.last_error == "s3 status 503: slow down"
    assert job.next_try_utc == "2026-11-19T03:12:11Z"
    uploader.drain()
    assert len(fake.puts) == 1, "must wait for the backoff"
    clock.advance(31)
    assert _run(uploader, store).status == "verified"
    assert len([p for p in fake.puts if p.url.path.endswith(".pdf")]) == 2  # one failed, one stored
    assert list(fake.items[ITEM]).count(NAME) == 1


def test_upload_waits_for_the_listing_then_verifies(tmp_path, monkeypatch):
    fake = FakeIA(listing_lag=1)
    store, game, clock, uploader = _setup(tmp_path, fake, monkeypatch)
    uploader.enqueue(store.versions(game.game_id)[0].id)
    job = _run(uploader, store)
    assert job.status == "uploaded" and job.ia_file_url is None
    puts = len(fake.puts)
    clock.advance(31)
    fake.publish()
    assert _run(uploader, store).status == "verified"
    assert len(fake.puts) == puts


def test_a_different_file_under_the_same_name_is_not_overwritten(tmp_path, monkeypatch):
    fake = FakeIA()
    store, game, clock, uploader = _setup(tmp_path, fake, monkeypatch)
    fake.items[ITEM] = {NAME: b"%PDF other"}
    fake.publish()
    uploader.enqueue(store.versions(game.game_id)[0].id)
    job = _run(uploader, store)
    assert job.status == "pending" and "different file" in job.last_error
    assert fake.puts == []


def test_a_slow_upload_does_not_block_the_caller(tmp_path, monkeypatch):
    fake = FakeIA()
    fake.gate = threading.Event()
    store, game, clock, uploader = _setup(tmp_path, fake, monkeypatch)
    uploader.enqueue(store.versions(game.game_id)[0].id)
    uploader.drain()
    assert uploader.pending()
    assert store.all_ia_uploads()[0].status == "pending"
    fake.gate.set()
    uploader.flush(timedelta(seconds=5))
    assert store.all_ia_uploads()[0].status == "verified"
    uploader.close()


def test_upload_gives_up_after_a_day(tmp_path, monkeypatch):
    fake = FakeIA(fail_puts=100)
    store, game, clock, uploader = _setup(tmp_path, fake, monkeypatch)
    uploader.enqueue(store.versions(game.game_id)[0].id)
    _run(uploader, store)
    clock.advance(25 * 3600)
    job = _run(uploader, store)
    assert job.status == "failed"
    assert job.last_error.startswith("gave up after 24h; last: s3 status 503: slow down")


def test_ingest_queues_only_live_first_finals_and_manifest_records_the_copy(tmp_path, monkeypatch):
    fake = FakeIA()
    monkeypatch.setenv("IA_ACCESS", ACCESS)
    monkeypatch.setenv("IA_SECRET", SECRET)
    store = Store(tmp_path)
    game = Game(
        game_id="0022600258", date_et="2026-11-18", away="MEM", home="CLE", slug="s",
        book_url=book_url(datetime(2026, 11, 18).date(), "MEM", "CLE"),
        tip_utc=datetime(2026, 11, 19, tzinfo=timezone.utc),
    )
    store.save_game(game)
    clock = Clock()
    uploader = IAUploader(store, httpx.Client(transport=httpx.MockTransport(fake)), clock)
    ingest_bytes(store, game, PDF, url=game.book_url, fetched_at=WHEN, source="wayback",
                 last_modified=None, etag=None, size=None, ia=uploader)
    assert store.all_ia_uploads() == []
    store.conn.execute("DELETE FROM versions")
    store.conn.commit()
    ingest_bytes(store, game, PDF, url=game.book_url, fetched_at=WHEN, source="live",
                 last_modified=None, etag=None, size=None, ia=uploader)
    assert [u.status for u in store.all_ia_uploads()] == ["pending"]
    write_manifests(store)
    record = json.loads((tmp_path / "20261118" / "MEMCLE" / "manifest.json").read_text())["versions"][0]
    assert record["ia_status"] == "pending" and record["ia_file_url"] is None
    _run(uploader, store)
    write_manifests(store)
    record = json.loads((tmp_path / "20261118" / "MEMCLE" / "manifest.json").read_text())["versions"][0]
    assert record["ia_status"] == "verified"
    assert record["ia_file_url"] == f"https://archive.org/download/{ITEM}/{NAME}"
    assert record["ia_item_url"] == f"https://archive.org/details/{ITEM}"
    assert record["ia_uploaded_utc"] == "2026-11-19T03:11:41Z"


def test_cli_ia_upload_backfills_a_stored_game(tmp_path, monkeypatch, capsys):
    fake = FakeIA()
    store, game, clock, _uploader = _setup(tmp_path, fake, monkeypatch)
    store.close()
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr("gbwatch.cli.make_client", lambda: httpx.Client(transport=httpx.MockTransport(fake)))
    code = main(["ia-upload", "--game", "MEMCLE", "--date", "20261118", "--wait-seconds", "5"])
    out = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert code == 0
    assert out[0]["status"] == "verified" and out[0]["ia_file_url"].endswith(NAME)
    assert main(["ia-upload", "--wait-seconds", "0"]) == 0
    assert len([p for p in fake.puts if p.url.path.endswith(".pdf")]) == 1


def test_s3_error_body_is_kept_one_line_short_and_without_keys(tmp_path, monkeypatch, caplog):
    caplog.set_level("INFO")
    body = "<Error>\n<Code>BadRequest</Code>\n<Message>" + ACCESS + " " + "x" * 600 + "</Message>\n</Error>"

    class Bad(FakeIA):
        def __call__(self, request):
            if request.url.host == "s3.us.archive.org":
                return httpx.Response(400, text=body)
            return super().__call__(request)

    store, game, clock, uploader = _setup(tmp_path, Bad(), monkeypatch)
    uploader.enqueue(store.versions(game.game_id)[0].id)
    job = _run(uploader, store)
    assert job.last_error.startswith("s3 status 400: <Error> <Code>BadRequest</Code>")
    assert "\n" not in job.last_error and ACCESS not in job.last_error and SECRET not in job.last_error
    assert len(job.last_error) <= len("s3 status 400: ") + 300
    assert "BadRequest" in caplog.text and ACCESS not in caplog.text


def test_repeated_identical_failures_are_logged_once(tmp_path, monkeypatch, caplog):
    caplog.set_level("WARNING")
    store, game, clock, uploader = _setup(tmp_path, FakeIA(fail_puts=100), monkeypatch)
    uploader.enqueue(store.versions(game.game_id)[0].id)
    for _ in range(4):
        _run(uploader, store)
        clock.advance(700)
    assert store.all_ia_uploads()[0].attempts >= 3
    assert caplog.text.count("archive.org upload failed") == 1


def test_give_up_without_a_prior_error_keeps_the_plain_reason(tmp_path, monkeypatch):
    store, game, clock, uploader = _setup(tmp_path, FakeIA(), monkeypatch)
    uploader.enqueue(store.versions(game.game_id)[0].id)
    clock.advance(25 * 3600)
    assert _run(uploader, store).last_error == "gave up after 24h"


def test_cli_retry_failed_requeues_and_uploads_a_failed_book(tmp_path, monkeypatch, capsys):
    fake = FakeIA()
    store, game, clock, uploader = _setup(tmp_path, fake, monkeypatch)
    uploader.enqueue(store.versions(game.game_id)[0].id)
    row = store.all_ia_uploads()[0]
    store.update_ia(row.id, status="failed", attempts=19, last_error="gave up after 24h; last: s3 status 400: boom")
    store.close()
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr("gbwatch.cli.make_client", lambda: httpx.Client(transport=httpx.MockTransport(fake)))

    assert main(["ia-upload", "--wait-seconds", "0"]) == 1  # failed books are left alone by default
    assert fake.puts == []
    assert json.loads(capsys.readouterr().out.splitlines()[0])["status"] == "failed"

    assert main(["ia-upload", "--retry-failed", "--date", "20261201", "--wait-seconds", "0"]) == 0
    assert fake.puts == [], "the date filter must apply"
    assert capsys.readouterr().out == ""

    assert main(["ia-upload", "--retry-failed", "--game", "memcle", "--wait-seconds", "5"]) == 0
    out = json.loads(capsys.readouterr().out.splitlines()[0])
    assert out["status"] == "verified" and out["ia_file_url"].endswith(NAME) and out["last_error"] is None
    assert len([p for p in fake.puts if p.url.path.endswith(".pdf")]) == 1


def test_retry_failed_leaves_verified_books_alone(tmp_path, monkeypatch, capsys):
    fake = FakeIA()
    store, game, clock, uploader = _setup(tmp_path, fake, monkeypatch)
    uploader.enqueue(store.versions(game.game_id)[0].id)
    assert _run(uploader, store).status == "verified"
    store.close()
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr("gbwatch.cli.make_client", lambda: httpx.Client(transport=httpx.MockTransport(fake)))
    assert main(["ia-upload", "--retry-failed", "--wait-seconds", "0"]) == 0
    assert len([p for p in fake.puts if p.url.path.endswith(".pdf")]) == 1
