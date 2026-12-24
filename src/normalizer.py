"""Deterministic normalization helpers for addresses, names, phones, and care types."""

from __future__ import annotations

import re
from typing import Iterable, Optional

from src.config import CARE_OFFERING_TO_CRM_TYPE, CARE_TYPE_PRIORITY

_DIRECTIONAL_AND_SUFFIX_MAP: list[tuple[str, str]] = [
    (r"\bnorthwest\b", "nw"),
    (r"\bnortheast\b", "ne"),
    (r"\bsouthwest\b", "sw"),
    (r"\bsoutheast\b", "se"),
    (r"\bnorth\b", "n"),
    (r"\bsouth\b", "s"),
    (r"\beast\b", "e"),
    (r"\bwest\b", "w"),
    (r"\bstreet\b", "st"),
    (r"\bavenue\b", "ave"),
    (r"\broad\b", "rd"),
    (r"\bdrive\b", "dr"),
    (r"\bboulevard\b", "blvd"),
    (r"\blane\b", "ln"),
    (r"\bcourt\b", "ct"),
    (r"\bplace\b", "pl"),
    (r"\bparkway\b", "pkwy"),
    (r"\bterrace\b", "ter"),
    (r"\bcircle\b", "cir"),
    (r"\bhighway\b", "hwy"),
    (r"\btrail\b", "trl"),
    (r"\bpk\b", "pike"),
    (r"\bway\b", "way"),
]

_PO_BOX_RE = re.compile(r"\bp\.?\s*o\.?\s*box\b|\bpost\s+office\s+box\b", re.IGNORECASE)


def is_po_box(street: str | None) -> bool:
    return bool(_PO_BOX_RE.search(street or ""))


def normalize_street(street: str | None) -> str:
    """Normalize a US street address into a canonical lowercase comparison form."""
    s = (street or "").lower().strip()
    if not s:
        return ""
    s = re.sub(r"[.,#]", " ", s)
    for pattern, repl in _DIRECTIONAL_AND_SUFFIX_MAP:
        s = re.sub(pattern, repl, s)
    return re.sub(r"\s+", " ", s).strip()


def normalize_city(city: str | None) -> str:
    s = re.sub(r"[^a-z0-9\s]", " ", (city or "").lower())
    return re.sub(r"\s+", " ", s).strip()


def normalize_state(state: str | None) -> str:
    return (state or "").strip().upper()


def normalize_zip(zipcode: str | None) -> str:
    digits = re.sub(r"\D", "", zipcode or "")
    return digits[:5]


def canonical_address_key(
    street: str | None, city: str | None, state: str | None
) -> Optional[tuple[str, str, str]]:
    """Return (norm_street, norm_city, norm_state) for real street addresses, else None."""
    if not street or is_po_box(street):
        return None
    ns = normalize_street(street)
    nc = normalize_city(city)
    nst = normalize_state(state)
    if not (ns and nc and nst):
        return None
    return (ns, nc, nst)


def normalize_phone(phone: str | None) -> str:
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits if len(digits) == 10 else ""


def normalize_name(name: str | None) -> str:
    """Canonicalize facility names for comparison (not for display)."""
    s = (name or "").lower().strip()
    s = s.replace("&", " and ")
    s = re.sub(r"\bhealth\s+care\b", "healthcare", s)
    s = re.sub(r"\bcentre\b", "center", s)
    s = re.sub(r"\brehab\b", "rehabilitation", s)
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def is_cosmetic_name_diff(crm_name: str, site_name: str) -> bool:
    """Return True if two facility names differ only cosmetically (punctuation/prepositions/spelling)."""
    if (crm_name or "").strip() == (site_name or "").strip():
        return False

    a = normalize_name(crm_name)
    b = normalize_name(site_name)
    if a == b:
        return True

    # Strip minor leading/connecting words ("the", "of", "at") to detect minor phrasing tweaks
    def strip_minor(text: str) -> str:
        tokens = [t for t in text.split() if t not in {"the", "of", "at"}]
        return " ".join(tokens)

    return strip_minor(a) == strip_minor(b)


def normalize_person(name: str | None) -> str:
    s = re.sub(r"[^a-z\s]", " ", (name or "").lower())
    return re.sub(r"\s+", " ", s).strip()


def map_care_offerings(
    offerings: Iterable[str], existing_crm_care_type: str | None = None
) -> str:
    """Map website marketing care offerings to the CRM's standardized care_type picklist."""
    mapped: list[str] = []
    for raw in offerings or []:
        key = re.sub(r"\s+", " ", raw.strip().lower())
        crm_val = CARE_OFFERING_TO_CRM_TYPE.get(key)
        if crm_val and crm_val not in mapped:
            mapped.append(crm_val)

    if not mapped:
        return existing_crm_care_type or "Assisted Living"

    # If the CRM already has one of the valid mapped care types, preserve it to avoid churn.
    if existing_crm_care_type and existing_crm_care_type in mapped:
        return existing_crm_care_type

    for preferred in CARE_TYPE_PRIORITY:
        if preferred in mapped:
            return preferred
    return mapped[0]
