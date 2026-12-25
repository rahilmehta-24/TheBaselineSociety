import html
import re
from datetime import date, datetime
from html.parser import HTMLParser
from typing import Any, List, Optional, Tuple, Union

# Regex patterns
RE_MOBILE_INDIAN = re.compile(r"^(?:\+91|0)?([6-9]\d{9})$")
RE_MOBILE_INTL = re.compile(r"^\+?[1-9]\d{6,14}$")
RE_EMAIL = re.compile(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$")
RE_UPI_ID = re.compile(r"^[a-zA-Z0-9.\-_]{2,256}@[a-zA-Z]{2,64}$")
RE_TRANSACTION_ID = re.compile(r"^[a-zA-Z0-9]{8,30}$")
RE_USERNAME = re.compile(r"^[a-zA-Z0-9_.-]{3,30}$")
RE_TIME_HHMM = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")

RE_INDIAN_10 = re.compile(r"^[6-9]\d{9}$")
RE_INDIAN_12 = re.compile(r"^91([6-9]\d{9})$")

_GENDER_MAP = {
    "m": "Male",
    "male": "Male",
    "boy": "Male",
    "boys": "Male",
    "men": "Male",
    "man": "Male",
    "f": "Female",
    "female": "Female",
    "girl": "Female",
    "girls": "Female",
    "women": "Female",
    "woman": "Female",
    "o": "Other",
    "other": "Other",
}

_SKILL_LEVEL_MAP = {
    "beginner": "Beginner",
    "intermediate": "Intermediate",
    "advanced": "Advanced",
    "pro": "Pro",
    "professional": "Pro",
}


def blank_to_none(val: Optional[str]) -> Optional[str]:
    """Strip whitespace and convert empty/blank strings to None."""
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def collapse_spaces(val: Optional[str]) -> Optional[str]:
    """Strip and collapse internal whitespace runs to single spaces; return None if blank."""
    if val is None:
        return None
    s = " ".join(str(val).strip().split())
    return s if s else None


def normalize_player_name(val: Optional[str]) -> Optional[str]:
    """Normalize a player name by collapsing whitespace and converting to UPPERCASE."""
    cleaned = collapse_spaces(val)
    if cleaned is None:
        return None
    if cleaned.startswith("TBD / Dummy"):
        return cleaned
    return cleaned.upper()


def normalize_email(val: Optional[str]) -> Optional[str]:
    """Strip and lowercase an email string; return None if blank."""
    s = blank_to_none(val)
    return s.lower() if s is not None else None


def normalize_username(val: Optional[str]) -> Optional[str]:
    """Strip and lowercase a username string; return None if blank."""
    s = blank_to_none(val)
    return s.lower() if s is not None else None


def normalize_phone(val: Optional[str]) -> Optional[str]:
    """Canonicalize phone numbers (10-digit Indian mobile or +<digits> international)."""
    s = blank_to_none(val)
    if s is None:
        return None
    cleaned = s.replace(" ", "").replace("-", "").replace("(", "").replace(")", "").replace(".", "")
    if not cleaned:
        return None
    # Strip +91 / 91 / 0 prefix for 10-digit Indian mobile numbers
    if cleaned.startswith("+91") and len(cleaned) == 13 and RE_INDIAN_10.match(cleaned[3:]):
        return cleaned[3:]
    m12 = RE_INDIAN_12.match(cleaned)
    if m12:
        return m12.group(1)
    if cleaned.startswith("0") and len(cleaned) == 11 and RE_INDIAN_10.match(cleaned[1:]):
        return cleaned[1:]
    if RE_INDIAN_10.match(cleaned):
        return cleaned
    return cleaned


def normalize_gender(val: Optional[str], default: Optional[str] = None) -> Optional[str]:
    """Normalize gender variants ('m', 'male', 'boys', 'female', etc.) to Male/Female/Other."""
    s = blank_to_none(val)
    if s is None:
        return default
    mapped = _GENDER_MAP.get(s.lower())
    return mapped if mapped is not None else s


def normalize_skill_level(val: Optional[str]) -> Optional[str]:
    """Normalize skill level ('Professional' -> 'Pro', case-insensitive match)."""
    s = blank_to_none(val)
    if s is None:
        return None
    return _SKILL_LEVEL_MAP.get(s.lower(), s)


def normalize_court_name(val: Optional[str]) -> Optional[str]:
    """Trim and collapse spaces on a single court name; return None if blank."""
    return collapse_spaces(val)


def normalize_court_names_csv(val: Optional[str]) -> Optional[str]:
    """Trim, collapse spaces, and deduplicate comma-separated court names; return None if blank."""
    s = blank_to_none(val)
    if s is None:
        return None
    seen: set[str] = set()
    parts: List[str] = []
    for raw in s.split(","):
        cleaned = collapse_spaces(raw)
        if not cleaned:
            continue
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            parts.append(cleaned)
    return ", ".join(parts) if parts else None


def validate_name(
    name: Optional[str], min_len: int = 2, max_len: int = 80, field_name: str = "Name"
) -> Tuple[bool, Union[str, None]]:
    """Validate full name: non-empty, reasonable length, contains letters."""
    if not name:
        return False, f"{field_name} is required."
    cleaned = " ".join(name.strip().split())
    if len(cleaned) < min_len:
        return False, f"{field_name} must be at least {min_len} characters long."
    if len(cleaned) > max_len:
        return False, f"{field_name} cannot exceed {max_len} characters."
    if not any(c.isalpha() for c in cleaned):
        return False, f"{field_name} must contain letters."
    # Disallow script tags or HTML injection
    if "<" in cleaned or ">" in cleaned:
        return False, f"{field_name} contains invalid characters."
    return True, cleaned


DOUBLES_PARTNER_PLACEHOLDERS = {
    "tbd",
    "tba",
    "tbc",
    "to be decided",
    "to be announced",
    "to be confirmed",
    "to be determined",
    "na",
    "n/a",
    "none",
    "no partner",
    "nil",
    "null",
    "no one",
    "nobody",
    "not yet",
    "not decided",
    "dont know",
    "don't know",
    "dont have",
    "don't have",
    "no",
    "nah",
    "later",
    "will confirm",
    "will update",
    "will tell later",
    "will inform",
    "pending",
    "afterwards",
    "soon",
    "self",
    "myself",
    "same",
    "me",
    "alone",
    "solo",
    "single",
    "myself only",
    "own",
    "any",
    "anyone",
    "anybody",
    "random",
    "looking for partner",
    "need partner",
    "find partner",
    "partner required",
    "open",
    "free",
    "player 2",
    "player2",
    "partner",
    "partner name",
    "dummy",
    "test",
    "testing",
    "asdf",
    "qwerty",
    "xyz",
    "anonymous",
    "unknown",
}

RE_BRACKETED_NOTE = re.compile(r"[\(\[\{].*?[\)\]\}]")
RE_NOISE_PREFIX = re.compile(
    r"^(?:tbd|tba|tbc|partner\s*name|partner\s*:|partner\s*-)\s*[-:]*\s*", re.IGNORECASE
)
RE_NOISE_SUFFIX = re.compile(
    r"\s*[-:/|]+\s*(?:tbd|tba|tbc|partner|partner\s*required|pending)\s*$", re.IGNORECASE
)
RE_DELIMITER_SPLIT = re.compile(r"\s*(?:/|&|\+|\band\b|,)\s*", re.IGNORECASE)


def normalize_text_for_comparison(text: Optional[str]) -> str:
    """Lowercases, strips apostrophes, removes punctuation, and normalizes whitespace."""
    if not text:
        return ""
    # Remove apostrophes so "don't" -> "dont"
    cleaned = text.lower().replace("'", "").replace("’", "")
    subbed = re.sub(r"[^\w\s]", " ", cleaned)
    return " ".join(subbed.split())


def validate_partner_name(
    partner_name: Optional[str],
    primary_player_name: Optional[str] = None,
    category_name: Optional[str] = None,
    required: bool = True,
) -> Tuple[bool, Union[str, None]]:
    """Smartly validates and analyzes a doubles partner name.

    1. Enforces mandatory partner presence for doubles when required=True.
    2. Smartly extracts real partner name from mixed text (e.g. 'Rohan Mehta (TBD)' -> 'Rohan Mehta').
    3. Handles compound entries (e.g. 'Player1 & Player2' or 'Player1, Player2'), isolating the real partner from the primary registering player.
    4. Detects and rejects evasive placeholders (e.g. 'TBD', 'N/A', 'None', 'Looking for partner').
    5. Blocks self-partnering (primary player entering their own name as partner).
    """
    cat_label = f" for {category_name}" if category_name else ""

    if not partner_name or not partner_name.strip():
        if required:
            return (
                False,
                f"Doubles partner full name is required{cat_label}. Entry cannot be submitted without a partner.",
            )
        return True, None

    raw_input = partner_name.strip()
    raw_norm = normalize_text_for_comparison(raw_input)
    raw_compact = re.sub(r"[^\w]", "", raw_input.lower())
    if raw_norm in DOUBLES_PARTNER_PLACEHOLDERS or raw_compact in DOUBLES_PARTNER_PLACEHOLDERS:
        return (
            False,
            f"Please enter a valid doubles partner name{cat_label}. Placeholders such as 'TBD', 'N/A', or 'Will confirm' are not accepted.",
        )

    candidate = raw_input

    # Step 1: Handle compound separators ('&', '/', '+', 'and', ',')
    parts = [p.strip() for p in RE_DELIMITER_SPLIT.split(candidate) if p.strip()]
    if len(parts) > 1:
        norm_primary = (
            normalize_text_for_comparison(primary_player_name) if primary_player_name else ""
        )
        viable_parts = []
        for p in parts:
            norm_p = normalize_text_for_comparison(p)
            # If part matches the primary player, discard it
            if norm_primary and norm_p == norm_primary:
                continue
            # If part is a known placeholder, discard it
            if norm_p in DOUBLES_PARTNER_PLACEHOLDERS:
                continue
            if len(norm_p) >= 2 and any(c.isalpha() for c in p):
                viable_parts.append(p)

        if viable_parts:
            # Take the first viable partner part
            candidate = viable_parts[0]

    # Step 2: Strip bracketed notes e.g. "Rohan Mehta (TBD)" or "Rohan Mehta [Looking for partner]"
    without_brackets = RE_BRACKETED_NOTE.sub("", candidate).strip()
    if without_brackets and any(c.isalpha() for c in without_brackets):
        # Keep stripped version only if it leaves actual letters
        candidate = without_brackets

    # Step 3: Strip noise prefixes and suffixes
    candidate = RE_NOISE_PREFIX.sub("", candidate).strip()
    candidate = RE_NOISE_SUFFIX.sub("", candidate).strip()
    candidate = " ".join(candidate.split())

    # Step 4: Check if normalized candidate is in placeholder denylist
    norm_candidate = normalize_text_for_comparison(candidate)
    compact_candidate = re.sub(r"[^\w]", "", candidate.lower())
    if (
        not norm_candidate
        or norm_candidate in DOUBLES_PARTNER_PLACEHOLDERS
        or compact_candidate in DOUBLES_PARTNER_PLACEHOLDERS
    ):
        return (
            False,
            f"Please enter a valid doubles partner name{cat_label}. Placeholders such as 'TBD', 'N/A', or 'Will confirm' are not accepted.",
        )

    # Check for pure punctuation, symbols, or single-character gibberish
    alpha_chars = [c for c in candidate if c.isalpha()]
    if len(alpha_chars) < 2:
        return (
            False,
            f"Please enter a valid doubles partner name{cat_label} (minimum 2 letters).",
        )

    # Check for repeated identical characters (e.g. 'aaaa', 'xxx')
    if len(set(alpha_chars)) == 1 and len(alpha_chars) >= 3:
        return (
            False,
            f"Please enter a valid doubles partner name{cat_label}.",
        )

    # Step 5: Check self-partnering
    if primary_player_name:
        norm_primary = normalize_text_for_comparison(primary_player_name)
        if norm_candidate == norm_primary:
            return (
                False,
                f"Doubles partner cannot be the same as the primary registering player ({primary_player_name}). Please enter your partner's name.",
            )

    # Step 6: Final name syntax validation
    ok, validated = validate_name(
        candidate, min_len=2, max_len=80, field_name=f"Partner Name{cat_label}"
    )
    if not ok:
        return False, validated

    return True, validated


def validate_mobile(
    mobile: Optional[str], required: bool = True, field_name: str = "Mobile Number"
) -> Tuple[bool, Union[str, None]]:
    """Validate phone number (accepts Indian 10-digit format or international format)."""
    cleaned = normalize_phone(mobile)
    if not cleaned:
        if required:
            return False, f"{field_name} is required."
        return True, None

    # Try Indian 10-digit format first
    if RE_INDIAN_10.match(cleaned):
        return True, cleaned

    # Try International format
    if RE_MOBILE_INTL.match(cleaned):
        return True, cleaned

    return False, f"Please enter a valid 10-digit mobile number for {field_name} (e.g. 9876543210)."


def validate_email(
    email: Optional[str], required: bool = False, field_name: str = "Email Address"
) -> Tuple[bool, Union[str, None]]:
    """Validate email address format."""
    if not email or not email.strip():
        if required:
            return False, f"{field_name} is required."
        return True, None

    cleaned = email.strip().lower()
    if not RE_EMAIL.match(cleaned):
        return False, "Please enter a valid email address (e.g. user@example.com)."
    if len(cleaned) > 120:
        return False, f"{field_name} cannot exceed 120 characters."
    return True, cleaned


def validate_age(
    age_val: Any,
    min_age: int = 4,
    max_age: int = 100,
    field_name: str = "Age",
    required: bool = True,
) -> Tuple[bool, Union[int, str, None]]:
    """Validate age within competitive bounds."""
    if age_val is None or (isinstance(age_val, str) and not age_val.strip()):
        if not required:
            return True, None
        return False, f"{field_name} is required."
    try:
        age_int = int(age_val)
    except (ValueError, TypeError):
        return False, f"{field_name} must be a valid number."

    if age_int < min_age or age_int > max_age:
        return False, f"{field_name} must be between {min_age} and {max_age}."
    return True, age_int


def validate_dob(
    dob_val: Any, min_age: int = 4, max_age: int = 100, field_name: str = "Date of Birth"
) -> Tuple[bool, Union[date, str]]:
    """Validate date of birth: must be in the past and result in valid age."""
    if not dob_val:
        return False, f"{field_name} is required."

    if isinstance(dob_val, str):
        raw_dob = dob_val.strip()
        parsed_date = None
        for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
            try:
                parsed_date = datetime.strptime(raw_dob, fmt).date()
                break
            except ValueError:
                continue
        if parsed_date is None:
            return False, f"Invalid {field_name} format. Use YYYY-MM-DD."
    elif isinstance(dob_val, datetime):
        parsed_date = dob_val.date()
    elif isinstance(dob_val, date):
        parsed_date = dob_val
    else:
        return False, f"Invalid {field_name} format."

    today = date.today()
    if parsed_date >= today:
        return False, f"{field_name} cannot be today or in the future."

    calc_age = (
        today.year
        - parsed_date.year
        - ((today.month, today.day) < (parsed_date.month, parsed_date.day))
    )
    if calc_age < min_age:
        return False, f"Player must be at least {min_age} years old."
    if calc_age > max_age:
        return False, f"Player age cannot exceed {max_age} years."

    return True, parsed_date


def derive_age_from_dob(dob_val: date, ref_date: Optional[date] = None) -> int:
    """Derive exact integer age in years from a date of birth."""
    today = ref_date or date.today()
    return (
        today.year
        - dob_val.year
        - ((today.month, today.day) < (dob_val.month, dob_val.day))
    )


def resolve_academy_selection(
    academy_choice: Optional[str],
    other_academy_name: Optional[str] = "",
    field_prefix: str = "",
) -> Tuple[bool, str]:
    """Validate and resolve standardized Academy dropdown selection."""
    prefix = f"{field_prefix} " if field_prefix else ""
    choice = (academy_choice or "").strip()
    if not choice:
        return False, f"{prefix}Academy / Club selection is required."

    low = choice.lower()
    if low in ("independent", "none", "unattached", "no academy"):
        return True, "Independent"

    if low == "other":
        other_clean = (other_academy_name or "").strip()
        if len(other_clean) < 2:
            return False, f"Please enter {prefix.lower()}Academy / Club name (at least 2 characters)."
        return True, other_clean[:100]

    if choice.isdigit():
        from app.domain.models import Academy, db

        acad = db.session.get(Academy, int(choice))
        if not acad:
            return False, f"Selected {prefix.lower()}Academy was not found."
        return True, acad.name

    # Direct academy name fallback (e.g. from CSV import)
    if len(choice) >= 2:
        return True, choice[:100]
    return False, f"{prefix}Academy / Club selection is required."


def validate_standardized_player_fields(
    name: Optional[str],
    mobile: Optional[str],
    dob_str: Any,
    gender: Optional[str],
    academy_choice: Optional[str],
    other_academy_name: Optional[str] = "",
    field_prefix: str = "",
) -> Tuple[bool, Union[dict, str]]:
    """Validate the 5 standardized mandatory player fields: Name, Contact Number, DOB, Gender, Academy."""
    prefix = f"{field_prefix} " if field_prefix else ""

    ok_name, clean_name = validate_name(name, field_name=f"{prefix}Name")
    if not ok_name:
        return False, clean_name

    ok_mob, clean_mob = validate_mobile(mobile, required=True, field_name=f"{prefix}Contact Number")
    if not ok_mob:
        return False, clean_mob

    ok_dob, parsed_dob = validate_dob(dob_str, field_name=f"{prefix}Date of Birth")
    if not ok_dob:
        return False, parsed_dob

    clean_gender = (gender or "").strip()
    if clean_gender not in ("Male", "Female", "Other"):
        return False, f"{prefix}Gender is required (Male, Female, or Other)."

    ok_acad, clean_acad = resolve_academy_selection(
        academy_choice, other_academy_name=other_academy_name, field_prefix=field_prefix
    )
    if not ok_acad:
        return False, clean_acad

    from app.domain.models import determine_age_category

    age_int = derive_age_from_dob(parsed_dob)
    age_cat = determine_age_category(age=age_int, dob=parsed_dob)

    return True, {
        "name": clean_name,
        "mobile": clean_mob,
        "dob": parsed_dob,
        "age": age_int,
        "age_category": age_cat,
        "gender": clean_gender,
        "academy": clean_acad,
    }


def validate_upi_id(upi_id: Optional[str], required: bool = False) -> Tuple[bool, Union[str, None]]:
    """Validate Virtual Payment Address (UPI ID)."""
    if not upi_id or not upi_id.strip():
        if required:
            return False, "UPI ID is required."
        return True, None

    cleaned = upi_id.strip().lower()
    if not RE_UPI_ID.match(cleaned):
        return False, "Invalid UPI ID format. Must follow username@bank (e.g. tourney@okhdfcbank)."
    return True, cleaned


def validate_transaction_id(
    tx_id: Optional[str], required: bool = True
) -> Tuple[bool, Union[str, None]]:
    """Validate payment reference / UPI 12-digit UTR."""
    if not tx_id or not tx_id.strip():
        if required:
            return False, "Transaction ID / UTR Number is required for paid registrations."
        return True, None

    cleaned = tx_id.strip().replace(" ", "").upper()

    # Reject common placeholder junk
    invalid_placeholders = {
        "NONE",
        "NA",
        "N/A",
        "NULL",
        "TEST",
        "0",
        "0000",
        "1234",
        "PAID",
        "DONE",
    }
    if cleaned in invalid_placeholders or len(cleaned) < 8 or len(cleaned) > 30:
        return False, "Please enter a valid 12-digit UTR or bank transaction reference number."

    if not RE_TRANSACTION_ID.match(cleaned):
        return False, "Transaction ID can only contain letters and numbers."

    return True, cleaned


def validate_tournament_dates(
    start_date: Optional[date], end_date: Optional[date], reg_deadline: Optional[datetime] = None
) -> Tuple[bool, Optional[str]]:
    """Validate tournament schedule consistency."""
    if not start_date or not end_date:
        return False, "Tournament start date and end date are both required."

    if end_date < start_date:
        return False, "Tournament end date cannot be earlier than start date."

    if reg_deadline:
        deadline_date = reg_deadline.date() if isinstance(reg_deadline, datetime) else reg_deadline
        if deadline_date > end_date:
            return False, "Registration deadline cannot be after the tournament ends."

    return True, None


def validate_operating_hours(
    start_str: str, end_str: str, num_courts: int, avg_duration: int
) -> Tuple[bool, Optional[str]]:
    """Validate court operating hours, court counts, and match duration."""
    if not RE_TIME_HHMM.match(start_str) or not RE_TIME_HHMM.match(end_str):
        return False, "Operating hours must be in valid HH:MM 24-hour format."

    if end_str <= start_str:
        return (
            False,
            f"Daily closing time ({end_str}) must be later than opening time ({start_str}).",
        )

    if num_courts < 1 or num_courts > 100:
        return False, "Number of courts must be between 1 and 100."

    if avg_duration < 15 or avg_duration > 360:
        return False, "Average match duration must be between 15 and 360 minutes."

    return True, None


def validate_score_value(
    score_val: Any, min_val: int = 0, max_val: int = 200, field_name: str = "Score"
) -> Tuple[bool, Union[int, str]]:
    """Validate individual score or game value."""
    if score_val is None or (isinstance(score_val, str) and not score_val.strip()):
        return False, f"{field_name} is required."
    try:
        val_int = int(score_val)
    except (ValueError, TypeError):
        return False, f"{field_name} must be an integer."

    if val_int < min_val:
        return False, f"{field_name} cannot be negative (minimum is {min_val})."
    if val_int > max_val:
        return False, f"{field_name} cannot exceed {max_val}."
    return True, val_int


def validate_username(username: Optional[str]) -> Tuple[bool, Optional[str]]:
    """Validate username for user account and canonicalize to lowercase."""
    if not username or not username.strip():
        return False, "Username is required."
    cleaned = normalize_username(username)
    if not cleaned or not RE_USERNAME.match(cleaned):
        return (
            False,
            "Username must be 3-30 characters long and can only contain letters, numbers, hyphens, and underscores.",
        )
    return True, cleaned


def validate_password(
    password: Optional[str], min_length: int = 8, min_len: Optional[int] = None
) -> Tuple[bool, Optional[str]]:
    """Validate password complexity."""
    if min_len is not None:
        min_length = min_len
    if not password:
        return False, "Password is required."
    if len(password) < min_length:
        return False, f"Password must be at least {min_length} characters long."
    if not any(c.isdigit() or not c.isalnum() for c in password):
        return False, "Password must include at least one number or special character."
    return True, password


def parse_date_safe(
    date_val: Optional[Union[str, date, datetime]], fmt: str = "%Y-%m-%d"
) -> Optional[date]:
    """Safely parse a date string or date/datetime instance into a date object."""
    if not date_val:
        return None
    if isinstance(date_val, datetime):
        return date_val.date()
    if isinstance(date_val, date):
        return date_val
    if isinstance(date_val, str):
        cleaned = date_val.strip()
        if not cleaned:
            return None
        try:
            return datetime.strptime(cleaned, fmt).date()
        except (ValueError, TypeError):
            return None
    return None


def parse_datetime_safe(
    dt_val: Optional[Union[str, date, datetime]],
    formats: Tuple[str, ...] = ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"),
) -> Optional[datetime]:
    """Safely parse a datetime string across multiple common formats."""
    if not dt_val:
        return None
    if isinstance(dt_val, datetime):
        return dt_val
    if isinstance(dt_val, date):
        return datetime.combine(dt_val, datetime.min.time())
    if isinstance(dt_val, str):
        cleaned = dt_val.strip()
        if not cleaned:
            return None
        for fmt in formats:
            try:
                return datetime.strptime(cleaned, fmt)
            except (ValueError, TypeError):
                continue
    return None


_ALLOWED_RICH_TAGS = frozenset(
    {
        "p",
        "br",
        "div",
        "span",
        "strong",
        "b",
        "em",
        "i",
        "u",
        "ul",
        "ol",
        "li",
        "h1",
        "h2",
        "h3",
        "h4",
        "a",
    }
)
_VOID_RICH_TAGS = frozenset({"br"})
_BLOCKED_CONTENT_TAGS = frozenset(
    {
        "script",
        "style",
        "iframe",
        "object",
        "embed",
        "svg",
        "math",
        "form",
        "input",
        "button",
        "textarea",
        "select",
        "link",
        "meta",
        "noscript",
    }
)
_RE_SAFE_COLOR = re.compile(
    r"^(?:#(?:[0-9a-f]{3}|[0-9a-f]{6})|rgb\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}\s*\)|rgba\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*(?:0|1|0?\.\d+)\s*\)|[a-z]{3,20}|transparent)$",
    re.IGNORECASE,
)
_RE_SAFE_ALIGN = re.compile(r"^(?:left|center|right|justify|start|end)$", re.IGNORECASE)
_RE_SAFE_FONT_SIZE = re.compile(
    r"^(?:(?:[89]|[1-3][0-9]|4[0-8])px|xx-small|x-small|small|medium|large|x-large|xx-large|smaller|larger)$",
    re.IGNORECASE,
)
_RE_SAFE_FONT_WEIGHT = re.compile(r"^(?:bold|bolder|normal|[4-9]00)$", re.IGNORECASE)
_RE_SAFE_FONT_STYLE = re.compile(r"^(?:italic|oblique|normal)$", re.IGNORECASE)
_RE_SAFE_TEXT_DECOR = re.compile(r"^(?:underline|line-through|none)$", re.IGNORECASE)
_FONT_SIZE_LEGACY_MAP = {
    "1": "12px",
    "2": "14px",
    "3": "15px",
    "4": "16px",
    "5": "18px",
    "6": "22px",
    "7": "28px",
}
_RE_HTML_TAG_CHECK = re.compile(
    r"<\s*/?\s*(?:p|br|div|span|strong|b|em|i|u|ul|ol|li|h[1-4]|a)\b", re.IGNORECASE
)


def _sanitize_inline_style(style_val: str) -> str:
    """Allows safe typography, color, alignment, and font-size CSS declarations."""
    if not style_val:
        return ""
    safe_props: List[str] = []
    for decl in style_val.split(";"):
        if ":" not in decl:
            continue
        prop, val = decl.split(":", 1)
        prop_clean = prop.strip().lower()
        val_clean = val.strip()
        if not val_clean or "{" in val_clean or "}" in val_clean or "url(" in val_clean.lower():
            continue
        if prop_clean in ("color", "background-color") and _RE_SAFE_COLOR.match(val_clean):
            safe_props.append(f"{prop_clean}: {val_clean}")
        elif prop_clean == "font-size" and _RE_SAFE_FONT_SIZE.match(val_clean):
            safe_props.append(f"font-size: {val_clean.lower()}")
        elif prop_clean == "font-weight" and _RE_SAFE_FONT_WEIGHT.match(val_clean):
            safe_props.append(f"font-weight: {val_clean.lower()}")
        elif prop_clean == "font-style" and _RE_SAFE_FONT_STYLE.match(val_clean):
            safe_props.append(f"font-style: {val_clean.lower()}")
        elif prop_clean in (
            "text-decoration",
            "text-decoration-line",
        ) and _RE_SAFE_TEXT_DECOR.match(val_clean):
            safe_props.append(f"text-decoration: {val_clean.lower()}")
        elif prop_clean == "font-weight" and _RE_SAFE_FONT_WEIGHT.match(val_clean):
            safe_props.append(f"font-weight: {val_clean.lower()}")
        elif prop_clean == "font-style" and _RE_SAFE_FONT_STYLE.match(val_clean):
            safe_props.append(f"font-style: {val_clean.lower()}")
        elif prop_clean in (
            "text-decoration",
            "text-decoration-line",
        ) and _RE_SAFE_TEXT_DECOR.match(val_clean):
            safe_props.append(f"text-decoration: {val_clean.lower()}")
        elif prop_clean == "text-align" and _RE_SAFE_ALIGN.match(val_clean):
            safe_props.append(f"text-align: {val_clean.lower()}")
    return "; ".join(safe_props)


def _sanitize_href(href_val: str) -> Optional[str]:
    """Validates link href against strict URL scheme allowlist (blocks javascript:/data:)."""
    if not href_val:
        return None
    cleaned = href_val.strip()
    lower = re.sub(r"[\x00-\x20]+", "", cleaned.lower())
    if lower.startswith(("https://", "http://", "mailto:", "tel:", "upi://")) or (
        lower.startswith("/") and not lower.startswith("//")
    ):
        return cleaned
    return None


class _RichTextHTMLSanitizer(HTMLParser):
    """Strict allowlist HTML sanitizer for tournament descriptions."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.chunks: List[str] = []
        self.open_tags: List[str] = []
        self.skip_depth: int = 0
        self.visible_text_parts: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t in _BLOCKED_CONTENT_TAGS:
            self.skip_depth += 1
            return
        if self.skip_depth > 0:
            return

        # Map legacy <font color="..." size="..."> emitted by browsers' execCommand to <span>
        if t == "font":
            style_parts = []
            color_val = next((v for k, v in attrs if k.lower() == "color" and v), "")
            if color_val:
                style_parts.append(f"color: {color_val}")
            size_val = next((v for k, v in attrs if k.lower() == "size" and v), "")
            if size_val and size_val.strip() in _FONT_SIZE_LEGACY_MAP:
                style_parts.append(f"font-size: {_FONT_SIZE_LEGACY_MAP[size_val.strip()]}")
            safe_style = _sanitize_inline_style("; ".join(style_parts))
            attr_str = f' style="{html.escape(safe_style, quote=True)}"' if safe_style else ""
            self.chunks.append(f"<span{attr_str}>")
            self.open_tags.append("span")
            return

        if t not in _ALLOWED_RICH_TAGS:
            return

        attr_map = {k.lower(): (v or "") for k, v in attrs}
        rendered_attrs: List[str] = []

        if "style" in attr_map:
            safe_style = _sanitize_inline_style(attr_map["style"])
            if safe_style:
                rendered_attrs.append(f'style="{html.escape(safe_style, quote=True)}"')

        if t == "a":
            safe_href = _sanitize_href(attr_map.get("href", ""))
            if safe_href:
                rendered_attrs.append(f'href="{html.escape(safe_href, quote=True)}"')
                if safe_href.startswith(("http://", "https://", "upi://")):
                    rendered_attrs.append('target="_blank"')
                    rendered_attrs.append('rel="noopener noreferrer"')

        attr_str = (" " + " ".join(rendered_attrs)) if rendered_attrs else ""
        self.chunks.append(f"<{t}{attr_str}>")
        if t not in _VOID_RICH_TAGS:
            self.open_tags.append(t)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _BLOCKED_CONTENT_TAGS:
            if self.skip_depth > 0:
                self.skip_depth -= 1
            return
        if self.skip_depth > 0:
            return

        mapped = "span" if t == "font" else t
        if mapped not in _ALLOWED_RICH_TAGS or mapped in _VOID_RICH_TAGS:
            return

        if mapped in self.open_tags:
            while self.open_tags:
                top = self.open_tags.pop()
                self.chunks.append(f"</{top}>")
                if top == mapped:
                    break

    def handle_data(self, data: str) -> None:
        if self.skip_depth > 0:
            return
        self.visible_text_parts.append(data)
        self.chunks.append(html.escape(data, quote=False))

    def handle_entityref(self, name: str) -> None:
        if self.skip_depth > 0:
            return
        self.chunks.append(f"&{re.sub(r'[^a-zA-Z0-9]', '', name)};")

    def handle_charref(self, name: str) -> None:
        if self.skip_depth > 0:
            return
        if re.match(r"^(?:\d{1,7}|x[0-9a-fA-F]{1,6})$", name):
            self.chunks.append(f"&#{name};")

    def get_sanitized(self) -> Optional[str]:
        while self.open_tags:
            self.chunks.append(f"</{self.open_tags.pop()}>")
        result = "".join(self.chunks).strip()
        text_only = html.unescape("".join(self.visible_text_parts)).replace("\xa0", " ").strip()
        if not text_only:
            return None
        return result


def sanitize_rich_html(raw_html: Optional[str], max_length: int = 50000) -> Optional[str]:
    """Sanitizes rich-text tournament descriptions, stripping scripts and unsafe URLs/styles."""
    if not raw_html or not raw_html.strip():
        return None
    parser = _RichTextHTMLSanitizer()
    parser.feed(raw_html[:max_length])
    parser.close()
    return parser.get_sanitized()


def get_safe_redirect_url(
    target: Optional[str], fallback_url: str, host_url: Optional[str] = None
) -> str:
    """Return target if it is a safe relative path or matches host_url, else fallback_url."""
    cleaned = (target or "").strip()
    if not cleaned:
        return fallback_url
    if cleaned.startswith("/") and not cleaned.startswith("//"):
        return cleaned
    if host_url and cleaned.startswith(host_url):
        return cleaned
    return fallback_url


def render_rich_description_html(desc_text: Optional[str]) -> str:
    """
    Renders sanitized rich HTML descriptions cleanly.
    Automatically formats legacy newline-separated plain text as a clean <ul> bullet list.
    """
    if not desc_text or not desc_text.strip():
        return ""
    if _RE_HTML_TAG_CHECK.search(desc_text):
        return sanitize_rich_html(desc_text) or ""

    items: List[str] = []
    for line in desc_text.splitlines():
        clean_line = line.strip().lstrip("-*• ").strip()
        if clean_line:
            items.append(f"<li>{html.escape(clean_line)}</li>")
    if not items:
        return ""
    return f"<ul>{''.join(items)}</ul>"
