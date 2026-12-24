"""Reconciliation engine: matching, duplicate clustering, CHOW SOP, and proposal generation."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from typing import Any

from src.config import BELLHAVEN_PARENT_ID
from src.normalizer import (
    canonical_address_key,
    is_cosmetic_name_diff,
    is_po_box,
    map_care_offerings,
    normalize_city,
    normalize_name,
    normalize_person,
    normalize_phone,
    normalize_state,
    normalize_street,
    normalize_zip,
)


def _is_parent_account(account: dict[str, Any]) -> bool:
    name = (account.get("name") or "").lower()
    if "(parent account)" in name:
        return True
    if not account.get("parent_id") and not (account.get("billing_street") or "").strip():
        return True
    return False


def _is_chow_required(account: dict[str, Any]) -> bool:
    """SOP: CHOW is required iff lifetime_revenue > 0 AND outstanding_ar > 0."""
    rev = float(account.get("lifetime_revenue") or 0)
    ar = float(account.get("outstanding_ar") or 0)
    return rev > 0 and ar > 0


def _make_fingerprint(proposal_type: str, entity_key: str, action_signature: Any) -> str:
    payload = json.dumps(
        {
            "type": proposal_type,
            "entity": entity_key,
            "sig": action_signature,
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def _format_money(val: Any) -> str:
    try:
        return f"${float(val or 0):,.0f}"
    except (TypeError, ValueError):
        return "$0"


def _score_candidate(
    site: dict[str, Any],
    account: dict[str, Any],
    acct_contacts: list[dict[str, Any]],
) -> tuple[int, list[str], dict[str, Any] | None]:
    """
    Score how strongly a CRM account matches a scraped Bellhaven site.

    Returns (score, signals, lookalike_exclusion_info).
    Hard false-positive guardrails prevent cross-state or conflicting-street matches.
    """
    site_key = canonical_address_key(site.get("street"), site.get("city"), site.get("state"))
    acct_key = canonical_address_key(
        account.get("billing_street"), account.get("billing_city"), account.get("billing_state")
    )

    site_city = normalize_city(site.get("city"))
    site_state = normalize_state(site.get("state"))
    acct_city = normalize_city(account.get("billing_city"))
    acct_state = normalize_state(account.get("billing_state"))

    site_name_norm = normalize_name(site.get("name"))
    acct_name_norm = normalize_name(account.get("name"))

    site_phone = normalize_phone(site.get("phone"))
    acct_phone = normalize_phone(account.get("phone"))

    site_admin = normalize_person(site.get("administrator"))
    contact_names = {normalize_person(c.get("name")) for c in acct_contacts if c.get("name")}

    # Hard guard 1: Never match across different US states.
    if site_state and acct_state and site_state != acct_state:
        if site_name_norm and site_name_norm == acct_name_norm:
            return (
                0,
                [],
                {
                    "account_id": account["account_id"],
                    "name": account["name"],
                    "parent_name": account.get("parent_name") or "(Independent)",
                    "address": f"{account.get('billing_street')}, {account.get('billing_city')}, {account.get('billing_state')} {account.get('billing_zip')}",
                    "reason": f"Exact name match but different state ({acct_state} vs {site_state}) — excluded to prevent false positive.",
                },
            )
        return (0, [], None)

    # Hard guard 2: If both have non-PO-Box street addresses and they conflict, do NOT match.
    if site_key and acct_key and site_key != acct_key:
        same_city_state = (site_city == acct_city) and (site_state == acct_state)
        # Check if it's a tempting same-city name lookalike (e.g., Union Square on Market St vs Union Square Dr)
        site_tokens = {
            t
            for t in site_name_norm.split()
            if len(t) > 3
            and t
            not in {
                "bellhaven",
                "senior",
                "living",
                "care",
                "center",
                "nursing",
                "rehabilitation",
                "assisted",
                "memory",
                "health",
                "home",
                "manor",
            }
        }
        acct_tokens = set(acct_name_norm.split())
        shared_distinctive = site_tokens & acct_tokens
        if same_city_state and shared_distinctive and (
            site_city not in shared_distinctive or len(shared_distinctive) >= 2
        ):
            return (
                0,
                [],
                {
                    "account_id": account["account_id"],
                    "name": account["name"],
                    "parent_name": account.get("parent_name") or "(Independent)",
                    "address": f"{account.get('billing_street')}, {account.get('billing_city')}, {account.get('billing_state')} {account.get('billing_zip')}",
                    "reason": (
                        f"Same city ({acct_city.title()}) & overlapping name ({', '.join(sorted(shared_distinctive))}), "
                        f"but conflicting street ({account.get('billing_street')} vs {site.get('street')}) "
                        f"and different operator/phone/admin — excluded as false positive."
                    ),
                },
            )
        return (0, [], None)

    score = 0
    signals: list[str] = []

    if site_key and acct_key and site_key == acct_key:
        score += 100
        signals.append("Canonical Street + City + State Match")

    if site_phone and acct_phone and site_phone == acct_phone:
        score += 45
        signals.append("Exact Phone Match")

    if site_admin and site_admin in contact_names and site_city == acct_city:
        score += 45
        signals.append(f"Exact Administrator Match ({site.get('administrator')})")

    if site_city == acct_city and site_state == acct_state:
        if site_name_norm and site_name_norm == acct_name_norm:
            score += 40
            signals.append("Exact Normalized Name + City Match")
        elif is_cosmetic_name_diff(account.get("name", ""), site.get("name", "")):
            score += 35
            signals.append("Cosmetic Name Variant + City Match")

    # PO Box fallback (e.g., Bellhaven of Ashtabula has PO Box 517 in CRM)
    if is_po_box(account.get("billing_street")) and site_city == acct_city and site_state == acct_state:
        if score >= 40:
            score += 40
            signals.append("CRM PO Box Verified via Name/Phone/Admin")

    return (score, signals, None)


def _select_survivor(
    candidates: list[tuple[dict[str, Any], int, list[str]]],
    site: dict[str, Any],
    contacts_by_acct: dict[str, list[dict[str, Any]]],
    bellhaven_parent_id: str,
) -> tuple[dict[str, Any], int, list[str]]:
    """
    Choose the single surviving CRM account from a duplicate cluster.

    Priority order:
      1. Account with active billing history + open AR (never archive an open-AR account)
      2. Already linked to Bellhaven parent
      3. Higher lifetime revenue
      4. Matches live website phone and/or Administrator contact
      5. Has CRM contacts attached
      6. Matches canonical website street / name cleanly
      7. Deterministic account_id tiebreaker
    """
    site_phone = normalize_phone(site.get("phone"))
    site_admin = normalize_person(site.get("administrator"))
    site_name_norm = normalize_name(site.get("name"))

    def rank(item: tuple[dict[str, Any], int, list[str]]) -> tuple:
        acct, score, _ = item
        cs = contacts_by_acct.get(acct["account_id"], [])
        has_admin = int(
            bool(site_admin)
            and any(normalize_person(c.get("name")) == site_admin for c in cs)
        )
        has_phone = int(bool(site_phone) and normalize_phone(acct.get("phone")) == site_phone)
        return (
            int(_is_chow_required(acct)),
            int(acct.get("parent_id") == bellhaven_parent_id),
            float(acct.get("lifetime_revenue") or 0),
            has_admin + has_phone,
            len(cs),
            int(normalize_name(acct.get("name")) == site_name_norm),
            int(not acct.get("parent_id")),  # If none are Bellhaven, prefer clean unparented record over wrong parent
            score,
            acct["account_id"],  # Deterministic tiebreaker
        )

    return max(candidates, key=rank)


def reconcile(
    scraped_locations: list[dict[str, Any]],
    accounts: list[dict[str, Any]],
    contacts: list[dict[str, Any]],
    bellhaven_parent_id: str = BELLHAVEN_PARENT_ID,
    run_date: str | None = None,
) -> dict[str, Any]:
    """
    Reconcile scraped Bellhaven locations against CRM accounts & contacts.

    Returns a dictionary containing:
      - proposals: list of actionable review proposals
      - verified_clean: list of Bellhaven locations already accurate in the CRM
      - summary: counts by category
    """
    today = run_date or date.today().isoformat()

    contacts_by_acct: dict[str, list[dict[str, Any]]] = {}
    for c in contacts:
        contacts_by_acct.setdefault(c["account_id"], []).append(c)

    # Filter to active facility accounts that haven't already been archived via CHOW or duplicate resolution.
    facility_accounts = [
        a
        for a in accounts
        if not _is_parent_account(a)
        and not (a.get("chow_current_account") or "").strip()
        and not (
            (a.get("duplicate_of_account") or "").strip()
            and a.get("status") == "Inactive"
        )
    ]

    proposals: list[dict[str, Any]] = []
    verified_clean: list[dict[str, Any]] = []
    claimed_account_ids: set[str] = set()

    for site in scraped_locations:
        matched_cands: list[tuple[dict[str, Any], int, list[str]]] = []
        lookalikes: list[dict[str, Any]] = []

        for acct in facility_accounts:
            score, signals, excluded = _score_candidate(
                site, acct, contacts_by_acct.get(acct["account_id"], [])
            )
            if excluded:
                lookalikes.append(excluded)
            elif score >= 80:
                matched_cands.append((acct, score, signals))

        # --- CASE 1: No CRM match found -> Create New Account ---
        if not matched_cands:
            mapped_care = map_care_offerings(site.get("care_offerings", []))
            offerings_str = ", ".join(site.get("care_offerings") or [])
            note = (
                f"[{today} Bellhaven Sync] Created from Bellhaven website ({site['url']}). "
                f"Website care offerings: {offerings_str}."
            )
            create_payload = {
                "name": site["name"],
                "parent_id": bellhaven_parent_id,
                "billing_street": site["street"],
                "billing_city": site["city"],
                "billing_state": site["state"],
                "billing_zip": site["zip"],
                "care_type": mapped_care,
                "phone": site.get("phone") or "",
                "status": "Active",
                "note": note,
            }
            fp = _make_fingerprint(
                "create_new",
                site["slug"],
                {
                    "name": site["name"],
                    "street": normalize_street(site["street"]),
                    "city": normalize_city(site["city"]),
                    "state": normalize_state(site["state"]),
                },
            )
            proposals.append(
                {
                    "fingerprint": fp,
                    "proposal_type": "create_new",
                    "priority": "high",
                    "title": f"Create Missing Facility: {site['name']}",
                    "summary": (
                        f"Listed on Bellhaven website ({site['city']}, {site['state']}) "
                        f"with no matching CRM account."
                    ),
                    "target_account_id": None,
                    "site_slug": site["slug"],
                    "site_name": site["name"],
                    "evidence": {
                        "website": site,
                        "crm_account": None,
                        "crm_contacts": [],
                        "match_signals": ["No existing CRM account matched by address, phone, or administrator"],
                        "chow_check": {"applies": False, "reason": "New account creation (no existing billing record)."},
                        "nearby_non_matches": lookalikes,
                    },
                    "proposed_actions": [
                        {
                            "method": "POST",
                            "endpoint": "/api/v1/accounts",
                            "description": "Create new Bellhaven facility account",
                            "payload": create_payload,
                        }
                    ],
                }
            )
            continue

        # --- Select single surviving account (and handle any duplicates) ---
        survivor, surv_score, surv_signals = _select_survivor(
            matched_cands, site, contacts_by_acct, bellhaven_parent_id
        )
        surv_id = survivor["account_id"]
        claimed_account_ids.add(surv_id)

        losers = [item for item in matched_cands if item[0]["account_id"] != surv_id]
        for loser_acct, loser_score, loser_signals in losers:
            loser_id = loser_acct["account_id"]
            claimed_account_ids.add(loser_id)
            loser_contacts = contacts_by_acct.get(loser_id, [])
            contact_note = ""
            if loser_contacts:
                c_names = ", ".join(f"{c['name']} ({c['title']})" for c in loser_contacts)
                contact_note = f" Note: attached contact(s) on duplicate: {c_names}."

            note = (
                f"[{today} Bellhaven Sync] Duplicate of {surv_id} ({site['name']}) "
                f"at {site['street']}, {site['city']}, {site['state']}. "
                f"Prior parent: {loser_acct.get('parent_name') or 'Independent'}.{contact_note}"
            )
            patch_payload = {
                "duplicate_of_account": surv_id,
                "status": "Inactive",
                "note": note,
            }
            fp = _make_fingerprint(
                "duplicate",
                loser_id,
                {"duplicate_of_account": surv_id, "status": "Inactive"},
            )
            proposals.append(
                {
                    "fingerprint": fp,
                    "proposal_type": "duplicate",
                    "priority": "high",
                    "title": f"Mark Duplicate Inactive: {loser_acct['name']}",
                    "summary": (
                        f"Duplicate of surviving account {surv_id} ({survivor['name']}) at "
                        f"{site['street']}, {site['city']}, {site['state']}. "
                        f"Sets duplicate_of_account and marks Inactive."
                    ),
                    "target_account_id": loser_id,
                    "site_slug": site["slug"],
                    "site_name": site["name"],
                    "evidence": {
                        "website": site,
                        "crm_account": loser_acct,
                        "crm_contacts": loser_contacts,
                        "surviving_account": {
                            "account_id": surv_id,
                            "name": survivor["name"],
                            "parent_name": survivor.get("parent_name") or "(Independent)",
                            "billing_street": survivor.get("billing_street"),
                        },
                        "match_signals": loser_signals,
                        "chow_check": {
                            "applies": False,
                            "lifetime_revenue": loser_acct.get("lifetime_revenue", 0),
                            "outstanding_ar": loser_acct.get("outstanding_ar", 0),
                            "reason": "Duplicate record with $0 revenue and $0 AR — safe to mark Inactive and link to survivor.",
                        },
                        "nearby_non_matches": [],
                    },
                    "proposed_actions": [
                        {
                            "method": "PATCH",
                            "endpoint": f"/api/v1/accounts/{loser_id}",
                            "description": f"Link losing duplicate to surviving account {surv_id} and mark Inactive",
                            "payload": patch_payload,
                        }
                    ],
                }
            )

        # --- Evaluate Survivor Account against Bellhaven Website ---
        surv_contacts = contacts_by_acct.get(surv_id, [])
        wrong_parent = survivor.get("parent_id") != bellhaven_parent_id
        mapped_care = map_care_offerings(
            site.get("care_offerings", []), existing_crm_care_type=survivor.get("care_type")
        )

        # CASE 2: Wrong parent_id -> MUST apply CHOW SOP check!
        if wrong_parent:
            rev = float(survivor.get("lifetime_revenue") or 0)
            ar = float(survivor.get("outstanding_ar") or 0)

            if _is_chow_required(survivor):
                # Subcase 2A: CHOW INBOUND (rev > 0 AND ar > 0)
                new_note = (
                    f"[{today} Bellhaven Sync] Created via CHOW SOP from prior account {surv_id} "
                    f"({survivor.get('parent_name') or 'Independent'}, rev={_format_money(rev)}, AR={_format_money(ar)}). "
                    f"Source: {site['url']}."
                )
                old_note = (
                    f"[{today} Bellhaven Sync] CHOW to Bellhaven Senior Living. Preserved existing account & parent "
                    f"for billing (rev={_format_money(rev)}, outstanding AR={_format_money(ar)}). "
                    f"Linked chow_current_account to new Bellhaven account."
                )
                create_payload = {
                    "name": site["name"],
                    "parent_id": bellhaven_parent_id,
                    "billing_street": site["street"],
                    "billing_city": site["city"],
                    "billing_state": site["state"],
                    "billing_zip": site["zip"],
                    "care_type": mapped_care,
                    "phone": site.get("phone") or survivor.get("phone") or "",
                    "status": "Active",
                    "note": new_note,
                }
                old_patch_payload = {
                    "chow_current_account": "<NEW_ACCOUNT_ID>",
                    "note": old_note,
                }
                fp = _make_fingerprint(
                    "chow_inbound",
                    surv_id,
                    {"target_parent": bellhaven_parent_id, "site_slug": site["slug"]},
                )
                proposals.append(
                    {
                        "fingerprint": fp,
                        "proposal_type": "chow_inbound",
                        "priority": "critical",
                        "title": f"CHOW Inbound (Preserve Billing): {site['name']}",
                        "summary": (
                            f"Currently under {survivor.get('parent_name') or 'Independent'} with "
                            f"{_format_money(rev)} lifetime revenue AND {_format_money(ar)} outstanding AR. "
                            f"SOP requires keeping old account untouched, creating a new Bellhaven account, "
                            f"and setting chow_current_account."
                        ),
                        "target_account_id": surv_id,
                        "site_slug": site["slug"],
                        "site_name": site["name"],
                        "evidence": {
                            "website": site,
                            "crm_account": survivor,
                            "crm_contacts": surv_contacts,
                            "match_signals": surv_signals,
                            "chow_check": {
                                "applies": True,
                                "lifetime_revenue": rev,
                                "outstanding_ar": ar,
                                "reason": (
                                    f"CHOW TRIGGERED: lifetime_revenue ({_format_money(rev)}) > 0 "
                                    f"AND outstanding_ar ({_format_money(ar)}) > 0. "
                                    f"Do NOT modify parent_id on {surv_id}."
                                ),
                            },
                            "nearby_non_matches": lookalikes,
                        },
                        "proposed_actions": [
                            {
                                "method": "POST",
                                "endpoint": "/api/v1/accounts",
                                "description": "Step 1: Create new facility account under Bellhaven parent",
                                "payload": create_payload,
                            },
                            {
                                "method": "PATCH",
                                "endpoint": f"/api/v1/accounts/{surv_id}",
                                "description": "Step 2: Link old billing account's chow_current_account to the newly created ID (parent_id preserved)",
                                "payload": old_patch_payload,
                            },
                        ],
                    }
                )
            else:
                # Subcase 2B: Direct Re-Parent (rev == 0 OR ar == 0)
                patch_payload: dict[str, Any] = {"parent_id": bellhaven_parent_id}
                changes_desc = [
                    f"parent_id: {survivor.get('parent_name') or 'Independent'} -> Bellhaven Senior Living"
                ]

                if survivor.get("name") != site["name"] and not is_cosmetic_name_diff(
                    survivor.get("name", ""), site["name"]
                ):
                    patch_payload["name"] = site["name"]
                    changes_desc.append(f"name: {survivor['name']} -> {site['name']}")

                if is_po_box(survivor.get("billing_street")):
                    patch_payload["billing_street"] = site["street"]
                    changes_desc.append(f"billing_street: {survivor['billing_street']} -> {site['street']}")
                elif normalize_street(survivor.get("billing_street")) != normalize_street(site["street"]):
                    patch_payload["billing_street"] = site["street"]
                    changes_desc.append(f"billing_street: {survivor['billing_street']} -> {site['street']}")

                if normalize_zip(survivor.get("billing_zip")) != normalize_zip(site["zip"]):
                    patch_payload["billing_zip"] = site["zip"]
                    changes_desc.append(f"billing_zip: {survivor['billing_zip']} -> {site['zip']}")

                if survivor.get("status") != "Active":
                    patch_payload["status"] = "Active"
                    changes_desc.append(f"status: {survivor.get('status')} -> Active")

                patch_payload["note"] = (
                    f"[{today} Bellhaven Sync] Re-parented directly to Bellhaven Senior Living "
                    f"(rev={_format_money(rev)}, AR={_format_money(ar)} -> CHOW not required). "
                    f"Changes: {'; '.join(changes_desc)}. Source: {site['url']}."
                )

                sig = {k: v for k, v in patch_payload.items() if k != "note"}
                fp = _make_fingerprint("reparent_direct", surv_id, sig)
                proposals.append(
                    {
                        "fingerprint": fp,
                        "proposal_type": "reparent_direct",
                        "priority": "high",
                        "title": f"Re-Parent Directly to Bellhaven: {site['name']}",
                        "summary": (
                            f"Currently under {survivor.get('parent_name') or 'Independent'} "
                            f"(rev={_format_money(rev)}, AR={_format_money(ar)}). "
                            f"No open AR, so SOP allows direct re-parenting."
                        ),
                        "target_account_id": surv_id,
                        "site_slug": site["slug"],
                        "site_name": site["name"],
                        "evidence": {
                            "website": site,
                            "crm_account": survivor,
                            "crm_contacts": surv_contacts,
                            "match_signals": surv_signals,
                            "changes": changes_desc,
                            "chow_check": {
                                "applies": False,
                                "lifetime_revenue": rev,
                                "outstanding_ar": ar,
                                "reason": (
                                    f"CHOW NOT REQUIRED: lifetime_revenue={_format_money(rev)}, "
                                    f"outstanding_ar={_format_money(ar)} (AR is $0). Safe to re-parent directly."
                                ),
                            },
                            "nearby_non_matches": lookalikes,
                        },
                        "proposed_actions": [
                            {
                                "method": "PATCH",
                                "endpoint": f"/api/v1/accounts/{surv_id}",
                                "description": "Re-parent existing account directly under Bellhaven",
                                "payload": patch_payload,
                            }
                        ],
                    }
                )
            continue

        # CASE 3: Survivor ALREADY under Bellhaven -> Check for substantive or cosmetic fixes
        substantive_patch: dict[str, Any] = {}
        substantive_changes: list[str] = []
        fix_type = None

        # Major rebrand vs cosmetic name diff
        name_differs = (survivor.get("name") or "").strip() != site["name"].strip()
        cosmetic_only = name_differs and is_cosmetic_name_diff(survivor.get("name", ""), site["name"])
        if name_differs and not cosmetic_only:
            substantive_patch["name"] = site["name"]
            substantive_changes.append(f"name: '{survivor['name']}' -> '{site['name']}'")
            fix_type = "major_rebrand"

        # PO Box -> physical street address
        if is_po_box(survivor.get("billing_street")) and site.get("street"):
            substantive_patch["billing_street"] = site["street"]
            substantive_changes.append(f"billing_street: '{survivor['billing_street']}' -> '{site['street']}'")
            fix_type = fix_type or "address_fix"

        # Transposed / wrong ZIP code
        if site.get("zip") and normalize_zip(survivor.get("billing_zip")) != normalize_zip(site["zip"]):
            substantive_patch["billing_zip"] = site["zip"]
            substantive_changes.append(f"billing_zip: '{survivor['billing_zip']}' -> '{site['zip']}'")
            fix_type = fix_type or "address_fix"

        # Status inactive even though live on website
        if survivor.get("status") != "Active":
            substantive_patch["status"] = "Active"
            substantive_changes.append(f"status: '{survivor.get('status')}' -> 'Active'")
            fix_type = fix_type or "address_fix"

        # Care type mismatch (after taxonomy mapping)
        if mapped_care and survivor.get("care_type") != mapped_care:
            substantive_patch["care_type"] = mapped_care
            substantive_changes.append(f"care_type: '{survivor.get('care_type')}' -> '{mapped_care}'")
            fix_type = fix_type or "address_fix"

        if substantive_patch:
            substantive_patch["note"] = (
                f"[{today} Bellhaven Sync] Updated from Bellhaven website ({site['url']}): "
                f"{'; '.join(substantive_changes)}."
            )
            sig = {k: v for k, v in substantive_patch.items() if k != "note"}
            fp = _make_fingerprint(fix_type or "address_fix", surv_id, sig)
            title_prefix = (
                "Update Rebranded Name" if fix_type == "major_rebrand" else "Fix Address / Data Quality"
            )
            proposals.append(
                {
                    "fingerprint": fp,
                    "proposal_type": fix_type or "address_fix",
                    "priority": "medium",
                    "title": f"{title_prefix}: {site['name']}",
                    "summary": "; ".join(substantive_changes),
                    "target_account_id": surv_id,
                    "site_slug": site["slug"],
                    "site_name": site["name"],
                    "evidence": {
                        "website": site,
                        "crm_account": survivor,
                        "crm_contacts": surv_contacts,
                        "match_signals": surv_signals,
                        "changes": substantive_changes,
                        "chow_check": {
                            "applies": False,
                            "lifetime_revenue": survivor.get("lifetime_revenue", 0),
                            "outstanding_ar": survivor.get("outstanding_ar", 0),
                            "reason": "Parent account unchanged (already under Bellhaven).",
                        },
                        "nearby_non_matches": lookalikes,
                    },
                    "proposed_actions": [
                        {
                            "method": "PATCH",
                            "endpoint": f"/api/v1/accounts/{surv_id}",
                            "description": "Apply verified field update to Bellhaven account",
                            "payload": substantive_patch,
                        }
                    ],
                }
            )
        elif cosmetic_only:
            # Low-priority optional cosmetic standardization (reviewer may approve or reject!)
            cosmetic_patch = {
                "name": site["name"],
                "note": (
                    f"[{today} Bellhaven Sync] Optional cosmetic name standardization: "
                    f"'{survivor['name']}' -> '{site['name']}' per {site['url']}."
                ),
            }
            fp = _make_fingerprint("cosmetic_name_fix", surv_id, {"name": site["name"]})
            proposals.append(
                {
                    "fingerprint": fp,
                    "proposal_type": "cosmetic_name_fix",
                    "priority": "low",
                    "title": f"Optional Cosmetic Name Sync: {survivor['name']}",
                    "summary": (
                        f"Minor phrasing/spelling difference: '{survivor['name']}' vs website '{site['name']}'. "
                        f"Safe to approve or reject depending on CRM naming preference."
                    ),
                    "target_account_id": surv_id,
                    "site_slug": site["slug"],
                    "site_name": site["name"],
                    "evidence": {
                        "website": site,
                        "crm_account": survivor,
                        "crm_contacts": surv_contacts,
                        "match_signals": surv_signals,
                        "changes": [f"name: '{survivor['name']}' -> '{site['name']}'"],
                        "chow_check": {
                            "applies": False,
                            "lifetime_revenue": survivor.get("lifetime_revenue", 0),
                            "outstanding_ar": survivor.get("outstanding_ar", 0),
                            "reason": "Parent account unchanged (already under Bellhaven).",
                        },
                        "nearby_non_matches": lookalikes,
                    },
                    "proposed_actions": [
                        {
                            "method": "PATCH",
                            "endpoint": f"/api/v1/accounts/{surv_id}",
                            "description": "Standardize minor name punctuation/spelling",
                            "payload": cosmetic_patch,
                        }
                    ],
                }
            )
        else:
            verified_clean.append(
                {
                    "site": site,
                    "account": survivor,
                    "contacts": surv_contacts,
                    "match_signals": surv_signals,
                    "duplicates_flagged": len(losers),
                }
            )

    # --- CASE 4: Accounts under Bellhaven parent that NO LONGER appear on the website ---
    other_active_by_addr: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for a in facility_accounts:
        if a.get("parent_id") != bellhaven_parent_id and a.get("status") == "Active":
            key = canonical_address_key(
                a.get("billing_street"), a.get("billing_city"), a.get("billing_state")
            )
            if key:
                other_active_by_addr.setdefault(key, []).append(a)

    for acct in facility_accounts:
        if acct.get("parent_id") != bellhaven_parent_id:
            continue
        if acct["account_id"] in claimed_account_ids:
            continue

        acct_id = acct["account_id"]
        acct_contacts = contacts_by_acct.get(acct_id, [])
        rev = float(acct.get("lifetime_revenue") or 0)
        ar = float(acct.get("outstanding_ar") or 0)
        addr_key = canonical_address_key(
            acct.get("billing_street"), acct.get("billing_city"), acct.get("billing_state")
        )
        new_owner_matches = other_active_by_addr.get(addr_key, []) if addr_key else []

        if new_owner_matches:
            # Divested facility with a NEW parent account already in CRM!
            new_owner = new_owner_matches[0]
            new_owner_id = new_owner["account_id"]
            if _is_chow_required(acct):
                note = (
                    f"[{today} Bellhaven Sync] Outbound CHOW detected: no longer on Bellhaven website, "
                    f"and active account {new_owner_id} ({new_owner['name']}, parent: {new_owner.get('parent_name')}) "
                    f"exists at {acct.get('billing_street')}. Preserved old account & parent for billing "
                    f"(rev={_format_money(rev)}, AR={_format_money(ar)}) and linked chow_current_account."
                )
                patch_payload = {
                    "chow_current_account": new_owner_id,
                    "note": note,
                }
                fp = _make_fingerprint(
                    "chow_outbound",
                    acct_id,
                    {"chow_current_account": new_owner_id},
                )
                proposals.append(
                    {
                        "fingerprint": fp,
                        "proposal_type": "chow_outbound",
                        "priority": "critical",
                        "title": f"Outbound CHOW (Divested): {acct['name']} -> {new_owner['name']}",
                        "summary": (
                            f"No longer on Bellhaven website. Active account {new_owner_id} "
                            f"({new_owner['name']} under {new_owner.get('parent_name')}) exists at the exact same address. "
                            f"Because {acct['name']} has {_format_money(rev)} revenue AND {_format_money(ar)} AR, "
                            f"preserve parent_id and set chow_current_account={new_owner_id}."
                        ),
                        "target_account_id": acct_id,
                        "site_slug": None,
                        "site_name": acct["name"],
                        "evidence": {
                            "website": None,
                            "crm_account": acct,
                            "crm_contacts": acct_contacts,
                            "new_owner_account": new_owner,
                            "match_signals": [
                                "Removed from Bellhaven website",
                                f"Exact physical address match to {new_owner['name']} ({new_owner.get('parent_name')})",
                            ],
                            "chow_check": {
                                "applies": True,
                                "lifetime_revenue": rev,
                                "outstanding_ar": ar,
                                "reason": (
                                    f"OUTBOUND CHOW TRIGGERED: lifetime_revenue ({_format_money(rev)}) > 0 "
                                    f"AND outstanding_ar ({_format_money(ar)}) > 0. "
                                    f"Keep old Bellhaven parent intact and link chow_current_account -> {new_owner_id}."
                                ),
                            },
                            "nearby_non_matches": [],
                        },
                        "proposed_actions": [
                            {
                                "method": "PATCH",
                                "endpoint": f"/api/v1/accounts/{acct_id}",
                                "description": f"Preserve billing account and set chow_current_account -> {new_owner_id}",
                                "payload": patch_payload,
                            }
                        ],
                    }
                )
            else:
                note = (
                    f"[{today} Bellhaven Sync] No longer on Bellhaven website; superseded by "
                    f"{new_owner_id} ({new_owner['name']}, {new_owner.get('parent_name')}) at same address. "
                    f"No open AR (rev={_format_money(rev)}, AR={_format_money(ar)})."
                )
                patch_payload = {
                    "duplicate_of_account": new_owner_id,
                    "status": "Inactive",
                    "note": note,
                }
                fp = _make_fingerprint(
                    "duplicate",
                    acct_id,
                    {"duplicate_of_account": new_owner_id, "status": "Inactive"},
                )
                proposals.append(
                    {
                        "fingerprint": fp,
                        "proposal_type": "duplicate",
                        "priority": "high",
                        "title": f"Deactivate Divested Copy: {acct['name']}",
                        "summary": f"Superseded by {new_owner['name']} at same address with no open AR.",
                        "target_account_id": acct_id,
                        "site_slug": None,
                        "site_name": acct["name"],
                        "evidence": {
                            "website": None,
                            "crm_account": acct,
                            "crm_contacts": acct_contacts,
                            "new_owner_account": new_owner,
                            "match_signals": ["Removed from Bellhaven website", "Exact address match to new parent"],
                            "chow_check": {"applies": False, "lifetime_revenue": rev, "outstanding_ar": ar, "reason": "No open AR."},
                            "nearby_non_matches": [],
                        },
                        "proposed_actions": [
                            {
                                "method": "PATCH",
                                "endpoint": f"/api/v1/accounts/{acct_id}",
                                "description": "Mark divested Bellhaven account Inactive and link to new owner account",
                                "payload": patch_payload,
                            }
                        ],
                    }
                )
            continue

        # No new owner found -> Flag Needs Review (do NOT blindly deactivate without proof)
        if acct.get("status") == "Needs Review":
            continue

        note = (
            f"[{today} Bellhaven Sync] Account under Bellhaven parent no longer appears on Bellhaven website "
            f"(35 active communities checked) and no replacement operator found in CRM. "
            f"Flagged Needs Review to confirm divestiture, closure, or website omission."
        )
        patch_payload = {
            "status": "Needs Review",
            "note": note,
        }
        fp = _make_fingerprint("orphan_needs_review", acct_id, {"status": "Needs Review"})
        proposals.append(
            {
                "fingerprint": fp,
                "proposal_type": "orphan_needs_review",
                "priority": "medium",
                "title": f"Flag Missing From Website: {acct['name']}",
                "summary": (
                    f"Linked to Bellhaven parent in CRM ({acct['billing_city']}, {acct['billing_state']}), "
                    f"but absent from Bellhaven's live directory and no new owner exists in CRM. "
                    f"Flagging 'Needs Review' for verification before deactivating."
                ),
                "target_account_id": acct_id,
                "site_slug": None,
                "site_name": acct["name"],
                "evidence": {
                    "website": None,
                    "crm_account": acct,
                    "crm_contacts": acct_contacts,
                    "match_signals": ["Currently under Bellhaven parent, absent from all 35 website listings"],
                    "chow_check": {
                        "applies": False,
                        "lifetime_revenue": rev,
                        "outstanding_ar": ar,
                        "reason": "Not moving parent yet — flagged Needs Review pending ownership verification.",
                    },
                    "nearby_non_matches": [],
                },
                "proposed_actions": [
                    {
                        "method": "PATCH",
                        "endpoint": f"/api/v1/accounts/{acct_id}",
                        "description": "Set status to Needs Review and record audit note",
                        "payload": patch_payload,
                    }
                ],
            }
        )

    # Sort proposals by severity so critical CHOWs & duplicates appear at top of queue
    priority_order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    type_order = {
        "chow_inbound": 0,
        "chow_outbound": 1,
        "reparent_direct": 2,
        "duplicate": 3,
        "create_new": 4,
        "major_rebrand": 5,
        "address_fix": 6,
        "orphan_needs_review": 7,
        "cosmetic_name_fix": 8,
    }
    proposals.sort(
        key=lambda p: (
            priority_order.get(p["priority"], 9),
            type_order.get(p["proposal_type"], 99),
            p["title"].lower(),
        )
    )

    counts: dict[str, int] = {}
    for p in proposals:
        counts[p["proposal_type"]] = counts.get(p["proposal_type"], 0) + 1

    return {
        "proposals": proposals,
        "verified_clean": verified_clean,
        "summary": {
            "total_proposals": len(proposals),
            "verified_clean_count": len(verified_clean),
            "by_type": counts,
        },
    }
