"""Daily reconciliation pipeline entrypoint (strictly read-only against the CRM)."""

from __future__ import annotations

import json
import sys
from typing import Any

from src.config import BELLHAVEN_PARENT_ID
from src.crm_client import CRMClient
from src.matcher import reconcile
from src.scraper import scrape_bellhaven
from src.store import ReviewStore


def run_sync(
    client: CRMClient | None = None,
    store: ReviewStore | None = None,
) -> dict[str, Any]:
    """
    Execute one full read-only sync run:
      1. Scrape all Bellhaven locations (homepage + /about + all paginated /communities pages).
      2. Fetch all CRM accounts and contacts (with full pagination).
      3. Run reconciliation & CHOW SOP matching engine.
      4. Persist proposals into SQLite with fingerprint-based idempotency.

    NEVER writes to the CRM API. Writes occur only after human approval via the Review Desk.
    """
    crm = client or CRMClient()
    db = store or ReviewStore()
    run_id = db.start_run()

    try:
        scrape_out = scrape_bellhaven(base_url=crm.base_url)
        accounts = crm.list_accounts()
        contacts = crm.list_contacts()

        reconcile_out = reconcile(
            scraped_locations=scrape_out["locations"],
            accounts=accounts,
            contacts=contacts,
            bellhaven_parent_id=BELLHAVEN_PARENT_ID,
        )

        summary = db.record_sync_results(
            run_id=run_id,
            scrape_meta=scrape_out["meta"],
            accounts_count=len(accounts),
            contacts_count=len(contacts),
            reconcile_result=reconcile_out,
        )
        return summary
    except Exception as exc:
        db.fail_run(run_id, str(exc))
        raise


if __name__ == "__main__":
    result = run_sync()
    print(json.dumps(result, indent=2))
    sys.exit(0)
