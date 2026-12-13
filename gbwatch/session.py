"""One bounded GitHub Actions shift.

A shift uses these poll intervals: the book is quiet until
tip + QUIET_MINUTES, quarter 4, or Final, then every 60s (30s after Final).
Before any game is that close, the shift only refreshes the slate every five
minutes so a quarter-4 status still opens the book early, and so a shift that
starts with nothing inside its budget can exit immediately.

The process stops at DEFAULT_BUDGET (five hours) so checkout and the publish
step finish inside GitHub's six-hour job cap. The next scheduled run restores
SQLite from the gamebooks branch and continues games that are not DONE.
"""

from __future__ import annotations

import logging
import os
import re
import time
from datetime import date, datetime, timedelta

import httpx

from gbwatch.http import make_client
from gbwatch.models import Game
from gbwatch.persist import write_manifests
from gbwatch.polymarket import EventCache, select_games
from gbwatch.schedule import get_games, is_final_status
from gbwatch.store import Store
from gbwatch.timeutil import SystemClock, et_calendar, format_utc
from gbwatch.watcher import Watcher, discovered_too_late, state_for
from gbwatch.wayback import Wayback

log = logging.getLogger("gbwatch.session")

# Start the 60s/30s loop this long before tip. Slate refresh before that is
# enough to notice quarter 4; the book itself stays on that same quiet window.
POLL_LEAD = timedelta(minutes=15)

# After the last game, keep polling Save Page Now jobs this often. Each job is
# still only checked on its own cadence (15s status polls, 2/5/10/20 minute retries).
WAYBACK_STEP_SECONDS = 10.0
# A shift that watched nothing only checks jobs already submitted, for this long.
WAYBACK_IDLE_WINDOW = timedelta(seconds=60)
_WAYBACK_MAX_LOOPS = 2000

# Leave room under the six-hour Actions cap for setup and publishing.
DEFAULT_BUDGET = timedelta(hours=5)


def default_budget() -> timedelta:
    raw = os.environ.get("GBWATCH_BUDGET_SECONDS", "").strip()
    if not raw:
        return DEFAULT_BUDGET
    try:
        seconds = int(raw)
    except ValueError:
        return DEFAULT_BUDGET
    if seconds <= 0:
        return DEFAULT_BUDGET
    return timedelta(seconds=seconds)


def actionable_at(game: Game) -> datetime:
    """When the fast poll loop should be running for this game.

    The instant is in the past once the game is already in that window.
    """
    if game.final_seen_utc is not None:
        return game.final_seen_utc
    if game.final_end_utc is not None or is_final_status(game.game_status, game.game_status_text):
        return game.final_end_utc or game.tip_utc
    if _late_game(game):
        return game.tip_utc
    return game.tip_utc - POLL_LEAD


def is_actionable(game: Game, now: datetime) -> bool:
    """True when this game should be on the 60s/30s poll, not the five-minute slate refresh."""
    if game.state == "DONE":
        return False
    if _late_game(game):
        return True
    if game.final_seen_utc is not None or game.final_end_utc is not None:
        return True
    if is_final_status(game.game_status, game.game_status_text):
        return True
    return now >= game.tip_utc - POLL_LEAD


def needs_this_run(game: Game, now: datetime, deadline: datetime) -> bool:
    """True when this shift can still do useful work before it must exit.

    A game already inside the window has an actionable time in the past, which
    is before the deadline. A game the watcher would already have dropped
    (tip + 6h, or 12h after the live final, the box-score end, or discovery)
    does not keep the shift alive.
    """
    if game.state == "DONE" or _expired(game, now):
        return False
    return actionable_at(game) <= deadline


def _expired(game: Game, now: datetime) -> bool:
    return (
        state_for(now, game.tip_utc, game.final_seen_utc, game.final_end_utc, game.final_discovered_utc)
        == "DONE"
    )


def settle_expired(store, now: datetime) -> None:
    """Mark games this shift would already have given up on, without HTTP."""
    for game in store.active_games():
        if _expired(game, now):
            game.state = "DONE"
            store.save_game(game)


def run_session(
    config,
    *,
    client: httpx.Client | None = None,
    clock=None,
    sleep=time.sleep,
    budget: timedelta | None = None,
    deadline: datetime | None = None,
    slate_date: date | None = None,
    mode: str = "watch",
    max_ticks: int | None = None,
    publisher=None,
) -> str:
    """Watch one shift. Returns idle, complete, budget, backfill, ticks, or error."""
    own_client = client is None
    client = client or make_client()
    clock = clock or SystemClock()
    store: Store | None = None
    outcome = "idle"
    try:
        store = Store(config.data_dir)
        if not (os.environ.get("IA_ACCESS") and os.environ.get("IA_SECRET")):
            log.warning(
                "Wayback skipped: add repository secrets IA_ACCESS and IA_SECRET to enable Save Page Now"
            )
        if mode not in {"watch", "backfill"}:
            log.error("mode must be watch or backfill")
            outcome = "error"
            return outcome
        if mode == "backfill":
            outcome = _backfill_shift(config, store, client, clock, sleep, slate_date)
            return outcome
        started = clock.now()
        shift_deadline = deadline or (started + (budget if budget is not None else default_budget()))
        log.info("actions shift deadline=%s", format_utc(shift_deadline))
        outcome = _watch_shift(
            config,
            store,
            client,
            clock,
            sleep,
            started,
            shift_deadline,
            slate_date,
            max_ticks,
            publisher,
        )
        return outcome
    finally:
        try:
            if store is not None:
                try:
                    write_manifests(store)
                except Exception:
                    log.exception("manifest write failed")
                    raise
                finally:
                    store.close()
        finally:
            if own_client:
                client.close()


def _backfill_shift(config, store, client, clock, sleep, slate_date: date | None) -> str:
    if slate_date is None:
        log.error("backfill requires a slate date")
        return "error"
    from gbwatch.backfill import backfill_date

    count = backfill_date(
        slate_date,
        store,
        client,
        prefixes=config.id_prefixes,
        sleeper=sleep,
        clock=clock,
    )
    log.info("backfill stored %s version(s) for %s", count, slate_date.isoformat())
    return "backfill"


def _watch_shift(
    config,
    store,
    client,
    clock,
    sleep,
    started: datetime,
    deadline: datetime,
    slate_date: date | None,
    max_ticks: int | None,
    publisher=None,
) -> str:
    http_sleeper = time.sleep if max_ticks is None else sleep
    watcher = Watcher(store, client, clock, sleeper=http_sleeper)
    cache = EventCache()
    extra = (slate_date,) if slate_date is not None else ()
    schedule_at: datetime | None = None
    ticks = 0
    polled = False
    outcome = "idle"
    # Record what was restored before the first tick, so a book stored during
    # that tick counts as a change to publish rather than as the starting state.
    _poll_publisher(publisher, store, clock)
    while True:
        try:
            now = clock.now()
            settle_expired(store, now)
            if now >= deadline:
                outcome = _deadline_outcome(store, now, deadline, polled)
                break
            if schedule_at is None or (now - schedule_at) >= timedelta(minutes=5):
                _refresh_schedule(
                    store,
                    client,
                    config,
                    cache,
                    now,
                    watcher.sleeper,
                    started,
                    extra,
                )
                schedule_at = clock.now()
            now = clock.now()
            settle_expired(store, now)
            needed = [game for game in store.active_games() if needs_this_run(game, now, deadline)]
            if not needed:
                outcome = "complete" if polled else "idle"
                _log_idle(store, deadline, outcome)
                break
            if not any(is_actionable(game, now) for game in needed):
                _drain_ia(watcher)
                _poll_publisher(publisher, store, clock)
                delay = _wait_delay(needed, now, deadline, schedule_at)
                sleep(delay)
            else:
                watcher.tick(now)
                watcher.wayback.drain(budget_seconds=2)
                _drain_ia(watcher)
                _poll_publisher(publisher, store, clock)
                polled = True
                now = clock.now()
                settle_expired(store, now)
                if not store.active_games():
                    outcome = "complete"
                    break
                remaining = (deadline - clock.now()).total_seconds()
                if remaining <= 0:
                    outcome = "budget"
                    break
                try:
                    delay = min(30.0, watcher.seconds_until_due(clock.now()), remaining)
                except Exception:
                    delay = 5.0
                sleep(max(1.0, delay))
        except Exception:
            log.exception("actions iteration failed")
            sleep(5)
        ticks += 1
        if max_ticks is not None and ticks >= max_ticks:
            outcome = "ticks"
            break
    if outcome == "budget":
        try:
            watcher.wayback.drain(budget_seconds=2)
        except Exception:
            log.warning("wayback drain failed")
    elif outcome in {"complete", "idle"}:
        # A shift that stored books keeps retrying its Wayback saves until they
        # resolve, the one-hour limit, or the shift deadline. A shift that
        # watched nothing only checks saves an earlier shift already submitted.
        _wayback_pass(
            watcher,
            clock,
            sleep,
            deadline=deadline,
            publisher=publisher,
            store=store,
            submit=polled,
            window=None if polled else WAYBACK_IDLE_WINDOW,
        )
    _flush_ia(watcher, clock, sleep, publisher=publisher, store=store)
    finals = sum(any(v.kind == "final" for v in store.versions(g.game_id)) for g in store.all_games())
    log.info("actions outcome=%s finals=%s active=%s", outcome, finals, len(store.active_games()))
    return outcome


def _deadline_outcome(store, now: datetime, deadline: datetime, polled: bool) -> str:
    if any(needs_this_run(game, now, deadline) for game in store.active_games()):
        return "budget"
    return "complete" if polled else "idle"


def _wait_delay(games: list[Game], now: datetime, deadline: datetime, schedule_at: datetime) -> float:
    wake = min(actionable_at(game) for game in games)
    refresh_in = 300.0 - (now - schedule_at).total_seconds()
    delay = min(
        60.0,
        max(0.0, (wake - now).total_seconds()),
        max(0.0, (deadline - now).total_seconds()),
        max(1.0, refresh_in),
    )
    return max(1.0, delay)


def _drain_ia(watcher: Watcher) -> None:
    try:
        watcher.ia.drain()
    except Exception:
        log.warning("archive.org drain failed")


def _poll_publisher(publisher, store, clock) -> None:
    if publisher is not None:
        publisher.poll(store, clock.now())


def _flush_ia(watcher: Watcher, clock, sleep, *, rounds: int = 12, publisher=None, store=None) -> None:
    """Finish archive.org uploads before the shift ends. Anything left resumes next shift."""
    ia = watcher.ia
    try:
        if ia.enabled():
            for _ in range(rounds):
                ia.drain()
                ia.flush(timedelta(seconds=10))
                _poll_publisher(publisher, store, clock)
                if not ia.pending():
                    break
                sleep(10)
    except Exception:
        log.warning("archive.org flush failed")
    finally:
        ia.close()
        if publisher is not None:
            publisher.close()


def _wayback_pass(
    watcher: Watcher,
    clock,
    sleep,
    *,
    deadline: datetime,
    publisher=None,
    store=None,
    submit: bool,
    window: timedelta | None = None,
) -> None:
    """Resolve Save Page Now jobs before the shift ends.

    submit=True (a shift that stored books): poll, retry and verify every open
    job on its normal cadence until none is left, the oldest job reaches the
    one-hour limit, or the shift deadline passes. A job that resolves is
    published like any other change.

    submit=False (a shift that watched nothing): poll and verify submitted jobs
    for at most `window`, and expire jobs past the limit. It never starts a
    save, since a save now would fetch the live URL and could archive a later
    revision of the book.
    """
    wayback: Wayback = watcher.wayback
    if not wayback.enabled():
        return
    started = clock.now()
    for _ in range(_WAYBACK_MAX_LOOPS):
        try:
            wayback.drain(budget_seconds=2, submit=submit)
        except Exception:
            log.warning("wayback drain failed")
            return
        _drain_ia(watcher)
        _poll_publisher(publisher, store, clock)
        jobs = wayback.open_jobs() if submit else watcher.store.wayback_by_status("submitted")
        if not jobs:
            return
        now = clock.now()
        end = min(deadline, max(wayback.give_up_at(job) for job in jobs))
        if window is not None:
            end = min(end, started + window)
        if now >= end:
            log.info("wayback: %s job(s) still open; leaving them for a later shift", len(jobs))
            return
        sleep(max(1.0, min(WAYBACK_STEP_SECONDS, (end - now).total_seconds())))


def _log_idle(store, deadline: datetime, outcome: str) -> None:
    if outcome != "idle":
        return
    upcoming = [
        (actionable_at(game), game.game_id)
        for game in store.all_games()
        if game.state != "DONE"
    ]
    if not upcoming:
        log.info("nothing to watch before %s", format_utc(deadline))
        return
    moment, game_id = min(upcoming)
    log.info(
        "nothing to watch before %s; next game %s opens at %s",
        format_utc(deadline),
        game_id,
        format_utc(moment),
    )


def _late_game(game: Game) -> bool:
    if game.period is not None and game.period >= 4:
        return True
    text = game.game_status_text or ""
    return bool(re.search(r"\bQ\s*[4-9]\b|\bOT\b|overtime", text, re.I))

def _refresh_schedule(
    store,
    client,
    config,
    cache: EventCache,
    now: datetime,
    sleeper,
    started_at: datetime,
    extra_dates: tuple[date, ...] = (),
) -> None:
    today = et_calendar(now)
    discovered = []
    deadline = time.monotonic() + 20
    skip = {game.slug for game in store.all_games() if game.state == "DONE" and game.slug}
    days: list[date] = []
    for day in (today, today - timedelta(days=1), *extra_dates):
        if day not in days:
            days.append(day)
    for day in days:
        if time.monotonic() >= deadline:
            log.warning("schedule refresh time budget exhausted")
            break
        try:
            discovered.extend(
                get_games(
                    day,
                    client,
                    config.id_prefixes,
                    sleeper=sleeper,
                    timeout=10.0,
                    retries=1,
                    deadline=deadline,
                    skip_slugs=skip,
                )
            )
        except Exception:
            log.warning("schedule refresh failed date=%s", day.isoformat())
    try:
        if config.game_filter == "polymarket":
            events = cache.get(now, client, discovered, sleeper=sleeper)
            if not events:
                log.warning("no polymarket events; watching every game on the slate")
                allowed = {game.game_id for game in discovered}
            else:
                allowed = {game.game_id for game in select_games(discovered, "polymarket", events)}
        else:
            allowed = {game.game_id for game in select_games(discovered, config.game_filter)}
    except Exception:
        log.warning("game filter failed; watching every game on the slate")
        allowed = {game.game_id for game in discovered}
    for game in discovered:
        known = store.get_game(game.game_id)
        if known is None and game.game_id not in allowed:
            continue
        finished = is_final_status(game.game_status, game.game_status_text)
        if known is None:
            if discovered_too_late(game, started_at):
                game.state = "DONE"
            else:
                # Not a live observation. final_seen_utc stays empty so lateness
                # cannot treat discovery time as the moment the game ended.
                if finished:
                    game.final_discovered_utc = now
                game.state = state_for(
                    now,
                    game.tip_utc,
                    game.final_seen_utc,
                    game.final_end_utc,
                    game.final_discovered_utc,
                )
        elif (
            finished
            and known.final_seen_utc is None
            and known.final_discovered_utc is None
            and not discovered_too_late(game, started_at)
        ):
            # The slate refresh runs before the 60s box poll, so it can see
            # the flip to Final first. A game last seen still playing is a
            # live observation, same as the watcher. Discovery time stays
            # for a game that was already final (restart, or first seen
            # mid-night).
            if not is_final_status(known.game_status, known.game_status_text):
                game.final_seen_utc = now
            else:
                game.final_discovered_utc = now
        store.upsert_game(game)
