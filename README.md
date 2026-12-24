# Bellhaven CRM Reconciliation Workbench

A local Python tool (`FastAPI` + `SQLite`) that scrapes Bellhaven Senior Living's public site, compares all listed communities against the CRM sandbox, enforces the CHOW billing SOP, and puts every proposed CRM update into a human-in-the-loop review queue before anything writes back.

![Bellhaven CRM Review Workbench](docs/review_workbench.png)

## Running Locally

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# Fill in CRM_BASE_URL, CRM_API_TOKEN, and BELLHAVEN_PARENT_ID in .env

# Run unit tests
pytest -v

# Run one read-only sync pass (populates local SQLite review queue)
python3 -m src.pipeline

# Start the local review UI
uvicorn src.app:app --reload --host 127.0.0.1 --port 8000
# Open http://127.0.0.1:8000
```

## How It Works

1. **Scrape (`src/scraper.py`):** Crawls `/`, `/about`, and all paginated `/communities` pages, then pulls each community detail page (name, address, city, state, zip, care offerings, administrator, phone). Includes a minimum location floor so a broken scrape aborts instead of falsely flagging every facility as missing.
2. **Fetch CRM (`src/crm_client.py`):** Pulls all paginated accounts and contacts from the CRM API (read-only during sync).
3. **Match & Classify (`src/normalizer.py`, `src/matcher.py`):** Normalizes street formats (`Pk`/`Pike`, `NW`/`Northwest`, `Rd`/`Road`, PO Boxes), matches on address/phone/administrator with strict anti-false-positive guards, resolves duplicate clusters, and applies the CHOW billing SOP.
4. **Review & Execute (`src/store.py`, `src/app.py`, `src/executor.py`):** Stores proposals in SQLite keyed by a SHA-256 fingerprint of the exact proposed change. Re-runs skip already approved or rejected changes unless underlying site or CRM data changes. Approving a proposal executes its API call(s) — including atomic two-step CHOW execution (create new account first, then patch `chow_current_account` on the old account without touching its `parent_id`).

## What I Found in the Data

- **Hidden 35th location:** `/communities` only lists 34 communities across 3 pages while the homepage mentions 35. Crawling `/` caught *Bellhaven Meadows of Findlay* from the homepage callout, which was sitting unparented in the CRM.
- **CHOW billing SOP (`lifetime_revenue > 0` AND `outstanding_ar > 0`):**
  - *Bellhaven of Tiffin* ($84k rev, $12.4k AR) and *Bellhaven of Marietta* ($51.25k rev, $3.8k AR) under Cedar Trail kept their original accounts and parents intact, with new Bellhaven accounts created and linked via `chow_current_account`.
  - *Lima* ($47k rev, $0 AR), *Findlay* ($22k rev, $0 AR), *Zanesville*, and *Kettering* all had $0 AR, so they were re-parented directly.
  - *Bellhaven of Sandusky* ($130k rev, $5.2k AR) disappeared from Bellhaven's site while *Millstone Care of Sandusky* already existed at the exact same address (`2715 Columbus Ave`). Treated it as an outbound CHOW: kept the old Bellhaven billing record intact and linked `chow_current_account` to the Millstone record. On future runs, accounts with `chow_current_account` populated are skipped as preserved billing records so they aren't misflagged as duplicates.
- **Duplicates:** Found 5 duplicate clusters (7 extra records across Monroe, Kettering, Owosso, Erie, and Port Clinton). Kept the best survivor (existing Bellhaven parent, live phone/administrator match, contacts) and marked losing copies `Inactive` with `duplicate_of_account` linked to the survivor.
- **False-positive guards:** Blocked cross-state and conflicting-street matches so *Amberly Manor* (Hudson, OH) did not match Juniper Point's *Amberly Manor* in Colorado Springs, and *Bellhaven at Union Square* (`118 Union Square Dr`) did not merge with Juniper Point's *Union Square Senior Living* (`240 Market St`). Both lookalikes are surfaced inside the review UI as a warning for the reviewer.
- **Other cleanup:** Matched *Ashtabula* (`PO Box 517`) via phone + Administrator contact to update its physical street address, fixed *Portsmouth*'s transposed ZIP (`45626` -> `45662`), updated 3 rebrands (*Sunny Acres*, *Riverbend Manor*, *Chesterton Senior Commons*), mapped website care badges to the CRM's `care_type` picklist, and marked *Alliance* and *Coldwater* `Needs Review` instead of blindly marking them `Inactive`.
- **Intentional rejection:** Rejected the minor spelling tweak on *Bellhaven Health Care Center of Ashland* ("Health Care Center" vs. "Healthcare Centre") to avoid unnecessary CRM churn, and verified re-runs suppress it cleanly.

## Daily Schedule & Scaling

- Daily schedule configs are included at `schedule/daily_sync.yml` (ready to drop into `.github/workflows/` for a `06:00 UTC` daily cron) and `schedule/crontab.example`.
- To scale this across hundreds of senior-care operators in production: back the queue with Postgres, send a daily Slack digest of newly flagged items, and split scraping into modular adapters (preferring sitemaps or location APIs over full-site crawls, and using headless/search-index fallbacks only on sites behind CAPTCHAs or WAFs).
