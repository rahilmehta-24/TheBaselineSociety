"""Jinja2 template filters for The Baseline Society."""

import re
import markupsafe


def register_template_filters(app) -> None:
    """Register all custom Jinja2 template filters on the Flask app."""
    from app.services.utils.time_utils import format_datetime_ist

    @app.template_filter("ist")
    def to_ist_filter(dt, format_str="%d %b %Y, %H:%M"):
        return format_datetime_ist(dt, format_str)

    @app.template_filter("category_daily_schedule")
    def category_daily_schedule_filter(category):
        """Format per-day category windows as 'Dec 19 06:00 - 11:30, Dec 20 06:00 - 11:30 IST'."""
        import json
        from datetime import date, timedelta

        if not category:
            return ""

        parts = []
        raw_ds = getattr(category, "daily_schedule", None)
        if raw_ds:
            try:
                ds_map = json.loads(raw_ds) if isinstance(raw_ds, str) else raw_ds
            except Exception:
                ds_map = {}
            if isinstance(ds_map, dict) and ds_map:
                for d_str in sorted(ds_map.keys()):
                    win = ds_map.get(d_str) or {}
                    try:
                        d_obj = date.fromisoformat(str(d_str).strip())
                        d_label = d_obj.strftime("%b %d")
                    except Exception:
                        d_label = str(d_str)
                    st = str(win.get("start") or getattr(category, "start_time", None) or "09:00").strip()
                    et = str(win.get("end") or getattr(category, "end_time", None) or "19:00").strip()
                    parts.append(f"{d_label} {st} - {et}")

        if not parts and getattr(category, "start_date", None):
            cur = category.start_date
            end_d = getattr(category, "end_date", None) or cur
            st = str(getattr(category, "start_time", None) or "09:00").strip()
            et = str(getattr(category, "end_time", None) or "19:00").strip()
            while cur <= end_d:
                parts.append(f"{cur.strftime('%b %d')} {st} - {et}")
                cur += timedelta(days=1)

        return f"{', '.join(parts)} IST" if parts else ""

    @app.template_filter("format_tennis_score")
    def format_tennis_score(score_str):
        if not score_str:
            return ""
        escaped = markupsafe.escape(score_str)
        formatted = re.sub(r"\((\d+)\)", r"<sup>\1</sup>", str(escaped))
        return markupsafe.Markup(formatted)

    @app.template_filter("display_match_score")
    def display_match_score_filter(match):
        """
        Formats a match scoreline for display:
        - If score1 and score2 are numeric totals (e.g. team ties 17 and 4): '17 – 4'
        - If score1 contains '-' (e.g. '6-4, 6-3'): formats with tiebreak superscripts
        - If only score1 is present: returns score1
        """
        if not match:
            return ""
        if isinstance(match, str):
            s1, s2 = match, None
        elif isinstance(match, dict):
            s1, s2 = match.get("score1"), match.get("score2")
        else:
            s1, s2 = getattr(match, "score1", None), getattr(match, "score2", None)

        s1_str = str(s1).strip() if s1 is not None else ""
        s2_str = str(s2).strip() if s2 is not None else ""

        if not s1_str and not s2_str:
            return ""
        if s1_str == "W/O" or s2_str == "W/O":
            return "W/O"

        esc_s1 = str(markupsafe.escape(s1_str))
        esc_s2 = str(markupsafe.escape(s2_str))

        if esc_s1 and esc_s2 and "-" not in s1_str and "-" not in s2_str:
            return markupsafe.Markup(f"{esc_s1} \u2013 {esc_s2}")
        if esc_s1 and "-" in s1_str:
            formatted = re.sub(r"\((\d+)\)", r"<sup>\1</sup>", esc_s1)
            if ("RET" in s1_str or "RET" in s2_str) and "RET" not in formatted:
                formatted = f"{formatted}, RET"
            return markupsafe.Markup(formatted)
        if esc_s1 and esc_s2:
            return markupsafe.Markup(f"{esc_s1} \u2013 {esc_s2}")
        return markupsafe.Markup(esc_s1 or esc_s2)

    @app.template_filter("participant_players")
    def participant_players_filter(participant):
        from app.services.utils.scheduler import extract_participant_players

        return extract_participant_players(participant)

    @app.template_filter("nl2br")
    def nl2br_filter(s):
        if not s:
            return ""
        return markupsafe.Markup(markupsafe.escape(s).replace("\n", "<br>\n"))

    @app.template_filter("rich_description")
    def rich_description_filter(s):
        if not s:
            return ""
        from app.services.utils.validation import render_rich_description_html

        return markupsafe.Markup(render_rich_description_html(s))

    @app.template_filter("division_gender")
    def division_gender_filter(gender, age_category=None):
        from app.domain.constants import format_division_gender

        return format_division_gender(gender, age_category)
