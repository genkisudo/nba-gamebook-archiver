"""Flag games whose first official final book is missing.

Reads the published `gamebooks` data (manifest.json files, no SQLite) and the
NBA.com box score, and prints one JSON object per problem:

- final_without_book: the box score says Final, the grace period has passed,
  and no `final` book is stored.
- done_without_final: the game is DONE in its manifest and has no `final` book.
- ia_copy_missing: the first final was fetched more than an hour ago and its
  archive.org copy is still not `verified` (manifests written before uploads
  existed have no `ia_status` and are ignored).
- ia_copy_skipped: the first final was fetched more than an hour ago and its
  `ia_status` is `skipped`, so no archive.org upload was ever queued (for
  example the IA credentials were missing). Same grace as `ia_copy_missing`.
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx

from gbwatch.models import Game
from gbwatch.polymarket import fetch_events, select_games
from gbwatch.schedule import get_games, is_final_status
from gbwatch.timeutil import et_calendar, format_utc, parse_utc

log = logging.getLogger("gbwatch.watchdog")

DEFAULT_GRACE_MINUTES = 30
DEFAULT_DAYS = 3
IA_GRACE = timedelta(hours=1)
_FALLBACK_GAME_LENGTH = timedelta(hours=2, minutes=30)


def load_manifests(data_dir: Path, since: date | None = None) -> list[dict]:
    """Every per-game manifest.json under data_dir, optionally only ET dates on or after `since`."""
    found = []
    for path in sorted(data_dir.glob("*/*/manifest.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log.warning("unreadable manifest %s", path)
            continue
        if since is not None and str(payload.get("date_et", "")) < since.isoformat():
            continue
        found.append(payload)
    return found


def has_final(manifest: dict | None) -> bool:
    return bool(manifest) and any(v.get("kind") == "final" for v in manifest.get("versions", []))


def find_issues(
    manifests: list[dict],
    games: list[Game],
    now: datetime,
    grace: timedelta = timedelta(minutes=DEFAULT_GRACE_MINUTES),
) -> list[dict]:
    """Pure check. `games` are box-score observations for the games that should be archived."""
    by_id = {m["game_id"]: m for m in manifests}
    issues: list[dict] = []
    flagged: set[str] = set()
    # Nothing was archived before the first stored game, so older games are not misses.
    first_day = min((str(m.get("date_et", "")) for m in manifests), default="")
    for game in games:
        if game.date_et < first_day:
            continue
        if not is_final_status(game.game_status, game.game_status_text):
            continue
        ended = game.final_end_utc
        basis = "box_score_end"
        if ended is None:
            ended, basis = game.tip_utc + _FALLBACK_GAME_LENGTH, "tip_plus_2h30"
        age = now - ended
        if age < grace or has_final(by_id.get(game.game_id)):
            continue
        flagged.add(game.game_id)
        issues.append(
            {
                "type": "final_without_book",
                "game_id": game.game_id,
                "matchup": game.matchup,
                "date_et": game.date_et,
                "final_at_utc": format_utc(ended),
                "final_at_basis": basis,
                "minutes_since_final": int(age.total_seconds() // 60),
                "manifest": game.game_id in by_id,
                "book_url": game.book_url,
            }
        )
    for manifest in manifests:
        if manifest["game_id"] in flagged or manifest.get("state") != "DONE" or has_final(manifest):
            continue
        issues.append(
            {
                "type": "done_without_final",
                "game_id": manifest["game_id"],
                "matchup": f"{manifest.get('away')}@{manifest.get('home')}",
                "date_et": manifest.get("date_et"),
                "versions": len(manifest.get("versions", [])),
                "book_url": manifest.get("book_url"),
            }
        )
    for manifest in manifests:
        first = next((v for v in manifest.get("versions", []) if v.get("first_final")), None)
        status = first.get("ia_status") if first else None
        if first is None or status in (None, "verified") or not first.get("fetched_utc"):
            continue
        age = now - parse_utc(first["fetched_utc"])
        if age < IA_GRACE:
            continue
        issues.append(
            {
                "type": "ia_copy_skipped" if status == "skipped" else "ia_copy_missing",
                "game_id": manifest["game_id"],
                "matchup": f"{manifest.get('away')}@{manifest.get('home')}",
                "date_et": manifest.get("date_et"),
                "ia_status": status,
                "minutes_since_fetch": int(age.total_seconds() // 60),
            }
        )
    return issues


def discover_games(
    client: httpx.Client, now: datetime, days: int, prefixes: tuple[str, ...], mode: str
) -> tuple[list[Game], list[str]]:
    """Box-score games for the last `days` ET dates, narrowed like the watcher's GAME_FILTER.

    Returns the games and the dates that could not be fetched.
    """
    today = et_calendar(now)
    found: list[Game] = []
    failed: list[str] = []
    for offset in range(days):
        day = today - timedelta(days=offset)
        try:
            found.extend(get_games(day, client, prefixes, timeout=20.0))
        except Exception as exc:
            log.warning("box score discovery failed for %s: %s", day.isoformat(), type(exc).__name__)
            failed.append(day.isoformat())
    return _filter(client, found, mode), failed


def _filter(client: httpx.Client, found: list[Game], mode: str) -> list[Game]:
    if mode == "polymarket":
        events = fetch_events(client, found)
        if not events:
            log.warning("no polymarket events; checking every game on the slate")
            return found
        return select_games(found, "polymarket", events)
    return select_games(found, mode)
