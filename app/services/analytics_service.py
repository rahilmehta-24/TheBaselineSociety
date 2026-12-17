import json
import math
import re
from collections import Counter, defaultdict
from typing import Any, Dict, List

from app.domain.models import (
    AcademyMember,
    Category,
    Match,
    Participant,
    Player,
    Registration,
    Tournament,
    TournamentExpense,
    TournamentSponsor,
)
from app.services.utils.time_utils import format_datetime_ist

EXPENSE_CATEGORY_META = {
    "venue": {"label": "Venue / Courts", "color": "#0F3D2E", "bg": "rgba(15, 61, 46, 0.08)"},
    "balls": {"label": "Balls & Gear", "color": "#B5593A", "bg": "rgba(181, 89, 58, 0.10)"},
    "trophies": {
        "label": "Trophies & Medals",
        "color": "#7A5F1E",
        "bg": "rgba(201, 165, 92, 0.16)",
    },
    "prizes": {"label": "Prize Purse", "color": "#059669", "bg": "rgba(5, 150, 105, 0.10)"},
    "staff": {"label": "Umpires & Staff", "color": "#0284C7", "bg": "rgba(2, 132, 199, 0.10)"},
    "hospitality": {
        "label": "Hospitality",
        "color": "#475569",
        "bg": "rgba(100, 116, 139, 0.12)",
    },
    "marketing": {"label": "Marketing", "color": "#7C3AED", "bg": "rgba(124, 58, 237, 0.10)"},
    "other": {"label": "Miscellaneous", "color": "#64748B", "bg": "rgba(100, 116, 139, 0.10)"},
}

SPONSOR_TIER_META = {
    "Title Sponsor": {"color": "#7A5F1E", "bg": "rgba(201, 165, 92, 0.18)"},
    "Co-Sponsor": {"color": "#0284C7", "bg": "rgba(2, 132, 199, 0.12)"},
    "Equipment": {"color": "#0F3D2E", "bg": "rgba(15, 61, 46, 0.10)"},
    "Nutrition": {"color": "#059669", "bg": "rgba(5, 150, 105, 0.12)"},
    "Medical": {"color": "#DC2626", "bg": "rgba(220, 38, 38, 0.10)"},
    "Associate": {"color": "#475569", "bg": "rgba(100, 116, 139, 0.12)"},
}


def _participant_fee_for_category(participant: Participant) -> float:
    if participant.category:
        return float(
            getattr(participant.category, "team_entry_fee", participant.category.entry_fee or 0.0)
            or 0.0
        )
    return 0.0


def _collect_entry_collections(tournament_id: int) -> Dict[str, Any]:
    """Collects verified and pending player entry fee revenues without double-counting."""
    registrations = Registration.query.filter_by(tournament_id=tournament_id).all()
    participants = Participant.query.filter_by(tournament_id=tournament_id).all()

    online_revenue = 0.0
    cash_revenue = 0.0
    cash_paid_count = 0
    pending_receivables = 0.0
    cash_pending_receivables = 0.0
    pending_count = 0
    cash_pending_count = 0
    approval_pending_count = 0
    paid_entries_count = 0

    category_revenue_map = defaultdict(float)
    reg_key_set = set()
    pending_reg_key_set = set()

    for reg in registrations:
        amt = float(reg.amount_due or 0.0)
        method = (reg.payment_method or "online").strip().lower()

        if reg.status == "approved" and reg.payment_status == "paid":
            reg_key_set.add((reg.category_id, reg.player_id))
            if method == "cash":
                cash_revenue += amt
                cash_paid_count += 1
            elif method != "free":
                online_revenue += amt
            if amt > 0 or method == "free":
                paid_entries_count += 1
            if reg.category_id:
                category_revenue_map[reg.category_id] += amt
        elif reg.status == "approved" and reg.payment_status == "pending":
            pending_reg_key_set.add((reg.category_id, reg.player_id))
            pending_receivables += amt
            pending_count += 1
            if method == "cash":
                cash_pending_receivables += amt
                cash_pending_count += 1
        elif reg.status == "pending":
            pending_reg_key_set.add((reg.category_id, reg.player_id))
            pending_receivables += amt
            pending_count += 1
            approval_pending_count += 1
            if method == "cash":
                cash_pending_receivables += amt
                cash_pending_count += 1

    # Account for paid/pending manual/late participants without a Registration record
    for p in participants:
        key = (p.category_id, p.player_id)
        if p.player_id and (key in reg_key_set or key in pending_reg_key_set):
            continue
        p_status = (p.payment_status or "paid").strip().lower()
        p_method = (p.payment_method or "online").strip().lower()
        if p_status == "paid" and p_method != "free":
            fee = _participant_fee_for_category(p)
            if p_method == "cash":
                cash_revenue += fee
                cash_paid_count += 1
            else:
                online_revenue += fee
            paid_entries_count += 1
            if p.category_id:
                category_revenue_map[p.category_id] += fee
        elif p_status == "pending" and p_method != "free":
            fee = _participant_fee_for_category(p)
            pending_receivables += fee
            pending_count += 1
            if p_method == "cash":
                cash_pending_receivables += fee
                cash_pending_count += 1

    return {
        "online_revenue": round(online_revenue, 2),
        "cash_revenue": round(cash_revenue, 2),
        "cash_paid_count": cash_paid_count,
        "player_revenue": round(online_revenue + cash_revenue, 2),
        "pending_receivables": round(pending_receivables, 2),
        "cash_pending_receivables": round(cash_pending_receivables, 2),
        "pending_count": pending_count,
        "cash_pending_count": cash_pending_count,
        "approval_pending_count": approval_pending_count,
        "paid_entries_count": paid_entries_count,
        "total_enrolled_count": len(participants),
        "category_revenue_map": dict(category_revenue_map),
    }


def calculate_tournament_pnl(tournament: Tournament) -> Dict[str, Any]:
    """Calculates complete financial KPIs, P&L, break-even metrics, and income distribution."""
    entries = _collect_entry_collections(tournament.id)
    expenses = (
        TournamentExpense.query.filter_by(tournament_id=tournament.id)
        .order_by(TournamentExpense.incurred_date.desc(), TournamentExpense.created_at.desc())
        .all()
    )
    sponsors = (
        TournamentSponsor.query.filter_by(tournament_id=tournament.id)
        .order_by(TournamentSponsor.amount.desc(), TournamentSponsor.created_at.desc())
        .all()
    )

    total_expenses = round(sum(float(e.amount or 0.0) for e in expenses), 2)
    expenses_by_cat = defaultdict(float)
    for exp in expenses:
        expenses_by_cat[exp.category or "other"] += float(exp.amount or 0.0)

    received_sponsors = round(
        sum(float(s.amount or 0.0) for s in sponsors if (s.status or "received") == "received"), 2
    )
    pledged_sponsors = round(
        sum(float(s.amount or 0.0) for s in sponsors if (s.status or "").lower() == "pledged"), 2
    )

    player_rev = entries["player_revenue"]
    total_income = round(player_rev + received_sponsors, 2)
    net_surplus = round(total_income - total_expenses, 2)
    profit_margin_pct = round((net_surplus / total_income * 100.0), 1) if total_income > 0 else 0.0

    # Income Source Distribution Percentages
    if total_income > 0:
        online_pct = round((entries["online_revenue"] / total_income) * 100.0, 1)
        sponsor_pct = round((received_sponsors / total_income) * 100.0, 1)
        cash_pct = round(max(0.0, 100.0 - online_pct - sponsor_pct), 1)
    else:
        online_pct = sponsor_pct = cash_pct = 0.0

    # Break-even math: cover expenses that aren't already covered by sponsorship, or total expenses against avg entry fee
    fees = [
        float(getattr(c, "team_entry_fee", c.entry_fee or 0.0) or 0.0)
        for c in (tournament.categories or [])
        if float(getattr(c, "team_entry_fee", c.entry_fee or 0.0) or 0.0) > 0
    ]
    if entries["paid_entries_count"] > 0 and player_rev > 0:
        avg_fee = player_rev / entries["paid_entries_count"]
    elif fees:
        avg_fee = sum(fees) / len(fees)
    else:
        avg_fee = 0.0

    current_entries = entries["total_enrolled_count"]
    if total_expenses > 0 and avg_fee > 0:
        breakeven_entries = int(math.ceil(total_expenses / avg_fee))
        breakeven_pct = (
            min(100, int(round((current_entries / breakeven_entries) * 100)))
            if breakeven_entries > 0
            else 100
        )
        breakeven_target_ratio = (
            int(round((current_entries / breakeven_entries) * 100))
            if breakeven_entries > 0
            else 100
        )
        breakeven_exceeded = net_surplus >= 0 and current_entries >= breakeven_entries
    else:
        breakeven_entries = 0
        breakeven_pct = 100 if total_income >= total_expenses else 0
        breakeven_target_ratio = 100 if total_income >= total_expenses else 0
        breakeven_exceeded = total_expenses == 0 or net_surplus >= 0

    return {
        "online_revenue": entries["online_revenue"],
        "cash_revenue": entries["cash_revenue"],
        "cash_paid_count": entries["cash_paid_count"],
        "player_revenue": player_rev,
        "received_sponsors": received_sponsors,
        "pledged_sponsors": pledged_sponsors,
        "total_income": total_income,
        "total_expenses": total_expenses,
        "net_surplus": net_surplus,
        "profit_margin_pct": profit_margin_pct,
        "pending_receivables": entries["pending_receivables"],
        "cash_pending_receivables": entries["cash_pending_receivables"],
        "pending_count": entries["pending_count"],
        "cash_pending_count": entries["cash_pending_count"],
        "approval_pending_count": entries["approval_pending_count"],
        "total_enrolled_count": current_entries,
        "paid_entries_count": entries["paid_entries_count"],
        "expenses": expenses,
        "expenses_count": len(expenses),
        "expenses_by_cat": dict(expenses_by_cat),
        "sponsors": sponsors,
        "sponsors_count": len(sponsors),
        "online_pct": online_pct,
        "sponsor_pct": sponsor_pct,
        "cash_pct": cash_pct,
        "avg_entry_fee": round(avg_fee, 2),
        "breakeven_entries": breakeven_entries,
        "breakeven_pct": breakeven_pct,
        "breakeven_target_ratio": breakeven_target_ratio,
        "breakeven_exceeded": breakeven_exceeded,
        "category_revenue_map": entries["category_revenue_map"],
    }


def get_category_revenue_contributions(
    tournament: Tournament, category_revenue_map: Dict[int, float]
) -> List[Dict[str, Any]]:
    """Computes per-category participation, gross revenue, and revenue share %."""
    categories = Category.query.filter_by(tournament_id=tournament.id).all()
    total_player_rev = sum(category_revenue_map.values())
    rows = []

    for cat in categories:
        entries_count = len(cat.participants or [])
        gross_rev = round(float(category_revenue_map.get(cat.id, 0.0)), 2)
        team_fee = float(getattr(cat, "team_entry_fee", cat.entry_fee or 0.0) or 0.0)
        share_pct = (
            round((gross_rev / total_player_rev) * 100.0, 1) if total_player_rev > 0 else 0.0
        )

        rows.append(
            {
                "id": cat.id,
                "name": cat.name,
                "is_doubles": bool(getattr(cat, "is_doubles", False)),
                "entries_count": entries_count,
                "unit_label": "pairs" if getattr(cat, "is_doubles", False) else "players",
                "team_fee": team_fee,
                "gross_revenue": gross_rev,
                "share_pct": share_pct,
            }
        )

    rows.sort(key=lambda r: (r["gross_revenue"], r["entries_count"]), reverse=True)
    return rows


def get_academy_leaderboard(tournament: Tournament) -> Dict[str, Any]:
    """Ranks contributing academies and clubs by registered entries and revenue."""
    participants = Participant.query.filter_by(tournament_id=tournament.id).all()
    registrations = Registration.query.filter_by(
        tournament_id=tournament.id, status="approved"
    ).all()

    reg_by_key = {(r.category_id, r.player_id): r for r in registrations}
    player_ids = [p.player_id for p in participants if p.player_id]
    players_map = (
        {pl.id: pl for pl in Player.query.filter(Player.id.in_(player_ids)).all()}
        if player_ids
        else {}
    )

    user_ids = [pl.user_id for pl in players_map.values() if pl.user_id]
    membership_map = {}
    if user_ids:
        memberships = AcademyMember.query.filter(
            AcademyMember.user_id.in_(user_ids), AcademyMember.membership_status == "ACTIVE"
        ).all()
        for mem in memberships:
            if mem.academy:
                membership_map[mem.user_id] = mem.academy

    academy_stats = defaultdict(
        lambda: {
            "entries": 0,
            "revenue": 0.0,
            "players": set(),
            "categories": Counter(),
            "coach_names": Counter(),
        }
    )

    city_counts = Counter()
    for p in participants:
        reg = reg_by_key.get((p.category_id, p.player_id))
        player = players_map.get(p.player_id) if p.player_id else None

        academy_name = None
        coach_name = None
        city_name = None

        if reg and getattr(reg, "academy_snapshot", None):
            academy_name = reg.academy_snapshot.name
            city_name = reg.academy_snapshot.city
        elif player and player.user_id and player.user_id in membership_map:
            acad = membership_map[player.user_id]
            academy_name = acad.name
            city_name = acad.city
        elif player and player.academy:
            academy_name = player.academy.strip()

        if player and player.coach:
            coach_name = player.coach.strip()

        if city_name:
            city_counts[city_name.strip().title()] += 1
        elif player and player.address:
            # Take last word/segment as rough city heuristic if present
            addr_parts = [part.strip() for part in player.address.split(",") if part.strip()]
            if addr_parts:
                city_counts[addr_parts[-1].title()] += 1

        if not academy_name:
            academy_name = "Independent / Unaffiliated"

        fee = float(reg.amount_due or 0.0) if reg else _participant_fee_for_category(p)
        stat = academy_stats[academy_name]
        stat["entries"] += 1
        stat["revenue"] += fee
        stat["players"].add(p.player_id or p.name)
        if p.category:
            stat["categories"][p.category.name] += 1
        if coach_name:
            stat["coach_names"][coach_name] += 1

    ranked = []
    for name, st in academy_stats.items():
        if name == "Independent / Unaffiliated" and len(academy_stats) > 1:
            continue
        top_cat = st["categories"].most_common(1)[0][0] if st["categories"] else "Mixed Events"
        top_coach = st["coach_names"].most_common(1)[0][0] if st["coach_names"] else None
        ranked.append(
            {
                "name": name,
                "entries": st["entries"],
                "unique_players": len(st["players"]),
                "revenue": round(st["revenue"], 2),
                "top_category": top_cat,
                "coach_name": top_coach,
            }
        )

    ranked.sort(key=lambda x: (x["entries"], x["revenue"]), reverse=True)

    # Local vs outstation breakdown based on host academy city or dominant city
    host_city = None
    if tournament.academy and tournament.academy.city:
        host_city = tournament.academy.city.strip().title()
    elif city_counts:
        host_city = city_counts.most_common(1)[0][0]

    total_city_known = sum(city_counts.values())
    if total_city_known > 0 and host_city:
        local_count = city_counts.get(host_city, 0)
        local_pct = int(round((local_count / total_city_known) * 100))
        outstation_pct = max(0, 100 - local_pct)
    else:
        local_pct = 100 if participants else 0
        outstation_pct = 0

    return {
        "leaderboard": ranked[:5],
        "independent_count": academy_stats["Independent / Unaffiliated"]["entries"]
        if "Independent / Unaffiliated" in academy_stats
        else 0,
        "local_pct": local_pct,
        "outstation_pct": outstation_pct,
        "host_city": host_city,
        "has_geo_data": total_city_known > 0,
    }


def _parse_court_list(tournament: Tournament) -> List[str]:
    courts = []
    if tournament.court_names:
        try:
            parsed = json.loads(tournament.court_names)
            if isinstance(parsed, list):
                courts = [str(c).strip() for c in parsed if str(c).strip()]
        except Exception:
            courts = [c.strip() for c in str(tournament.court_names).split(",") if c.strip()]
    if not courts:
        num = max(1, int(tournament.num_courts or 1))
        courts = [f"Court {i}" for i in range(1, num + 1)]
    return courts


def get_court_and_match_velocity(tournament: Tournament) -> Dict[str, Any]:
    """Computes court operational utilization, match timings, and schedule pace."""
    matches = Match.query.filter_by(tournament_id=tournament.id).all()
    configured_courts = _parse_court_list(tournament)

    # Include any court names actually assigned to matches
    court_names_seen = list(configured_courts)
    for m in matches:
        if m.court_name and m.court_name not in court_names_seen:
            court_names_seen.append(m.court_name)

    court_strips = []
    for cname in court_names_seen:
        c_matches = [m for m in matches if m.court_name == cname]
        total_c = len(c_matches)
        completed_c = sum(1 for m in c_matches if m.status == "completed")
        live_c = sum(1 for m in c_matches if m.status == "in_progress")
        upcoming_c = max(0, total_c - completed_c - live_c)

        if total_c > 0:
            completed_pct = int(round((completed_c / total_c) * 100))
            live_pct = int(round((live_c / total_c) * 100))
            upcoming_pct = max(0, 100 - completed_pct - live_pct)
        else:
            completed_pct = live_pct = upcoming_pct = 0

        court_strips.append(
            {
                "name": cname,
                "total": total_c,
                "completed": completed_c,
                "live": live_c,
                "upcoming": upcoming_c,
                "completed_pct": completed_pct,
                "live_pct": live_pct,
                "upcoming_pct": upcoming_pct,
            }
        )

    # Compute match durations from actual timestamps when available
    durations = []
    delay_deltas = []
    for m in matches:
        if m.status == "completed" and m.scheduled_time and m.completed_at:
            diff_mins = (m.completed_at - m.scheduled_time).total_seconds() / 60.0
            if 5.0 <= diff_mins <= 300.0:
                durations.append(diff_mins)
            if m.scheduled_end_time:
                delta_end = (m.completed_at - m.scheduled_end_time).total_seconds() / 60.0
                if -120.0 <= delta_end <= 240.0:
                    delay_deltas.append(delta_end)

    total_play_mins = int(round(sum(durations)))
    avg_duration_mins = int(round(sum(durations) / len(durations))) if durations else 0
    longest_duration_mins = int(round(max(durations))) if durations else 0

    def _fmt_mins(mins: int) -> str:
        if mins <= 0:
            return "—"
        hrs, rem = divmod(mins, 60)
        return f"{hrs}h {rem}m" if hrs > 0 else f"{rem} mins"

    if delay_deltas:
        avg_delta = int(round(sum(delay_deltas) / len(delay_deltas)))
        if avg_delta <= 5:
            pace_label = f"Courts On Time ({'+' if avg_delta >= 0 else ''}{avg_delta}m)"
            pace_status = "ontime"
        else:
            pace_label = f"Running Behind (+{avg_delta}m)"
            pace_status = "delayed"
    else:
        total_completed = sum(1 for m in matches if m.status == "completed")
        total_live = sum(1 for m in matches if m.status == "in_progress")
        if total_live > 0:
            pace_label = f"{total_live} Match{'es' if total_live > 1 else ''} Live"
            pace_status = "ontime"
        elif total_completed > 0:
            pace_label = f"{total_completed} Completed"
            pace_status = "ontime"
        else:
            pace_label = "Ready for Play"
            pace_status = "ontime"

    return {
        "court_strips": court_strips,
        "total_matches": len(matches),
        "completed_matches": sum(1 for m in matches if m.status == "completed"),
        "live_matches": sum(1 for m in matches if m.status == "in_progress"),
        "total_play_time_display": _fmt_mins(total_play_mins),
        "avg_duration_display": f"{avg_duration_mins} mins" if avg_duration_mins > 0 else "—",
        "longest_match_display": _fmt_mins(longest_duration_mins),
        "pace_label": pace_label,
        "pace_status": pace_status,
    }


def _is_walkover_or_default(match: Match) -> bool:
    combined = f"{match.score1 or ''} {match.score2 or ''}".lower()
    return any(
        token in combined for token in ["w/o", "wo", "walkover", "ret", "retired", "def", "default"]
    )


def _is_nail_biter(match: Match) -> bool:
    s1 = (match.score1 or "").strip()
    s2 = (match.score2 or "").strip()
    combined = f"{s1} {s2}"
    if not combined.strip() or _is_walkover_or_default(match):
        return False

    # Contains tiebreak or 3 sets (two or more set separators)
    if "(" in combined or combined.count(",") >= 2 or s1.count(",") >= 2:
        return True

    # Check single-set tight score like "7-5", "7-6", "6-4", "11-9"
    pairs = re.findall(r"(\d+)\s*[-–]\s*(\d+)", combined)
    if len(pairs) >= 3:
        return True
    for a_str, b_str in pairs:
        a, b = int(a_str), int(b_str)
        if max(a, b) >= 6 and abs(a - b) <= 2:
            return True
    return False


def get_match_quality_stats(tournament: Tournament) -> Dict[str, Any]:
    """Computes Nail-Biter Rate, Seeding Accuracy, Upset Count, and Walkover Rate."""
    matches = Match.query.filter_by(tournament_id=tournament.id, status="completed").all()
    total_completed = len(matches)

    if total_completed == 0:
        return {
            "total_completed": 0,
            "nail_biter_pct": 0.0,
            "seeding_accuracy_pct": 0.0,
            "upset_count": 0,
            "walkover_count": 0,
            "walkover_pct": 0.0,
            "quality_badge": "Pending Results",
        }

    nail_biters = sum(1 for m in matches if _is_nail_biter(m))
    walkovers = sum(1 for m in matches if _is_walkover_or_default(m))

    seeded_matches = 0
    seeded_expected_wins = 0
    upset_count = 0

    for m in matches:
        p1 = m.participant1
        p2 = m.participant2
        if not p1 or not p2 or not m.winner_id:
            continue

        s1 = p1.manual_seed or p1.seed
        s2 = p2.manual_seed or p2.seed
        if s1 is None and s2 is None:
            continue

        seeded_matches += 1
        # Lower seed number is stronger (Seed 1 > Seed 4 > Unseeded)
        if s1 is not None and s2 is not None:
            expected_winner_id = p1.id if s1 < s2 else p2.id
        elif s1 is not None:
            expected_winner_id = p1.id
        else:
            expected_winner_id = p2.id

        if m.winner_id == expected_winner_id:
            seeded_expected_wins += 1
        else:
            upset_count += 1

    nail_biter_pct = round((nail_biters / total_completed) * 100.0, 1)
    walkover_pct = round((walkovers / total_completed) * 100.0, 1)
    seeding_accuracy_pct = (
        round((seeded_expected_wins / seeded_matches) * 100.0, 1) if seeded_matches > 0 else 100.0
    )

    if nail_biter_pct >= 25 and walkover_pct <= 10:
        quality_badge = "High Quality"
    elif walkover_pct > 20:
        quality_badge = "High Defaults"
    else:
        quality_badge = "Competitive"

    return {
        "total_completed": total_completed,
        "nail_biter_pct": nail_biter_pct,
        "seeding_accuracy_pct": seeding_accuracy_pct,
        "upset_count": upset_count,
        "walkover_count": walkovers,
        "walkover_pct": walkover_pct,
        "quality_badge": quality_badge,
    }


def get_tournament_analytics_dashboard(tournament: Tournament) -> Dict[str, Any]:
    """Master aggregator returning all financial, operational, and match quality analytics."""
    pnl = calculate_tournament_pnl(tournament)
    categories_breakdown = get_category_revenue_contributions(
        tournament, pnl["category_revenue_map"]
    )
    academy_data = get_academy_leaderboard(tournament)
    velocity_data = get_court_and_match_velocity(tournament)
    quality_data = get_match_quality_stats(tournament)

    return {
        "pnl": pnl,
        "categories_breakdown": categories_breakdown,
        "academy_data": academy_data,
        "velocity": velocity_data,
        "quality": quality_data,
        "expense_meta": EXPENSE_CATEGORY_META,
        "sponsor_meta": SPONSOR_TIER_META,
    }


def build_financial_ledger_rows(tournament: Tournament) -> List[Dict[str, Any]]:
    """Builds chronological ledger rows of all inflows and outflows for CSV/PDF export."""
    rows = []

    registrations = Registration.query.filter_by(tournament_id=tournament.id).all()
    for reg in registrations:
        if reg.status == "approved" and reg.payment_status == "paid":
            cat_name = reg.category.name if reg.category else "General"
            player_name = reg.player.name if reg.player else "Player"
            partner_suffix = f" / {reg.partner_name}" if reg.partner_name else ""
            rows.append(
                {
                    "date": format_datetime_ist(reg.created_at, "%Y-%m-%d %H:%M"),
                    "sort_key": reg.created_at.isoformat() if reg.created_at else "",
                    "type": "INCOME",
                    "source": f"Entry Fee ({cat_name})",
                    "party": f"{player_name}{partner_suffix}",
                    "method": (reg.payment_method or "online").upper(),
                    "reference": reg.transaction_id or "-",
                    "amount": float(reg.amount_due or 0.0),
                }
            )

    sponsors = TournamentSponsor.query.filter_by(tournament_id=tournament.id).all()
    for sp in sponsors:
        rows.append(
            {
                "date": format_datetime_ist(sp.created_at, "%Y-%m-%d %H:%M"),
                "sort_key": sp.created_at.isoformat() if sp.created_at else "",
                "type": "INCOME" if (sp.status or "received") == "received" else "PLEDGED",
                "source": f"Sponsor ({sp.tier})",
                "party": sp.name,
                "method": (sp.payment_method or "bank_transfer").upper(),
                "reference": sp.deliverables or "-",
                "amount": float(sp.amount or 0.0),
            }
        )

    expenses = TournamentExpense.query.filter_by(tournament_id=tournament.id).all()
    for exp in expenses:
        date_str = (
            exp.incurred_date.strftime("%Y-%m-%d")
            if exp.incurred_date
            else format_datetime_ist(exp.created_at, "%Y-%m-%d")
        )
        rows.append(
            {
                "date": date_str,
                "sort_key": exp.created_at.isoformat() if exp.created_at else date_str,
                "type": "EXPENSE",
                "source": EXPENSE_CATEGORY_META.get(exp.category or "other", {}).get(
                    "label", "Expense"
                ),
                "party": exp.title,
                "method": (exp.payment_method or "cash").upper(),
                "reference": exp.reference_number or exp.notes or "-",
                "amount": -float(exp.amount or 0.0),
            }
        )

    rows.sort(key=lambda r: r["sort_key"], reverse=True)
    return rows
