import json
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gbwatch.ingest import ingest_bytes
from gbwatch.livepublish import LivePublisher, snapshot_data
from gbwatch.models import Game
from gbwatch.persist import publish_data, restore_data, write_manifests
from gbwatch.schedule import book_url
from gbwatch.store import Store

FIXTURES = Path(__file__).resolve().parent / "fixtures"
PDF = (FIXTURES / "MEMCLE_final.pdf").read_bytes()
T0 = datetime(2026, 11, 19, 3, 11, 41, tzinfo=timezone.utc)


def _game() -> Game:
    return Game(
        game_id="0022600258", date_et="2026-11-18", away="MEM", home="CLE", slug="s",
        book_url=book_url(datetime(2026, 11, 18).date(), "MEM", "CLE"),
        tip_utc=datetime(2026, 11, 19, tzinfo=timezone.utc), state="FINAL_SEEN",
        game_status=3, game_status_text="Final",
    )


def _store_with_book(data: Path) -> Store:
    store = Store(data)
    game = _game()
    store.save_game(game)
    ingest_bytes(store, game, PDF, url=game.book_url, fetched_at=T0, source="live",
                 last_modified=None, etag=None, size=None, now=T0)
    return store


def _git_repo(tmp_path: Path):
    repo, bare = tmp_path / "repo", tmp_path / "bare.git"
    repo.mkdir()
    for args in (["init", "-b", "main"], ["config", "user.email", "t@example.com"],
                 ["config", "user.name", "T"], ["config", "commit.gpgsign", "false"]):
        subprocess.check_call(["git", *args], cwd=repo)
    (repo / "README.md").write_text("code\n")
    subprocess.check_call(["git", "add", "."], cwd=repo)
    subprocess.check_call(["git", "commit", "-qm", "init"], cwd=repo)
    subprocess.check_call(["git", "init", "-q", "--bare", str(bare)])
    subprocess.check_call(["git", "remote", "add", "origin", str(bare)], cwd=repo)
    return repo, bare


def test_snapshot_is_consistent_and_leaves_the_source_alone(tmp_path):
    data, snap = tmp_path / "data", tmp_path / "snap"
    store = _store_with_book(data)
    write_manifests(store)
    (data / ".restore-ok").write_text("ok\n")
    snapshot_data(data, snap)
    assert not (snap / ".restore-ok").exists()
    pdfs = list(snap.rglob("*.pdf"))
    assert len(pdfs) == 1 and pdfs[0].read_bytes() == PDF
    copy = Store(snap)
    assert [v.kind for v in copy.all_versions()] == ["final"]
    copy.close()
    # A manifest rewritten in the live tree must not change the snapshot.
    manifest = next(snap.rglob("manifest.json"))
    before = manifest.read_text()
    next(data.rglob("manifest.json")).write_text("{}")
    assert manifest.read_text() == before


def test_publishes_after_the_debounce_and_batches_changes(tmp_path):
    store = _store_with_book(tmp_path / "data")
    calls = []
    publisher = LivePublisher(
        tmp_path / "repo", tmp_path / "data", debounce=timedelta(seconds=60),
        publish=lambda repo, snap: calls.append(sorted(p.name for p in snap.rglob("manifest.json"))) or True,
    )
    publisher.poll(store, T0)  # first call records the starting state
    assert calls == []
    # A new first final arrives, then a Wayback job a few seconds later.
    store.conn.execute("DELETE FROM versions")
    store.conn.commit()
    game = _game()
    ingest_bytes(store, game, PDF, url=game.book_url, fetched_at=T0, source="live",
                 last_modified=None, etag=None, size=None, now=T0)
    publisher.poll(store, T0 + timedelta(seconds=10))
    store.enqueue_wayback(store.versions(game.game_id)[0].id, game.book_url, created_at=T0)
    publisher.poll(store, T0 + timedelta(seconds=40))
    publisher.close()
    assert calls == []
    publisher.poll(store, T0 + timedelta(seconds=75))
    publisher.close()
    assert calls == [["manifest.json"]], "one batched publish with the manifests written"
    publisher.poll(store, T0 + timedelta(minutes=10))
    publisher.close()
    assert len(calls) == 1, "nothing changed, nothing to publish"


def test_failure_is_logged_retried_later_and_never_raises(tmp_path, caplog):
    store = _store_with_book(tmp_path / "data")
    attempts = []

    def flaky(repo, snap):
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("git push failed: https://x-access-token:SECRETTOKEN123@github.com denied")
        return True

    publisher = LivePublisher(tmp_path / "repo", tmp_path / "data", debounce=timedelta(seconds=0), publish=flaky)
    publisher.poll(store, T0)
    store.conn.execute("UPDATE games SET state = 'DONE'")
    store.conn.commit()
    caplog.set_level("WARNING")
    publisher.poll(store, T0 + timedelta(seconds=1))
    publisher.close()
    publisher.poll(store, T0 + timedelta(seconds=2))
    assert len(attempts) == 1, "backs off after a failure"
    publisher.poll(store, T0 + timedelta(minutes=3))
    publisher.close()
    publisher.poll(store, T0 + timedelta(minutes=3, seconds=1))
    assert len(attempts) == 2 and publisher.published_count == 1
    assert "SECRETTOKEN123" not in caplog.text


def test_enabled_only_after_restore_and_can_be_turned_off(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    assert LivePublisher.for_data_dir(tmp_path, data) is None
    (data / ".restore-ok").write_text("ok\n")
    assert LivePublisher.for_data_dir(tmp_path, data) is not None
    monkeypatch.setenv("GBWATCH_LIVE_PUBLISH", "0")
    assert LivePublisher.for_data_dir(tmp_path, data) is None


def test_live_publish_reaches_the_branch_and_the_end_of_shift_publish_still_works(tmp_path):
    repo, bare = _git_repo(tmp_path)
    data = tmp_path / "data"
    store = Store(data)
    (data / ".restore-ok").write_text("ok\n")
    publisher = LivePublisher(repo, data, debounce=timedelta(seconds=0))
    publisher.poll(store, T0)
    game = _game()
    store.save_game(game)
    ingest_bytes(store, game, PDF, url=game.book_url, fetched_at=T0, source="live",
                 last_modified=None, etag=None, size=None, now=T0)
    publisher.poll(store, T0 + timedelta(seconds=1))
    publisher.close()
    # While the shift is still running, a reader of the branch already sees the first final.
    seen = tmp_path / "seen"
    assert restore_data(tmp_path / "repo", seen) is True
    manifest = json.loads((seen / "20261118" / "MEMCLE" / "manifest.json").read_text())
    assert manifest["versions"][0]["first_final"] is True
    assert not (seen / ".restore-ok").read_text().startswith("missing")
    # More captures, a second live publish, then the end-of-shift publish: fast-forwards only.
    publisher.poll(store, T0 + timedelta(seconds=2))
    store.conn.execute("UPDATE games SET state = 'DONE'")
    store.conn.commit()
    publisher.poll(store, T0 + timedelta(seconds=3))
    publisher.close()
    write_manifests(store)
    publish_data(repo, data)
    log = subprocess.check_output(["git", "--git-dir", str(bare), "log", "--format=%H %P", "gamebooks"], text=True).split("\n")
    commits = [line.split() for line in log if line]
    assert len(commits) >= 2
    for child, *parents in commits[:-1]:
        assert parents, "linear history, nothing was force-pushed over"
    store.close()
