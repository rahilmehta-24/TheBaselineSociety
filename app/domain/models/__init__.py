"""Domain ORM models package — re-exports all models and db for backward compatibility."""

from app.domain.models.base import db
from app.domain.models.academy import (
    Academy,
    AcademyAnnouncement,
    AcademyApplication,
    AcademyBatch,
    AcademyMember,
    GuardianConsent,
)
from app.domain.models.finance import (
    AuditLog,
    ParticipantImportBatch,
    TournamentExpense,
    TournamentSponsor,
)
from app.domain.models.match import Match, MatchAttachment, MatchScoreRevision
from app.domain.models.staff import (
    DeviceRegistration,
    InAppNotification,
    TournamentStaff,
    TournamentStaffRole,
    UserNotificationPreferences,
)
from app.domain.models.tournament import (
    Category,
    Group,
    Participant,
    Tournament,
    TournamentSettings,
)
from app.domain.models.user import (
    AccountLinkRequest,
    Player,
    PlayerCategoryTier,
    PlayerTournamentRecord,
    RefreshToken,
    Registration,
    TeamMember,
    User,
    UserSession,
    calculate_age_from_dob,
    determine_age_category,
    estimate_dob_from_age,
)

__all__ = [
    "db",
    "Tournament",
    "Category",
    "Group",
    "Participant",
    "TournamentSettings",
    "Match",
    "MatchAttachment",
    "MatchScoreRevision",
    "User",
    "RefreshToken",
    "UserSession",
    "AccountLinkRequest",
    "Player",
    "calculate_age_from_dob",
    "estimate_dob_from_age",
    "determine_age_category",
    "PlayerTournamentRecord",
    "PlayerCategoryTier",
    "TeamMember",
    "Registration",
    "Academy",
    "AcademyBatch",
    "AcademyMember",
    "AcademyApplication",
    "AcademyAnnouncement",
    "GuardianConsent",
    "TournamentStaffRole",
    "TournamentStaff",
    "DeviceRegistration",
    "InAppNotification",
    "UserNotificationPreferences",
    "AuditLog",
    "ParticipantImportBatch",
    "TournamentExpense",
    "TournamentSponsor",
]
