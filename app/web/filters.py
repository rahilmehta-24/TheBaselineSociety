"""Jinja2 template filters for The Baseline Society."""

import re
import markupsafe


def register_template_filters(app) -> None:
    """Register all custom Jinja2 template filters on the Flask app."""
    from app.services.utils.time_utils import format_datetime_ist

    @app.template_filter("ist")
    def to_ist_filter(dt, format_str="%d %b %Y, %H:%M"):
        return format_datetime_ist(dt, format_str)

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
