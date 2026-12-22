"""Turn an ExtractionResult into a Cartograph ingest payload.

This is the piece between "the engine finished an audit" and "Cartograph
received it". Signing and delivery already exist; nothing built the body.

Scope: the envelope, the target, `cert_review`, `household_members`,
`income_records` (with paystubs nested), and `asset_records` (with bank
statements and the verification of assets nested).

Not yet carried:

  - `expense_records`. The engine does not extract expenses at all, so the
    section would be empty rather than incomplete. It stays absent until
    extraction exists, because an empty array asserts "no expenses" while
    absence asserts nothing.

  - `findings`. Each one has to arrive attached to a subject with a stable
    key, and only two of the seven emitting modules produce that shape so
    far. Sending the migrated minority would look like a short finding list
    rather than a partial migration.

Two rules the mapping follows, both of which matter more than they look:

  - **Unknown is not false.** The engine records `disabled` and `student` as
    "Y", "N", or None, where None means the packet never said. Sending false
    for None would assert something the audit does not know, and "disability
    field null when a cert doc exists" is one of the pipeline's own findings.
    Unknown is transmitted as null. A disability box ticked "decline to
    answer" is the one exception: Cartograph stores disability as yes or no
    and asked for a decline to arrive as "No".

  - **SSNs leave as last four digits only.** CertHouseholdMember#ssn is a
    plaintext column on Cartograph with no `encrypts` declaration, so writing
    full digits there would be a downgrade in handling. Nothing in this module
    can emit more than four digits.

Anything the mapping cannot carry is reported in `AdapterResult.warnings`
rather than dropped silently — a payload that quietly loses a date is
indistinguishable from a packet that never had one.
"""

import hashlib
import logging
import re

from app.services.validation import normalize_date, normalize_months, normalize_rate
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

from app.core.config import Settings
from app.schemas.extraction import ExtractionResult, Finding, HouseholdMember
from app.services.findings import ASSIGN_INTERNAL, CATEGORY_ASSET, RESOLVE_PRESENCE, make_finding
from app.services.cartograph.checklist import match_checklist
from app.services.income_calculator import ended_employment_note, match_paystubs_to_sources, normalize_rate_unit
from app.services.members import is_unborn
from app.services.cartograph.directory import account_last4, suggest_directory_entries
from app.services.cartograph.manifest import link_payload
from app.services.doc_taxonomy import is_certification_source
from app.services.name_reconciler import _name_similarity
from app.services.race_ethnicity import ethnicity_out, race_out

logger = logging.getLogger(__name__)

SCHEMA_VERSION = "1.3"

# Below this, two names are different people rather than two spellings of
# one. Deliberately strict: attaching an income record to the wrong member
# is worse than leaving it unattached, because an unattached record is
# reported as a warning while a misattached one looks correct.
_NAME_MATCH_THRESHOLD = 0.72

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _normalize_term(value: str) -> str:
    """Reduce a vocabulary term to a comparable form.

    'Non-Federal Wage', 'non federal wages' and 'NON_FEDERAL_WAGE' are the
    same term written three ways. Matching on the normalized form means the
    engine does not need a lookup entry per spelling, which is what makes the
    mapping survive documents it has not seen.
    """
    slug = _SLUG_RE.sub("_", str(value).strip().lower()).strip("_")
    # Trailing plural: 'wages' and 'wage' are one term.
    return slug[:-1] if slug.endswith("s") and not slug.endswith("ss") else slug

# The engine's four certification types and Cartograph's names for them.
# AR-SC is a distinct value on both sides: it applies its own rule set here
# (the certification form is the source of truth, so no third-party wage
# verification is expected) and Cartograph carries ar_self_cert to match.
_CERT_TYPE_OUT = {
    "MI": "initial",
    "AR": "annual",
    "AR-SC": "ar_self_cert",
    "IR": "interim",
}

# The same mapping read backwards, for the cert type arriving on a
# notification. Without it the consumer's vocabulary reaches the extraction
# pipeline unchanged, where "annual" matches none of the engine's types and
# every cert-type rule silently stops applying.
_CERT_TYPE_IN = {value: key for key, value in _CERT_TYPE_OUT.items()}

# Values the extractor uses for these fields. "H" marks head of household;
# disabled and student are Y/N. See field_scorer's business rules.
_HEAD_OF_HOUSEHOLD = "H"
_YES = "Y"
_NO = "N"

# Date formats seen in extracted certification packets, most specific first.
# OCR returns whatever the form printed, so a single format is not enough.
_DATE_FORMATS = (
    "%Y-%m-%d",
    "%m/%d/%Y",
    "%m-%d-%Y",
    "%m/%d/%y",
    "%b %d, %Y",
    "%B %d, %Y",
    "%d %B %Y",
)


@dataclass
class AdapterResult:
    """A payload plus everything the mapping could not carry.

    Warnings are the engine's own view of what it lost, distinct from the
    warnings Cartograph returns on the import callback about what *it* could
    not store. Both are needed: they describe different ends of the trip.
    """
    payload: dict
    warnings: list[str] = field(default_factory=list)

    @property
    def member_count(self) -> int:
        return len(self.payload.get("household_members", []))


def _tri_state(value: str | None) -> bool | None:
    """Map the extractor's Y/N/None onto true/false/null.

    None is preserved rather than collapsed to false: the difference between
    "not disabled" and "the packet never said" is exactly what a reviewer
    needs to see.
    """
    if value is None:
        return None
    normalized = str(value).strip().upper()
    if normalized in (_YES, "YES", "TRUE"):
        return True
    if normalized in (_NO, "NO", "FALSE"):
        return False
    return None


def _declined(value: str | None) -> bool:
    return str(value or "").strip().lower().startswith("decline")


def _disability_out(value: str | None) -> tuple[bool | None, str | None]:
    """(is_disabled, disability) for the consumer. "Yes"/true or "No"/false
    from a Y/N cell; null/null when the packet never said.

    A member who declined to answer goes out as "No"/false: Cartograph holds
    disability as a yes-or-no (their request, 2026-10-29), and a declined
    box is not a claim of disability. The engine's own record keeps the
    decline, so the distinction is not lost, only not sent."""
    flag = _tri_state(value)
    if flag is None and _declined(value):
        flag = False
    if flag is None:
        return None, None
    return flag, ("Yes" if flag else "No")


def _gender_out(value: str | None) -> str | None:
    key = str(value or "").strip().upper()
    if key in ("M", "MALE"):
        return "Male"
    if key in ("F", "FEMALE"):
        return "Female"
    return None


def _ssn_last4(value: str | None) -> str | None:
    """Last four digits of an SSN, whether it arrived full or masked.

    Works on '123-45-6789' and on '***-**-6789' alike, and cannot return more
    than four characters regardless of input.
    """
    if not value:
        return None
    digits = re.findall(r"\d", str(value))
    if len(digits) < 4:
        return None
    return "".join(digits[-4:])


def _iso_date(value: str | None) -> str | None:
    """Normalize a date to YYYY-MM-DD, or None if no format matches."""
    if not value:
        return None
    raw = str(value).strip()
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _full_name(member: HouseholdMember) -> str:
    return " ".join(
        p for p in (member.FirstName, member.LastName) if p
    ).strip()


def _member_ref(index: int) -> str:
    """Payload-scoped handle for a member, e.g. 'm01'.

    Income, asset, and expense records reference members by this handle, so it
    only has to be unique within one request. It carries no meaning outside
    the payload and is not persisted.
    """
    return f"m{index + 1:02d}"


# Cartograph's relationship picklist, and how the forms' own words map onto
# it. The HUD 50059 prints codes (D for dependent, K for co-head) and the
# TIC prints whatever the manager wrote (Son, Daughter, Child, Grandchild);
# Cartograph has one word for every child under eighteen. Age decides the
# child/adult split when the form's word does not.
_RELATIONSHIP_HEAD = "Head of Household"
_RELATIONSHIP_OUT = {
    "head": _RELATIONSHIP_HEAD, "head of household": _RELATIONSHIP_HEAD, "hoh": _RELATIONSHIP_HEAD,
    "spouse": "Spouse", "wife": "Spouse", "husband": "Spouse",
    "co-head": "Co-Head", "cohead": "Co-Head", "co head": "Co-Head", "k": "Co-Head",
    "live-in aide": "Live-in Aide", "live in aide": "Live-in Aide", "aide": "Live-in Aide", "l": "Live-in Aide",
    "foster child": "Foster Child", "foster": "Foster Child", "f": "Foster Child",
    "foster adult": "Other Adult",
    "unborn child": "Unborn", "unborn": "Unborn", "expected child": "Unborn",
    "other adult": "Other Adult", "adult": "Other Adult", "o": "Other Adult",
}
_ADULT_ONLY_OUT = frozenset({"Co-Head", "Spouse", "Other Adult", "Live-in Aide"})
_CHILD_WORDS = ("dependent", "child", "son", "daughter", "grandson", "granddaughter", "grandchild",
                "minor", "stepson", "stepdaughter", "stepchild", "niece", "nephew", "d", "c")
_ADULT_RELATIVE_WORDS = ("mother", "father", "parent", "brother", "sister", "sibling", "grandmother",
                         "grandfather", "grandparent", "aunt", "uncle", "cousin", "partner", "friend",
                         "roommate", "in-law", "relative", "other")


def _age_at(dob: str | None, on: str | None) -> float | None:
    from datetime import date
    try:
        y, m, d = (int(x) for x in (dob or "").split("-"))
        born = date(y, m, d)
    except (TypeError, ValueError):
        return None
    try:
        y, m, d = (int(x) for x in (on or "").split("-"))
        ref = date(y, m, d)
    except (TypeError, ValueError):
        ref = date.today()
    return (ref - born).days / 365.25


def relationship_out(printed: str | None, dob: str | None, effective_date: str | None) -> str | None:
    """The Cartograph relationship for a member, from the form's word and age.

    "Dependent", "Son", "Daughter" and "Child" are "Minor Child" under
    eighteen and "Other Adult" from eighteen; a child relationship with no
    date of birth is taken as a minor, which is what the word means on the
    forms. Words Cartograph has no value for ("Mother", "Friend") are
    adults. The form's own word travels beside it as relationship_as_printed.
    """
    key = (printed or "").strip().lower().rstrip(".")
    if not key:
        return None
    age = _age_at(dob, effective_date)
    if key in _RELATIONSHIP_OUT:
        out = _RELATIONSHIP_OUT[key]
        # A role only an adult can hold cannot belong to a minor, whatever
        # a one-letter code on the form was taken to mean.
        if age is not None and age < 18 and out in _ADULT_ONLY_OUT:
            return "Minor Child"
        return out
    if any(key == w or key.startswith(w + " ") or key.endswith(" " + w) for w in _CHILD_WORDS):
        if age is not None and age >= 18:
            return "Other Adult"
        return "Minor Child"
    if any(w in key for w in _ADULT_RELATIVE_WORDS):
        return "Minor Child" if age is not None and age < 18 else "Other Adult"
    return None


def build_household_members(
    extraction: ExtractionResult,
    warnings: list[str],
) -> list[dict]:
    """Map the household roster onto the ingest contract's member records."""
    members: list[dict] = []

    for index, member in enumerate(extraction.household_demographics.houseHold):
        name = _full_name(member)
        if not name:
            # Nothing to import and nothing to reference it by. Reported
            # rather than dropped, because a nameless roster entry usually
            # means a misread page, not an empty row.
            warnings.append(
                f"household_members[{index}] has no name; omitted from payload"
            )
            continue

        dob = _iso_date(member.DOB)
        if member.DOB and not dob:
            warnings.append(
                f"household_members[{index}].date_of_birth could not be parsed "
                f"(value: {member.DOB!r}); sent as null"
            )

        is_hoh = (member.head or "").strip().upper() == _HEAD_OF_HOUSEHOLD
        is_disabled, disability = _disability_out(member.disabled)

        record = {
            "ref": _member_ref(index),
            "first_name": member.FirstName,
            "last_name": member.LastName,
            "middle_name": member.MiddleName,
            "date_of_birth": dob,
            "is_hoh": is_hoh,
            "is_disabled": is_disabled,
            "disability": disability,
            "full_time_student": _tri_state(member.student),
            "gender": _gender_out(member.gender),
            "race": race_out(member.race),
            "ethnicity": ethnicity_out(member.ethnicity),
            "ssn_last4": _ssn_last4(member.socialSecurityNumber),
            "email": member.email,
            "cell_phone": member.phone,
            "sort_order": index + 1,
        }

        # The certification states each member's relationship to the head
        # and the extractor now reads it. Head of household is still asserted
        # from the roster position, which is authoritative for that one
        # value; everyone else carries what the form says, and the warning
        # is reserved for a member the form genuinely left blank.
        effective = extraction.certification_info.effectiveDate if extraction.certification_info else None
        unborn = is_unborn(member)
        record["member_status"] = "Unborn" if unborn else "Active"
        record["relationship_as_printed"] = member.relationship
        if is_hoh:
            record["relationship"] = _RELATIONSHIP_HEAD
        elif unborn:
            record["relationship"] = "Unborn"
        elif member.relationship:
            mapped = relationship_out(member.relationship, member.DOB, effective)
            if mapped:
                record["relationship"] = mapped
            else:
                record["relationship"] = member.relationship
                warnings.append(
                    f"household_members[{index}].relationship {member.relationship!r} has no "
                    f"Cartograph equivalent; sent as printed"
                )
        else:
            warnings.append(
                f"household_members[{index}].relationship not extracted; left unset"
            )

        members.append(record)

    if not members:
        warnings.append("no household members extracted from this packet")

    return members


def cert_type_from_cartograph(value: str | None) -> str | None:
    """Translate an arriving certification type into the engine's vocabulary.

    Cartograph names these initial, annual, interim and ar_self_cert; the
    engine calls them MI, AR, AR-SC and IR, and every cert-type rule keys on
    its own names. Passing the consumer's value straight through means those
    rules stop applying — an AR-SC packet labelled "annual" is audited as an
    ordinary recertification, so the exemptions that expect no third-party
    wage verification never fire and the file collects false findings about
    documents it is not supposed to have.

    An unrecognized value returns None rather than a guess. None lets the
    engine determine the type from the documents; a wrong override silently
    replaces what the forms say.
    """
    if not value:
        return None
    return _CERT_TYPE_IN.get(str(value).strip().lower())


def _cert_type_out(value: str | None, warnings: list[str]) -> str | None:
    """Translate the certification type for delivery, or omit it.

    Recognized in either vocabulary: the engine's own names, and Cartograph's
    if a value reaches here already translated. Recognizing the consumer's
    term is not a guess — it is the same table read the other way — and it
    keeps a correct value correct instead of reporting it as unknown.

    Anything else is omitted rather than defaulted. This field used to fall
    back to 'annual', which is the most common type and therefore the most
    convincing wrong answer: cert_type selects the checklist template through
    `cert_type_scope`, so a move-in delivered as an annual is audited against
    the wrong rule set and reads as a clean result. A missing value is
    visible and recoverable; a plausible one is neither.

    The same reasoning as the classifier's unknown labels and the employment
    status that held prose — report, never invent.
    """
    raw = (value or "").strip()
    if not raw:
        warnings.append(
            "cert_review.cert_type omitted: no certification type was "
            "extracted, so the checklist template cannot be selected"
        )
        return None

    mapped = _CERT_TYPE_OUT.get(raw.upper())
    if mapped:
        return mapped

    if raw.lower() in _CERT_TYPE_IN:
        # Already in Cartograph's vocabulary — recognized, not guessed.
        return raw.lower()

    warnings.append(
        f"cert_review.cert_type omitted: '{value}' is not one of "
        f"MI, AR, AR-SC or IR, and the wrong type selects the wrong "
        f"checklist template"
    )
    return None


# The certification forms Cartograph compares against its own calculation,
# by the name it knows them under. A figure read off any other form is kept
# on the engine's record and not sent as a certified amount: an amount
# without a recognisable form is dropped with a warning on import.
_CERTIFICATION_FORM_RE = (
    (re.compile(r"50059", re.I), "HUD-50059"),
    (re.compile(r"\btic\b|tenant income certification", re.I), "TIC"),
)


def _certification_form_out(label: str | None) -> str | None:
    for pattern, name in _CERTIFICATION_FORM_RE:
        if label and pattern.search(label):
            return name
    return None


def _certified(form: str | None, *figures: str | None, context: str) -> tuple:
    """(form name, figures...) as Cartograph takes them, or Nones when the
    form is not one it recognises."""
    name = _certification_form_out(form)
    if name is None:
        if form and any(f is not None for f in figures):
            logger.info("%s: certification figures read off the %s are not sent — Cartograph "
                        "recognises HUD-50059 and TIC", context, form)
        return (None,) + (None,) * len(figures)
    return (name,) + tuple(_money(f) for f in figures)


def _certified_income(entry) -> tuple[str | None, str | None]:
    """(form, annual figure) the certification states for an income record.

    From the field reconciled for it; failing that, from a declared figure
    whose source is the certification form — a record reconciled before
    the field existed carries the form's line that way."""
    if entry.certificationAmount:
        return entry.certificationForm, entry.certificationAmount
    if is_certification_source(getattr(entry, "declaredSource", None)) and entry.declaredAnnualAmount:
        return entry.declaredSource, entry.declaredAnnualAmount
    if is_certification_source(entry.selfDeclaredSource) and entry.selfDeclaredAmount:
        return entry.selfDeclaredSource, entry.selfDeclaredAmount
    return entry.certificationForm, None


def _certified_asset(asset) -> tuple[str | None, str | None, str | None]:
    """(form, cash value, annual income) the certification states for an
    asset, on the same fallback as income for the cash value. The income
    line has no fallback: incomeAmount carries no provenance."""
    form, cash = asset.certificationForm, asset.certificationCashValue
    if cash is None and is_certification_source(asset.selfDeclaredSource) and asset.selfDeclaredAmount is not None:
        form, cash = asset.selfDeclaredSource, asset.selfDeclaredAmount
    return form, cash, asset.certificationIncome


def _own_statement(amount: str | None, source: str | None) -> tuple[str | None, str | None]:
    """The household's own figure and where it wrote it, or Nones when the
    figure was read off the certification form: that one is the certified
    amount, sent as such, never as a self-declaration."""
    if is_certification_source(source):
        return None, None
    return amount, source


def _money(value: str | None) -> str | None:
    """Normalize a money string to plain digits, or None if unparseable.

    Extraction returns whatever the form printed — '$2,095.43', '2095.43',
    sometimes a bare float coerced to str. Cartograph's decimal columns
    reject the formatted forms.
    """
    if value is None or str(value).strip() == "":
        return None
    cleaned = str(value).replace("$", "").replace(",", "").strip()
    try:
        return f"{float(cleaned):.2f}"
    except ValueError:
        return None


def _balance(value: str | None, warnings: list[str], context: str) -> str | None:
    """A balance for Cartograph: money, floored at zero.

    Cartograph validates every asset value as >= 0 and rejects the whole
    import otherwise, which lost case J-VIV-06642 to one overdrawn checking
    account (a credit union VOA printing "93.30-"). The extractor is right
    to read that as negative, and the audit reports it as an ASSET_OVERDRAWN
    finding; the record itself carries what the asset worksheet would show,
    a cash value of $0.
    """
    money = _money(value)
    if money is not None and money.startswith("-"):
        warnings.append(
            f"{context}: balance {money} is negative (overdrawn); sent as 0.00, "
            f"the account's cash value on the asset worksheet"
        )
        return "0.00"
    return money


def _percent(value: str | None, warnings: list[str], context: str) -> str | None:
    """An interest rate for Cartograph: a percent figure between 0 and 100.

    Cartograph drops a rate outside that range and reports it in the import
    warnings; dropping it here keeps the rest of the row intact and names
    the field in our own warnings instead.
    """
    if value is None or str(value).strip() == "":
        return None
    rate = normalize_rate(value, context)
    if rate is None and re.search(r"\d", str(value)):
        # "N/A" on the form is no rate and needs no warning; a figure that
        # is not a rate between 0 and 100 does.
        warnings.append(f"{context}: interest rate {value!r} is not a rate between 0 and 100; not sent")
    return rate


def _interest_dollars(value: str | None, warnings: list[str], context: str) -> str | None:
    """Interest or dividends in dollars. A negative figure is an investment
    loss, not interest, and Cartograph validates asset values as >= 0."""
    money = _money(value)
    if money is not None and money.startswith("-"):
        warnings.append(f"{context}: {money} is a loss, not interest earned; not sent")
        return None
    return money


def _months_covered(value: str | None, warnings: list[str], context: str) -> int | None:
    if value is None or str(value).strip() == "":
        return None
    months = normalize_months(value)
    if months is None:
        warnings.append(f"{context}: months covered {value!r} is not a whole number of months; not sent")
        return None
    return int(months)


def _annual_income_from_assets(asset, statements: list[dict], voa: dict | None) -> str | None:
    """The annual income from the asset, only when a document states it as
    an annual figure.

    Cartograph works the income out itself from the dollars or the rate on
    each statement or VOA, so it asks for the annual figure only when a
    document states one outright. incomeAmount is often the interest a
    single statement showed for its period (which the statement row now
    carries) or the institution's annual figure (which the VOA row carries).
    A figure that one of those rows already carries is that row's figure,
    not an annual total, and is not sent twice.
    """
    income = _money(asset.incomeAmount)
    if income is None:
        return None
    period_figures = {s.get("interest_earned") for s in statements} - {None}
    if income in period_figures:
        return None
    if period_figures and income == f"{sum(float(f) for f in period_figures):.2f}":
        return None
    if voa and voa.get("interest_income") == income:
        return None
    return income


_MONTH_FORMATS = ("%Y-%m", "%Y-%m-%d", "%m/%Y", "%m/%d/%Y", "%m/%d/%y", "%B %Y", "%b %Y",
                  "%B %d, %Y", "%b %d, %Y", "%m/%y")


def _month_key(value: str | None) -> tuple[int, int] | None:
    """(year, month) of a month label as a VOA prints it, or None."""
    text = (value or "").strip()
    if not text:
        return None
    for fmt in _MONTH_FORMATS:
        try:
            d = datetime.strptime(text, fmt)
            return (d.year, d.month)
        except ValueError:
            continue
    return None


def _monthly_balances(entries, warnings: list[str], context: str) -> list[str]:
    """The VOA's monthly balances, oldest month first, at most six.

    Sorted by month when every label parses; kept in printed order
    otherwise, since a VOA lists them chronologically and a guess at the
    unparsed ones would be worse than the form's own order. More than six
    months keeps the most recent six, which is the window the average is
    defined over. Months without a balance are dropped.
    """
    rows = []
    for e in entries or []:
        amount = _balance(getattr(e, "balance", None), warnings, f"{context}.monthly_balances")
        if amount is not None:
            rows.append((getattr(e, "month", None), amount))
    if not rows:
        return []
    keys = [_month_key(m) for m, _ in rows]
    if all(k is not None for k in keys):
        rows = [r for _, r in sorted(zip(keys, rows), key=lambda kr: kr[0])]
    elif any(k is not None for k in keys):
        warnings.append(f"{context}: some month labels could not be read; monthly balances sent in printed order")
    if len(rows) > 6:
        warnings.append(f"{context}: {len(rows)} monthly balances on the VOA; the most recent six were sent")
        rows = rows[-6:]
    return [amount for _, amount in rows]


def _resolve_member_ref(
    name: str | None,
    members: list[dict],
    warnings: list[str],
    context: str,
) -> str | None:
    """Match a name on an income or asset record to a household member.

    Records name their owner in prose; the payload references members by the
    handle assigned in `household_members`. An unmatched record is still sent
    with a null ref and a warning — the money is real even when the engine
    cannot say whose it is, and dropping it would understate the household.
    """
    if not name or not members:
        return None

    best_ref, best_score = None, 0.0
    for member in members:
        candidate = " ".join(
            p for p in (member.get("first_name"), member.get("last_name")) if p
        )
        if not candidate:
            continue
        score = _name_similarity(name, candidate)
        if score > best_score:
            best_ref, best_score = member["ref"], score

    if best_score < _NAME_MATCH_THRESHOLD:
        # A one-person household leaves no one else the record could belong
        # to: a card embossed "LYDIA Y HURST" is Lynda Hurst's when she is
        # the only member and the surname agrees. Two members who share a
        # surname stay ambiguous and the record goes out unreferenced.
        if len(members) == 1 and _surname(name) and _surname(name) == _surname(members[0].get("last_name")):
            warnings.append(
                f"{context}: '{name}' matched the only household member by surname "
                f"(closest {best_score:.2f}); check the first name on the document"
            )
            return members[0]["ref"]
        warnings.append(
            f"{context}: '{name}' did not match any household member "
            f"(closest {best_score:.2f}); sent without a member reference"
        )
        return None
    return best_ref


def _surname(name: str | None) -> str:
    """The last alphabetic word of a name, lower-cased, suffixes dropped."""
    words = [w for w in re.findall(r"[a-z]+", (name or "").lower()) if w not in {"jr", "sr", "ii", "iii", "iv"}]
    return words[-1] if words else ""


# The only values this field is defined to hold. Anything else is prose that
# reached a status column.
# Cartograph's three words for the field, and what the documents say for
# each. "Inactive" is a Work Number record's word for a job that ended
# (inactive, transferred, "historical only"); tested before "active",
# which it contains.
_EMPLOYMENT_STATUSES = (
    ("On Leave", ("on leave", "leave of absence", "furlough")),
    ("Terminated", ("terminated", "inactive", "separated", "resigned", "laid off", "no longer employed")),
    ("Active", ("active", "employed", "current")),
)


def _employment_status(
    value: str | None,
    warnings: list[str],
    context: str,
) -> str | None:
    """Pass through a real employment status; drop anything else.

    The extractor occasionally writes an explanation into this field rather
    than a status — "Flagged — disclosed on questionnaire but no VOI/paystub
    found" appeared on a real case. Forwarded, that prose lands in a status
    column and every later reader treats it as a value, including the checks
    that ask whether employment was terminated.

    The note is real information, but it belongs in a finding, not in a field
    whose vocabulary is three words. Dropping it with a warning keeps the
    column meaningful and keeps the observation visible.
    """
    if not value:
        return None
    lowered = value.strip().lower()
    for status, words in _EMPLOYMENT_STATUSES:
        if any(word in lowered for word in words):
            return status
    warnings.append(
        f"{context}: employment_status held prose rather than a status "
        f"({value[:60]!r}); omitted"
    )
    return None


_ENGINE_SYNONYMS = {
    "supplemental_security_income": "ssi",
    "social_security_disability": "social_security",
    "direct_express": "prepaid_debit_card",
    "prepaid_card": "prepaid_debit_card",
    "debit_card": "prepaid_debit_card",
    "certificate_of_deposit": "cd",
    "certificates_of_deposit": "cd",
    "cash": "cash_on_hand",
    "life_insurance": "whole_life_insurance",
    "temporary_assistance": "public_assistance",
    "tanf": "public_assistance",
}


def _map_vocabulary(
    value: str | None,
    allowed: list[str],
    warnings: list[str],
    context: str,
    aliases: dict[str, str] | None = None,
) -> str:
    """Map an extracted type onto the consumer's picklist, or to 'other'.

    `allowed` is the consumer's own list of valid values, supplied as
    configuration rather than compiled in. The engine does not decide what
    Cartograph accepts, and a table of terms observed in whatever documents
    happened to be tested is a table that silently stops working on the next
    property, the next state, the next funding program.

    Matching is on the normalized form, so a term the consumer spells
    'non_federal_wages' matches an extraction reading 'Non-Federal Wage'
    without an entry per spelling.

    Anything unmatched collapses to 'other' and is reported. Reporting is the
    point: their validators reject unknown values, and assets are created
    with create!, so a guess surfaces as a 500 with nothing to debug. A
    warning naming the original converts their exception into our diagnostic,
    and the accumulated warnings are the list of terms to agree with them.
    """
    if not value:
        warnings.append(f"{context}: no type extracted; sent as 'other'")
        return "other"
    # The engine's own long names for terms the picklists abbreviate. These
    # are facts about our vocabulary, not the consumer's decisions, so they
    # live here; the configured aliases still override them.
    value = _ENGINE_SYNONYMS.get(_normalize_term(value), value)

    if not allowed:
        warnings.append(
            f"{context}: type '{value}' sent as 'other' — no picklist is "
            f"configured, so no value can be confirmed valid"
        )
        return "other"

    target = _normalize_term(value)

    # An alias wins over a spelling match. A term can normalize onto a value
    # the consumer still accepts but has moved away from, and matching on
    # spelling would keep sending the one they are retiring.
    aliased = (aliases or {}).get(target)
    if aliased:
        return aliased

    for candidate in allowed:
        if _normalize_term(candidate) == target:
            return candidate

    warnings.append(
        f"{context}: type '{value}' is not in the configured picklist; "
        f"collapsed to 'other'"
    )
    return "other"


def build_cert_review(
    extraction: ExtractionResult,
    members: list[dict],
    asset_records: list[dict],
    warnings: list[str],
    document_spans: list[dict] | None = None,
) -> dict:
    """Map the certification form onto the cert_review record."""
    info = extraction.certification_info
    if info is None:
        warnings.append("no certification form extracted; cert_review omitted")
        return {}

    cert_type = _cert_type_out(info.certificationType, warnings)
    unfound = _fields_not_found_in_source(extraction, "CertificationInfo")
    for field in unfound:
        if getattr(info, field, None) not in (None, ""):
            warnings.append(
                f"cert_review.{field}: {getattr(info, field)} was not found on the "
                f"certification pages — not sent"
            )
            setattr(info, field, None)

    hoh = next(
        (m for m in members if m.get("is_hoh")),
        members[0] if members else None,
    )
    hoh_name = (
        " ".join(p for p in (hoh.get("first_name"), hoh.get("last_name")) if p)
        if hoh else None
    )

    # Summed from the records actually sent, not from the certification form,
    # which carries no asset total. Cartograph recomputes from its children
    # anyway; this is here so the two can be compared.
    asset_total = 0.0
    for record in asset_records:
        value = (record.get("current_value") or record.get("manual_balance")
                 or record.get("certification_cash_value"))
        if value:
            asset_total += float(value)

    review = {
        "cert_type": cert_type,
        "effective_date": _iso_date(info.effectiveDate),
        "unit_number": info.unitNumber,
        "hh_size": len(members),
        "annual_income": _money(info.householdIncome),
        "annual_assets": f"{asset_total:.2f}" if asset_records else None,
        "head_of_household_name": hoh_name,
        "tenant_rent": _money(info.tenantRent),
        "contract_rent": _money(info.contractRent),
        "gross_rent": _money(info.grossRent),
        "gross_rent_basis": _gross_rent_basis(info),
        "utility_allowance": _money(info.utilityAllowance),
        "max_program_rent": _money(info.rentLimit),
    }
    review.update(_rent_by_definition(review, extraction, document_spans))
    return review


# The certification form's label as Cartograph names form types.
_FORM_TYPE_OUT = {
    "HUD 50059": "HUD-50059",
    "Tenant Income Certification (TIC)": "TIC",
    "RD 3560-8 Form": "RD-3560-8",
    "HUD Model Lease": "HUD-LEASE",
}
# Forms whose printed gross rent is HUD's: contract rent + utility allowance.
_HUD_RENT_FORMS = {"HUD-50059", "RD-3560-8", "HUD-LEASE"}
_RENT_FIELDS = ("tenant_rent", "utility_allowance", "contract_rent", "gross_rent", "max_program_rent")


def _rent_by_definition(review: dict, extraction, document_spans: list[dict] | None) -> dict:
    """The two gross rents under their own names, and the source of every
    rent figure sent.

    `hud_gross_rent` is contract rent + utility allowance (a 50059's box
    31); `tenant_gross_rent` is the tenant's rent + utility allowance with
    no subsidy in it (a TIC's gross rent, a 50059's total tenant payment).
    Each is given only when the form's own figures settle it. Every rent
    figure then carries `rent_field_sources[field]`: the form type, the
    request document and effective date it was read from, so a consumer
    that keeps HUD's and the tax credit's gross rent apart can route the
    figure without guessing from the form type.
    """
    from app.services.doc_taxonomy import canonical_label, is_current_certification_form
    group = next(
        (g for g in (getattr(extraction, "document_groups", None) or [])
         if is_current_certification_form(g.document_type) and g.category != "ignore"),
        None,
    )
    if group is None:
        return {}
    label = canonical_label(group.document_type)[0]
    form_type = _FORM_TYPE_OUT.get(label, label)
    pages = sorted(int(p) for p in group.pages)
    source = {"form_type": form_type, "effective_date": review.get("effective_date"), "pages": pages}
    for span in document_spans or []:
        if pages and span.get("first_page") and span.get("last_page") and \
                span["first_page"] <= pages[0] <= span["last_page"]:
            source["source_job_document_id"] = span.get("job_document_id")
            break

    def _f(value):
        try:
            return float(value) if value not in (None, "") else None
        except (TypeError, ValueError):
            return None
    tenant, allowance, gross = _f(review.get("tenant_rent")), _f(review.get("utility_allowance")), _f(review.get("gross_rent"))
    basis = review.get("gross_rent_basis")
    out: dict = {"hud_gross_rent": None, "tenant_gross_rent": None}
    derived: dict[str, list[str]] = {}
    if gross is not None and (basis == "contract_plus_allowance" or (basis is None and form_type in _HUD_RENT_FORMS)):
        out["hud_gross_rent"] = review["gross_rent"]
    if gross is not None and basis == "tenant_plus_allowance":
        out["tenant_gross_rent"] = review["gross_rent"]
    elif tenant is not None and allowance is not None:
        out["tenant_gross_rent"] = f"{tenant + allowance:.2f}"
        derived["tenant_gross_rent"] = ["tenant_rent", "utility_allowance"]
    sources = {}
    for field in _RENT_FIELDS + ("hud_gross_rent", "tenant_gross_rent"):
        value = out.get(field) if field in out else review.get(field)
        if value in (None, ""):
            continue
        sources[field] = dict(source)
        if field in derived:
            sources[field]["derived_from"] = derived[field]
    out["rent_field_sources"] = sources
    return out


def _gross_rent_basis(info) -> str | None:
    """Which definition the certification's gross rent follows, read from
    its own arithmetic: HUD's "contract rent + utility allowance" or the
    tax-credit "tenant rent + utility allowance". The two share a name and
    a consumer that assumes one of them warns on every form that uses the
    other. None when the form's figures settle neither."""
    def _f(value):
        try:
            return float(str(value).replace(",", ""))
        except (TypeError, ValueError):
            return None
    gross, allowance = _f(info.grossRent), _f(info.utilityAllowance)
    if gross is None or allowance is None:
        return None
    contract, tenant = _f(info.contractRent), _f(info.tenantRent)
    if contract is not None and abs(contract + allowance - gross) <= 1.0:
        return "contract_plus_allowance"
    if tenant is not None and abs(tenant + allowance - gross) <= 1.0:
        return "tenant_plus_allowance"
    return None


# Cartograph's benefit types for an EIV report row, by the engine's income type.
_EIV_BENEFIT_TYPES = (
    ("supplemental security", "ssi"),
    (" ssi", "ssi"),
    ("social security", "social_security"),
    ("unemployment", "unemployment_benefits"),
    ("wage", "employment_wages"),
    ("employment", "employment_wages"),
)
# Cartograph's pay-frequency vocabulary, keyed by the engine's canonical
# spelling: the engine keeps its hyphens internally, the columns take
# none. One table for the EIV rows, the VOI rows, the stubs and the income
# record, so the spellings cannot drift apart within a payload.
_CARTOGRAPH_FREQUENCIES = {"weekly": "weekly", "bi-weekly": "biweekly", "semi-monthly": "semimonthly",
                           "monthly": "monthly", "quarterly": "quarterly", "annually": "annually"}
_EIV_FREQUENCIES = _CARTOGRAPH_FREQUENCIES


_EIV_SECTION_HEADINGS = {
    "social_security": ("social security benefits",),
    "ssi": ("supplemental security income benefits",),
    "dual_entitlement": ("dual entitlement",),
    "unemployment_benefits": ("unemployment benefits",),
    "employment_wages": ("wages", "employment information"),
}
_EIV_STATUS_RE = re.compile(r"payment\s+status\s+code\s*:?\s*([A-Z]{1,3}\d{0,2}\s*[-–]\s*[^\n]{3,60}?)(?:\s{2,}|\n|$)", re.IGNORECASE)
_EIV_REPORT_DATE_RE = re.compile(r"report\s+date\s*:?\s*(\d{1,2}/\d{1,2}/\d{2,4})", re.IGNORECASE)


def _eiv_pages(extraction) -> dict[int, str]:
    """{page: text} for every page of an EIV income report in the packet."""
    from app.services.doc_taxonomy import canonical_label
    out: dict[int, str] = {}
    for g in getattr(extraction, "document_groups", None) or []:
        if g.category == "ignore" or canonical_label(g.document_type)[0] != "EIV Income Report":
            continue
        for page in g.pages:
            out[int(page)] = g.combined_text or ""
    return out


def _eiv_rows(entry, extraction) -> list[dict]:
    """The `eivs` rows for a verification entry read off an EIV income
    report: one per benefit section, in Cartograph's shape.

    An entry is the report's when any of its pages is an EIV income report
    page — the record may also rest on an award letter the extractor
    merged in, and the VOI type it was given then names the letter. The
    report date is the report's own (it can list benefits since
    discontinued, so the date places the amount) and is read off the
    report page, as is the section's payment status code; the amount is
    the record's rate when the report prints it. Nothing for a
    countersigned confirmation sheet, which is a declaration.
    """
    from app.services.extractor import _amount_on_pages
    from app.services.income_calculator import normalize_frequency
    kind = (entry.type_of_VOI or "").lower()
    if "confirmation" in kind:
        return []
    report_pages = _eiv_pages(extraction)
    pages = [p for p in _pages_of(entry) if p in report_pages]
    if not pages and "eiv" not in kind:
        return []
    income_type = f" {(entry.incomeType or '').lower()}"
    if "dual" in (entry.programName or "").lower():
        benefit_type = "dual_entitlement"
    else:
        benefit_type = next((out for word, out in _EIV_BENEFIT_TYPES if word in income_type), "other")
    # The OCR renders the report's tables as HTML; cells become spaced text.
    text = re.sub(r"<[^>]+>", "  ", "\n".join(report_pages[p] for p in pages))
    report_date = next((normalize_date(m.group(1)) for m in _EIV_REPORT_DATE_RE.finditer(text)), None)
    status = entry.paymentStatus or _eiv_section_status(text, benefit_type)
    amount = _money(entry.rateOfPay)
    if amount and pages and not _amount_on_pages(amount, {p: report_pages[p] for p in pages}, pages):
        amount = None
    frequency = _EIV_FREQUENCIES.get(normalize_frequency(entry.frequencyOfPay or entry.rateUnit) or "")
    return [{
        "benefit_type": benefit_type,
        "source_name": entry.sourceName,
        "report_date": report_date or _iso_date(entry.dateReceived),
        "amount": amount,
        "frequency": frequency if amount else None,
        "annual_amount": None,
        "payment_status": status,
        "notes": None,
        "pages": pages or _pages_of(entry),
    }]


def _eiv_section_status(text: str, benefit_type: str) -> str | None:
    """The payment status code printed in the report section for this
    benefit, as printed; None when the section or its code is not there."""
    lower = text.lower()
    for heading in _EIV_SECTION_HEADINGS.get(benefit_type, ()):
        idx = lower.find(heading)
        while idx >= 0:
            m = _EIV_STATUS_RE.search(text, idx, idx + 1500)
            if m:
                return " ".join(m.group(1).split())
            idx = lower.find(heading, idx + len(heading))
    return None


def _calc_key(member: str | None, source: str | None, income_type: str | None = None) -> tuple[str, str, str]:
    return ((member or "").strip().lower(), (source or "").strip().lower(), (income_type or "").strip().lower())


def _calc_for(calculations: dict, member: str | None, source: str | None, income_type: str | None) -> dict | None:
    """The calculation for one income record.

    One payer can pay a member two incomes: the Social Security
    Administration pays retirement and SSI, each its own record with its
    own figure. Keyed on member and payer alone, both records carried the
    first calculation, so an SSI record arrived with the retirement figure
    as its annual income. The record's own type picks its calculation;
    with one calculation under the payer, or one whose type means the
    same thing, that one is it.
    """
    exact = calculations.get(_calc_key(member, source, income_type))
    if exact is not None:
        return exact
    m, s, _ = _calc_key(member, source)
    under_payer = {t: c for (cm, cs, t), c in calculations.items() if cm == m and cs == s}
    if len(under_payer) == 1:
        return next(iter(under_payer.values()))
    if income_type and under_payer:
        from app.services.extractor import _same_income_type
        alike = [c for t, c in under_payer.items() if _same_income_type(t, income_type)]
        if len(alike) == 1:
            return alike[0]
    return None


_PAY_FREQUENCIES = ("weekly", "bi-weekly", "semi-monthly", "monthly", "quarterly")

def _cartograph_frequency(value: str | None) -> str | None:
    """A pay frequency in the spelling Cartograph's income record stores."""
    from app.services.income_calculator import normalize_frequency
    return _CARTOGRAPH_FREQUENCIES.get(normalize_frequency(value) or "")


def _frequency_out(entry, stubs: list | None = None) -> str | None:
    """How often the person is paid.

    The stubs say it best when there are any; otherwise the record's stated
    frequency, or the rate's own unit ($1,489.50 monthly is paid monthly).
    "Annually" is the period of a declared figure, not a pay frequency, and
    an hourly rate implies none.
    """
    from app.services.income_calculator import normalize_frequency
    for stub in stubs or []:
        freq = normalize_frequency(getattr(stub, "payInterval", None))
        if freq in _PAY_FREQUENCIES:
            return freq
    freq = normalize_frequency(entry.frequencyOfPay)
    if freq in _PAY_FREQUENCIES:
        return freq
    unit = normalize_rate_unit(getattr(entry, "rateUnit", None))
    if unit in _PAY_FREQUENCIES:
        return unit
    return None


def _is_history_only(entry, calc: dict | None) -> bool:
    """A source with no current figure whose every calculation is historical
    and that carries no declaration and no rate of its own."""
    if not calc or calc.get("annual_income") is not None:
        return False
    alternatives = calc.get("alternatives") or []
    if not alternatives or any(a.get("status") != "historical" for a in alternatives if a.get("status") != "audit"):
        return False
    return not (entry.rateOfPay or entry.selfDeclaredAmount or getattr(entry, "declaredAnnualAmount", None)
                or entry.ytdAmount or getattr(entry, "paymentHistory", None))


def _calculations_by_source(extraction: ExtractionResult) -> dict[tuple[str, str, str], dict]:
    """The engine's annual figure per source, with how it was reached.

    One primary row per (member, source, income type): the method that produced the
    figure and its arithmetic in words. The audit rows (a year-to-date
    projection beside a stub average) and rejected attempts travel as
    alternatives, each stating why it did not stand, so a reviewer sees the
    same comparison the findings were made from.
    """
    out: dict[tuple[str, str], dict] = {}
    for calc in extraction.income_calculations or []:
        key = _calc_key(calc.memberName, calc.sourceName, calc.incomeType)
        details = calc.details or ""
        status = ("audit" if details.startswith("[audit]") else
                  "rejected" if details.startswith("[rejected]") else
                  "historical" if details.startswith("[historical]") else "primary")
        row = {"method": calc.method, "annual_income": _money(calc.annualIncome),
               "status": status, "details": details}
        slot = out.setdefault(key, {"method": None, "annual_income": None, "details": None, "alternatives": []})
        if status == "primary" and slot["annual_income"] is None and row["annual_income"] is not None:
            slot.update(method=calc.method, annual_income=row["annual_income"], details=details)
        else:
            slot["alternatives"].append(row)
    return out


# How far before the certification a pay stub is still current. HUD 4350.3
# takes the most recent consecutive stubs; a wage quarter years earlier is
# history the calculator already declines to annualize, and Cartograph's
# paystub table is for current pay evidence.
_STUB_MAX_AGE_DAYS = 548  # eighteen months


def _date_of(value: str | None):
    iso = _iso_date(value)
    if not iso:
        return None
    try:
        return datetime.strptime(iso, "%Y-%m-%d").date()
    except ValueError:
        return None


def _deliverable_stubs(stubs: list, reference, warnings: list[str], context: str) -> list:
    """The stubs that are pay-period evidence of current income.

    A quarterly aggregate (an EIV or Work Number wage-history row) is not
    a pay stub: it is a quarter's total the engine uses for its own
    calculation, and Cartograph's stub table has no such frequency. A stub
    dated more than eighteen months before the certification's effective
    date is history. Both are kept out of the delivered stubs, with a
    warning naming what was withheld.
    """
    kept = []
    dropped_quarterly = 0
    dropped_old = 0
    for stub in stubs:
        if (stub.payInterval or "").strip().lower() == "quarterly":
            dropped_quarterly += 1
            continue
        when = _date_of(stub.payDate)
        if reference and when and (reference - when).days > _STUB_MAX_AGE_DAYS:
            dropped_old += 1
            continue
        kept.append(stub)
    if dropped_quarterly:
        warnings.append(f"{context}: {dropped_quarterly} quarterly wage-history row(s) not sent as pay stubs")
    if dropped_old:
        warnings.append(f"{context}: {dropped_old} pay stub(s) dated more than 18 months before the "
                        f"certification not sent (history, not current pay)")
    return kept


def build_income_records(
    extraction: ExtractionResult,
    members: list[dict],
    settings: Settings,
    warnings: list[str],
) -> list[dict]:
    """Map income sources, with their paystubs nested underneath.

    The engine extracts one entry per physical paystub; grouping them by
    member and employer happens here so the importer receives them already
    attached to the source they belong to.
    """
    source_income = extraction.income.sourceIncome
    entries = source_income.verificationIncome
    if not entries:
        if source_income.payStub:
            warnings.append(
                f"{len(source_income.payStub)} paystub(s) extracted with no "
                f"income source to attach them to; not sent"
            )
        return []

    grouped = match_paystubs_to_sources(source_income.payStub, entries)
    reference = _date_of(getattr(extraction.certification_info, "effectiveDate", None)
                         if extraction.certification_info else None)
    calculations = _calculations_by_source(extraction)

    records: list[dict] = []
    for index, entry in enumerate(entries):
        context = f"income_records[{index}]"
        member_ref = _resolve_member_ref(
            entry.memberName, members, warnings, context,
        )
        calc = _calc_for(calculations, entry.memberName, entry.sourceName, entry.incomeType)
        if _is_history_only(entry, calc):
            # Prior employment the audit reports as a finding. Cartograph
            # totals what it receives, so a past employer sent as a record
            # is counted as current income there whatever the engine says.
            warnings.append(
                f"{context}: '{entry.sourceName}' is wage history only (not declared, no current "
                f"pay document); reported as a finding, not sent as an income record"
            )
            continue
        ended = ended_employment_note(entry, grouped.get(index, []), reference)
        if ended:
            # A job that ended before the certification. Its rate is what
            # the person was paid; sent as a record it is annualised into
            # today's income on Cartograph's side.
            warnings.append(
                f"{context}: '{entry.sourceName}' {ended}; reported as a finding, "
                f"not sent as an income record"
            )
            continue

        paystubs = [
            {
                "pay_date": _iso_date(stub.payDate),
                "period_start": _iso_date(stub.periodStart),
                "period_end": _iso_date(stub.periodEnd),
                "gross_pay": _money(stub.grossPay),
                "ytd_amount": _money(stub.ytdGross),
                "pay_frequency": _cartograph_frequency(stub.payInterval),
                "pages": _pages_of(stub),
            }
            for stub in _deliverable_stubs(grouped.get(index, []), reference, warnings, context)
        ]

        # A VOI row states what a verification form stated: a rate, hours,
        # a year-to-date figure or an overtime rate. A record whose only
        # verification is its stubs, or a declaration, has no such row —
        # an empty one arrived in Cartograph as a placeholder to delete.
        vois: list[dict] = []
        # An EIV income report is its own child row in Cartograph, one per
        # benefit section, keyed on the report date and the amount in force;
        # it is not a VOI.
        eivs = _eiv_rows(entry, extraction)
        # The VOI row stays when the entry also rests on a form of its own
        # (an award letter the extractor merged with the report).
        letter_pages = set(_pages_of(entry)) - {p for row in eivs for p in row["pages"]}
        if (not eivs or letter_pages) and (entry.rateOfPay or entry.ytdAmount or entry.hoursPerPayPeriod or entry.overtimeRate):
            vois.append({
                "voi_type": entry.type_of_VOI,
                "date_received": _iso_date(entry.dateReceived),
                "rate_of_pay": _money(entry.rateOfPay),
                "rate_unit": normalize_rate_unit(entry.rateUnit),
                "hours_per_pay_period": entry.hoursPerPayPeriod,
                "frequency_of_pay": _cartograph_frequency(_frequency_out(entry, grouped.get(index, []))),
                "ytd_amount": _money(entry.ytdAmount),
                "ytd_start_date": _iso_date(entry.ytdStartDate),
                "ytd_end_date": _iso_date(entry.ytdEndDate),
                "overtime_rate": _money(entry.overtimeRate),
                "overtime_frequency": entry.overtimeFrequency,
                "employment_start_date": _iso_date(entry.hireDate),
            })

        own_amount, own_source = _own_statement(entry.selfDeclaredAmount, entry.selfDeclaredSource)
        cert_form, cert_amount = _certified(*_certified_income(entry), context=context)
        records.append({
            "member_ref": member_ref,
            "income_type": _map_vocabulary(
                entry.incomeType, settings.cartograph_income_types, warnings, context,
                aliases=settings.cartograph_type_aliases,
            ),
            "source_name": entry.sourceName,
            "frequency_of_pay": _cartograph_frequency(_frequency_out(entry, grouped.get(index, []))),
            "rate_unit": normalize_rate_unit(entry.rateUnit),
            "date_received": _iso_date(entry.dateReceived),
            "employment_start_date": _iso_date(entry.hireDate),
            "employment_status": _employment_status(
                entry.employmentStatus, warnings, context,
            ),
            "termination_date": _iso_date(entry.terminationDate),
            "self_declared_amount": _money(own_amount),
            "source_of_declaration": own_source,
            "certification_form": cert_form,
            "certification_amount": cert_amount,
            "verification_status": entry.verificationStatus,
            "pages": _pages_of(entry),
            "annual_income": calc["annual_income"] if calc else None,
            "calculation": calc,
            "payment_history": [
                {"date": _iso_date(row.date) if row.date else None, "amount": _money(row.amount)}
                for row in (entry.paymentHistory or [])
                if row.amount
            ],
            "paystubs": paystubs,
            "vois": vois,
            "eivs": eivs,
            "zero_income": None,
        })

    # Paystubs left over after matching describe an employer the extractor
    # never raised a verification entry for. That happens: on this packet the
    # employer verification came back blank and the manager substituted
    # paystubs, so the source exists only as a stack of stubs.
    #
    # Building records solely from verificationIncome would drop the largest
    # income in the household while sending the small self-declared ones,
    # and Cartograph recomputes the total from what it receives. A source the
    # engine demonstrably knows about must not vanish because it is recorded
    # in one of the three income structures rather than another.
    matched = {id(stub) for group in grouped.values() for stub in group}
    orphans = _deliverable_stubs(
        [s for s in source_income.payStub if id(s) not in matched], reference, warnings, "income_records[orphans]",
    )
    if orphans:
        by_source: dict[tuple, list] = {}
        for stub in orphans:
            key = ((stub.memberName or "").strip(), (stub.sourceName or "").strip())
            by_source.setdefault(key, []).append(stub)

        for (member_name, source_name), stubs in by_source.items():
            context = f"income_records[{len(records)}]"
            warnings.append(
                f"{context}: '{source_name or 'unnamed employer'}' has "
                f"{len(stubs)} paystub(s) but no verification entry; record "
                f"reconstructed from the paystubs"
            )
            calc = _calc_for(calculations, member_name, source_name, None)
            records.append({
                "member_ref": _resolve_member_ref(
                    member_name, members, warnings, context,
                ),
                # No type is inferred from the fact that stubs exist. Which
                # kind of employment income this is depends on the employer
                # and the program, and a stub says neither — so it goes
                # through the same mapping as anything else and collapses to
                # 'other' with a warning, rather than arriving as a
                # determination nobody made.
                "income_type": _map_vocabulary(
                    None, settings.cartograph_income_types, warnings, context,
                    aliases=settings.cartograph_type_aliases,
                ),
                "source_name": source_name or None,
                "frequency_of_pay": _cartograph_frequency(
                    next((s.payInterval for s in stubs if s.payInterval), None),
                ),
                "date_received": None,
                "employment_start_date": None,
                "employment_status": None,
                "termination_date": None,
                "self_declared_amount": None,
                "source_of_declaration": None,
                "certification_form": None,
                "certification_amount": None,
                "verification_status": "verified",
                "pages": sorted({p for s in stubs for p in _pages_of(s)}),
                "rate_unit": None,
                "annual_income": calc["annual_income"] if calc else None,
                "calculation": calc,
                "payment_history": [],
                "paystubs": [
                    {
                        "pay_date": _iso_date(s.payDate),
                        "period_start": _iso_date(s.periodStart),
                        "period_end": _iso_date(s.periodEnd),
                        "gross_pay": _money(s.grossPay),
                        "ytd_amount": _money(s.ytdGross),
                        "pay_frequency": _cartograph_frequency(s.payInterval),
                        "pages": _pages_of(s),
                    }
                    for s in stubs
                ],
                "vois": [],
                "eivs": [],
                "zero_income": None,
            })

    return records


def _statement_unread_finding(asset) -> Finding:
    """The finding for an account whose statements are present but gave no
    balance: the reviewer learns the document is there and reads it, and the
    checklist is not told the account is unverified."""
    dates = sorted({s.statementDate for s in asset.bankStatment if s.statementDate})
    count = len(asset.bankStatment)
    where = f" at {asset.sourceName}" if asset.sourceName else ""
    kind = asset.accountType or "account"
    owner = asset.assetOwner or "the household"
    span = (f" dated {dates[0]}" if len(dates) == 1 else f" dated {dates[0]} to {dates[-1]}") if dates else ""
    pages = _pages_of(asset)
    page_note = f" (pages {pages[0]}-{pages[-1]})" if len(pages) > 1 else (f" (page {pages[0]})" if pages else "")
    return make_finding(
        "ASSET_STATEMENT_UNREAD",
        f"{count} bank statement{'s' if count != 1 else ''}{span} for {owner}'s {kind}{where} "
        f"{'are' if count != 1 else 'is'} in the packet{page_note} but no balance could be read from "
        f"{'them' if count != 1 else 'it'}; the account is not sent as a verified asset until the "
        f"figures are confirmed on the pages",
        label="Bank statement present but no balance read",
        category=CATEGORY_ASSET,
        subject_type="asset_record",
        subject_ref={"member_name": asset.assetOwner, "source_name": asset.sourceName,
                     "account_type": asset.accountType},
        result="na",
        assignment=ASSIGN_INTERNAL,
        correction_required="Read the balances from the statement pages and enter the account",
        resolution_type=RESOLVE_PRESENCE,
        pages=pages,
    )


def _asset_states_nothing(asset) -> bool:
    """True when no document gives the asset a figure of any kind: no
    balance, no average, no declared or certified value, no income, no
    statement with a balance, and a VOA with nothing filled in."""
    voa = asset.verificationOfAsset
    figures = [asset.currentBalance, asset.averageSixMonthBalance, asset.selfDeclaredAmount,
               asset.certificationCashValue, asset.incomeAmount]
    figures += [s.balance for s in asset.bankStatment]
    if voa is not None:
        figures += [voa.currentBalance, voa.averageSixMonthBalance, voa.incomeAmount]
        figures += [m.balance for m in voa.monthlyBalances]
    return all(_money(f) is None for f in figures)


def build_asset_records(
    extraction: ExtractionResult,
    members: list[dict],
    settings: Settings,
    warnings: list[str],
    findings: list[Finding] | None = None,
) -> list[dict]:
    """Map assets, with statements and the verification of assets nested.

    `findings`, when given, collects the findings this mapping itself
    raises: an account whose statements are in the packet but gave no
    figure is withheld as a record and reported there, so that the
    document's presence reaches the reviewer even though its figures did
    not."""
    records: list[dict] = []

    for asset in extraction.assets.assetInformation:
        context = f"asset_records[{len(records)}]"
        # A verification request the bank has not answered names an owner,
        # a bank and an account and verifies nothing. Sent as a record it
        # arrives as a verified account with an empty VOA row, and the
        # checklist item asking whether a verification was obtained reads
        # as satisfied. The audit reports the unanswered request as a
        # finding; the account is not an asset record until a document
        # gives it a figure. The same holds for a life insurance policy
        # whose verification states no cash value. A declared account with
        # no figure is still the household's statement that the account
        # exists, and is sent.
        if asset.verificationStatus != "declared_only" and _asset_states_nothing(asset):
            account = f" (account {asset.accountNumber})" if asset.accountNumber else ""
            warnings.append(
                f"{context}: {asset.assetOwner or 'unnamed owner'} {asset.accountType or 'asset'}"
                f" at {asset.sourceName or 'an unnamed institution'}{account} carries no figure from"
                f" any document (an unanswered verification request, or a policy with no cash value"
                f" stated); not sent as an asset record"
            )
            # Statements in the packet that yielded no balance are a
            # different case from a request the bank never answered: the
            # document is there and its figures were not read. Withheld
            # silently, the account looked unverified on Cartograph's side
            # while six months of statements sat in the file (J-ALP2-12937).
            if findings is not None and asset.bankStatment:
                findings.append(_statement_unread_finding(asset))
            continue
        member_ref = _resolve_member_ref(
            asset.assetOwner, members, warnings, context,
        )

        # A statement with neither a date nor a balance carries nothing and
        # would arrive as an empty row asserting that a statement exists.
        # That is worse than sending none: the checklist item asking whether
        # a statement was obtained would read as satisfied.
        statements = [
            entry for entry in (
                {
                    "statement_date": _iso_date(s.statementDate),
                    "balance": _balance(s.balance, warnings, f"{context}.bank_statements"),
                    # The interest the statement shows for its period, in
                    # dollars or as the rate it prints, and the months the
                    # period spans. Cartograph annualises the dollars over
                    # the months and keeps the dollars when both arrive.
                    "interest_earned": _interest_dollars(s.incomeFromAsset, warnings, f"{context}.bank_statements.interest_earned"),
                    "interest_rate": _percent(s.interestRate, warnings, f"{context}.bank_statements.interest_rate"),
                    "months_covered": _months_covered(s.monthsCovered, warnings, f"{context}.bank_statements.months_covered"),
                }
                for s in asset.bankStatment
            )
            if entry["statement_date"] or entry["balance"]
        ]

        voa = None
        computed_average = None
        if asset.verificationOfAsset is not None:
            v = asset.verificationOfAsset
            voa = {
                "voa_date": _iso_date(v.dateReceived),
                "reported_value": _balance(v.currentBalance, warnings, f"{context}.voa"),
                "source": asset.sourceName,
                # What the institution states about income: annual dollars,
                # or the rate, each only as printed.
                "interest_income": _interest_dollars(v.incomeAmount, warnings, f"{context}.voa.interest_income"),
                "interest_rate": _percent(v.interestRate, warnings, f"{context}.voa.interest_rate"),
            }
            months = _monthly_balances(v.monthlyBalances, warnings, f"{context}.voa")
            if months:
                # Cartograph's VOA record has month_1_balance..month_6_balance,
                # month 1 the oldest, and averages whichever are filled.
                for i, amount in enumerate(months, start=1):
                    voa[f"month_{i}_balance"] = amount
                computed_average = f"{sum(float(m) for m in months) / len(months):.2f}"

        # current_value asserts a third-party verified balance; manual_balance
        # asserts the resident's own figure. The extractor sometimes copies a
        # self-certified amount into currentBalance as well, which would send
        # a resident's declaration to Cartograph dressed as verification and
        # let it satisfy a checklist item that requires third-party proof.
        #
        # A balance counts as verified only when verification evidence came
        # with it: a bank statement or a verification of assets. Tested on the
        # presence of the evidence rather than on the name of the document
        # that carried it — document titles vary by state, by management
        # company and by form revision, so a title test passes or fails on
        # spelling rather than on whether anyone actually verified anything.
        verified = bool(asset.bankStatment or asset.verificationOfAsset)
        current_value = _balance(asset.currentBalance, warnings, context) if verified else None
        own_balance, own_source = _own_statement(asset.selfDeclaredAmount, asset.selfDeclaredSource)
        cert_form, cert_cash_value, cert_income = _certified(*_certified_asset(asset), context=context)
        if asset.currentBalance and not verified:
            warnings.append(
                f"{context}: balance arrived with no statement or "
                f"verification of assets behind it; sent as manual_balance "
                f"rather than as a verified value"
            )

        records.append({
            "member_ref": member_ref,
            "asset_type": _map_vocabulary(
                asset.accountType, settings.cartograph_asset_types, warnings, context,
                aliases=settings.cartograph_type_aliases,
            ),
            "institution_name": asset.sourceName,
            # The last four digits of the account number as read, and only
            # those: the full number is never sent.
            "account_last4": account_last4(asset.accountNumber),
            "current_value": current_value,
            # The resident's own figure, from a self-certification or the
            # certification's asset table. Never a copy of the verified
            # balance: a field on the wire does not borrow another's value.
            "manual_balance": _balance(own_balance, warnings, f"{context}.manual_balance"),
            "source_of_declaration": own_source,
            "certification_form": cert_form,
            "certification_cash_value": cert_cash_value,
            "certification_income": cert_income,
            # The six-month average as the form printed it, or, when the VOA
            # listed monthly balances instead, the mean of those.
            "bank_stmt_avg_balance": _balance(
                asset.averageSixMonthBalance, warnings, f"{context}.bank_stmt_avg_balance"
            ) or computed_average,
            "annual_income_from_assets": _annual_income_from_assets(asset, statements, voa),
            "interest_type": asset.interestType,
            # The rate the household itself wrote for the account.
            "interest_rate": _percent(asset.interestRate, warnings, f"{context}.interest_rate"),
            "percentage_of_ownership": asset.percentageOfOwnership,
            "verification_status": asset.verificationStatus,
            "pages": _pages_of(asset),
            "bank_statements": statements,
            "voa": voa,
        })

    return records


_NOT_FOUND_MESSAGE = "not found in source text"


def _fields_not_found_in_source(extraction, record_label: str) -> set[str]:
    """Field names on a score card whose source check found no trace of the
    value on the pages. Such a value is never delivered: a figure on no page
    is not a figure."""
    summary = getattr(extraction, "field_scores", None)
    records = getattr(summary, "records", None) or []
    out: set[str] = set()
    for card in records:
        if (getattr(card, "record_label", "") or "") != record_label:
            continue
        for f in getattr(card, "fields", None) or []:
            for stage in getattr(f, "stages", None) or []:
                if getattr(stage, "stage", "") == "source_verification" and \
                        _NOT_FOUND_MESSAGE in (getattr(stage, "reason", "") or "").lower():
                    out.add(f.field_name)
    return out


def _pages_of(record) -> list[int]:
    """The packet pages a record was read from, as the extractor set them."""
    pages = getattr(record, "sourcePages", None) or []
    return sorted({int(p) for p in pages if p is not None})


# Per-field review notes ("[YELLOW] Randy Buck — Savings → incomeAmount:
# Review recommended") are the scorer's commentary, not findings: they
# have no subject a reviewer acts on and would fill the thread twenty rows
# deep. They stay out of the findings section.
_FIELD_NOTE_RE = re.compile(r"^\[(GREEN|YELLOW|RED)\]")
_DIGITS_RE = re.compile(r"[\d$,.]+")


def _note_key(text: str) -> str:
    """A stable key for a finding that is still plain text.

    Digits and amounts are stripped before hashing so a re-scan that reads
    a figure slightly differently updates the same row instead of opening
    a new one; two notes of the same shape about different people still
    differ, since the names stay in.
    """
    shape = _DIGITS_RE.sub("", text.lower())
    shape = re.sub(r"\s+", " ", shape).strip()
    return f"NOTE:{hashlib.sha1(shape.encode()).hexdigest()[:12]}"


def _subject_label(ref: dict) -> str | None:
    parts = [
        ref.get(k) for k in ("member_name", "source_name", "account_type", "document_type", "table", "field")
        if ref.get(k) and str(ref.get(k)).lower() not in ("unknown", "none")
    ]
    return " — ".join(str(p) for p in parts) or None


def build_findings(extraction: ExtractionResult, members: list[dict],
                   extra: list[Finding] | None = None) -> list[dict]:
    """Every finding of the audit, one object each, in the shape Cartograph's
    Scan Findings thread stores.

    Structured findings carry their derived key (code + subject), so a
    re-scan reporting the same finding updates the same row. Findings that
    are still plain strings get a hash key with code NOTE. Field-level
    review notes are not findings and are left out. `extra` holds findings
    the payload mapping itself raised (section build_asset_records).
    """
    structured = list(getattr(extraction, "finding_records", None) or []) + list(extra or [])
    covered = {f.text for f in structured}
    out: list[dict] = []
    for f in structured:
        ref = dict(f.subject_ref or {})
        member_ref = _resolve_member_ref(ref.get("member_name"), members, [], "findings") if ref.get("member_name") else None
        out.append({
            "finding_key": f.finding_key,
            "code": f.code,
            "category": f.category,
            "result": f.result,
            "subject_type": f.subject_type,
            "subject_label": _subject_label(ref),
            "member_ref": member_ref,
            "pages": sorted({int(p) for p in (f.pages or [])}),
            "label": f.label,
            "description": f.text,
            "correction_required": f.correction_required,
            "assignment": f.assignment,
            "resolution_type": f.resolution_type,
            "disputes_extraction": bool(f.disputes_extraction),
        })
    for text in getattr(extraction, "findings", None) or []:
        if not text or text in covered or _FIELD_NOTE_RE.match(text):
            continue
        out.append({
            "finding_key": _note_key(text),
            "code": "NOTE",
            "category": "file_review",
            "result": "non_compliant",
            "subject_type": None,
            "subject_label": None,
            "member_ref": None,
            "pages": [],
            "label": None,
            "description": text,
            "correction_required": None,
            "assignment": None,
            "resolution_type": None,
            "disputes_extraction": False,
        })
    # One row per key: the dedupe upstream is by key too, but a NOTE whose
    # shape repeats (the same wording about two different pages) would
    # otherwise arrive twice and update one row twice.
    seen: set = set(); unique: list[dict] = []
    for row in out:
        if row["finding_key"] in seen:
            continue
        seen.add(row["finding_key"]); unique.append(row)
    return unique


def _confidence_of(card) -> dict:
    """The engine's confidence in one record: its score, its flag, and the
    fields a reviewer should look at with the reason for each."""
    review = [
        {"field": f.field_name, "flag": f.flag.value, "reason": f.flag_message}
        for f in card.fields if f.flag.value in ("yellow", "red")
    ]
    out = {"score": round(card.composite, 3), "flag": card.flag.value, "review": review}
    if getattr(card, "excluded", None):
        out["not_counted"] = card.excluded
    return out


def attach_confidence(payload: dict, extraction: ExtractionResult) -> None:
    """Put each score card's confidence on the payload record it scored.

    Cards are built from the same lists the records are, in the same
    order: one per household member, one per income entry, one per asset,
    one for the certification. Income records reconstructed from orphan
    pay stubs have no card and get none. When the counts do not line up
    the cards are matched on their label instead, and a record no card
    matches is left without confidence rather than given another's.
    """
    scores = getattr(extraction, "field_scores", None)
    if not scores:
        return
    by_type: dict[str, list] = {}
    for card in scores.records:
        by_type.setdefault(card.record_type, []).append(card)

    def _assign(records: list[dict], cards: list, label_of) -> None:
        if not records or not cards:
            return
        if len(records) == len(cards):
            for rec, card in zip(records, cards):
                rec["confidence"] = _confidence_of(card)
            return
        by_label = {(c.record_label or "").lower(): c for c in cards}
        for rec in records:
            card = by_label.get(label_of(rec).lower())
            if card:
                rec["confidence"] = _confidence_of(card)

    members = payload.get("household_members") or []
    _assign(members, by_type.get("household_member", []),
            lambda m: " ".join(p for p in (m.get("first_name"), m.get("last_name")) if p))
    ref_name = {m.get("ref"): " ".join(p for p in (m.get("first_name"), m.get("last_name")) if p) for m in members}
    income = [r for r in (payload.get("income_records") or [])
              if r.get("vois") or r.get("self_declared_amount") is not None
              or r.get("certification_amount") is not None or not r.get("paystubs")]
    _assign(income, by_type.get("income", []),
            lambda r: f"{ref_name.get(r.get('member_ref'), '')} — {r.get('source_name') or ''}".strip(" —"))
    _assign(payload.get("asset_records") or [], by_type.get("asset", []),
            lambda r: f"{ref_name.get(r.get('member_ref'), '')} — {r.get('asset_type') or ''}".strip(" —"))
    cert_cards = by_type.get("certification", [])
    if cert_cards and isinstance(payload.get("cert_review"), dict):
        payload["cert_review"]["confidence"] = _confidence_of(cert_cards[0])
    payload["confidence"] = {"score": round(scores.overall_composite, 3), "flag": scores.overall_flag.value,
                             "fields": {"green": scores.green_fields, "yellow": scores.yellow_fields,
                                        "red": scores.red_fields, "na": scores.na_fields}}


def build_payload(
    extraction: ExtractionResult,
    settings: Settings,
    *,
    case_ref: str,
    job_id: int | None = None,
    community_id: int | None = None,
    unit_number: str | None = None,
    extraction_id: str | None = None,
    extracted_at: str | None = None,
    checklist_rows: list[dict] | None = None,
    document_spans: list[dict] | None = None,
    existing_records_manifest: dict | list | None = None,
    program: str | None = None,
    verification_methods: dict | None = None,
    directory: dict | None = None,
) -> AdapterResult:
    """Build the ingest body for one audited case.

    `case_ref` is Cartograph's `Job#ref_number` and is the field their
    importer resolves against, so it is required even when the numeric ids
    are not yet known.
    """
    warnings: list[str] = []

    # Members first: income and asset records reference them by the handle
    # assigned here, so the roster has to exist before anything can point at
    # it. Assets before cert_review for the same reason — the asset total is
    # summed from the records actually sent.
    members = build_household_members(extraction, warnings)
    mapping_findings: list[Finding] = []
    assets = build_asset_records(extraction, members, settings, warnings, mapping_findings)
    income = build_income_records(extraction, members, settings, warnings)

    payload = {
        "schema_version": SCHEMA_VERSION,
        "extraction_id": extraction_id or f"ext_{uuid.uuid4().hex}",
        "engine_version": f"idp-{settings.app_version}",
        "extracted_at": extracted_at or datetime.now(timezone.utc)
            .replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "case_ref": case_ref,
        "target": {
            "job_id": job_id,
            "community_id": community_id,
            "unit_number": unit_number,
        },
        "cert_review": build_cert_review(extraction, members, assets, warnings, document_spans),
        "household_members": members,
        "income_records": income,
        "asset_records": assets,
        "findings": build_findings(extraction, members, mapping_findings),
        # One entry per checklist row the packet can answer; rows left out
        # stay untouched on Cartograph's side.
        "checklist_matches": match_checklist(
            checklist_rows or [], extraction,
            expect_previous=settings.report_previous_cert_missing,
            members=members, document_spans=document_spans,
            verification_methods=verification_methods, program=program,
        ),
    }
    # Cartograph's own ids on the rows that correspond to records it already
    # holds, so its import updates them in place instead of recreating them.
    link_payload(payload, existing_records_manifest, warnings, aliases=settings.cartograph_type_aliases)
    # Beside each employer and bank name, as read, the directory entry it
    # probably is. Only when Cartograph sent its directory with the case.
    suggest_directory_entries(payload, directory, warnings)
    attach_confidence(payload, extraction)

    if warnings:
        logger.info(
            "Cartograph payload for case_ref=%s built with %d warning(s): %s",
            case_ref, len(warnings), warnings,
        )

    return AdapterResult(payload=payload, warnings=warnings)
