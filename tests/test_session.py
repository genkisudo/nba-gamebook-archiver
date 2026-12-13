"""Bounded Actions shifts: when a run has work, when it waits, and when it resumes."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from gbwatch.cli import main
from gbwatch.config import Config
from gbwatch.models import Game
from gbwatch.schedule import book_url
from gbwatch.session import (
    DEFAULT_BUDGET,
    POLL_LEAD,
    WAYBACK_IDLE_WINDOW,
    actionable_at,
    is_actionable,
    needs_this_run,
    run_session,
    settle_expired,
)
from gbwatch.store import Store

FIXTURES = Path(__file__).resolve().parent / "fixtures"
ROOT = Path(__file__).resolve().parent.parent
PDF = (FIXTURES / "MEMCLE_final.pdf").read_bytes()
TIP = datetime(2026, 11, 19, 0, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self, now):
        self._now = now

    def now(self):
        return self._now

    def advance(self, seconds):
        self._now += timedelta(seconds=seconds)


def _game(**overrides) -> Game:
    game = Game(
        game_id="0022600258",
        date_et="2026-11-18",
        away="MEM",
        home="CLE",
        slug="mem-vs-cle-0022600258",
        book_url=book_url(datetime(2026, 11, 18).date(), "MEM", "CLE"),
        tip_utc=TIP,
        state="SCHEDULED",
        game_status=1,
        game_status_text="7:00 pm ET",
    )
    for key, value in overrides.items():
        setattr(game, key, value)
    return game


def _offline(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(500, text="offline")


def test_window_opens_at_the_lead_quarter_four_or_final():
    now = TIP - timedelta(hours=3)
    scheduled = _game(tip_utc=TIP)
    assert actionable_at(scheduled) == TIP - POLL_LEAD
    assert not is_actionable(scheduled, now)
    assert not needs_this_run(scheduled, now, TIP - POLL_LEAD - timedelta(seconds=1))
    assert needs_this_run(scheduled, now, TIP - POLL_LEAD)

    early = _game(tip_utc=TIP, period=4, game_status=2, game_status_text="Q4 6:00")
    assert is_actionable(early, TIP + timedelta(minutes=90))
    overtime = _game(tip_utc=TIP, game_status=2, game_status_text="OT 1:00")
    assert is_actionable(overtime, TIP + timedelta(minutes=90))

    final = _game(
        tip_utc=TIP,
        game_status=3,
        game_status_text="Final",
        final_seen_utc=TIP + timedelta(minutes=40),
        state="FINAL_SEEN",
    )
    assert is_actionable(final, TIP + timedelta(minutes=40))
    assert needs_this_run(final, TIP + timedelta(minutes=40), TIP + timedelta(hours=2))
    done = _game(state="DONE")
    assert not needs_this_run(done, now, now + timedelta(hours=5))


def test_settle_expired_drops_only_games_the_daemon_would_drop(tmp_path):
    store = Store(tmp_path)
    now = TIP + timedelta(hours=8)
    stale = _game(state="LIVE")
    store.save_game(stale)
    fresh = _game(
        game_id="0022600999",
        away="BOS",
        home="LAL",
        state="FINAL_SEEN",
        final_seen_utc=now - timedelta(hours=1),
        game_status=3,
        game_status_text="Final",
    )
    store.save_game(fresh)
    settle_expired(store, now)
    assert store.get_game(stale.game_id).state == "DONE"
    assert store.get_game(fresh.game_id).state == "FINAL_SEEN"
    fresh.final_seen_utc = now - timedelta(hours=12)
    store.save_game(fresh)
    settle_expired(store, now)
    assert store.get_game(fresh.game_id).state == "DONE"


def test_discovered_final_without_an_end_time_lasts_twelve_hours(tmp_path):
    """Already final at discovery, and the box score has no actualEndTimeUTC.

    The daemon keeps that game for 12h after discovery. Dropping it at tip + 6h
    ends the shift while the watcher would still be polling the book.
    """
    discovered = TIP + timedelta(hours=5)
    game = _game(
        state="FINAL_SEEN",
        game_status=3,
        game_status_text="Final",
        final_seen_utc=None,
        final_end_utc=None,
        final_discovered_utc=discovered,
    )
    # Past tip + 6h, still inside 12h of discovery.
    now = TIP + timedelta(hours=7)
    assert needs_this_run(game, now, now + timedelta(hours=1))
    store = Store(tmp_path)
    store.save_game(game)
    settle_expired(store, now)
    assert store.get_game(game.game_id).state == "FINAL_SEEN"
    later = discovered + timedelta(hours=12)
    assert not needs_this_run(game, later, later + timedelta(hours=1))
    settle_expired(store, later)
    assert store.get_game(game.game_id).state == "DONE"


def test_shift_with_nothing_in_budget_exits_without_waiting(tmp_path, monkeypatch):
    monkeypatch.delenv("IA_ACCESS", raising=False)
    monkeypatch.delenv("IA_SECRET", raising=False)
    now = datetime(2026, 11, 20, 15, 0, tzinfo=timezone.utc)
    store = Store(tmp_path)
    # Quiet window is 23:45 UTC, after a five-hour shift that starts at 15:00.
    store.save_game(_game(tip_utc=datetime(2026, 11, 21, 0, 0, tzinfo=timezone.utc), state="SCHEDULED"))
    store.close()
    slept = []
    clock = Clock(now)
    outcome = run_session(
        Config(data_dir=tmp_path, game_filter="all"),
        client=httpx.Client(transport=httpx.MockTransport(_offline)),
        clock=clock,
        sleep=lambda seconds: slept.append(seconds),
        deadline=now + DEFAULT_BUDGET,
    )
    assert outcome == "idle"
    assert slept == []


def test_shift_sleeps_through_a_long_gap_when_the_game_opens_inside_the_budget(tmp_path, monkeypatch):
    monkeypatch.delenv("IA_ACCESS", raising=False)
    monkeypatch.delenv("IA_SECRET", raising=False)
    now = datetime(2026, 11, 20, 19, 0, tzinfo=timezone.utc)
    store = Store(tmp_path)
    store.save_game(_game(tip_utc=now + timedelta(hours=4), state="SCHEDULED"))
    store.close()
    clock = Clock(now)
    outcome = run_session(
        Config(data_dir=tmp_path, game_filter="all"),
        client=httpx.Client(transport=httpx.MockTransport(_offline)),
        clock=clock,
        sleep=lambda seconds: clock.advance(seconds),
        deadline=now + DEFAULT_BUDGET,
        max_ticks=10,
    )
    assert outcome == "ticks"
    assert clock.now() > now


def test_shift_waits_until_the_lead_without_polling_the_book(tmp_path, monkeypatch):
    monkeypatch.delenv("IA_ACCESS", raising=False)
    monkeypatch.delenv("IA_SECRET", raising=False)
    now = datetime(2026, 11, 20, 18, 0, tzinfo=timezone.utc)
    books = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "statsdmz" in str(request.url):
            books.append(request.method)
        return httpx.Response(500, text="offline")

    store = Store(tmp_path)
    store.save_game(_game(tip_utc=now + timedelta(minutes=40), state="SCHEDULED"))
    store.close()
    clock = Clock(now)

    def sleep(seconds):
        clock.advance(seconds)

    outcome = run_session(
        Config(data_dir=tmp_path, game_filter="all"),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        clock=clock,
        sleep=sleep,
        deadline=now + timedelta(hours=3),
        max_ticks=3,
    )
    assert outcome == "ticks"
    assert books == []
    assert clock.now() == now + timedelta(minutes=3)


def test_book_stays_quiet_until_tip_plus_105_then_polls(tmp_path, monkeypatch):
    monkeypatch.delenv("IA_ACCESS", raising=False)
    monkeypatch.delenv("IA_SECRET", raising=False)
    books = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "statsdmz" in str(request.url):
            books.append(request.method)
            return httpx.Response(404)
        return httpx.Response(500, text="offline")

    store = Store(tmp_path)
    store.save_game(_game(state="LIVE", game_status=2, game_status_text="Q3 5:00"))
    store.close()
    client = httpx.Client(transport=httpx.MockTransport(handler))
    early = Clock(TIP + timedelta(minutes=104))
    assert (
        run_session(
            Config(data_dir=tmp_path, game_filter="all"),
            client=client,
            clock=early,
            sleep=lambda _seconds: None,
            deadline=early.now() + timedelta(hours=1),
            max_ticks=1,
        )
        == "ticks"
    )
    assert books == []
    later = Clock(TIP + timedelta(minutes=105))
    run_session(
        Config(data_dir=tmp_path, game_filter="all"),
        client=client,
        clock=later,
        sleep=lambda _seconds: None,
        deadline=later.now() + timedelta(hours=1),
        max_ticks=1,
    )
    assert books == ["HEAD"]


def test_budget_exit_resumes_and_keeps_only_the_first_final(tmp_path, monkeypatch):
    monkeypatch.delenv("IA_ACCESS", raising=False)
    monkeypatch.delenv("IA_SECRET", raising=False)
    phase = {"pdf": False}
    gets = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "statsdmz" not in url:
            return httpx.Response(500, text="offline")
        if request.method == "GET":
            gets.append(url)
            if not phase["pdf"]:
                return httpx.Response(404)
            return httpx.Response(
                200,
                content=PDF,
                headers={"ETag": '"final"', "Last-Modified": "Thu, 19 Nov 2026 02:10:00 GMT"},
            )
        if not phase["pdf"]:
            return httpx.Response(404)
        return httpx.Response(
            200,
            headers={
                "ETag": '"final"',
                "Last-Modified": "Thu, 19 Nov 2026 02:10:00 GMT",
                "Content-Length": str(len(PDF)),
            },
        )

    start = datetime(2026, 11, 19, 2, 0, tzinfo=timezone.utc)
    store = Store(tmp_path)
    store.save_game(
        _game(
            state="FINAL_SEEN",
            game_status=3,
            game_status_text="Final",
            final_seen_utc=start,
        )
    )
    store.close()
    clock = Clock(start)
    client = httpx.Client(transport=httpx.MockTransport(handler))
    config = Config(data_dir=tmp_path, game_filter="all")

    def sleep(seconds):
        clock.advance(seconds)

    assert (
        run_session(config, client=client, clock=clock, sleep=sleep, deadline=start + timedelta(seconds=50))
        == "budget"
    )
    mid = Store(tmp_path)
    assert mid.versions("0022600258") == []
    assert mid.get_game("0022600258").state != "DONE"
    mid.close()
    assert gets == []

    phase["pdf"] = True
    assert run_session(config, client=client, clock=clock, sleep=sleep, deadline=clock.now() + timedelta(hours=1)) == (
        "complete"
    )
    done = Store(tmp_path)
    versions = done.versions("0022600258")
    assert [row.kind for row in versions] == ["final"]
    assert done.get_game("0022600258").state == "DONE"
    assert len(gets) == 1
    done.close()

    def explode(request: httpx.Request) -> httpx.Response:
        if "statsdmz" in str(request.url):
            raise AssertionError("book polled after the first final")
        return httpx.Response(500, text="offline")

    assert (
        run_session(
            config,
            client=httpx.Client(transport=httpx.MockTransport(explode)),
            clock=clock,
            sleep=sleep,
            deadline=clock.now() + timedelta(hours=1),
        )
        == "idle"
    )
    assert len(gets) == 1


def test_backfill_mode_requires_a_date_and_does_not_poll_forever(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.delenv("IA_ACCESS", raising=False)
    monkeypatch.delenv("IA_SECRET", raising=False)
    assert main(["actions", "--date", "tomorrow"]) == 2
    assert main(["actions", "--mode", "backfill"]) == 2

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[])

    outcome = run_session(
        Config(data_dir=tmp_path, game_filter="all"),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        clock=Clock(TIP),
        sleep=lambda _seconds: None,
        mode="backfill",
        slate_date=TIP.date(),
    )
    assert outcome == "backfill"


def test_schedule_covers_early_tips_and_late_endings_including_delays_and_drops():
    """A runner must be up from the poll lead through 20 minutes after a 06:30 UTC ending.

    Runs that cannot reach that window exit in a couple of minutes. A run that
    overlaps it stays until its budget or the window ends. Concurrency keeps
    one pending run, which starts as soon as the current one exits.
    """
    text = (ROOT / ".github" / "workflows" / "watch.yml").read_text()
    assert "cancel-in-progress: false" in text
    assert "concurrency:" in text
    assert "secrets.IA_ACCESS" in text
    assert "secrets.IA_SECRET" in text
    assert "set -x" not in text
    assert "echo " not in text
    assert 'timeout-minutes: 340' in text
    assert "workflow_dispatch:" in text
    minutes = set()
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("- cron:"):
            continue
        expr = stripped.split(":", 1)[1].strip().strip("'\"")
        minutes |= _expand_cron(expr)
    budget = int(DEFAULT_BUDGET.total_seconds() // 60)
    assert budget == 300
    assert 340 > budget
    # Weekend noon ET (17:00 UTC in winter, 16:00 UTC in summer) through a
    # 06:30 UTC ending, plus 20 minutes for the book to land.
    weekend = (1 * 1440 + 16 * 60 + 45, 2 * 1440 + 6 * 60 + 50)
    # 7:00 pm ET tip (00:00 UTC) through the same late ending.
    weeknight = (23 * 60 + 45, 1 * 1440 + 6 * 60 + 50)
    for start, end in (weekend, weeknight):
        assert _gaps(minutes, budget, start, end, delay=0) == []
        assert _gaps(minutes, budget, start, end, delay=45) == []
        for dropped in sorted(minutes):
            kept = minutes - {dropped}
            missing = _gaps(kept, budget, start, end, delay=0)
            assert missing == [], f"dropping {dropped // 60:02d}:{dropped % 60:02d} leaves {missing[:3]}"


def _expand_cron(expr: str) -> set[int]:
    minute, hour, dom, month, dow = expr.split()
    assert dom == month == dow == "*"
    return {item * 60 + bit for item in _field(hour, 23) for bit in _field(minute, 59)}


def _field(field: str, hi: int) -> set[int]:
    values = set()
    for part in field.split(","):
        if "-" in part:
            start, stop = part.split("-")
            values.update(range(int(start), int(stop) + 1))
        else:
            values.add(int(part))
    assert values and min(values) >= 0 and max(values) <= hi
    return values


def _gaps(minutes: set[int], budget: int, required_start: int, required_end: int, delay: int) -> list[int]:
    fires = {day * 1440 + minute + delay for day in range(4) for minute in minutes}
    missing = []
    running_until = -10**9
    pending = None
    covered = set()
    for minute in range(4 * 1440):
        if minute in fires:
            if minute < running_until:
                pending = minute
            else:
                pending = None
                running_until = minute + _duration(minute, required_start, required_end, budget)
        elif pending is not None and minute >= running_until:
            pending = None
            running_until = minute + _duration(minute, required_start, required_end, budget)
        if minute < running_until:
            covered.add(minute)
    for minute in range(required_start, required_end):
        if minute not in covered:
            missing.append(minute)
    return missing


def _duration(start: int, required_start: int, required_end: int, budget: int) -> int:
    if start >= required_end or start + budget < required_start:
        return 2
    if required_end <= start + budget:
        return max(2, required_end - start)
    return budget


def test_session_polls_the_live_publisher_each_loop(tmp_path, monkeypatch):
    monkeypatch.delenv("IA_ACCESS", raising=False)
    monkeypatch.delenv("IA_SECRET", raising=False)
    now = datetime(2026, 11, 20, 18, 0, tzinfo=timezone.utc)
    store = Store(tmp_path)
    store.save_game(_game(tip_utc=now + timedelta(minutes=40), state="SCHEDULED"))
    store.close()
    clock = Clock(now)

    class Publisher:
        polls = 0
        closed = False

        def poll(self, _store, _now):
            self.polls += 1

        def close(self):
            self.closed = True

    publisher = Publisher()
    run_session(
        Config(data_dir=tmp_path, game_filter="all"),
        client=httpx.Client(transport=httpx.MockTransport(_offline)),
        clock=clock,
        sleep=lambda seconds: clock.advance(seconds),
        deadline=now + timedelta(hours=3),
        max_ticks=3,
        publisher=publisher,
    )
    assert publisher.polls >= 3 and publisher.closed


def test_publisher_baseline_is_taken_before_the_first_tick(tmp_path, monkeypatch):
    # A book stored on the very first tick must count as a change to publish.
    # If the publisher's first look came after that tick, it would take the new
    # book as the starting state and wait for the end of the shift.
    monkeypatch.delenv("IA_ACCESS", raising=False)
    monkeypatch.delenv("IA_SECRET", raising=False)
    now = datetime(2026, 11, 20, 18, 0, tzinfo=timezone.utc)
    store = Store(tmp_path)
    store.save_game(_game(tip_utc=now + timedelta(minutes=40), state="SCHEDULED"))
    store.close()
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url)
        return httpx.Response(500, text="offline")

    seen = []

    class Publisher:
        def poll(self, _store, _now):
            seen.append(len(requests))

        def close(self):
            pass

    clock = Clock(now)
    run_session(
        Config(data_dir=tmp_path, game_filter="all"),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        clock=clock,
        sleep=lambda seconds: clock.advance(seconds),
        deadline=now + timedelta(hours=3),
        max_ticks=2,
        publisher=Publisher(),
    )
    assert seen[0] == 0 and len(requests) > 0


# --- Wayback keep-alive and idle polling --------------------------------------

SNAP = "https://web.archive.org/web/20261119021030/https://statsdmz.nba.com/pdfs/20261118/20261118_MEMCLE_book.pdf"
WB_ENV = {"IA_ACCESS": "ACCESSKEYVALUE", "IA_SECRET": "SECRETKEYVALUE"}


class WaybackServer:
    """Archive.org stand-in: a save returns a job, the job resolves after `ready_after`."""

    def __init__(self, clock, ready_after=None, snapshot_bytes=PDF):
        self.clock = clock
        self.ready_after = ready_after
        self.snapshot_bytes = snapshot_bytes
        self.saves = 0
        self.status_polls = 0
        self.book_gets = 0
        self.t0 = clock.now()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/save"):
            self.saves += 1
            return httpx.Response(200, json={"job_id": "job-%d" % self.saves})
        if "/save/status/" in url:
            self.status_polls += 1
            waited = (self.clock.now() - self.t0).total_seconds()
            if self.ready_after is not None and waited >= self.ready_after:
                return httpx.Response(200, json={"status": "success", "job_id": "job-1", "wayback_url": SNAP})
            return httpx.Response(200, json={"status": "pending", "job_id": "job-1"})
        if "/web/20261119021030id_/" in url:
            return httpx.Response(200, content=self.snapshot_bytes)
        if "statsdmz" in url:
            self.book_gets += 1
            if request.method == "GET":
                return httpx.Response(
                    200, content=PDF, headers={"ETag": '"final"', "Last-Modified": "Thu, 19 Nov 2026 02:10:00 GMT"}
                )
            return httpx.Response(
                200,
                headers={"ETag": '"final"', "Last-Modified": "Thu, 19 Nov 2026 02:10:00 GMT", "Content-Length": str(len(PDF))},
            )
        return httpx.Response(500, text="offline")


class FingerprintPublisher:
    def __init__(self):
        self.seen = []
        self.closed = False

    def poll(self, store, _now):
        self.seen.append(store.progress_fingerprint())

    def close(self):
        self.closed = True


def _final_shift(tmp_path, monkeypatch, *, ready_after, deadline_after, snapshot_bytes=PDF):
    for key, value in WB_ENV.items():
        monkeypatch.setenv(key, value)
    start = datetime(2026, 11, 19, 2, 0, tzinfo=timezone.utc)
    store = Store(tmp_path)
    store.save_game(
        _game(state="FINAL_SEEN", game_status=3, game_status_text="Final", final_seen_utc=start)
    )
    store.close()
    clock = Clock(start)
    server = WaybackServer(clock, ready_after=ready_after, snapshot_bytes=snapshot_bytes)
    publisher = FingerprintPublisher()
    outcome = run_session(
        Config(data_dir=tmp_path, game_filter="all"),
        client=httpx.Client(transport=httpx.MockTransport(server)),
        clock=clock,
        sleep=lambda seconds: clock.advance(seconds),
        deadline=start + deadline_after,
        publisher=publisher,
    )
    return start, clock, server, publisher, outcome


def _job_states(tmp_path):
    store = Store(tmp_path)
    try:
        return [job.status for job in store.all_wayback_jobs()], [v.wayback_url for v in store.versions("0022600258")]
    finally:
        store.close()


def test_last_game_shift_stays_alive_until_the_wayback_job_resolves(tmp_path, monkeypatch):
    start, clock, server, publisher, outcome = _final_shift(
        tmp_path, monkeypatch, ready_after=300, deadline_after=timedelta(hours=5)
    )
    assert outcome == "complete"
    statuses, urls = _job_states(tmp_path)
    assert statuses == ["done"] and urls == [SNAP]
    # Well past the old 30s flush, but nowhere near the one-hour limit.
    elapsed = (clock.now() - start).total_seconds()
    assert 300 <= elapsed < 15 * 60
    assert server.status_polls > 1 and server.saves == 1
    assert publisher.closed
    # The publisher saw the job leave "submitted": its last look is not its first.
    assert publisher.seen[-1] != publisher.seen[0]
    assert (("done", 1),) in publisher.seen[-1]


def test_last_game_shift_gives_up_at_the_one_hour_wayback_limit(tmp_path, monkeypatch):
    start, clock, server, _publisher, outcome = _final_shift(
        tmp_path, monkeypatch, ready_after=None, deadline_after=timedelta(hours=5)
    )
    assert outcome == "complete"
    statuses, urls = _job_states(tmp_path)
    assert statuses == ["failed"] and urls == [None]
    elapsed = clock.now() - start
    assert timedelta(minutes=59) <= elapsed <= timedelta(minutes=62)


def test_last_game_shift_never_outlives_its_budget_waiting_for_wayback(tmp_path, monkeypatch):
    start, clock, _server, _publisher, outcome = _final_shift(
        tmp_path, monkeypatch, ready_after=None, deadline_after=timedelta(minutes=12)
    )
    assert outcome == "complete"
    statuses, _urls = _job_states(tmp_path)
    assert statuses == ["submitted"]
    # The archive.org flush after the loop needs a little time, nothing more.
    assert clock.now() - start <= timedelta(minutes=12, seconds=150)


def test_keep_alive_does_not_attach_a_snapshot_of_a_different_book(tmp_path, monkeypatch):
    _start, _clock, _server, _publisher, _outcome = _final_shift(
        tmp_path, monkeypatch, ready_after=60, deadline_after=timedelta(hours=5), snapshot_bytes=b"later revision"
    )
    statuses, urls = _job_states(tmp_path)
    # The snapshot was taken 10+ minutes after our fetch and differs: flagged, never attached.
    assert statuses == ["late_retry"] and urls == [None]


def _idle_store(tmp_path, clock, *, submitted_age, pending_age=None):
    store = Store(tmp_path)
    store.save_game(_game(state="DONE", game_status=3, game_status_text="Final"))
    for index, (age, status) in enumerate(((submitted_age, "submitted"), (pending_age, "pending"))):
        if age is None:
            continue
        version = store.insert_version(
            game_id="0022600258",
            url=_game().book_url,
            fetched_utc="2026-11-19T02:10:20Z",
            sha256=__import__("hashlib").sha256(PDF).hexdigest() if index == 0 else "b" * 64,
            kind="final" if index == 0 else "post_final",
            path="/tmp/x%d.pdf" % index,
            source="live",
        )
        store.enqueue_wayback(version.id, _game().book_url, created_at=clock.now() - age)
        job = store.wayback_by_status("pending")[0]
        fields = {"status": "submitted", "job_id": "job-1"} if status == "submitted" else {}
        if fields:
            store.update_wayback_job(job.id, **fields)
    store.close()


def _idle_run(tmp_path, clock, server, publisher=None):
    return run_session(
        Config(data_dir=tmp_path, game_filter="all"),
        client=httpx.Client(transport=httpx.MockTransport(server)),
        clock=clock,
        sleep=lambda seconds: clock.advance(seconds),
        deadline=clock.now() + timedelta(hours=5),
        publisher=publisher,
    )


def test_idle_shift_verifies_a_submitted_wayback_job_and_publishes_it(tmp_path, monkeypatch):
    for key, value in WB_ENV.items():
        monkeypatch.setenv(key, value)
    clock = Clock(datetime(2026, 11, 19, 3, 0, tzinfo=timezone.utc))
    _idle_store(tmp_path, clock, submitted_age=timedelta(minutes=20))
    server = WaybackServer(clock, ready_after=0)
    publisher = FingerprintPublisher()
    assert _idle_run(tmp_path, clock, server, publisher) == "idle"
    statuses, urls = _job_states(tmp_path)
    assert statuses == ["done"] and urls == [SNAP]
    assert server.saves == 0 and server.book_gets == 0
    assert publisher.seen[-1] != publisher.seen[0]
    # Manifests are written at the end of the shift, so the Publish step sees it.
    manifest_text = "".join(p.read_text() for p in tmp_path.rglob("*.json"))
    assert SNAP in manifest_text


def test_idle_shift_never_starts_a_new_save_and_expires_stale_jobs(tmp_path, monkeypatch):
    for key, value in WB_ENV.items():
        monkeypatch.setenv(key, value)
    clock = Clock(datetime(2026, 11, 19, 3, 0, tzinfo=timezone.utc))
    # One job waiting to be re-saved 10 minutes after it was queued, one 61 minutes old.
    _idle_store(tmp_path, clock, submitted_age=timedelta(minutes=61), pending_age=timedelta(minutes=10))
    server = WaybackServer(clock, ready_after=None)
    start = clock.now()
    assert _idle_run(tmp_path, clock, server) == "idle"
    assert server.saves == 0
    store = Store(tmp_path)
    by_status = {job.status: job for job in store.all_wayback_jobs()}
    store.close()
    # The 61-minute job is closed out; the 10-minute retry is left, not submitted.
    assert set(by_status) == {"failed", "pending"}
    assert clock.now() - start <= WAYBACK_IDLE_WINDOW + timedelta(minutes=3)


def test_idle_shift_with_nothing_in_flight_returns_without_waiting(tmp_path, monkeypatch):
    for key, value in WB_ENV.items():
        monkeypatch.setenv(key, value)
    clock = Clock(datetime(2026, 11, 19, 3, 0, tzinfo=timezone.utc))
    store = Store(tmp_path)
    store.save_game(_game(state="DONE"))
    store.close()
    server = WaybackServer(clock)
    start = clock.now()
    assert _idle_run(tmp_path, clock, server) == "idle"
    assert clock.now() == start and server.saves == 0 and server.status_polls == 0
