"""
Bulk CSV Import Service for Baseline Society Tournament Participants
Provides robust validation, duplicate detection, formula injection prevention,
idempotency, and transactional participant creation.
"""

from app.services.utils.time_utils import now_utc
import csv
from datetime import date, datetime
import hashlib
import io
import json
import re
from typing import Dict, Any, List, Tuple, Optional

from app.domain.models import (
    db,
    Player,
    Participant,
    Registration,
    Category,
    Tournament,
    ParticipantImportBatch,
    User,
)
from app.services.utils.validation import (
    collapse_spaces,
    normalize_email,
    normalize_phone,
    normalize_skill_level,
    validate_email,
    validate_mobile,
    validate_name,
)
from app.services.utils.audit import log_audit


MAX_CSV_FILE_SIZE = 5 * 1024 * 1024  # 5 MB
MAX_CSV_ROWS = 1000

# Mapping of canonical fields to expected CSV column header variations
COLUMN_ALIASES = {
    "first_name": ["first name", "firstname", "first", "first_name"],
    "last_name": ["last name", "lastname", "last", "last_name"],
    "email": ["email", "e-mail", "email address", "email_address"],
    "phone": [
        "mobile number",
        "mobile_number",
        "mobile no",
        "phone number",
        "phone",
        "mobile",
        "contact number",
        "contact",
        "phone_number",
    ],
    "dob": [
        "date of birth",
        "date_of_birth",
        "dob",
        "birth date",
        "birthdate",
        "birth_date",
    ],
    "gender": ["gender", "sex"],
    "academy": ["academy", "academy name", "club", "academy / club", "academy_name"],
    "category": ["tournament category", "category", "category name", "event", "category_name"],
    "registration_type": ["registration type", "type", "event type", "registration_type"],
    "doubles_partner": [
        "doubles partner identifier or email",
        "doubles partner identifier",
        "doubles partner",
        "partner identifier",
        "partner",
        "partner email",
        "partner name",
        "partner_identifier",
        "doubles_partner",
    ],
    "player_level": ["player level", "level", "skill level", "skill_level", "player_level"],
    "notes": ["optional notes", "notes", "remarks", "comment", "comments"],
    "payment_method": ["payment method", "payment_method", "payment mode", "payment"],
    "payment_status": ["payment status", "payment_status", "paid status"],
}


def sanitize_for_csv_injection(val: Any) -> str:
    """
    Mitigate CSV Formula Injection (CWE-1236) by prepending a single quote
    if cell value starts with '=', '+', '-', '@', tab, or carriage return.
    """
    if val is None:
        return ""
    s = str(val)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{s}"
    return s


_SAMPLE_PLAYERS = [
    ("Roger", "Federer", "1981-08-08"),
    ("Rafael", "Nadal", "1986-06-03"),
    ("Novak", "Djokovic", "1987-05-22"),
    ("Carlos", "Alcaraz", "2003-05-05"),
    ("Jannik", "Sinner", "2001-08-16"),
    ("Iga", "Swiatek", "2001-05-31"),
    ("Coco", "Gauff", "2004-03-13"),
    ("Aryna", "Sabalenka", "1998-05-05"),
    ("Elena", "Rybakina", "1999-06-17"),
    ("Alexander", "Zverev", "1997-04-20"),
]


def _parse_dob(raw_dob: str) -> Optional[date]:
    """Parse an optional Date of Birth string (YYYY-MM-DD, DD/MM/YYYY, or DD-MM-YYYY)."""
    cleaned = (raw_dob or "").strip()
    if not cleaned:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            parsed = datetime.strptime(cleaned, fmt).date()
            if parsed > date.today():
                raise ValueError(f"Date of Birth '{cleaned}' cannot be in the future.")
            return parsed
        except ValueError as exc:
            if "future" in str(exc):
                raise
            continue
    raise ValueError(f"Invalid Date of Birth '{cleaned}'. Use YYYY-MM-DD (e.g., 1995-08-08).")


def generate_csv_template(tournament: Optional[Tournament] = None) -> str:
    """
    Generates a UTF-8 CSV template string with headers and dynamic sample rows
    (one example per category in the tournament, or 2 default rows if none).
    """
    output = io.StringIO()
    writer = csv.writer(output)
    headers = [
        "First Name",
        "Last Name",
        "Email",
        "Mobile Number",
        "Date of Birth",
        "Gender",
        "Academy",
        "Tournament Category",
        "Registration Type",
        "Doubles Partner Identifier",
        "Player Level",
        "Notes",
    ]
    writer.writerow(headers)

    categories = (
        sorted(tournament.categories, key=lambda c: c.id)
        if tournament is not None and getattr(tournament, "categories", None)
        else []
    )

    if categories:
        for idx, category in enumerate(categories, start=1):
            base_first, base_last, sample_dob = _SAMPLE_PLAYERS[(idx - 1) % len(_SAMPLE_PLAYERS)]
            suffix = "" if idx <= len(_SAMPLE_PLAYERS) else f" {idx}"
            first_name = f"{base_first}{suffix}"
            last_name = base_last
            email = f"player{idx}@example.com"
            mobile = f"98765{10000 + idx}"

            requires_partner = bool(getattr(category, "requires_partner_registration", False))
            reg_type = "Doubles" if requires_partner else "Singles"
            partner_val = f"Partner {idx}" if requires_partner else ""
            note = (
                "Example - Partner required" if requires_partner else "Example - Individual entry"
            )

            writer.writerow(
                [
                    first_name,
                    last_name,
                    email,
                    mobile,
                    sample_dob,
                    "Male",
                    "Independent",
                    sanitize_for_csv_injection(category.name),
                    reg_type,
                    partner_val,
                    "Pro",
                    sanitize_for_csv_injection(note),
                ]
            )
        return output.getvalue()

    writer.writerow(
        [
            "Roger",
            "Federer",
            "roger@example.com",
            "9876543210",
            "1981-08-08",
            "Men's Singles",
            "Singles",
            "",
            "Pro",
            "Seed 1",
        ]
    )
    writer.writerow(
        [
            "Rafael",
            "Nadal",
            "rafael@example.com",
            "9876543211",
            "1986-06-03",
            "Men's Doubles",
            "Doubles",
            "Carlos Alcaraz",
            "Pro",
            "Doubles pair",
        ]
    )
    return output.getvalue()


def _normalize_header(header: str) -> str:
    return re.sub(r"[_\-\s]+", " ", header.strip().lower())


def _resolve_column_mapping(fieldnames: List[str]) -> Dict[str, str]:
    """
    Resolves CSV file headers to canonical column keys.
    """
    mapping = {}
    normalized_headers = {_normalize_header(h): h for h in fieldnames if h}

    for canonical, aliases in COLUMN_ALIASES.items():
        for alias in aliases:
            norm_alias = _normalize_header(alias)
            if norm_alias in normalized_headers:
                mapping[canonical] = normalized_headers[norm_alias]
                break
    return mapping


def validate_and_parse_csv(
    tournament: Tournament, file_bytes: bytes, original_filename: str, organizer_id: int
) -> Dict[str, Any]:
    """
    Validates CSV file content, structure, categories, and rows.
    Detects intra-file and database duplicates.
    Creates a ParticipantImportBatch in status PENDING_CONFIRMATION.
    """
    if len(file_bytes) > MAX_CSV_FILE_SIZE:
        raise ValueError(
            f"File size exceeds the maximum limit of {MAX_CSV_FILE_SIZE // (1024 * 1024)}MB."
        )

    # Calculate SHA-256 for idempotency and tracking
    file_hash = hashlib.sha256(file_bytes).hexdigest()

    # Decode content
    try:
        content_str = file_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            content_str = file_bytes.decode("latin-1")
        except Exception:
            raise ValueError("Invalid file encoding. Please upload a valid UTF-8 CSV file.")

    csv_file = io.StringIO(content_str)
    # Check for empty file
    first_char = content_str.strip()
    if not first_char:
        raise ValueError("The uploaded CSV file is empty.")

    reader = csv.reader(csv_file)
    try:
        headers = next(reader)
    except StopIteration:
        raise ValueError("CSV file contains no headers.")

    mapping = _resolve_column_mapping(headers)
    required_cols = ["first_name", "last_name", "category", "phone", "dob", "gender", "academy"]
    missing = [col for col in required_cols if col not in mapping]
    if missing:
        readable_missing = [c.replace("_", " ").title() for c in missing]
        raise ValueError(f"Missing required CSV columns: {', '.join(readable_missing)}.")

    # Load categories for tournament (case-insensitive lookup)
    categories_by_name = {c.name.strip().lower(): c for c in tournament.categories}

    total_rows = 0
    valid_rows: List[Dict[str, Any]] = []
    invalid_rows: List[Dict[str, Any]] = []
    duplicate_rows: List[Dict[str, Any]] = []

    seen_intra_file = set()

    # Re-read with DictReader
    csv_file.seek(0)
    dict_reader = csv.DictReader(csv_file)

    for row_idx, row in enumerate(dict_reader, start=2):  # Row 1 is header
        total_rows += 1
        if total_rows > MAX_CSV_ROWS:
            raise ValueError(
                f"CSV row limit exceeded. Maximum {MAX_CSV_ROWS} rows permitted per import."
            )

        first_name = collapse_spaces(row.get(mapping.get("first_name", ""))) or ""
        last_name = collapse_spaces(row.get(mapping.get("last_name", ""))) or ""
        email = normalize_email(row.get(mapping.get("email", ""))) or ""
        raw_phone = (row.get(mapping.get("phone", "")) or "").strip()
        phone = normalize_phone(raw_phone) or ""
        dob_raw = (row.get(mapping.get("dob", "")) or "").strip()
        gender_raw = (collapse_spaces(row.get(mapping.get("gender", ""))) or "").strip().title()
        academy_raw = (collapse_spaces(row.get(mapping.get("academy", ""))) or "").strip()
        cat_name = collapse_spaces(row.get(mapping.get("category", ""))) or ""
        reg_type = collapse_spaces(row.get(mapping.get("registration_type", ""))) or "Singles"
        partner = collapse_spaces(row.get(mapping.get("doubles_partner", ""))) or ""
        level = normalize_skill_level(row.get(mapping.get("player_level", ""))) or ""
        notes = (row.get(mapping.get("notes", "")) or "").strip()
        raw_pm = (row.get(mapping.get("payment_method", "")) or "").strip().lower()
        raw_ps = (row.get(mapping.get("payment_status", "")) or "").strip().lower()
        if raw_ps == "received":
            raw_ps = "paid"

        row_data = {
            "row_number": row_idx,
            "first_name": first_name,
            "last_name": last_name,
            "full_name": f"{first_name} {last_name}".strip(),
            "email": email,
            "phone": phone,
            "dob": dob_raw,
            "gender": gender_raw,
            "academy": academy_raw,
            "category_name": cat_name,
            "registration_type": reg_type,
            "doubles_partner": partner,
            "player_level": level,
            "notes": notes,
            "payment_method": raw_pm,
            "payment_status": raw_ps,
        }

        # 1. Required field checks
        if not first_name or not last_name:
            row_data["error"] = "First name and Last name are required."
            invalid_rows.append(row_data)
            continue

        ok_name, clean_full_name = validate_name(
            row_data["full_name"], min_len=2, max_len=100, field_name="Full Name"
        )
        if not ok_name:
            row_data["error"] = clean_full_name
            invalid_rows.append(row_data)
            continue
        row_data["full_name"] = clean_full_name

        if not cat_name:
            row_data["error"] = "Tournament category is required."
            invalid_rows.append(row_data)
            continue

        # 2. Email, Phone, Payment & DOB format validation if provided
        if raw_pm and raw_pm not in ("online", "cash", "free"):
            row_data["error"] = (
                f"Invalid payment method '{raw_pm}'. Allowed values: online, cash, free."
            )
            invalid_rows.append(row_data)
            continue

        if raw_ps and raw_ps not in ("paid", "pending", "free"):
            row_data["error"] = (
                f"Invalid payment status '{raw_ps}'. Allowed values: paid, pending, free."
            )
            invalid_rows.append(row_data)
            continue
        if email:
            ok_email, clean_email = validate_email(email, required=False)
            if not ok_email:
                row_data["error"] = f"Invalid email format: '{email}'."
                invalid_rows.append(row_data)
                continue
            email = clean_email or ""
            row_data["email"] = email

        ok_phone, clean_phone = validate_mobile(raw_phone, required=True)
        if not ok_phone:
            row_data["error"] = clean_phone
            invalid_rows.append(row_data)
            continue
        phone = clean_phone or ""
        row_data["phone"] = phone

        if not dob_raw:
            row_data["error"] = "Date of Birth is required."
            invalid_rows.append(row_data)
            continue
        try:
            parsed_dob = _parse_dob(dob_raw)
            row_data["dob"] = parsed_dob.isoformat() if parsed_dob else ""
        except ValueError as dob_err:
            row_data["error"] = str(dob_err)
            invalid_rows.append(row_data)
            continue

        if gender_raw not in ("Male", "Female", "Other"):
            row_data["error"] = "Gender is required (Male, Female, or Other)."
            invalid_rows.append(row_data)
            continue

        if not academy_raw or len(academy_raw) < 2:
            row_data["error"] = "Academy / Club is required (use 'Independent' if none)."
            invalid_rows.append(row_data)
            continue

        # 3. Category existence & status check
        category = categories_by_name.get(cat_name.lower())
        if not category:
            row_data["error"] = f"Category '{cat_name}' does not exist in this tournament."
            invalid_rows.append(row_data)
            continue

        row_data["category_id"] = category.id

        if (
            not category.is_registration_open
            or getattr(category, "registration_status", "OPEN") != "OPEN"
        ):
            row_data["error"] = f"Registration for category '{category.name}' is closed."
            invalid_rows.append(row_data)
            continue

        # 4. Check category participant limit
        if category.max_participants and category.max_participants > 0:
            current_count = len(category.participants)
            if current_count >= category.max_participants:
                row_data["error"] = (
                    f"Category '{category.name}' has reached its participant capacity ({category.max_participants})."
                )
                invalid_rows.append(row_data)
                continue

        # 5. Doubles validation
        needs_partner = bool(getattr(category, "requires_partner_registration", False)) or (
            "doubles" in reg_type.lower()
            and (category.format or "").lower()
            not in getattr(category, "INDIVIDUAL_TEAM_FORMATS", ())
        )
        if needs_partner:
            if not partner:
                row_data["error"] = "Doubles registrations require a partner identifier or name."
                invalid_rows.append(row_data)
                continue
            if partner.lower() == row_data["full_name"].lower() or (
                email and partner.lower() == email.lower()
            ):
                row_data["error"] = "Doubles partner cannot be the same player."
                invalid_rows.append(row_data)
                continue

        # 6. Intra-file duplicate check
        file_key = (row_data["full_name"].lower(), email.lower() if email else phone, category.id)
        if file_key in seen_intra_file:
            row_data["error"] = "Duplicate registration within this CSV file."
            duplicate_rows.append(row_data)
            continue
        seen_intra_file.add(file_key)

        # 7. Database duplicate check (case-insensitive; require matching name when checking shared contact)
        norm_full_name = row_data["full_name"].lower()
        dup_filters = [db.func.lower(Participant.name) == norm_full_name]
        if email:
            dup_filters.append(
                db.and_(
                    db.func.lower(Participant.name) == norm_full_name,
                    Participant.email.isnot(None),
                    Participant.email != "",
                    db.func.lower(Participant.email) == email.lower(),
                )
            )
        if phone:
            dup_filters.append(
                db.and_(
                    db.func.lower(Participant.name) == norm_full_name,
                    Participant.mobile.isnot(None),
                    Participant.mobile != "",
                    Participant.mobile == phone,
                )
            )
        existing_participant = Participant.query.filter(
            Participant.tournament_id == tournament.id,
            Participant.category_id == category.id,
            db.or_(*dup_filters),
        ).first()

        if existing_participant:
            row_data["error"] = (
                f"Player '{row_data['full_name']}' is already registered/participating in '{category.name}'."
            )
            duplicate_rows.append(row_data)
            continue

        player_filters = [db.func.lower(Player.name) == norm_full_name]
        if email:
            player_filters.append(
                db.and_(
                    db.func.lower(Player.name) == norm_full_name,
                    db.func.lower(Player.email) == email.lower(),
                )
            )
        if phone:
            player_filters.append(
                db.and_(
                    db.func.lower(Player.name) == norm_full_name,
                    Player.contact_number == phone,
                )
            )
        matched_player = Player.query.filter(db.or_(*player_filters)).first()
        if matched_player:
            existing_reg = Registration.query.filter(
                Registration.tournament_id == tournament.id,
                Registration.category_id == category.id,
                Registration.status.in_(("pending", "approved")),
                db.or_(
                    Registration.player_id == matched_player.id,
                    Registration.player2_id == matched_player.id,
                ),
            ).first()
            if existing_reg:
                row_data["error"] = (
                    f"Player '{row_data['full_name']}' is already registered/participating in '{category.name}'."
                )
                duplicate_rows.append(row_data)
                continue

        valid_rows.append(row_data)

    # Compile error data for rejected rows (invalid + duplicate)
    all_errors = invalid_rows + duplicate_rows

    batch = ParticipantImportBatch(
        tournament_id=tournament.id,
        user_id=organizer_id,
        filename=original_filename,
        file_hash=file_hash,
        total_rows=total_rows,
        valid_rows=len(valid_rows),
        invalid_rows=len(invalid_rows),
        duplicate_rows=len(duplicate_rows),
        imported_rows=0,
        status="PENDING_CONFIRMATION",
        error_data=json.dumps({"errors": all_errors, "valid": valid_rows}),
        created_at=now_utc(),
    )
    db.session.add(batch)
    db.session.commit()

    return {
        "batch_id": batch.id,
        "filename": original_filename,
        "total_rows": total_rows,
        "valid_count": len(valid_rows),
        "invalid_count": len(invalid_rows),
        "duplicate_count": len(duplicate_rows),
        "preview_valid": valid_rows[:10],
        "preview_errors": all_errors[:10],
        "valid_rows": valid_rows,  # full list for confirmation
    }


def execute_import_batch(
    batch_id: int, organizer_id: int, valid_rows: Optional[List[Dict[str, Any]]] = None
) -> Tuple[bool, str, int]:
    """
    Executes and commits the valid rows for a pending import batch in a database transaction.
    Guarantees idempotency and prevents double-import.
    """
    batch = db.session.get(ParticipantImportBatch, batch_id)
    if not batch:
        return False, "Import batch not found.", 0

    if batch.status == "COMPLETED":
        return True, "Batch has already been imported.", batch.imported_rows
    if batch.status != "PENDING_CONFIRMATION":
        return False, "Batch can't be imported again. Please re-upload.", 0

    tournament = batch.tournament
    if not tournament:
        return False, "Target tournament not found.", 0

    # If valid_rows not provided in arguments, reconstruct from cached batch data
    if not valid_rows and batch.error_data:
        try:
            cached_data = json.loads(batch.error_data)
            if isinstance(cached_data, dict):
                valid_rows = cached_data.get("valid", [])
        except Exception:
            valid_rows = []

    if valid_rows is None:
        valid_rows = []

    imported_count = 0

    try:
        with db.session.begin_nested():
            for row in valid_rows:
                cat_id = row.get("category_id")
                category = db.session.get(Category, cat_id)
                if not category or category.tournament_id != tournament.id:
                    continue

                full_name = row["full_name"]
                email = row.get("email") or ""
                phone = row.get("phone") or ""
                dob_str = row.get("dob") or ""
                parsed_dob = date.fromisoformat(dob_str) if dob_str else None
                row_gender = row.get("gender") or (
                    "Female"
                    if ("women" in category.name.lower() or "girl" in category.name.lower())
                    else "Male"
                )
                row_academy = row.get("academy") or "Independent"
                from app.services.utils.validation import derive_age_from_dob
                from app.domain.models import determine_age_category

                derived_age_cat = (
                    determine_age_category(age=derive_age_from_dob(parsed_dob), dob=parsed_dob)
                    if parsed_dob
                    else "Open"
                )
                cat_accepts_partner = bool(
                    getattr(category, "is_doubles", False)
                    or getattr(category, "requires_partner_registration", False)
                )
                partner = (row.get("doubles_partner") or None) if cat_accepts_partner else None
                notes = row.get("notes") or ""
                level = row.get("player_level") or None

                # Find or create Player (require name + email/phone/dob to avoid merging siblings or namesakes)
                from app.services.utils.validation import normalize_player_name

                norm_name = normalize_player_name(full_name) or full_name
                player = None
                if email:
                    player = Player.query.filter_by(email=email, name=norm_name).first()
                if not player and phone:
                    player = Player.query.filter_by(contact_number=phone, name=norm_name).first()
                if not player and parsed_dob:
                    player = Player.query.filter_by(name=norm_name, dob=parsed_dob).first()

                if not player:
                    # Match user if exists
                    user_match = User.query.filter_by(email=email).first() if email else None
                    player = Player(
                        user_id=user_match.id if user_match else None,
                        name=full_name,
                        email=email or None,
                        contact_number=phone or None,
                        dob=parsed_dob,
                        gender=row_gender,
                        academy=row_academy,
                        age_category=derived_age_cat,
                        skill_level=level,
                        bio=notes or None,
                    )
                    db.session.add(player)
                    db.session.flush()
                else:
                    if parsed_dob:
                        player.dob = parsed_dob
                        player.age_category = derived_age_cat
                    if phone:
                        player.contact_number = phone
                    if row_gender:
                        player.gender = row_gender
                    if row_academy:
                        player.academy = row_academy

                # Build participant name
                participant_display_name = full_name
                if partner:
                    participant_display_name = f"{full_name} / {partner}"

                if (getattr(category, "entry_fee", 0) or 0) == 0:
                    imported_payment_method = "free"
                    imported_payment_status = "free"
                else:
                    row_pm = (row.get("payment_method") or "online").strip().lower()
                    imported_payment_method = (
                        row_pm if row_pm in ("online", "cash", "free") else "online"
                    )
                    row_ps = (row.get("payment_status") or "").strip().lower()
                    if imported_payment_method == "free":
                        imported_payment_status = "free"
                    elif row_ps in ("paid", "pending"):
                        imported_payment_status = row_ps
                    else:
                        imported_payment_status = "paid"

                # Create Participant
                participant = Participant(
                    tournament_id=tournament.id,
                    category_id=category.id,
                    player_id=player.id,
                    name=participant_display_name,
                    email=email or None,
                    mobile=phone or None,
                    dob=parsed_dob,
                    gender=player.gender,
                    partner_name=partner or None,
                    payment_status=imported_payment_status,
                    payment_method=imported_payment_method,
                )
                db.session.add(participant)

                # Create Registration record
                reg = Registration(
                    tournament_id=tournament.id,
                    category_id=category.id,
                    user_id=organizer_id,
                    player_id=player.id,
                    partner_name=partner or None,
                    status="approved",
                    payment_status=imported_payment_status,
                    payment_method=imported_payment_method,
                    transaction_id=f"CSV_BATCH_{batch.id}",
                )
                db.session.add(reg)
                imported_count += 1

            batch.imported_rows = imported_count
            batch.status = "COMPLETED" if imported_count == batch.valid_rows else "PARTIAL"
            batch.completed_at = now_utc()

        db.session.commit()

        # Audit Log
        log_audit(
            action_type="IMPORT_PARTICIPANTS_CSV",
            target_id=tournament.id,
            target_name=tournament.name,
            reason="Bulk CSV import committed",
            details={
                "batch_id": batch.id,
                "filename": batch.filename,
                "total_rows": batch.total_rows,
                "imported_rows": imported_count,
                "invalid_rows": batch.invalid_rows,
                "duplicate_rows": batch.duplicate_rows,
                "status": batch.status,
            },
            user_id=organizer_id,
        )

        return True, f"Successfully imported {imported_count} participant(s).", imported_count

    except Exception as e:
        db.session.rollback()
        batch.status = "FAILED"
        db.session.commit()
        return False, f"Import transaction failed: {str(e)}", 0


def generate_error_csv_report(batch: ParticipantImportBatch) -> str:
    """
    Generates a downloadable CSV containing all failed and duplicate rows with exact reasons,
    properly protected against CSV formula injection.
    """
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "Row Number",
            "First Name",
            "Last Name",
            "Email",
            "Phone Number",
            "Category",
            "Registration Type",
            "Doubles Partner",
            "Error Reason",
        ]
    )

    if batch.error_data:
        try:
            raw_data = json.loads(batch.error_data)
            if isinstance(raw_data, dict):
                errors = raw_data.get("errors", [])
            elif isinstance(raw_data, list):
                errors = raw_data
            else:
                errors = []
        except Exception:
            errors = []

        for item in errors:
            writer.writerow(
                [
                    sanitize_for_csv_injection(item.get("row_number", "")),
                    sanitize_for_csv_injection(item.get("first_name", "")),
                    sanitize_for_csv_injection(item.get("last_name", "")),
                    sanitize_for_csv_injection(item.get("email", "")),
                    sanitize_for_csv_injection(item.get("phone", "")),
                    sanitize_for_csv_injection(item.get("category_name", "")),
                    sanitize_for_csv_injection(item.get("registration_type", "")),
                    sanitize_for_csv_injection(item.get("doubles_partner", "")),
                    sanitize_for_csv_injection(item.get("error", "Unknown error")),
                ]
            )

    return output.getvalue()
