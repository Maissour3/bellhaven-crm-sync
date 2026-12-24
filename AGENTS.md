# Bellhaven CRM Sync — Antigravity Workspace Guide

This is a standalone **Sales Operations Reconciliation & Human-in-the-Loop Review App** built for the Clipboard Health Sales Operations Analyst technical walkthrough.

## Critical Operating Rules
1. **NEVER write to the CRM API automatically.** All `POST` / `PATCH` calls to the CRM sandbox MUST go through explicit user approval in the Review Desk (`src/executor.py` via `POST /api/proposals/{id}/approve`).
2. **Keep `.env` private.** Never print or commit `CRM_API_TOKEN` into tracked files, logs, or UI exports.
3. **Always preserve the CHOW SOP (`src/matcher.py` & `src/executor.py`):**
   - When an account moves to a different `parent_id`, check `lifetime_revenue` AND `outstanding_ar` first.
   - If **`lifetime_revenue > 0 AND outstanding_ar > 0`**: **DO NOT change `parent_id` on the old account.** Create a new account under the target parent, then set `chow_current_account = <new_account_id>` on the old account.
   - If **`lifetime_revenue == 0 OR outstanding_ar == 0`**: Re-parent the existing account directly (`PATCH parent_id`).
   - **Outbound CHOW:** If a Bellhaven account disappears from the website AND another active account already exists at the exact same physical address under a new parent (e.g., `Bellhaven of Sandusky` -> `Millstone Care of Sandusky`), and the old account has `revenue > 0 AND AR > 0`, link `chow_current_account = <existing_new_owner_id>` without touching `parent_id`.
4. **Duplicates (No merge/delete API):** Set `duplicate_of_account = <surviving_account_id>` and `status = "Inactive"` on losing copies, plus an audit `note`.
5. **Valid CRM `status` values:** Only `"Active"`, `"Inactive"`, `"Needs Review"`.
6. **CRM `care_type` picklist values:** `"Skilled Nursing"`, `"Assisted Living"`, `"Memory Care"`, `"Independent Living"`. Map website copy (`Short-Term Rehabilitation & Nursing` -> `Skilled Nursing`, `Memory Support` -> `Memory Care`) via `src/config.py`.
7. **Idempotency:** Proposals are deduplicated by `fingerprint` in SQLite (`data/review_queue.db`). Re-running the pipeline MUST NOT re-propose already Approved or Rejected items unless the underlying source state changes.

## Project File Map
- `src/config.py` — Environment config (`CRM_BASE_URL`, `CRM_API_TOKEN`, `BELLHAVEN_PARENT_ID` loaded from `.env`), care-type taxonomy map, scrape safety floor.
- `src/scraper.py` — Crawls `/`, `/about`, all paginated `/communities?page=N`, and every `/communities/<slug>` detail page (extracts `name`, `street`, `city`, `state`, `zip`, `care_offerings`, `administrator`, `phone`, `url`). Includes scrape-drop circuit breaker.
- `src/crm_client.py` — Paginated HTTP client for `/api/v1/accounts` and `/api/v1/contacts` (`GET`, `POST`, `PATCH`) with Bearer token auth.
- `src/normalizer.py` — Deterministic street normalization (`Pk`/`Pike`, `Rd`/`Road`, `NW`/`Northwest`, etc.), phone digit extraction, name normalization, and PO Box detection.
- `src/matcher.py` — Pure-Python reconciliation engine:
  1. Clusters CRM accounts by canonical physical address to detect duplicates & select deterministic survivors.
  2. Matches each scraped site using multi-signal scoring (canonical address, phone, Administrator contact, normalized name + city/state) with strict anti-false-positive guards (never cross-state or conflicting street matches like `Amberly Manor` OH vs CO or `Union Square` 118 Union Square Dr vs 240 Market St).
  3. Classifies into: `chow_inbound`, `chow_outbound`, `reparent_direct`, `duplicate`, `create_new`, `major_rebrand`, `address_fix`, `orphan_needs_review`, `cosmetic_name_fix`, and `verified_clean`.
- `src/store.py` — SQLite persistence for `sync_runs`, `scraped_sites`, `proposals` (with `fingerprint` idempotency), and `audit_log`.
- `src/executor.py` — Executes approved proposals against the CRM API (atomic two-step CHOW: `POST` new account first, then `PATCH` old account's `chow_current_account`).
- `src/pipeline.py` — Headless daily sync CLI (`python3 -m src.pipeline`).
- `src/app.py` — FastAPI backend (`localhost:8000`) serving the Review Desk UI and proposal actions.
- `templates/index.html` — Single-file vanilla HTML/CSS/JS Review Desk UI (no build step; edits take effect on browser refresh).
- `schedule/daily_sync.yml` & `schedule/crontab.example` — Daily schedule configurations.
- `tests/test_matcher.py` — Unit tests covering CHOW AND/OR logic, outbound CHOW, duplicates, false-positive traps, PO Box matching, and idempotency.

## Common Commands (Live Walkthrough)
```bash
# Activate local venv
source .venv/bin/activate

# Run unit tests
pytest -v

# Run headless daily sync (read-only against CRM, populates local SQLite review queue)
python3 -m src.pipeline

# Start local Review Desk UI (auto-reloads on code edits)
uvicorn src.app:app --reload --host 127.0.0.1 --port 8000
```

## Quick Live-Edit Playbook
- **Add/tweak a matching rule or add a new proposal type (e.g., phone/admin sync):** Edit `src/matcher.py` (data is already scraped into `scraped_sites` including `phone` and `administrator`, and CRM `contacts` are already passed into `reconcile()`).
- **Change UI filters, badges, or columns:** Edit `templates/index.html` and refresh the browser.
- **Change API payload fields or audit note format:** Edit `src/matcher.py` (`proposed_actions`) and `src/executor.py`.
- **Verify zero regressions after any live edit:** Run `pytest -v`.
