"""Runtime configuration. Archive.org keys stay in the environment."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from gbwatch.timeutil import et_calendar, utcnow

# NBA game ids are a 3-digit game type (002 regular season, 004 playoffs,
# 005 play-in, 006 NBA Cup championship) plus the 2-digit year the season started.
GAME_TYPES = ("002", "004", "005", "006")
# The season start year is the calendar year if the ET date is in September or
# later, else the previous year. So the new season's prefixes take over on
# 1 September (ET), before training camp and preseason, and the December to
# January boundary and the summer offseason stay with the season in progress.
SEASON_ROLLOVER_MONTH = 9


def season_start_year(day: date) -> int:
    """Year the NBA season covering `day` started (2026 for the 2026-27 season)."""
    return day.year if day.month >= SEASON_ROLLOVER_MONTH else day.year - 1


def default_prefixes(day: date | None = None) -> tuple[str, ...]:
    """Game-id prefixes for the season covering `day` (default: today in ET).

    For example ("00226", "00426", "00526", "00626") for any ET date from 2026-09-01
    through 2027-08-31.
    """
    if day is None:
        day = et_calendar(utcnow())
    yy = season_start_year(day) % 100
    return tuple(f"{game_type}{yy:02d}" for game_type in GAME_TYPES)


@dataclass
class Config:
    data_dir: Path
    game_filter: str = "polymarket"
    id_prefixes: tuple[str, ...] = field(default_factory=default_prefixes)

def load_config(now: datetime | None = None) -> Config:
    data = Path(os.environ.get("DATA_DIR", "./data")).expanduser().resolve()
    filt = os.environ.get("GAME_FILTER", "polymarket").strip() or "polymarket"
    defaults = default_prefixes(et_calendar(now) if now is not None else None)
    raw = os.environ.get("GAME_ID_PREFIXES", ",".join(defaults))
    prefixes = tuple(part.strip() for part in raw.split(",") if part.strip())
    return Config(data_dir=data, game_filter=filt, id_prefixes=prefixes or defaults)
