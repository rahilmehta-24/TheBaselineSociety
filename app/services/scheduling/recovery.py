"""Dynamic workload-based player recovery calculation engine."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any


def _to_naive(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.replace(tzinfo=None)
    return dt


def _parse_policy(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _match_format_weight(match_format: str | None) -> float:
    fmt = (match_format or "singles").lower()
    if "doubles" in fmt:
        return 0.75
    if "rubber" in fmt:
        return 0.85
    return 1.0


def calculate_player_recovery(
    player_id: Any,
    previous_matches: list[dict[str, Any]],
    upcoming_match: dict[str, Any] | None,
    tournament_rules: dict[str, Any] | None = None,
    category_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Calculate a player's next eligible match time from actual completion times,
    cumulative playing duration, rolling-window workload, and match importance.
    """
    rules = dict(tournament_rules or {})
    override = _parse_policy(category_override)
    if override:
        rules.update(override)

    base_rest = int(rules.get("base_rest_minutes", rules.get("min_rest_minutes", 15)) or 15)
    rolling_hours = float(rules.get("rolling_window_hours", 8.0) or 8.0)
    high_duration_mins = int(rules.get("high_duration_minutes", 90) or 90)
    high_workload_mins = int(rules.get("high_workload_minutes", 120) or 120)
    medium_workload_mins = int(rules.get("medium_workload_minutes", 75) or 75)
    high_rest_mins = int(rules.get("high_workload_rest_minutes", max(base_rest, 45)) or 45)
    medium_rest_mins = int(rules.get("medium_workload_rest_minutes", max(base_rest, 25)) or 25)
    final_rest_mins = int(rules.get("sf_final_rest_minutes", max(base_rest, 30)) or 30)

    if not previous_matches:
        return {
            "player_id": player_id,
            "last_match_end": None,
            "calculated_rest_minutes": 0,
            "next_eligible_time": None,
            "workload_level": "none",
            "reason": "No prior matches recorded.",
        }

    normalized: list[tuple[datetime, int, float]] = []
    for pm in previous_matches:
        end_dt = _to_naive(pm.get("actual_end_time") or pm.get("scheduled_end_time"))
        if end_dt is None:
            continue
        start_dt = _to_naive(pm.get("actual_start_time") or pm.get("scheduled_time"))
        dur_mins = pm.get("actual_duration_minutes")
        if dur_mins is None and start_dt is not None and end_dt >= start_dt:
            dur_mins = int((end_dt - start_dt).total_seconds() // 60)
        if dur_mins is None:
            dur_mins = int(pm.get("estimated_duration_minutes") or 45)
        weight = _match_format_weight(pm.get("format") or pm.get("rubber_type"))
        normalized.append((end_dt, max(int(dur_mins), 0), weight))

    if not normalized:
        return {
            "player_id": player_id,
            "last_match_end": None,
            "calculated_rest_minutes": 0,
            "next_eligible_time": None,
            "workload_level": "none",
            "reason": "No completed/scheduled end timestamps.",
        }

    normalized.sort(key=lambda item: item[0])
    last_end, last_dur, _ = normalized[-1]
    window_start = last_end - timedelta(hours=rolling_hours)

    rolling_matches = [item for item in normalized if item[0] >= window_start]
    weighted_workload = sum(dur * wt for _, dur, wt in rolling_matches)
    match_count = len(rolling_matches)

    rest_minutes = base_rest
    workload_level = "low"
    reasons: list[str] = []

    if (
        last_dur >= high_duration_mins
        or weighted_workload >= high_workload_mins
        or match_count >= 3
    ):
        rest_minutes = max(rest_minutes, high_rest_mins)
        workload_level = "high"
        reasons.append(
            f"High workload ({match_count} matches, {int(weighted_workload)} weighted mins in {rolling_hours:g}h)"
        )
    elif weighted_workload >= medium_workload_mins or match_count >= 2:
        rest_minutes = max(rest_minutes, medium_rest_mins)
        workload_level = "medium"
        reasons.append(
            f"Moderate workload ({match_count} matches, {int(weighted_workload)} weighted mins)"
        )
    else:
        reasons.append(f"Standard base recovery ({base_rest}m)")

    up_stage = str((upcoming_match or {}).get("match_stage") or "").lower()
    if up_stage == "final":
        rest_minutes = max(rest_minutes, final_rest_mins)
        reasons.append(f"Championship final minimum rest ({final_rest_mins}m)")

    next_eligible = last_end + timedelta(minutes=rest_minutes)
    return {
        "player_id": player_id,
        "last_match_end": last_end,
        "calculated_rest_minutes": rest_minutes,
        "next_eligible_time": next_eligible,
        "workload_level": workload_level,
        "reason": "; ".join(reasons),
    }
