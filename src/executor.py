"""Safe, approval-gated CRM write executor (handles single PATCH/POST and two-step CHOW)."""

from __future__ import annotations

import copy
from typing import Any

from src.crm_client import CRMClient, CRMClientError


class ExecutionError(RuntimeError):
    """Raised if executing an approved proposal fails."""


def execute_proposal(proposal: dict[str, Any], client: CRMClient) -> dict[str, Any]:
    """
    Execute an approved proposal's API actions against the CRM.

    For `chow_inbound`:
      1. POST /api/v1/accounts to create the new facility account under Bellhaven.
      2. Capture the returned `account_id`.
      3. Substitute `<NEW_ACCOUNT_ID>` into Step 2's PATCH payload for the old account's
         `chow_current_account` field (never touching the old account's parent_id).
    """
    if proposal.get("decision") == "approved":
        raise ExecutionError(
            f"Proposal #{proposal['id']} was already approved and executed. Refusing duplicate write."
        )

    actions = copy.deepcopy(proposal.get("proposed_actions") or [])
    if not actions:
        raise ExecutionError(f"Proposal #{proposal['id']} has no proposed API actions.")

    steps_executed: list[dict[str, Any]] = []
    created_account_id: str | None = None

    for idx, action in enumerate(actions, start=1):
        method = action["method"].upper()
        endpoint = action["endpoint"]
        payload = action["payload"]

        # Substitute newly created account ID into Step 2 of CHOW
        if created_account_id:
            for k, v in list(payload.items()):
                if v == "<NEW_ACCOUNT_ID>":
                    payload[k] = created_account_id
                elif isinstance(v, str) and "<NEW_ACCOUNT_ID>" in v:
                    payload[k] = v.replace("<NEW_ACCOUNT_ID>", created_account_id)

        try:
            if method == "POST" and endpoint == "/api/v1/accounts":
                resp = client.create_account(payload)
                created_account_id = resp.get("account_id") or resp.get("id")
                if not created_account_id:
                    raise ExecutionError(
                        f"Step {idx} created account but response lacked account_id: {resp}"
                    )
                steps_executed.append(
                    {
                        "step": idx,
                        "method": method,
                        "endpoint": endpoint,
                        "payload_sent": payload,
                        "response": resp,
                        "crm_browser_url": client.crm_browser_url(created_account_id),
                    }
                )
            elif method == "PATCH" and endpoint.startswith("/api/v1/accounts/"):
                account_id = endpoint.rsplit("/", 1)[-1]
                # Double-safety guard: CHOW proposals must NEVER alter parent_id on the old account.
                if proposal.get("proposal_type") in ("chow_inbound", "chow_outbound"):
                    if "parent_id" in payload:
                        raise ExecutionError(
                            "CHOW safety violation: refusing to patch parent_id on an account with open AR."
                        )
                resp = client.update_account(account_id, payload)
                steps_executed.append(
                    {
                        "step": idx,
                        "method": method,
                        "endpoint": endpoint,
                        "payload_sent": payload,
                        "response": resp,
                        "crm_browser_url": client.crm_browser_url(account_id),
                    }
                )
            else:
                raise ExecutionError(f"Unsupported API action: {method} {endpoint}")
        except CRMClientError as exc:
            raise ExecutionError(f"Step {idx} ({method} {endpoint}) failed: {exc}") from exc

    primary_link_id = created_account_id or proposal.get("target_account_id")
    return {
        "ok": True,
        "created_account_id": created_account_id,
        "primary_crm_url": client.crm_browser_url(primary_link_id),
        "steps": steps_executed,
    }
