"""Suggest, for each employer and bank the packet names, the entry in
Cartograph's directory it probably is.

Cartograph keeps a directory of employers and banks (a name, alternate
names, a franchise flag, the usual pay frequency, statement layouts) and
sends the part of it that concerns the case with each request, under the
`directory` key. The engine keeps no copy: the block is used for the one
scan and forgotten. Nothing here changes what the engine read. The
printed name stays on the row exactly as read; beside it goes a
`directory_suggestion` naming the entry, and Cartograph decides what
links. Only an exact match of the name or an alias links there without
a prompt, so the confidence says how the suggestion was reached:

    exact   the printed name is the entry's name or one of its aliases,
            up to case, punctuation and spacing ("U.S. Bank" / "US Bank")
    high    the same once the words that name a kind of institution are
            set aside ("Direct Express" / "Direct Express Bank"), or a
            franchise's brand name printed with a location after it
    low     the printed name is part of the entry's name or the other
            way round ("Huntington" / "Huntington National Bank"), or
            its initials ("OCCU" / "Oregon Community Credit Union")

Two entries that fit equally well are no suggestion: a guess between
them would be a wrong link half the time. A request without the key is
scanned exactly as before, and nothing in the block can fail the scan:
an entry of an unexpected shape is skipped.
"""

from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

# Words that say what kind of institution it is, not which one. Set aside
# for the "high" tier only: "Bank" alone still matches nothing, because a
# name with no distinctive word left is not a name.
_GENERIC = frozenset({
    "bank", "the", "of", "and", "inc", "incorporated", "llc", "ltd", "co", "corp",
    "corporation", "company", "na", "n", "a", "nat", "national", "association",
    "fsb", "online", "account", "accounts", "checking", "savings",
})
# Engine-added suffix on a source the household declared but no document
# backs. Not part of the name as printed anywhere.
_DECLARED_SUFFIX = re.compile(r"\s*\((declared|self-declared|self-certified)\)\s*$", re.I)
_NON_WORD = re.compile(r"[^a-z0-9]+")
_TIERS = {"exact": 3, "high": 2, "low": 1}

# What the row's names are compared against, by the kind of row.
ROW_KIND = {"income_records": "employer", "asset_records": "bank"}


def _tokens(value: str | None) -> tuple[str, ...]:
    """The words of a name, lower-case, punctuation dropped so that
    "U.S. Bank", "US Bank" and "U S Bank" are the same words. A dotted
    initialism ("U.S.") is one word; a slash or hyphen separates two."""
    text = _DECLARED_SUFFIX.sub("", str(value or ""))
    text = re.sub(r"(?<=\b[A-Za-z])\.(?=[A-Za-z]\b|\s|$)", "", text)  # U.S. -> US
    text = text.replace("&", " and ")
    tokens = [t for t in _NON_WORD.split(text.lower()) if t]
    # Letters printed one by one ("U S Bank", "T D Bank") are one word.
    merged: list[str] = []
    run = ""
    for t in tokens + [""]:
        if len(t) == 1 and t.isalpha():
            run += t
            continue
        if run:
            merged.append(run)
            run = ""
        if t:
            merged.append(t)
    return tuple(merged)


def _core(tokens: tuple[str, ...]) -> tuple[str, ...]:
    core = tuple(t for t in tokens if t not in _GENERIC)
    return core if core else tokens


def _initials(tokens: tuple[str, ...]) -> str:
    return "".join(t[0] for t in tokens if t not in {"the", "of", "and"})


def normalise_directory(raw) -> list[dict]:
    """The directory's entries in one shape, whatever arrived. An entry
    without an id, a type and a name is of no use and is left out."""
    if isinstance(raw, dict):
        entries = raw.get("entries")
    elif isinstance(raw, list):
        entries = raw
    else:
        return []
    out: list[dict] = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        entry_id, kind, name = entry.get("entry_id"), entry.get("type"), entry.get("name")
        if entry_id in (None, "") or not isinstance(name, str) or not name.strip():
            continue
        kind = str(kind or "").strip().lower()
        if kind not in ("employer", "bank"):
            continue
        aliases = entry.get("aliases")
        out.append({
            "entry_id": entry_id,
            "type": kind,
            "name": name.strip(),
            "aliases": [a.strip() for a in aliases if isinstance(a, str) and a.strip()]
                       if isinstance(aliases, list) else [],
            "franchise": bool(entry.get("franchise")),
            "usual_pay_frequency": entry.get("usual_pay_frequency"),
            "layouts": entry.get("layouts") if isinstance(entry.get("layouts"), list) else [],
        })
    return out


def _fit(printed: tuple[str, ...], entry: dict) -> str | None:
    """How well the printed name fits one entry: a tier, or None."""
    if not printed:
        return None
    names = [entry["name"], *entry["aliases"]]
    candidates = [_tokens(n) for n in names]
    candidates = [c for c in candidates if c]
    if any(c == printed for c in candidates):
        return "exact"
    printed_core = _core(printed)
    if all(t in _GENERIC for t in printed_core):
        return None
    for c in candidates:
        if _core(c) == printed_core:
            return "high"
    # A franchise is matched on its brand name: the entry's words at the
    # start of what is printed, the location after them ignored.
    if entry["franchise"]:
        for c in candidates:
            if len(printed) > len(c) and printed[:len(c)] == c:
                return "high"
    for c in candidates:
        c_core = _core(c)
        shorter, longer = sorted((set(printed_core), set(c_core)), key=len)
        # One name within the other, the shorter one carrying a word of
        # its own ("Life Insurance" is within "Lincoln Heritage Life
        # Insurance" but names no institution).
        if shorter and shorter < longer and any(t not in _GENERIC for t in shorter):
            return "low"
        if len(printed) == 1 and len(printed[0]) >= 3 and printed[0] == _initials(c):
            return "low"
        if len(c) == 1 and len(c[0]) >= 3 and c[0] == _initials(printed):
            return "low"
    return None


def suggest(name: str | None, entries: list[dict], kind: str) -> tuple[dict | None, list[dict]]:
    """The one entry of this kind the printed name fits best, as the
    suggestion to send, and the entries tied with it when there is no one
    best (the suggestion is then None)."""
    printed = _tokens(name)
    if not printed:
        return None, []
    best_tier = 0
    best: list[dict] = []
    for entry in entries:
        if entry["type"] != kind:
            continue
        tier = _fit(printed, entry)
        if tier is None:
            continue
        rank = _TIERS[tier]
        if rank > best_tier:
            best_tier, best = rank, [(entry, tier)]
        elif rank == best_tier:
            best.append((entry, tier))
    if not best:
        return None, []
    if len({e["entry_id"] for e, _ in best}) > 1:
        return None, [e for e, _ in best]
    entry, tier = best[0]
    return {"entry_id": entry["entry_id"], "name": entry["name"], "confidence": tier}, []


def suggest_directory_entries(payload: dict, raw_directory, warnings: list[str]) -> None:
    """Put a `directory_suggestion` on every income and asset record.

    The key is present on each row whenever a directory came with the
    request, null when nothing in it fits, so Cartograph can tell "looked
    and found nothing" from "no directory was sent". The row's own name
    field is not touched.
    """
    if raw_directory is None:
        return
    entries = normalise_directory(raw_directory)
    scope = raw_directory.get("scope") if isinstance(raw_directory, dict) else None
    for list_key, kind in ROW_KIND.items():
        name_key = "source_name" if kind == "employer" else "institution_name"
        for index, row in enumerate(payload.get(list_key) or []):
            suggestion, tied = suggest(row.get(name_key), entries, kind)
            row["directory_suggestion"] = suggestion
            if tied:
                warnings.append(
                    f"{list_key}[{index}]: '{row.get(name_key)}' fits {len(tied)} directory entries "
                    f"equally ({', '.join(str(e['name']) for e in tied)}); no suggestion made"
                )
    logger.info(
        "Directory of %d entr%s (scope %s) consulted for %d income and %d asset record(s)",
        len(entries), "y" if len(entries) == 1 else "ies", scope or "unstated",
        len(payload.get("income_records") or []), len(payload.get("asset_records") or []),
    )


def account_last4(value: str | None) -> str | None:
    """The last four digits of an account number as read, or None when
    fewer than four digits were read. Digits only, and only four: the
    full number is never sent."""
    digits = re.sub(r"\D", "", str(value or ""))
    return digits[-4:] if len(digits) >= 4 else None
