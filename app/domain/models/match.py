"""Match, MatchAttachment, and MatchScoreRevision ORM models."""

from sqlalchemy.orm import validates

from app.domain.models.base import db
from app.services.utils.time_utils import now_utc
from app.services.utils.validation import blank_to_none, normalize_court_name


class Match(db.Model):
    __tablename__ = "matches"

    id = db.Column(db.Integer, primary_key=True)
    tournament_id = db.Column(db.Integer, db.ForeignKey("tournaments.id"), nullable=False)
    category_id = db.Column(
        db.Integer, db.ForeignKey("categories.id")
    )  # Nullable for backward compatibility
    group_id = db.Column(db.Integer, db.ForeignKey("groups.id"))  # For group stage matches
    round = db.Column(db.Integer, nullable=False)
    match_number = db.Column(db.Integer, nullable=False)
    participant1_id = db.Column(db.Integer, db.ForeignKey("participants.id"))
    participant2_id = db.Column(db.Integer, db.ForeignKey("participants.id"))
    winner_id = db.Column(db.Integer, db.ForeignKey("participants.id"))
    score1 = db.Column(db.String(50))
    score2 = db.Column(db.String(50))
    bracket_type = db.Column(db.String(20), default="main")  # main, winners, losers
    match_type = db.Column(db.String(20), default="knockout")  # knockout, group_stage, round_robin
    status = db.Column(db.String(20), default="pending")  # pending, in_progress, completed
    scheduled_time = db.Column(db.DateTime)
    scheduled_date = db.Column(db.Date)  # Match calendar day
    scheduled_end_time = db.Column(db.DateTime)  # Estimated finish time
    is_not_before = db.Column(
        db.Boolean, default=False
    )  # True if match is 'Not Before (Followed By)'
    court_name = db.Column(db.String(100))  # e.g. "Court 1", assigned by scheduler
    completed_at = db.Column(db.DateTime)
    actual_start_time = db.Column(db.DateTime, nullable=True)
    actual_end_time = db.Column(db.DateTime, nullable=True)
    manual_lock = db.Column(db.Boolean, default=False, nullable=False)
    overflow = db.Column(db.Boolean, default=False, nullable=False)
    is_bye = db.Column(db.Boolean, default=False, nullable=False)
    lock_version = db.Column(db.Integer, default=1, nullable=False)
    match_stage = db.Column(
        db.String(20), nullable=True
    )  # 'group', 'quarterfinal', 'semifinal', 'final', 'third_place'
    is_final_group_round = db.Column(db.Boolean, default=False)
    win_by_margin = db.Column(db.Integer, nullable=True)
    score_cap = db.Column(db.Integer, nullable=True)
    estimated_duration_minutes = db.Column(db.Integer, nullable=True)
    actual_duration_minutes = db.Column(db.Integer, nullable=True)
    rescheduling_history_json = db.Column(db.Text, nullable=True)
    unscheduled_reason = db.Column(db.Text, nullable=True)

    # Match-specific scoring overrides (only for knockout)
    scoring_format = db.Column(db.String(20))  # 'games', 'points', or None to inherit
    num_sets = db.Column(db.Integer)
    games_per_set = db.Column(db.Integer)
    points_to_win = db.Column(db.Integer)

    # Rubber & sub-match hierarchy
    parent_match_id = db.Column(
        db.Integer, db.ForeignKey("matches.id", ondelete="CASCADE"), nullable=True
    )
    rubber_type = db.Column(db.String(20), nullable=True)  # 'singles', 'doubles_1', 'doubles_2'
    rubber_number = db.Column(db.Integer, nullable=True)  # 1, 2, 3

    # Specific player assignments for the rubber
    p1_player1_id = db.Column(db.Integer, db.ForeignKey("players.id"), nullable=True)
    p1_player2_id = db.Column(db.Integer, db.ForeignKey("players.id"), nullable=True)
    p2_player1_id = db.Column(db.Integer, db.ForeignKey("players.id"), nullable=True)
    p2_player2_id = db.Column(db.Integer, db.ForeignKey("players.id"), nullable=True)
    p1_out_player_id = db.Column(db.Integer, db.ForeignKey("players.id"), nullable=True)
    p2_out_player_id = db.Column(db.Integer, db.ForeignKey("players.id"), nullable=True)
    no_draw_reason = db.Column(db.String(30), nullable=True)  # 'DUMMY', 'ABSENT', or None

    # Relationships for participants
    participant1 = db.relationship(
        "Participant", foreign_keys=[participant1_id], backref="matches_as_p1"
    )
    participant2 = db.relationship(
        "Participant", foreign_keys=[participant2_id], backref="matches_as_p2"
    )
    winner = db.relationship("Participant", foreign_keys=[winner_id], backref="matches_won")

    # Sub-matches relationship and player rubber relationships
    sub_matches = db.relationship(
        "Match",
        backref=db.backref("parent_fixture", remote_side=[id]),
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    p1_player1 = db.relationship("Player", foreign_keys=[p1_player1_id])
    p1_player2 = db.relationship("Player", foreign_keys=[p1_player2_id])
    p2_player1 = db.relationship("Player", foreign_keys=[p2_player1_id])
    p2_player2 = db.relationship("Player", foreign_keys=[p2_player2_id])

    __table_args__ = (
        db.Index("idx_matches_category_round_num", "category_id", "round", "match_number"),
    )

    @validates("court_name")
    def _validate_court_name(self, _key, value):
        return normalize_court_name(value)

    @validates("score1", "score2")
    def _validate_scores(self, _key, value):
        return blank_to_none(value)


class MatchAttachment(db.Model):
    __tablename__ = "match_attachments"

    id = db.Column(db.Integer, primary_key=True)
    match_id = db.Column(db.Integer, db.ForeignKey("matches.id"), nullable=False)
    participant_id = db.Column(db.Integer, db.ForeignKey("participants.id"), nullable=False)
    file_path = db.Column(db.String(500), nullable=False)
    uploaded_at = db.Column(db.DateTime, default=now_utc)

    match = db.relationship(
        "Match", backref=db.backref("attachments", cascade="all, delete-orphan")
    )
    participant = db.relationship(
        "Participant", backref=db.backref("attachments", cascade="all, delete-orphan")
    )


class MatchScoreRevision(db.Model):
    __tablename__ = "match_score_revisions"

    id = db.Column(db.Integer, primary_key=True)
    match_id = db.Column(
        db.Integer, db.ForeignKey("matches.id", ondelete="CASCADE"), nullable=False
    )
    edited_by_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    previous_score1 = db.Column(db.String(50), nullable=True)
    previous_score2 = db.Column(db.String(50), nullable=True)
    previous_winner_id = db.Column(db.Integer, nullable=True)
    new_score1 = db.Column(db.String(50), nullable=True)
    new_score2 = db.Column(db.String(50), nullable=True)
    new_winner_id = db.Column(db.Integer, nullable=True)
    reason = db.Column(db.String(255), nullable=False)
    explanation = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=now_utc)

    match = db.relationship(
        "Match", backref=db.backref("score_revisions", cascade="all, delete-orphan")
    )
    edited_by = db.relationship("User")
