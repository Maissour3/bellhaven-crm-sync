"""Unit tests locking in CHOW SOP, false-positive guards, duplicate resolution, and idempotency."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from src.executor import ExecutionError, execute_proposal
from src.matcher import reconcile
from src.normalizer import canonical_address_key, is_cosmetic_name_diff, map_care_offerings
from src.store import ReviewStore

BELL_ID = "PARENT_BELLHAVEN"


def _site(
    slug: str,
    name: str,
    street: str,
    city: str,
    state: str,
    zipcode: str,
    care: list[str] | None = None,
    admin: str = "",
    phone: str = "",
) -> dict[str, Any]:
    return {
        "slug": f"/communities/{slug}",
        "url": f"https://example.test/communities/{slug}",
        "name": name,
        "street": street,
        "city": city,
        "state": state,
        "zip": zipcode,
        "care_offerings": care or ["Assisted Living"],
        "administrator": admin,
        "phone": phone,
        "discovered_on": ["/communities"],
    }


def _acct(
    aid: str,
    name: str,
    parent_id: str,
    parent_name: str,
    street: str,
    city: str,
    state: str,
    zipcode: str,
    care_type: str = "Assisted Living",
    status: str = "Active",
    rev: float = 0,
    ar: float = 0,
    phone: str = "",
    chow: str = "",
    dup: str = "",
) -> dict[str, Any]:
    return {
        "account_id": aid,
        "name": name,
        "parent_id": parent_id,
        "parent_name": parent_name,
        "billing_street": street,
        "billing_city": city,
        "billing_state": state,
        "billing_zip": zipcode,
        "care_type": care_type,
        "status": status,
        "phone": phone,
        "lifetime_revenue": rev,
        "outstanding_ar": ar,
        "chow_current_account": chow,
        "duplicate_of_account": dup,
        "note": "",
    }


def test_address_normalization_and_taxonomy():
    assert canonical_address_key("3313 Wilmington Pk", "Kettering", "OH") == canonical_address_key(
        "3313 Wilmington Pike", "Kettering", "OH"
    )
    assert canonical_address_key("4850 Northwest Sylvania Avenue", "Toledo", "OH") == canonical_address_key(
        "4850 NW Sylvania Ave", "Toledo", "OH"
    )
    assert canonical_address_key("PO Box 517", "Ashtabula", "OH") is None
    assert map_care_offerings(["Short-Term Rehabilitation & Nursing"]) == "Skilled Nursing"
    assert map_care_offerings(["Memory Support"]) == "Memory Care"
    assert is_cosmetic_name_diff("Arbors at Bellhaven Dayton", "The Arbors at Bellhaven - Dayton")
    assert not is_cosmetic_name_diff("Sunny Acres Retirement Home", "Bellhaven Willow Creek")


def test_chow_and_vs_or_rule():
    sites = [
        _site("tiffin", "Bellhaven of Tiffin", "45 St Lawrence Dr", "Tiffin", "OH", "44883", ["Short-Term Rehabilitation & Nursing"]),
        _site("lima", "Bellhaven Crossings of Lima", "3115 N Cole St", "Lima", "OH", "45801", ["Assisted Living"]),
    ]
    accounts = [
        # Both rev > 0 AND ar > 0 -> MUST trigger CHOW
        _acct("A_TIFFIN", "Bellhaven of Tiffin", "CEDAR", "Cedar Trail", "45 St Lawrence Dr", "Tiffin", "OH", "44883", "Skilled Nursing", rev=84000, ar=12400),
        # rev > 0 BUT ar == 0 -> MUST be direct re-parent (NOT CHOW)
        _acct("A_LIMA", "Bellhaven Crossings of Lima", "HARBOR", "Harborview", "3115 N Cole St", "Lima", "OH", "45801", "Assisted Living", rev=47000, ar=0),
    ]
    res = reconcile(sites, accounts, [], bellhaven_parent_id=BELL_ID, run_date="2026-12-24")
    by_id = {p["target_account_id"]: p for p in res["proposals"]}

    assert by_id["A_TIFFIN"]["proposal_type"] == "chow_inbound"
    assert len(by_id["A_TIFFIN"]["proposed_actions"]) == 2
    assert by_id["A_TIFFIN"]["proposed_actions"][0]["method"] == "POST"
    assert "parent_id" not in by_id["A_TIFFIN"]["proposed_actions"][1]["payload"]
    assert by_id["A_TIFFIN"]["proposed_actions"][1]["payload"]["chow_current_account"] == "<NEW_ACCOUNT_ID>"

    assert by_id["A_LIMA"]["proposal_type"] == "reparent_direct"
    assert by_id["A_LIMA"]["proposed_actions"][0]["payload"]["parent_id"] == BELL_ID


def test_outbound_chow_divested_with_open_ar():
    accounts = [
        _acct("A_SANDUSKY_OLD", "Bellhaven of Sandusky", BELL_ID, "Bellhaven", "2715 Columbus Ave", "Sandusky", "OH", "44870", "Skilled Nursing", rev=130000, ar=5200),
        _acct("A_SANDUSKY_NEW", "Millstone Care of Sandusky", "MILL", "Millstone", "2715 Columbus Ave", "Sandusky", "OH", "44870", "Skilled Nursing", rev=0, ar=0),
    ]
    res = reconcile([], accounts, [], bellhaven_parent_id=BELL_ID, run_date="2026-12-24")
    assert len(res["proposals"]) == 1
    p = res["proposals"][0]
    assert p["proposal_type"] == "chow_outbound"
    assert p["target_account_id"] == "A_SANDUSKY_OLD"
    payload = p["proposed_actions"][0]["payload"]
    assert payload["chow_current_account"] == "A_SANDUSKY_NEW"
    assert "parent_id" not in payload


def test_false_positive_guards_cross_state_and_conflicting_street():
    sites = [
        _site("amberly", "Amberly Manor", "4390 Darrow Rd", "Hudson", "OH", "44236"),
        _site("union", "Bellhaven at Union Square", "118 Union Square Dr", "New Albany", "OH", "43054", admin="Phil Holloway"),
    ]
    accounts = [
        _acct("A_CO", "Amberly Manor", "JUNIPER", "Juniper Point", "918 S Nevada Ave", "Colorado Springs", "CO", "80903"),
        _acct("A_UN", "Union Square Senior Living", "JUNIPER", "Juniper Point", "240 Market St", "New Albany", "OH", "43054"),
    ]
    res = reconcile(sites, accounts, [], bellhaven_parent_id=BELL_ID, run_date="2026-12-24")
    assert all(p["proposal_type"] == "create_new" for p in res["proposals"])
    assert len(res["proposals"]) == 2
    # Both lookalikes should be surfaced transparently in evidence
    for p in res["proposals"]:
        assert len(p["evidence"]["nearby_non_matches"]) == 1


def test_po_box_match_and_triple_duplicate():
    sites = [
        _site("ashtabula", "Bellhaven of Ashtabula", "3156 W Prospect Rd", "Ashtabula", "OH", "44004", ["Short-Term Rehabilitation & Nursing"], admin="Ned Green", phone="(260) 440-4975"),
        _site("monroe", "Bellhaven Gardens of Monroe", "750 Stewart Rd", "Monroe", "MI", "48162", ["Assisted Living"]),
    ]
    accounts = [
        _acct("A_ASH", "Bellhaven of Ashtabula", BELL_ID, "Bellhaven", "PO Box 517", "Ashtabula", "OH", "44004", "Skilled Nursing", phone="(260) 440-4975"),
        _acct("A_MON_BH", "Bellhaven Gardens of Monroe", BELL_ID, "Bellhaven", "750 Stewart Rd", "Monroe", "MI", "48162"),
        _acct("A_MON_CT", "Cedar Trail of Monroe", "CEDAR", "Cedar Trail", "750 Stewart Road", "Monroe", "MI", "48162"),
        _acct("A_MON_HV", "Monroe Gardens Care Center", "HARBOR", "Harborview", "750 Stewart Rd", "Monroe", "MI", "48162"),
    ]
    contacts = [{"contact_id": "C1", "account_id": "A_ASH", "name": "Ned Green", "title": "Administrator"}]
    res = reconcile(sites, accounts, contacts, bellhaven_parent_id=BELL_ID, run_date="2026-12-24")
    types = {p["target_account_id"]: p["proposal_type"] for p in res["proposals"]}
    assert types["A_ASH"] == "address_fix"
    assert types["A_MON_CT"] == "duplicate"
    assert types["A_MON_HV"] == "duplicate"
    assert "A_MON_BH" not in types  # Survivor stays clean!


def test_idempotency_never_reproposes_decided_items(tmp_path: Path):
    store = ReviewStore(db_path=tmp_path / "test.db")
    sites = [_site("batavia", "Bellhaven of Batavia", "2000 Hospital Dr", "Batavia", "OH", "45103")]
    rec = reconcile(sites, [], [], bellhaven_parent_id=BELL_ID, run_date="2026-12-24")

    run1 = store.start_run()
    s1 = store.record_sync_results(run1, {"total_scraped": 1}, 0, 0, rec)
    assert s1["new_proposals"] == 1
    assert s1["skipped_decided"] == 0

    # Reject the proposal
    prop = store.list_proposals(decision="pending")[0]
    store.mark_rejected(prop["id"], decision_note="Test suppression")

    # Run a second daily sync -> MUST NOT re-propose!
    run2 = store.start_run()
    s2 = store.record_sync_results(run2, {"total_scraped": 1}, 0, 0, rec)
    assert s2["new_proposals"] == 0
    assert s2["skipped_decided"] == 1
    assert store.list_proposals(decision="pending") == []


def test_executor_chow_atomic_two_step_and_safety_guard():
    class FakeClient:
        def __init__(self):
            self.calls = []
        def create_account(self, payload):
            self.calls.append(("POST", payload))
            return {"account_id": "NEW_999", **payload}
        def update_account(self, account_id, payload):
            self.calls.append(("PATCH", account_id, payload))
            return {"account_id": account_id, **payload}
        def crm_browser_url(self, account_id=None):
            return f"https://example.test/crm/{account_id or ''}"

    proposal = {
        "id": 1,
        "decision": "pending",
        "proposal_type": "chow_inbound",
        "target_account_id": "OLD_111",
        "proposed_actions": [
            {"method": "POST", "endpoint": "/api/v1/accounts", "payload": {"name": "Bellhaven of Tiffin", "parent_id": BELL_ID}},
            {"method": "PATCH", "endpoint": "/api/v1/accounts/OLD_111", "payload": {"chow_current_account": "<NEW_ACCOUNT_ID>", "note": "CHOW"}},
        ],
    }
    fake = FakeClient()
    result = execute_proposal(proposal, fake)
    assert result["created_account_id"] == "NEW_999"
    assert fake.calls[1] == ("PATCH", "OLD_111", {"chow_current_account": "NEW_999", "note": "CHOW"})

    # Safety guard: refusing parent_id mutation on CHOW
    bad = {
        "id": 2,
        "decision": "pending",
        "proposal_type": "chow_inbound",
        "target_account_id": "OLD_111",
        "proposed_actions": [
            {"method": "PATCH", "endpoint": "/api/v1/accounts/OLD_111", "payload": {"parent_id": BELL_ID}},
        ],
    }
    try:
        execute_proposal(bad, FakeClient())
        assert False, "Expected ExecutionError on CHOW parent_id mutation"
    except ExecutionError:
        pass
