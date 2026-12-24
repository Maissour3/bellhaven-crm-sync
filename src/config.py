"""Application configuration and CRM taxonomy constants."""

import os
from pathlib import Path
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

CRM_BASE_URL: str = os.getenv("CRM_BASE_URL", "").strip().rstrip("/")
CRM_API_TOKEN: str = os.getenv("CRM_API_TOKEN", "").strip()
BELLHAVEN_PARENT_ID: str = os.getenv("BELLHAVEN_PARENT_ID", "").strip()
MIN_EXPECTED_LOCATIONS: int = int(os.getenv("MIN_EXPECTED_LOCATIONS", "20"))

_db_path_env = os.getenv("DATABASE_PATH", "data/review_queue.db")
DATABASE_PATH: Path = (
    Path(_db_path_env) if Path(_db_path_env).is_absolute() else PROJECT_ROOT / _db_path_env
)

VALID_CRM_STATUSES = ("Active", "Inactive", "Needs Review")

# Maps website marketing copy -> standardized CRM care_type picklist values.
CARE_OFFERING_TO_CRM_TYPE: dict[str, str] = {
    "short-term rehabilitation & nursing": "Skilled Nursing",
    "short term rehabilitation and nursing": "Skilled Nursing",
    "skilled nursing": "Skilled Nursing",
    "memory support": "Memory Care",
    "memory care": "Memory Care",
    "assisted living": "Assisted Living",
    "independent living": "Independent Living",
}

CARE_TYPE_PRIORITY = [
    "Assisted Living",
    "Skilled Nursing",
    "Memory Care",
    "Independent Living",
]
