from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from gbwatch.models import Game
from gbwatch.schedule import book_url
from gbwatch.store import Store
from gbwatch.watcher import Watcher, book_interval, box_interval, state_for

FIXTURES = Path(__file__).resolve().parent / "fixtures"
TIP = datetime(2026, 11, 19, 0, 0, tzinfo=timezone.utc)
BOX = """
<script id="__NEXT_DATA__" type="application/json">{"props":{"pageProps":{"game":{
  "gameId":"0022600258","gameStatus":3,"gameStatusText":"Final",
  "gameTimeUTC":"2026-11-19T00:00:00Z","gameEt":"2026-11-18T19:00:00Z",
  "awayTeam":{"teamTricode":"MEM"},"homeTeam":{"teamTricode":"CLE"}
}}}}</script>
"""


class Clock:
    def __init__(self, now):
        self._now = now

    def now(self):
        return self._now

    def advance(self, seconds):
        self._now += timedelta(seconds=seconds)


def _game():
    return Game(
        game_id="0022600258",
        date_et="2026-11-18",
        away="MEM",
        home="CLE",
        slug="mem-vs-cle-0022600258",
        book_url=book_url(datetime(2026, 11, 18).date(), "MEM", "CLE"),
        tip_utc=TIP,
        state="LIVE",
        game_status=2,
        game_status_text="Q3 5:00",
    )


def test_intervals_and_postponed_done():
    final = TIP + timedelta(hours=2)
    assert state_for(TIP - timedelta(minutes=11), TIP, None) == "SCHEDULED"
    assert state_for(TIP - timedelta(minutes=10), TIP, None) == "LIVE"
    assert state_for(final, TIP, final) == "FINAL_SEEN"
    assert book_interval(final, TIP, final) == timedelta(seconds=30)
    assert state_for(final + timedelta(minutes=30), TIP, final) == "WATCH_BOOK"
    assert book_interval(final + timedelta(minutes=30), TIP, final) == timedelta(seconds=30)
    assert book_interval(final + timedelta(hours=3), TIP, final) == timedelta(seconds=30)
    assert state_for(final + timedelta(hours=12), TIP, final) == "DONE"
    assert book_interval(final + timedelta(hours=12), TIP, final) is None
    assert state_for(TIP + timedelta(hours=6), TIP, None) == "DONE"
    assert book_interval(TIP - timedelta(seconds=1), TIP, None) is None
    assert book_interval(TIP, TIP, None) is None
    assert box_interval(TIP, TIP, None) == timedelta(minutes=10)
    assert book_interval(TIP + timedelta(minutes=105), TIP, None) == timedelta(seconds=60)
    assert box_interval(TIP + timedelta(minutes=105), TIP, None) == timedelta(seconds=60)
    assert book_interval(TIP + timedelta(minutes=90), TIP, None, period=4) == timedelta(seconds=60)
    # Listed tip is stale: still pre-game half an hour later, so tip+105 does not open the book.
    assert book_interval(TIP + timedelta(minutes=110), TIP, None, status=1, status_text="10:30 pm ET") is None
    # Final before tip+105 jumps straight to the fast book poll.
    assert book_interval(TIP + timedelta(minutes=40), TIP, TIP + timedelta(minutes=40)) == timedelta(seconds=30)


def test_quiet_window_skips_the_book_until_tip_plus_105(tmp_path, monkeypatch):
    monkeypatch.delenv("IA_ACCESS", raising=False)
    monkeypatch.delenv("IA_SECRET", raising=False)
    books = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "box-score" in url:
            return httpx.Response(200, text=BOX.replace('"gameStatus":3', '"gameStatus":2').replace("Final", "Q2 8:00"))
        books.append(request.method)
        return httpx.Response(404)

    store = Store(tmp_path)
    store.save_game(_game())
    clock = Clock(TIP + timedelta(minutes=20))
    watcher = Watcher(store, httpx.Client(transport=httpx.MockTransport(handler)), clock, sleeper=lambda _s: None)
    watcher.tick(clock.now())
    assert books == []
    clock.advance(10 * 60)
    watcher.tick(clock.now())
    assert books == []

    clock = Clock(TIP + timedelta(minutes=105))
    watcher2 = Watcher(store, httpx.Client(transport=httpx.MockTransport(handler)), clock, sleeper=lambda _s: None)
    watcher2.tick(clock.now())
    assert "HEAD" in books


def test_quarter_four_opens_the_book_early(tmp_path, monkeypatch):
    monkeypatch.delenv("IA_ACCESS", raising=False)
    books = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "box-score" in str(request.url):
            return httpx.Response(
                200,
                text=BOX.replace('"gameStatus":3', '"gameStatus":2,"period":4').replace("Final", "Q4 6:00"),
            )
        books.append(request.method)
        return httpx.Response(404)

    store = Store(tmp_path)
    game = _game()
    game.game_status_text = "Q4 6:00"
    game.period = 4
    store.save_game(game)
    clock = Clock(TIP + timedelta(minutes=90))
    Watcher(store, httpx.Client(transport=httpx.MockTransport(handler)), clock, sleeper=lambda _s: None).tick(clock.now())
    assert books == ["HEAD"]


def test_sequence_saves_first_final_then_stops(tmp_path, monkeypatch):
    monkeypatch.delenv("IA_ACCESS", raising=False)
    monkeypatch.delenv("IA_SECRET", raising=False)
    partial = (FIXTURES / "MEMCLE_1Q_partial.pdf").read_bytes()
    final = (FIXTURES / "MEMCLE_final.pdf").read_bytes()
    script = [
        {"status": 404},
        {"status": 200, "etag": "partial", "lm": "t1", "body": partial},
        {"status": 200, "etag": "final", "lm": "t2", "body": final},
        {"status": 200, "etag": "corrected", "lm": "t3", "body": final + b"\n%later\n"},
    ]
    calls = {"head": 0, "get": 0, "urls": []}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "box-score" in url:
            assert request.headers["user-agent"].startswith("Mozilla/5.0")
            return httpx.Response(200, text=BOX)
        if "statsdmz.nba.com" in url:
            assert "t=" in url
            calls["urls"].append(request.method)
            if request.method == "HEAD":
                spec = script[min(calls["head"], len(script) - 1)]
                calls["head"] += 1
                if spec["status"] == 404:
                    return httpx.Response(404)
                return httpx.Response(
                    200,
                    headers={
                        "ETag": spec["etag"],
                        "Last-Modified": spec["lm"],
                        "Content-Length": str(len(spec["body"])),
                    },
                )
            spec = script[calls["head"] - 1]
            calls["get"] += 1
            return httpx.Response(200, content=spec["body"])
        return httpx.Response(500)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    store = Store(tmp_path)
    store.save_game(_game())
    clock = Clock(datetime(2026, 11, 19, 1, 0, tzinfo=timezone.utc))
    watcher = Watcher(store, client, clock, sleeper=lambda _s: None)

    watcher.tick(clock.now())
    assert store.versions("0022600258") == []

    clock.advance(30)
    watcher.tick(clock.now())
    partial_rows = store.versions("0022600258")
    assert [row.kind for row in partial_rows] == ["in_game"]
    # The box score already said Final, so this partial is kept as evidence.
    assert partial_rows[0].path.endswith(".pdf")
    assert Path(partial_rows[0].path).is_file()

    clock.advance(30)
    watcher.tick(clock.now())
    versions = store.versions("0022600258")
    assert [row.kind for row in versions] == ["in_game", "final"]
    assert versions[1].path.endswith(".pdf")
    assert Path(versions[1].path).is_file()
    alerts = store.unread_alerts(0)
    assert [alert["type"] for alert in alerts] == ["first_final"]
    assert alerts[0]["matchup"] == "MEM@CLE"
    assert alerts[0]["sha256"] == versions[1].sha256
    assert store.get_game("0022600258").state == "DONE"
    gets_after_final = calls["get"]

    # A later book must not be fetched or alerted. Restart stays stopped.
    clock.advance(30)
    watcher.tick(clock.now())
    store.close()
    store2 = Store(tmp_path)
    watcher2 = Watcher(store2, client, clock, sleeper=lambda _s: None)
    clock.advance(30)
    watcher2.tick(clock.now())
    assert calls["get"] == gets_after_final
    assert [row.kind for row in store2.versions("0022600258")] == ["in_game", "final"]
    assert [alert["type"] for alert in store2.unread_alerts(0)] == ["first_final"]
    assert store2.get_game("0022600258").state == "DONE"
    assert (tmp_path / "alerts.jsonl").read_text().count("\n") == 1


def test_reparse_failure_does_not_mark_the_game_done(tmp_path, monkeypatch):
    """Classification says final, then the ingest re-parse raises."""
    monkeypatch.delenv("IA_ACCESS", raising=False)
    monkeypatch.delenv("IA_SECRET", raising=False)
    final = (FIXTURES / "MEMCLE_final.pdf").read_bytes()
    calls = {"n": 0}

    def parse(path):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("reparse failed")
        from gbwatch.classify import parse_pdf

        return parse_pdf(path)

    headers = {"ETag": "final", "Last-Modified": "t", "Content-Length": str(len(final))}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers=headers)
        return httpx.Response(200, headers=headers, content=final)

    store = Store(tmp_path)
    game = _game()
    game.game_status = 3
    game.game_status_text = "Final"
    game.final_seen_utc = datetime(2026, 11, 19, 2, 40, tzinfo=timezone.utc)
    game.state = "FINAL_SEEN"
    store.save_game(game)
    clock = Clock(datetime(2026, 11, 19, 2, 45, tzinfo=timezone.utc))
    watcher = Watcher(
        store,
        httpx.Client(transport=httpx.MockTransport(handler)),
        clock,
        sleeper=lambda _s: None,
        parse_pdf=parse,
    )
    watcher.tick(clock.now())
    assert store.get_game(game.game_id).state != "DONE"
    saved = store.versions(game.game_id)[0]
    assert saved.kind == "unknown"
    assert store.unread_alerts(0) == []

    clock.advance(30)
    watcher.tick(clock.now())
    assert store.versions(game.game_id)[0].kind == "final"
    assert store.get_game(game.game_id).state == "DONE"
    assert store.unread_alerts(0)[0]["type"] == "first_final"


def test_postponed_game_stops_without_requests(tmp_path):
    def handler(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("no HTTP for a game already past tip+6h")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    store = Store(tmp_path)
    game = _game()
    store.save_game(game)
    clock = Clock(TIP + timedelta(hours=6, seconds=1))
    Watcher(store, client, clock, sleeper=lambda _s: None).tick(clock.now())
    assert store.get_game(game.game_id).state == "DONE"


def test_due_games_are_fetched_concurrently_in_one_tick(tmp_path):
    import threading

    # Every box request waits for the other game's. A sequential tick would time out.
    barrier = threading.Barrier(2, timeout=5)
    threads = set()

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "box-score" in url:
            threads.add(threading.get_ident())
            barrier.wait()
            return httpx.Response(200, text=BOX)
        return httpx.Response(404)

    store = Store(tmp_path)
    first = _game()
    second = _game()
    second.game_id = "0022600259"
    second.away, second.home = "MIL", "MIA"
    second.slug = "mil-vs-mia-0022600259"
    second.book_url = book_url(datetime(2026, 11, 18).date(), "MIL", "MIA")
    store.save_game(first)
    store.save_game(second)
    clock = Clock(TIP + timedelta(minutes=20))
    watcher = Watcher(store, httpx.Client(transport=httpx.MockTransport(handler)), clock, sleeper=lambda _s: None)
    watcher.tick(clock.now())

    assert len(threads) == 2
    assert not barrier.broken
    for game_id in (first.game_id, second.game_id):
        saved = store.get_game(game_id)
        # Both results applied (the fake box says Final), SQLite written from the main thread.
        assert saved.game_status == 3
        assert saved.next_box_poll_utc is None or saved.next_box_poll_utc >= clock.now()
    assert watcher._fail == {}


def test_one_failing_game_does_not_block_or_fail_the_others(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "box-score" in url and "0022600259" in url:
            return httpx.Response(500)
        if "box-score" in url:
            return httpx.Response(200, text=BOX)
        return httpx.Response(404)

    store = Store(tmp_path)
    good = _game()
    bad = _game()
    bad.game_id = "0022600259"
    bad.slug = "mil-vs-mia-0022600259"
    store.save_game(good)
    store.save_game(bad)
    clock = Clock(TIP + timedelta(minutes=20))
    watcher = Watcher(store, httpx.Client(transport=httpx.MockTransport(handler)), clock, sleeper=lambda _s: None)
    watcher.tick(clock.now())
    assert store.get_game(good.game_id).game_status == 3
    assert store.get_game(bad.game_id).game_status == 2
    assert store.get_game(bad.game_id).next_box_poll_utc is not None
    assert (bad.game_id, "box") in watcher._fail
    assert (good.game_id, "box") not in watcher._fail
