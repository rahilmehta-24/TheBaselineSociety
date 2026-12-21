"""Deterministic player rest recovery calculation."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any


def _to_naive(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.replace(tzinfo=None)
    return dt


def calculate_player_recovery(
    player_id: Any,
    previous_matches: list[dict[str, Any]],
    upcoming_match: dict[str, Any] | None,
    tournament_rules: dict[str, Any] | None = None,
    category_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Calculate a player's next eligible match time from their last match end time
    using tournament min_rest_minutes (and sf_final_rest_minutes before Finals).
    """
    rules = dict(tournament_rules or {})
    base_rest = int(rules.get("base_rest_minutes", rules.get("min_rest_minutes", 15)) or 15)
    final_rest_mins = int(rules.get("sf_final_rest_minutes", max(base_rest, 30)) or 30)

    end_times = [
        dt
        for pm in (previous_matches or [])
        if (dt := _to_naive(pm.get("actual_end_time") or pm.get("scheduled_end_time"))) is not None
    ]
    if not end_times:
        return {
            "player_id": player_id,
            "last_match_end": None,
            "calculated_rest_minutes": 0,
            "next_eligible_time": None,
            "workload_level": "none",
            "reason": "No prior matches recorded.",
        }

    last_end = max(end_times)
    rest_minutes = base_rest
    up_stage = str((upcoming_match or {}).get("match_stage") or "").lower()
    if up_stage == "final":
        rest_minutes = max(rest_minutes, final_rest_mins)

    return {
        "player_id": player_id,
        "last_match_end": last_end,
        "calculated_rest_minutes": rest_minutes,
        "next_eligible_time": last_end + timedelta(minutes=rest_minutes),
        "workload_level": "standard",
        "reason": f"Standard recovery ({rest_minutes}m)",
    }
