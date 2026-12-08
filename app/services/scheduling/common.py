"""Shared scheduling primitives: time windows, court lists, player keys, and CourtSchedule."""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

from app.domain.models import (
    Match,
    Participant,
    Tournament,
)

logger = logging.getLogger(__name__)

DONE_STATUSES = ("completed", "walkover", "retired", "bye", "cancelled")
ACTIVE_LOCKED_STATUSES = ("in_progress",) + DONE_STATUSES


def parse_time_str(time_str: str | None, default: time | None = time(9, 0)) -> time | None:
    """Parse 'HH:MM' string to time object."""
    if not time_str:
        return default
    try:
        parts = str(time_str).strip().split(":")
        return time(int(parts[0]), int(parts[1]))
    except Exception:
        return default


def _get_tournament_now(tournament: Tournament, now: datetime | None = None) -> datetime | None:
    """Return tournament-local now if explicitly passed or if tournament spans today."""
    if now is not None:
        return now
    tz_name = getattr(tournament, "timezone", None) or "Asia/Kolkata"
    try:
        tz = ZoneInfo(tz_name)
        local_now = datetime.now(tz).replace(tzinfo=None)
    except Exception:
        local_now = datetime.now()
    start_d = tournament.start_date
    end_d = tournament.end_date or start_d
    # Clamp live tournaments spanning today; leave historical/fixed-date fixtures untouched
    if start_d and end_d and start_d <= local_now.date() <= end_d:
        return local_now
    return None


def get_court_names_list(source_courts_text: str | None, num_courts: int) -> list[str]:
    """Parse court names string, deduplicate preserving order, and pad unique 'Court N' names."""
    target = max(int(num_courts or 1), 1)
    seen: set[str] = set()
    names: list[str] = []
    if source_courts_text:
        cleaned = (
            source_courts_text.replace("[", "").replace("]", "").replace('"', "").replace("'", "")
        )
        for raw in cleaned.split(","):
            item = raw.strip()
            if item and item not in seen:
                seen.add(item)
                names.append(item)
    idx = 1
    while len(names) < target:
        cand = f"Court {idx}"
        idx += 1
        if cand not in seen:
            seen.add(cand)
            names.append(cand)
    return names[:target]


def get_court_windows(
    tournament: Tournament, courts: list[str], day_start: time, day_end: time
) -> dict[str, dict[str, time]]:
    """
    Resolve per-court open/close windows for a day from tournament.court_availability JSON,
    clamped within [day_start, day_end].
    """
    raw_avail = getattr(tournament, "court_availability", None)
    parsed: dict[str, Any] = {}
    if raw_avail:
        try:
            parsed = json.loads(raw_avail) if isinstance(raw_avail, str) else (raw_avail or {})
        except Exception:
            parsed = {}

    windows: dict[str, dict[str, time]] = {}
    for c in courts:
        cfg = parsed.get(c) if isinstance(parsed, dict) else None
        if isinstance(cfg, dict):
            c_open = (
                parse_time_str(cfg.get("open") or cfg.get("start"), default=day_start) or day_start
            )
            c_close = parse_time_str(cfg.get("close") or cfg.get("end"), default=day_end) or day_end
            windows[c] = {
                "open": max(day_start, c_open),
                "close": min(day_end, c_close),
            }
        else:
            windows[c] = {"open": day_start, "close": day_end}
    return windows


def get_tournament_daily_schedule(
    tournament: Tournament, tournament_days: list[date]
) -> dict[date, dict[str, time]]:
    """
    Return {date: {'start': time, 'end': time}} falling back to
    tournament.court_operating_start & tournament.court_operating_end.
    """
    default_start = parse_time_str(tournament.court_operating_start, default=time(10, 0)) or time(
        10, 0
    )
    default_end = parse_time_str(tournament.court_operating_end, default=time(20, 0)) or time(20, 0)

    custom_hours: dict[str, Any] = {}
    if getattr(tournament, "daily_operating_hours", None):
        try:
            raw = tournament.daily_operating_hours
            custom_hours = json.loads(raw) if isinstance(raw, str) else (raw or {})
        except Exception:
            custom_hours = {}

    schedule: dict[date, dict[str, time]] = {}
    for d in tournament_days:
        d_str = d.strftime("%Y-%m-%d")
        entry = custom_hours.get(d_str) if isinstance(custom_hours, dict) else None
        if isinstance(entry, dict):
            s_val = entry.get("start")
            e_val = entry.get("end")
            d_start = (
                (parse_time_str(s_val, default=default_start) or default_start)
                if s_val
                else default_start
            )
            d_end = (
                (parse_time_str(e_val, default=default_end) or default_end)
                if e_val
                else default_end
            )
        else:
            d_start = default_start
            d_end = default_end
        schedule[d] = {"start": d_start, "end": d_end}
    return schedule


def _is_placeholder_name(name: str | None) -> bool:
    if not name:
        return True
    return name.strip().lower() in ("", "tbd", "bye")


def get_participant_player_keys(p: Participant | None) -> set[str]:
    """
    Return unique player keys for Singles/Doubles/Mixed Doubles participants.
    Prefers player_id/player2_id; skips TBD/Bye/empty; splits '/', '&', and partner_name.
    """
    if not p:
        return set()
    keys: set[str] = set()
    if p.player_id:
        keys.add(f"player_{p.player_id}")
    if getattr(p, "player2_id", None):
        keys.add(f"player_{p.player2_id}")

    if p.player_id and (not getattr(p, "partner_name", None) or getattr(p, "player2_id", None)):
        return keys

    raw = (p.name or "").strip()
    if _is_placeholder_name(raw):
        return keys

    parts: list[str] = []
    if " / " in raw:
        parts = [x.strip() for x in raw.split(" / ")]
    elif "/" in raw:
        parts = [x.strip() for x in raw.split("/")]
    elif " & " in raw:
        parts = [x.strip() for x in raw.split(" & ")]
    elif getattr(p, "partner_name", None):
        parts = [raw, str(p.partner_name).strip()]
    else:
        parts = [raw]

    for idx, part in enumerate(parts):
        if idx == 0 and p.player_id:
            continue
        if idx == 1 and getattr(p, "player2_id", None):
            continue
        if not _is_placeholder_name(part):
            keys.add(f"name_{part.lower()}")
    return keys


def _get_rubber_player_keys(rubber: Match) -> set[str]:
    """Extract individual player keys assigned to a child rubber."""
    keys: set[str] = set()
    for pid in (
        rubber.p1_player1_id,
        rubber.p1_player2_id,
        rubber.p2_player1_id,
        rubber.p2_player2_id,
    ):
        if pid:
            keys.add(f"player_{pid}")
    if keys:
        return keys
    return get_participant_player_keys(rubber.participant1).union(
        get_participant_player_keys(rubber.participant2)
    )


def get_earliest_day_index(round_num: int, max_rounds: int, num_days: int) -> int:
    """Spread rounds proportionally across num_days, pinning finals to concluding day."""
    if num_days <= 1 or max_rounds <= 1:
        return 0
    if round_num >= max_rounds:
        return num_days - 1
    if num_days == 2:
        if round_num >= max_rounds - 1 and max_rounds > 2:
            return 1
        return 0
    if num_days == 3:
        if max_rounds <= 3:
            return min(round_num - 1, 2)
        if max_rounds == 4:
            return 0 if round_num == 1 else (1 if round_num == 2 else 2)
        return 0 if round_num == 1 else (1 if round_num in (2, 3) else 2)
    step = (num_days - 1) / max(max_rounds - 1, 1)
    return min(int((round_num - 1) * step), num_days - 1)


def get_target_session(round_num: int, max_rounds: int, num_days: int) -> str:
    """Target 'day' or 'evening' session for knockout marquee rounds."""
    if num_days >= 3:
        if max_rounds >= 4 and round_num == max_rounds - 2:
            return "evening"
        if round_num >= max_rounds and max_rounds >= 3:
            return "evening"
    elif num_days == 2:
        if round_num >= max_rounds and max_rounds >= 2:
            return "evening"
    return "day"


class CourtSchedule(list):
    """List of matches on a court with day/evening session breakdowns."""

    def __init__(self, matches=(), day_matches=(), evening_matches=()):
        super().__init__(matches)
        self.matches = list(matches)
        self.day_matches = list(day_matches)
        self.evening_matches = list(evening_matches)
        self.day_count = len(day_matches)
        self.evening_count = len(evening_matches)
        self.total_matches = len(matches)


def _is_bye_match(m: Match) -> bool:
    return bool(
        getattr(m, "is_bye", False)
        or m.score1 == "Bye"
        or m.score2 == "Bye"
        or (m.winner_id is not None and (m.participant1_id is None or m.participant2_id is None))
    )


def _match_scope(m: Match) -> tuple:
    is_league = m.match_type in ("group_stage", "round_robin")
    return (
        m.category_id,
        m.match_type,
        m.bracket_type or "main",
        m.group_id if is_league else None,
    )
