"""Audit users with linked Player profiles who have no email_verified_at timestamp."""

from app import create_app, db
from app.domain.models import Player, User


def main() -> None:
    app = create_app()
    with app.app_context():
        rows = (
            db.session.query(User, Player)
            .join(Player, Player.user_id == User.id)
            .filter(User.email_verified_at.is_(None), User.role != "deleted")
            .order_by(User.id.asc())
            .all()
        )
        print(f"Found {len(rows)} user-player links without email_verified_at:")
        for user, player in rows:
            print(
                f"  user_id={user.id} username={user.username} email={user.email} "
                f"verified={user.is_email_verified} -> player_id={player.id} player_name={player.name}"
            )


if __name__ == "__main__":
    main()
