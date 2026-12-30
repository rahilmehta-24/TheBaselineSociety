"""Public and player tournament registration routes."""

from app.services.utils.time_utils import now_utc

from flask import (
    current_app,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from app.core.security import (
    get_current_user,
)
from app.domain.models import (
    Academy,
    Category,
    Participant,
    Player,
    Registration,
    Tournament,
    TournamentStaff,
    User,
    calculate_age_from_dob,
    db,
    determine_age_category,
    estimate_dob_from_age,
)
from app.services.utils.validation import (
    validate_age,
    validate_dob,
    validate_email,
    validate_mobile,
    validate_name,
    validate_partner_name,
    validate_transaction_id,
)


from app.web.controllers.tournament import tournament_bp
from app.web.controllers.tournament.helpers import _user_can_access_internal_academy_tournament


def _get_player_registered_category_ids(tournament_id, player_id):
    """Return set of category IDs in which player_id already has a Participant or active Registration."""
    if not player_id:
        return set()
    part_rows = (
        db.session.query(Participant.category_id)
        .filter(
            Participant.tournament_id == tournament_id,
            Participant.category_id.isnot(None),
            db.or_(Participant.player_id == player_id, Participant.player2_id == player_id),
        )
        .all()
    )
    reg_rows = (
        db.session.query(Registration.category_id)
        .filter(
            Registration.tournament_id == tournament_id,
            Registration.category_id.isnot(None),
            Registration.status.in_(("pending", "approved")),
            db.or_(Registration.player_id == player_id, Registration.player2_id == player_id),
        )
        .all()
    )
    return {cid for (cid,) in part_rows} | {cid for (cid,) in reg_rows}


def cancel_registrations_for_participant(participant):
    """Cancel approved registrations tied to a removed Participant so player/partner can re-register."""
    if not participant or not participant.category_id:
        return
    player_ids = [pid for pid in (participant.player_id, participant.player2_id) if pid]
    if not player_ids:
        return
    matching_regs = Registration.query.filter(
        Registration.tournament_id == participant.tournament_id,
        Registration.category_id == participant.category_id,
        Registration.status == "approved",
        db.or_(
            Registration.player_id.in_(player_ids),
            Registration.player2_id.in_(player_ids),
        ),
    ).all()
    for reg in matching_regs:
        reg.status = "cancelled"


@tournament_bp.route("/t/<slug>/register", methods=["GET", "POST"])
@tournament_bp.route("/tournaments/<slug>/register", methods=["GET", "POST"])
def register_for_tournament(slug):
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()

    current_u = get_current_user()
    if not _user_can_access_internal_academy_tournament(current_u, tournament):
        flash(
            "This tournament is private to members of its host academy.",
            "error",
        )
        return redirect(url_for("academy.index"))

    # 1. Verification of tournament publication
    if not getattr(tournament, "is_published", True):
        flash("This tournament is not published.", "warning")
        return redirect(url_for("tournament.view_tournament", slug=slug, view="bracket"))

    # 2. Verification of tournament registration status
    reg_status = getattr(tournament, "registration_status", None)
    is_open = (
        reg_status == "OPEN" or tournament.status == "registration"
    ) and reg_status != "CLOSED"
    if not is_open:
        flash("Registration is currently closed for this tournament.", "warning")
        return redirect(url_for("tournament.view_tournament", slug=slug, view="bracket"))

    # 3. Verification of registration time window
    now = now_utc()
    if (
        reg_status != "OPEN"
        and tournament.registration_opens_at
        and now < tournament.registration_opens_at
    ):
        flash("Registration has not opened yet for this tournament.", "warning")
        return redirect(url_for("tournament.view_tournament", slug=slug, view="bracket"))

    if tournament.registration_closes_at and now > tournament.registration_closes_at:
        if tournament.status == "registration":
            tournament.status = "in_progress"
            db.session.commit()
        flash("Registration deadline has passed for this tournament.", "warning")
        return redirect(url_for("tournament.view_tournament", slug=slug, view="bracket"))

    categories = Category.query.filter_by(tournament_id=tournament.id).all()
    if categories and not any(getattr(c, "is_registration_open", True) for c in categories):
        flash("Registration is currently closed for all categories in this tournament.", "warning")
        return redirect(url_for("tournament.view_tournament", slug=slug, view="bracket"))
    registered_academies = (
        Academy.query.filter_by(status="ACTIVE").order_by(Academy.name.asc()).all()
    )

    is_admin = False
    if current_u:
        if current_u.role == "superadmin" or tournament.user_id == current_u.id:
            is_admin = True
        else:
            staff = TournamentStaff.query.filter_by(
                tournament_id=tournament.id, user_id=current_u.id
            ).first()
            if staff and staff.role in ("manager", "tournament_admin"):
                is_admin = True

    # Track registration page view on GET (exclude admin visits to keep view counts authentic)
    if request.method == "GET":
        session_view_key = f"viewed_reg_{tournament.id}"
        if not is_admin and not session.get(session_view_key):
            try:
                tournament.registration_views = (tournament.registration_views or 0) + 1
                db.session.commit()
                session[session_view_key] = True
            except Exception as e:
                db.session.rollback()
                current_app.logger.warning(
                    "Could not increment tournament registration views: %s", e
                )

    player = None
    if current_u:
        if not current_u.profile_completed and current_u.role not in ("admin", "superadmin"):
            flash(
                "Please complete your player profile before registering for a tournament.", "info"
            )
            return redirect(
                url_for(
                    "auth.complete_profile",
                    next=url_for("tournament.register_for_tournament", slug=slug),
                )
            )
        player = Player.query.filter_by(user_id=current_u.id).first()
        if not player:
            from app.services.user_service import ensure_user_profile

            player = ensure_user_profile(current_u.id)

    if request.method == "POST":
        if not (tournament.academy_id and getattr(tournament, "is_internal", False)):
            if "academy_choice" in request.form:
                raw_choice = (request.form.get("academy_choice") or "").strip()
                if not raw_choice:
                    flash("Please select your Academy / Club affiliation.", "error")
                    return redirect(url_for("tournament.register_for_tournament", slug=slug))
                if raw_choice == "other":
                    raw_other = (request.form.get("other_academy_name") or "").strip()
                    if len(raw_other) < 2:
                        flash("Please enter your academy or club name.", "error")
                        return redirect(url_for("tournament.register_for_tournament", slug=slug))

        category_ids = request.form.getlist("category_id", type=int)
        if not category_ids:
            flash("Please select at least one category.", "error")
            return redirect(url_for("tournament.register_for_tournament", slug=slug))

        selected_categories = Category.query.filter(Category.id.in_(category_ids)).all()

        # 4. Verification of category availability and capacity
        for cat in selected_categories:
            if (
                not getattr(cat, "is_registration_open", True)
                or getattr(cat, "registration_status", "OPEN") != "OPEN"
            ):
                flash(f"Registration for category '{cat.name}' is closed.", "error")
                return redirect(url_for("tournament.register_for_tournament", slug=slug))
            if cat.max_participants:
                current_parts = Participant.query.filter_by(category_id=cat.id).count()
                pending_regs = Registration.query.filter_by(
                    category_id=cat.id, status="pending"
                ).count()
                if (current_parts + pending_regs) >= cat.max_participants:
                    flash(f"Category '{cat.name}' has reached its participant capacity.", "error")
                    return redirect(url_for("tournament.register_for_tournament", slug=slug))

        # Calculate total fee (entry fee is per person; doubles teams pay per-person fee * 2)
        total_due = sum(
            getattr(
                cat,
                "team_entry_fee",
                (cat.entry_fee or 0.0) * (2 if getattr(cat, "is_doubles", False) else 1),
            )
            for cat in selected_categories
        )

        # Payment method handling: 'online' or 'cash' for paid categories (and 'free' when ₹0)
        requested_method = (request.form.get("payment_method") or "online").strip().lower()
        transaction_id = request.form.get("transaction_id", "").strip()
        if total_due > 0:
            if requested_method == "cash":
                payment_method = "cash"
                transaction_id = None
            else:
                if not tournament.payment_upi_id:
                    flash(
                        "Online payment is not configured for this tournament yet. Please select Cash on Arrival or contact the organizer.",
                        "error",
                    )
                    return redirect(url_for("tournament.register_for_tournament", slug=slug))
                payment_method = "online"
                ok, tx_res = validate_transaction_id(transaction_id, required=True)
                if not ok:
                    flash(tx_res, "error")
                    return redirect(url_for("tournament.register_for_tournament", slug=slug))
                transaction_id = tx_res
        else:
            payment_method = "free"
            transaction_id = None

        registration_for = (request.form.get("registration_for") or "").strip().lower()
        is_third_party_mode = bool(current_u and registration_for == "someone_else")

        participant_name = (
            request.form.get("guest_name") or request.form.get("participant_name") or ""
        ).strip()
        if player and not is_third_party_mode:
            participant_name = participant_name or player.name

        partners_data = {}
        from app.services.utils.validation import resolve_academy_selection, derive_age_from_dob
        for cat in selected_categories:
            is_cat_doubles = bool(getattr(cat, "is_doubles", False))
            needs_partner = bool(getattr(cat, "requires_partner_registration", is_cat_doubles))
            if is_cat_doubles and needs_partner:
                p_name = request.form.get(f"partner_name_{cat.id}", "").strip()
                p_dob_str = request.form.get(f"partner_dob_{cat.id}", "").strip()
                p_mobile = request.form.get(f"partner_mobile_{cat.id}", "").strip()
                p_email = request.form.get(f"partner_email_{cat.id}", "").strip()
                p_gender = request.form.get(f"partner_gender_{cat.id}", "").strip()
                p_acad_choice = request.form.get(f"partner_academy_choice_{cat.id}", "").strip()
                p_other_acad = request.form.get(f"partner_other_academy_name_{cat.id}", "").strip()

                ok, clean_p_name = validate_partner_name(
                    p_name,
                    primary_player_name=participant_name,
                    category_name=cat.name,
                    required=True,
                )
                if not ok:
                    flash(clean_p_name, "error")
                    return redirect(url_for("tournament.register_for_tournament", slug=slug))

                ok, clean_p_dob = validate_dob(
                    p_dob_str, min_age=4, max_age=100, field_name=f"Partner Date of Birth for {cat.name}"
                )
                if not ok:
                    flash(clean_p_dob, "error")
                    return redirect(url_for("tournament.register_for_tournament", slug=slug))
                clean_p_age = derive_age_from_dob(clean_p_dob)

                ok, clean_p_mobile = validate_mobile(
                    p_mobile, required=True, field_name=f"Partner Mobile for {cat.name}"
                )
                if not ok:
                    flash(clean_p_mobile, "error")
                    return redirect(url_for("tournament.register_for_tournament", slug=slug))

                if p_gender not in ("Male", "Female", "Other"):
                    flash(f"Partner Gender is required for {cat.name}.", "error")
                    return redirect(url_for("tournament.register_for_tournament", slug=slug))

                ok_pacad, clean_p_acad = resolve_academy_selection(
                    p_acad_choice, other_academy_name=p_other_acad, field_prefix=f"Partner ({cat.name})"
                )
                if not ok_pacad:
                    flash(clean_p_acad, "error")
                    return redirect(url_for("tournament.register_for_tournament", slug=slug))

                if p_email:
                    ok, clean_p_email = validate_email(
                        p_email, required=False, field_name=f"Partner Email for {cat.name}"
                    )
                    if not ok:
                        flash(clean_p_email, "error")
                        return redirect(url_for("tournament.register_for_tournament", slug=slug))
                    p_email = clean_p_email

                partners_data[cat.id] = {
                    "name": clean_p_name,
                    "dob": clean_p_dob,
                    "age": clean_p_age,
                    "mobile": clean_p_mobile,
                    "email": p_email or None,
                    "gender": p_gender,
                    "academy": clean_p_acad,
                }

        participant_name = (
            request.form.get("guest_name") or request.form.get("participant_name") or ""
        ).strip()
        participant_age_str = (
            request.form.get("guest_age") or request.form.get("age") or ""
        ).strip()
        participant_mobile = (
            request.form.get("guest_mobile")
            or request.form.get("mobile")
            or request.form.get("contact_number")
            or ""
        ).strip()
        participant_email = (
            request.form.get("guest_email") or request.form.get("email") or ""
        ).strip()
        participant_gender = (
            request.form.get("guest_gender") or request.form.get("gender") or ""
        ).strip()
        participant_dob_str = (
            request.form.get("guest_dob") or request.form.get("dob") or ""
        ).strip()

        # If user is logged in with profile (and registering for self), auto-fill
        if player and not is_third_party_mode:
            participant_name = participant_name or player.name
            participant_email = (
                participant_email or player.email or (current_u.email if current_u else None)
            )
            participant_mobile = (
                participant_mobile
                or player.contact_number
                or (getattr(current_u, "phone_number", None) if current_u else None)
            )
            participant_gender = participant_gender or player.gender
            participant_dob = player.dob
            participant_age = player.age

            if participant_mobile:
                ok, clean_p_mobile = validate_mobile(
                    participant_mobile, required=False, field_name="Mobile Number"
                )
                if not ok:
                    flash(clean_p_mobile, "error")
                    return redirect(url_for("tournament.register_for_tournament", slug=slug))
                participant_mobile = clean_p_mobile

            if participant_email:
                ok, clean_p_email = validate_email(
                    participant_email, required=False, field_name="Email Address"
                )
                if not ok:
                    flash(clean_p_email, "error")
                    return redirect(url_for("tournament.register_for_tournament", slug=slug))
                participant_email = clean_p_email
        else:
            ok, clean_p_name = validate_name(participant_name, field_name="Full Name")
            if not ok:
                flash(clean_p_name, "error")
                return redirect(url_for("tournament.register_for_tournament", slug=slug))
            participant_name = clean_p_name

            ok, clean_p_mobile = validate_mobile(
                participant_mobile, required=True, field_name="Mobile Number"
            )
            if not ok:
                flash(clean_p_mobile, "error")
                return redirect(url_for("tournament.register_for_tournament", slug=slug))
            participant_mobile = clean_p_mobile

            ok, clean_p_email = validate_email(
                participant_email, required=True, field_name="Email Address"
            )
            if not ok:
                flash(clean_p_email, "error")
                return redirect(url_for("tournament.register_for_tournament", slug=slug))
            participant_email = clean_p_email

            if not participant_gender:
                flash("Gender is required.", "error")
                return redirect(url_for("tournament.register_for_tournament", slug=slug))

            participant_dob = None
            participant_age = None
            if participant_dob_str:
                ok, clean_dob = validate_dob(participant_dob_str, field_name="Date of Birth")
                if not ok:
                    flash(clean_dob, "error")
                    return redirect(url_for("tournament.register_for_tournament", slug=slug))
                participant_dob = clean_dob
                participant_age = calculate_age_from_dob(participant_dob)
            elif participant_age_str:
                ok, clean_age = validate_age(participant_age_str, field_name="Age")
                if not ok:
                    flash(clean_age, "error")
                    return redirect(url_for("tournament.register_for_tournament", slug=slug))
                participant_age = clean_age
                participant_dob = estimate_dob_from_age(participant_age)
            else:
                flash("Date of Birth is required.", "error")
                return redirect(url_for("tournament.register_for_tournament", slug=slug))

        # 1. VERIFIED USER IDENTITY: Ensure authenticated user owns the registration or assign anonymous proxy user
        if current_u:
            current_u_id = current_u.id
            clean_p_name = " ".join((participant_name or "").strip().split())
            has_real_player_name = bool(
                player and player.name
                and player.name.strip().lower() != (current_u.username or "").strip().lower()
            )
            email_matches_user = bool(
                participant_email and current_u.email
                and participant_email.strip().lower() == current_u.email.strip().lower()
            )
            is_self_entry = False if is_third_party_mode else bool(
                player and (
                    not clean_p_name
                    or (has_real_player_name and player.name.strip().lower() == clean_p_name.lower())
                    or (not has_real_player_name and email_matches_user)
                )
            )

            if is_self_entry:
                new_player = player
                if participant_mobile and not new_player.contact_number:
                    new_player.contact_number = participant_mobile
                if participant_email and not new_player.email:
                    new_player.email = participant_email
                if participant_dob and not new_player.dob:
                    new_player.dob = participant_dob
            elif clean_p_name:
                # Registering a different person (e.g., parent/admin registering another player)
                sibling_filters = [db.func.lower(Player.name) == clean_p_name.lower()]
                if participant_mobile:
                    sibling_filters.append(Player.contact_number == participant_mobile)
                new_player = Player.query.filter(db.and_(*sibling_filters)).first()
                if not new_player:
                    p_dob = participant_dob or estimate_dob_from_age(participant_age)
                    new_player = Player(
                        user_id=None,
                        name=clean_p_name,
                        email=participant_email or None,
                        contact_number=participant_mobile,
                        gender=participant_gender,
                        dob=p_dob,
                        age_category=determine_age_category(age=participant_age, dob=p_dob),
                    )
                    db.session.add(new_player)
                    db.session.flush()
            else:
                is_self_entry = True
                new_player = Player.query.filter_by(user_id=current_u.id).first()
                if not new_player:
                    from app.services.user_service import ensure_user_profile

                    new_player = ensure_user_profile(current_u.id)

            if is_self_entry and new_player and participant_name:
                if not new_player.name or new_player.name.strip().lower() == (current_u.username or "").strip().lower():
                    new_player.name = participant_name
                if not current_u.full_name and new_player.user_id == current_u.id:
                    current_u.full_name = participant_name
        else:
            # Guest registration: use anonymous proxy user to satisfy Registration.user_id FK
            anon_user = User.query.filter_by(username="anonymous_registrations").first()
            if not anon_user:
                import secrets

                anon_user = User(
                    username="anonymous_registrations",
                    email="anonymous@thebaselinesociety.com",
                    role="user",
                    account_status="INACTIVE",
                )
                anon_user.set_password(secrets.token_urlsafe(32))
                db.session.add(anon_user)
                db.session.flush()
            current_u_id = anon_user.id

            # Create or match unlinked Player profile by Name + Mobile (so siblings sharing a phone stay distinct)
            clean_guest_name = " ".join((participant_name or "").strip().split())
            new_player = Player.query.filter(
                Player.contact_number == participant_mobile,
                db.func.lower(Player.name) == clean_guest_name.lower(),
            ).first()
            if not new_player:
                p_dob = participant_dob or estimate_dob_from_age(participant_age)
                new_player = Player(
                    user_id=None,
                    name=participant_name,
                    email=participant_email or None,
                    contact_number=participant_mobile,
                    gender=participant_gender,
                    dob=p_dob,
                    age_category=determine_age_category(age=participant_age, dob=p_dob),
                )
                db.session.add(new_player)
                db.session.flush()
            else:
                if participant_email and not new_player.email:
                    new_player.email = participant_email

        # 2. DUPLICATE CATEGORY REGISTRATION GUARD
        existing_cat_ids = _get_player_registered_category_ids(tournament.id, new_player.id)
        duplicate_cats = []
        clean_check_name = " ".join((participant_name or "").strip().split()).lower()
        for cat in selected_categories:
            if cat.id in existing_cat_ids:
                duplicate_cats.append(cat.name)
                continue
            contact_filters = []
            if participant_mobile:
                contact_filters.append(Participant.mobile == participant_mobile)
            if participant_email:
                contact_filters.append(
                    db.func.lower(Participant.email) == participant_email.lower()
                )
            if contact_filters and clean_check_name:
                dup_contact = Participant.query.filter(
                    Participant.tournament_id == tournament.id,
                    Participant.category_id == cat.id,
                    db.func.lower(Participant.name) == clean_check_name,
                    db.or_(*contact_filters),
                ).first()
                if dup_contact:
                    duplicate_cats.append(cat.name)

        if duplicate_cats:
            flash(
                f"The player has already registered for one or more selected categories ({', '.join(duplicate_cats)}). Duplicate entry is not allowed.",
                "error",
            )
            return redirect(url_for("tournament.register_for_tournament", slug=slug))

        # 3. AUTO PROFILE CREATION FOR DOUBLES PARTNERS
        partner_players = {}
        dup_partner_errors = []
        for cat_id, p_info in partners_data.items():
            p_name = p_info["name"]
            p_age = p_info["age"]
            p_mobile = p_info["mobile"]
            p_email = p_info.get("email")
            p_gender = p_info.get("gender") or "Male"
            p_dob = p_info.get("dob") or estimate_dob_from_age(p_age)
            p_cat = determine_age_category(age=p_age, dob=p_dob)

            # Match partner by (contact_number, lower(name)) so siblings sharing a phone stay distinct
            clean_p_name = " ".join((p_name or "").strip().split()).lower()
            p_player = None
            if p_mobile and clean_p_name:
                p_player = Player.query.filter(
                    Player.contact_number == p_mobile,
                    db.func.lower(Player.name) == clean_p_name,
                ).first()
            if not p_player and clean_p_name:
                p_player = Player.query.filter(
                    db.func.lower(Player.name) == clean_p_name,
                    Player.contact_number.is_(None),
                ).first()

            if p_player:
                partner_existing_cats = _get_player_registered_category_ids(
                    tournament.id, p_player.id
                )
                if cat_id in partner_existing_cats:
                    cat_obj = next((c for c in selected_categories if c.id == cat_id), None)
                    cat_label = cat_obj.name if cat_obj else f"Category #{cat_id}"
                    dup_partner_errors.append(f"{p_name} ({cat_label})")
                    continue
                if p_email and not p_player.email:
                    p_player.email = p_email
                if p_mobile and not p_player.contact_number:
                    p_player.contact_number = p_mobile
            else:
                p_player = Player(
                    user_id=None,
                    name=p_name,
                    email=p_email or None,
                    contact_number=p_mobile,
                    gender=p_gender,
                    dob=p_dob,
                    age_category=p_cat,
                    academy=p_info.get("academy"),
                )
                db.session.add(p_player)
                db.session.flush()

            partner_players[cat_id] = p_player

        if dup_partner_errors:
            db.session.rollback()
            flash(
                f"Doubles partner is already registered for the selected category ({', '.join(dup_partner_errors)}). Duplicate entry is not allowed.",
                "error",
            )
            return redirect(url_for("tournament.register_for_tournament", slug=slug))

        # Resolve player's Academy affiliation for this tournament entry (Section 4 rules)
        academy_choice = (request.form.get("academy_choice") or "").strip()
        other_academy_name = (request.form.get("other_academy_name") or "").strip()
        other_academy_city = (request.form.get("other_academy_city") or "").strip()

        if (
            not (tournament.academy_id and getattr(tournament, "is_internal", False))
            and "academy_choice" in request.form
            and not academy_choice
        ):
            flash("Please select your Academy / Club affiliation.", "error")
            return redirect(url_for("tournament.register_for_tournament", slug=slug))

        guardian_data = None
        if request.form.get("guardian_name"):
            guardian_data = {
                "guardian_name": request.form.get("guardian_name", ""),
                "guardian_relationship": request.form.get("guardian_relationship", "Parent"),
                "guardian_phone": request.form.get("guardian_phone"),
                "guardian_email": request.form.get("guardian_email"),
                "method": request.form.get("consent_method", "link"),
            }

        from app.services.academy_service import resolve_registration_academy_choice

        try:
            resolved_snapshot_id, resolved_academy_name, offer_transfer = (
                resolve_registration_academy_choice(
                    user_id=current_u_id,
                    player=new_player,
                    tournament=tournament,
                    academy_choice=academy_choice,
                    other_academy_name=other_academy_name,
                    other_academy_city=other_academy_city,
                    guardian_data=guardian_data,
                )
            )
        except ValueError as e:
            flash(str(e), "error")
            return redirect(url_for("tournament.register_for_tournament", slug=slug))

        if offer_transfer and resolved_academy_name:
            flash(
                f"Registered! Note: You remain active in your current academy. "
                f"To switch to {resolved_academy_name}, use the Transfer Membership option on its hub.",
                "info",
            )

        if resolved_academy_name and new_player:
            new_player.academy = resolved_academy_name

        # Create Registrations and Participants for each category
        created_registrations = []
        for cat in selected_categories:
            p2_obj = partner_players.get(cat.id)
            p2_id = p2_obj.id if p2_obj else None
            cat_partner_name = p2_obj.name if p2_obj else partners_data.get(cat.id, {}).get("name")
            cat_partner_mobile = (
                p2_obj.contact_number if p2_obj else partners_data.get(cat.id, {}).get("mobile")
            )

            is_cat_doubles = bool(getattr(cat, "is_doubles", False))
            if is_cat_doubles:
                if p2_id and p2_id == new_player.id:
                    flash(
                        f"Registration failed for {cat.name}: A player cannot partner with themselves in a doubles event.",
                        "error",
                    )
                    return redirect(url_for("tournament.register_for_tournament", slug=slug))
                if p2_id:
                    dup_reg = Participant.query.filter(
                        Participant.category_id == cat.id,
                        db.or_(
                            Participant.player_id.in_([new_player.id, p2_id]),
                            Participant.player2_id.in_([new_player.id, p2_id]),
                        ),
                    ).first()
                    if dup_reg:
                        flash(
                            f"Registration failed for {cat.name}: One or both players are already registered in this doubles event.",
                            "error",
                        )
                        return redirect(url_for("tournament.register_for_tournament", slug=slug))

            cat_fee = getattr(
                cat,
                "team_entry_fee",
                (cat.entry_fee or 0.0) * (2 if getattr(cat, "is_doubles", False) else 1),
            )
            amount_due = cat_fee

            reg_status = "pending" if amount_due > 0 else "approved"

            reg = Registration(
                tournament_id=tournament.id,
                category_id=cat.id,
                user_id=current_u_id,
                player_id=new_player.id,
                player2_id=p2_id,
                partner_name=cat_partner_name,
                partner_mobile=cat_partner_mobile,
                status=reg_status,
                amount_due=amount_due,
                transaction_id=transaction_id if amount_due > 0 else None,
                payment_status="pending" if amount_due > 0 else "paid",
                payment_method=payment_method if amount_due > 0 else "free",
                academy_id_snapshot=resolved_snapshot_id,
            )
            db.session.add(reg)
            created_registrations.append(reg)

            if reg_status == "approved":
                display_name = (
                    f"{participant_name} / {cat_partner_name}"
                    if cat_partner_name
                    else participant_name
                )
                p = Participant(
                    tournament_id=tournament.id,
                    category_id=cat.id,
                    player_id=new_player.id,
                    player2_id=p2_id,
                    name=display_name,
                    email=participant_email or "",
                    mobile=participant_mobile,
                    gender=participant_gender,
                    dob=participant_dob,
                    partner_name=cat_partner_name,
                    partner_mobile=cat_partner_mobile,
                    payment_status="paid",
                    payment_method="free",
                )
                db.session.add(p)

        db.session.commit()

        # Dispatch email notifications to Player, Organizer, and Superadmin
        try:
            from app.services.email_service import notify_registration_created

            for created_reg in created_registrations:
                notify_registration_created(created_reg.id)
        except Exception as e:
            current_app.logger.error("Failed to dispatch registration email notifications: %s", e)

        is_guest = not current_u
        if total_due > 0:
            flash(
                "Registration submitted! Your entry will be officially confirmed once the organizer verifies your payment UTR.",
                "success",
            )
        else:
            flash(
                "Registration successful! You are now officially enrolled in the tournament.",
                "success",
            )
        return redirect(
            url_for(
                "tournament.view_tournament", slug=slug, registered="guest" if is_guest else "1"
            )
        )

    admin_telemetry = None
    if is_admin:
        total_views = tournament.registration_views or 0
        total_registrations = Registration.query.filter_by(tournament_id=tournament.id).count()
        approved_registrations = Registration.query.filter_by(
            tournament_id=tournament.id, status="approved"
        ).count()
        conversion_rate = (
            round((total_registrations / total_views) * 100, 1) if total_views > 0 else 0.0
        )
        admin_telemetry = {
            "total_views": total_views,
            "total_registrations": total_registrations,
            "approved_registrations": approved_registrations,
            "conversion_rate": conversion_rate,
        }

    default_academy_choice = ""
    if tournament.academy_id and getattr(tournament, "is_internal", False):
        default_academy_choice = str(tournament.academy_id)

    registered_category_ids = (
        _get_player_registered_category_ids(tournament.id, player.id) if player else set()
    )

    return render_template(
        "tournament/register.html",
        tournament=tournament,
        categories=categories,
        player=player,
        is_admin=is_admin,
        admin_telemetry=admin_telemetry,
        registered_academies=registered_academies,
        default_academy_choice=default_academy_choice,
        registered_category_ids=registered_category_ids,
    )
