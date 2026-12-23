import os
import tempfile
import unittest
from datetime import date

from app import create_app
from app.domain.models import Category, Group, Match, Participant, Tournament, User, db
from app.web.controllers.category.helpers import start_single_category


class RoundRobinGroupsAndSwapTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_fd, cls.db_path = tempfile.mkstemp(suffix=".db")
        os.close(cls.db_fd)

        class TestConfig:
            TESTING = True
            SECRET_KEY = "test-secret-key"
            SQLALCHEMY_DATABASE_URI = f"sqlite:///{cls.db_path}"
            SQLALCHEMY_TRACK_MODIFICATIONS = False
            WTF_CSRF_ENABLED = False
            UPLOAD_FOLDER = tempfile.mkdtemp()

        cls.app = create_app(TestConfig)
        cls.app_context = cls.app.app_context()
        cls.app_context.push()
        with cls.app.app_context():
            db.create_all()

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        cls.app_context.pop()
        if os.path.exists(cls.db_path):
            os.remove(cls.db_path)

    def setUp(self):
        self.client = self.app.test_client()
        Match.query.delete()
        Participant.query.delete()
        Group.query.delete()
        Category.query.delete()
        Tournament.query.delete()
        User.query.delete()
        db.session.commit()

        self.admin = User(
            username="admin_rr_grp",
            email="admin_rr_grp@example.com",
            role="admin",
        )
        self.admin.set_password("TestPass123!")
        db.session.add(self.admin)
        db.session.commit()

    def _login_admin(self):
        with self.client.session_transaction() as sess:
            sess["user_id"] = self.admin.id
            sess["username"] = self.admin.username
            sess["role"] = self.admin.role

    def test_balanced_split_late_entry_balancing_and_group_swap(self):
        self._login_admin()
        t = Tournament(
            user_id=self.admin.id,
            name="Balanced RR Open",
            url_slug="balanced-rr-open",
            status="in_progress",
            start_date=date(2026, 12, 20),
            end_date=date(2026, 12, 21),
        )
        db.session.add(t)
        db.session.flush()

        cat = Category(
            tournament_id=t.id,
            name="Mens RR",
            format="round_robin",
            status="setup",
            num_groups=2,
            teams_per_group=5,
        )
        db.session.add(cat)
        db.session.flush()

        for i in range(1, 7):
            db.session.add(Participant(tournament_id=t.id, category_id=cat.id, name=f"Player {i}"))
        db.session.commit()

        # Before launching fixtures: Manage page shows Round Robin Group Allocation & Player Swap
        resp_manage_setup = self.client.get(f"/tournaments/{t.url_slug}/categories/{cat.id}/manage")
        self.assertEqual(resp_manage_setup.status_code, 200)
        self.assertIn(b"Round Robin Group Allocation", resp_manage_setup.data)

        # Auto-distribute groups in setup, then swap & move players pre-launch
        resp_alloc = self.client.post(
            f"/tournaments/{t.url_slug}/categories/{cat.id}/allocate-rr-groups",
            data={"force": "1"},
            follow_redirects=True,
        )
        self.assertEqual(resp_alloc.status_code, 200)

        groups = Group.query.filter_by(category_id=cat.id).order_by(Group.id).all()
        self.assertEqual(len(groups), 2)
        pa = Participant.query.filter_by(category_id=cat.id, group_id=groups[0].id).first()
        pb = Participant.query.filter_by(category_id=cat.id, group_id=groups[1].id).first()
        resp_swap = self.client.post(
            f"/tournaments/{t.url_slug}/categories/{cat.id}/swap-rr-players",
            data={
                "mode": "swap",
                "next_target": "manage",
                "player_a_id": pa.id,
                "player_b_id": pb.id,
            },
            follow_redirects=True,
        )
        self.assertEqual(resp_swap.status_code, 200)
        db.session.refresh(pa)
        db.session.refresh(pb)
        self.assertEqual(pa.group_id, groups[1].id)
        self.assertEqual(pb.group_id, groups[0].id)

        start_single_category(cat, t)

        # Pre-launch swap must be preserved after launching fixtures
        db.session.refresh(pa)
        db.session.refresh(pb)
        self.assertEqual(pa.group_id, groups[1].id)
        self.assertEqual(pb.group_id, groups[0].id)

        # Once fixtures are generated, Swap UI must disappear on both view.html and manage.html
        resp_view = self.client.get(f"/tournaments/{t.url_slug}/categories/{cat.id}")
        self.assertEqual(resp_view.status_code, 200)
        self.assertNotIn(b"Swap or Move Player Between Groups", resp_view.data)
        self.assertIn(b"rr-fixtures-table", resp_view.data)

        resp_manage_after = self.client.get(f"/tournaments/{t.url_slug}/categories/{cat.id}/manage")
        self.assertEqual(resp_manage_after.status_code, 200)
        self.assertNotIn(b"Round Robin Group Allocation", resp_manage_after.data)
        counts = sorted(
            Participant.query.filter_by(category_id=cat.id, group_id=g.id).count() for g in groups
        )
        # 6 players across 2 groups of max 5 -> 3-3 balanced split
        self.assertEqual(counts, [3, 3])

        # 7th player enters -> 4-3
        resp7 = self.client.post(
            f"/tournaments/{t.url_slug}/categories/{cat.id}/manage",
            data={
                "action": "add_participant",
                "participant_name": "Player 7",
                "participant_mobile": "9876543207",
                "participant_dob": "2001-05-10",
                "participant_gender": "Male",
                "participant_academy_choice": "independent",
            },
            follow_redirects=False,
        )
        self.assertEqual(resp7.status_code, 302)
        counts_7 = sorted(
            Participant.query.filter_by(category_id=cat.id, group_id=g.id).count() for g in groups
        )
        self.assertEqual(counts_7, [3, 4])

        # 8th player enters -> must fill the smaller (3) group first -> 4-4
        resp8 = self.client.post(
            f"/tournaments/{t.url_slug}/categories/{cat.id}/manage",
            data={
                "action": "add_participant",
                "participant_name": "Player 8",
                "participant_mobile": "9876543208",
                "participant_dob": "2001-05-10",
                "participant_gender": "Male",
                "participant_academy_choice": "independent",
            },
            follow_redirects=False,
        )
        self.assertEqual(resp8.status_code, 302)
        counts_8 = sorted(
            Participant.query.filter_by(category_id=cat.id, group_id=g.id).count() for g in groups
        )
        self.assertEqual(counts_8, [4, 4])

        # Once fixtures are generated, swap POST must be blocked
        resp_blocked = self.client.post(
            f"/tournaments/{t.url_slug}/categories/{cat.id}/swap-rr-players",
            data={"mode": "swap", "player_a_id": pb.id, "player_b_id": pa.id},
            follow_redirects=True,
        )
        self.assertEqual(resp_blocked.status_code, 200)
        self.assertIn(b"Cannot swap or move players once fixtures are generated.", resp_blocked.data)
