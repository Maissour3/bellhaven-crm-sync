"""Local FastAPI Review Desk server for human-in-the-loop CRM reconciliation."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from src.config import PROJECT_ROOT
from src.crm_client import CRMClient
from src.executor import ExecutionError, execute_proposal
from src.pipeline import run_sync
from src.store import ReviewStore

app = FastAPI(
    title="Bellhaven CRM Reconciliation Desk",
    version="1.0.0",
)

TEMPLATE_PATH = PROJECT_ROOT / "templates" / "index.html"


def get_store() -> ReviewStore:
    return ReviewStore()


def get_client() -> CRMClient:
    return CRMClient()


class DecisionRequest(BaseModel):
    note: str = ""


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    html = TEMPLATE_PATH.read_text(encoding="utf-8")
    return HTMLResponse(content=html)


@app.get("/api/health")
def health() -> dict[str, Any]:
    store = get_store()
    latest = store.get_latest_run()
    return {
        "status": "ok",
        "latest_run_id": latest["id"] if latest else None,
    }


@app.get("/api/dashboard")
def dashboard() -> dict[str, Any]:
    store = get_store()
    client = get_client()
    return {
        "crm_browser_accounts_url": client.crm_browser_url(),
        "crm_browser_base": client.crm_browser_url(),
        "latest_run": store.get_latest_run(),
        "counts": store.get_counts(),
    }


@app.post("/api/sync")
def trigger_sync() -> dict[str, Any]:
    """Run the read-only scrape + match pipeline and update the local SQLite review queue."""
    try:
        summary = run_sync(client=get_client(), store=get_store())
        return {"ok": True, "summary": summary}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/api/proposals")
def list_proposals(
    decision: str = Query("pending"),
    proposal_type: str = Query("all"),
) -> dict[str, Any]:
    store = get_store()
    client = get_client()
    items = store.list_proposals(decision=decision, proposal_type=proposal_type)
    # Attach convenient direct CRM browser URLs for UI inspection
    for item in items:
        tid = item.get("target_account_id")
        item["target_crm_url"] = client.crm_browser_url(tid) if tid else None
        ev = item.get("evidence") or {}
        if ev.get("surviving_account"):
            ev["surviving_account"]["crm_url"] = client.crm_browser_url(
                ev["surviving_account"]["account_id"]
            )
        if ev.get("new_owner_account"):
            ev["new_owner_account"]["crm_url"] = client.crm_browser_url(
                ev["new_owner_account"]["account_id"]
            )
    return {"proposals": items, "counts": store.get_counts()}


@app.post("/api/proposals/{proposal_id}/approve")
def approve_proposal(proposal_id: int, body: Optional[DecisionRequest] = None) -> dict[str, Any]:
    """Approve a pending proposal and execute its API write(s) against the CRM."""
    store = get_store()
    proposal = store.get_proposal(proposal_id)
    if not proposal:
        raise HTTPException(status_code=404, detail=f"Proposal #{proposal_id} not found.")
    if proposal["decision"] == "approved":
        raise HTTPException(status_code=409, detail=f"Proposal #{proposal_id} was already approved.")
    if proposal["decision"] == "rejected":
        raise HTTPException(status_code=409, detail=f"Proposal #{proposal_id} was already rejected.")

    note = (body.note if body else "").strip()
    try:
        exec_result = execute_proposal(proposal, get_client())
    except ExecutionError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    updated = store.mark_approved(proposal_id, exec_result, decision_note=note)
    return {
        "ok": True,
        "proposal": updated,
        "execution_result": exec_result,
        "counts": store.get_counts(),
    }


@app.post("/api/proposals/{proposal_id}/reject")
def reject_proposal(proposal_id: int, body: Optional[DecisionRequest] = None) -> dict[str, Any]:
    """Reject a proposal and persist the decision so future daily runs do not re-propose it."""
    store = get_store()
    proposal = store.get_proposal(proposal_id)
    if not proposal:
        raise HTTPException(status_code=404, detail=f"Proposal #{proposal_id} not found.")
    if proposal["decision"] == "approved":
        raise HTTPException(status_code=409, detail="Cannot reject an already approved proposal.")

    note = (body.note if body else "").strip()
    updated = store.mark_rejected(proposal_id, decision_note=note)
    return {
        "ok": True,
        "proposal": updated,
        "counts": store.get_counts(),
    }


@app.post("/api/proposals/{proposal_id}/reopen")
def reopen_proposal(proposal_id: int) -> dict[str, Any]:
    """Move a previously rejected proposal back to Needs Review (safe: rejected items never wrote to CRM)."""
    store = get_store()
    proposal = store.get_proposal(proposal_id)
    if not proposal:
        raise HTTPException(status_code=404, detail=f"Proposal #{proposal_id} not found.")
    if proposal["decision"] != "rejected":
        raise HTTPException(status_code=409, detail="Only rejected proposals can be reopened.")

    updated = store.mark_reopened(proposal_id)
    return {
        "ok": True,
        "proposal": updated,
        "counts": store.get_counts(),
    }


@app.get("/api/verified-clean")
def verified_clean() -> dict[str, Any]:
    store = get_store()
    client = get_client()
    rows = store.get_verified_clean()
    for row in rows:
        acct = row.get("account") or {}
        if acct.get("account_id"):
            row["crm_url"] = client.crm_browser_url(acct["account_id"])
    return {"items": rows}


@app.get("/api/audit-log")
def audit_log(limit: int = Query(100, ge=1, le=500)) -> dict[str, Any]:
    store = get_store()
    return {"entries": store.get_audit_log(limit=limit)}
