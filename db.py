from datetime import datetime, timezone
from pymongo import MongoClient
from config import DEFAULT_UPI_ID, MONGO_DB_NAME, MONGO_URI

_client = MongoClient(MONGO_URI)
db = _client[MONGO_DB_NAME]

users_col = db["users"]
plans_col = db["plans"]
settings_col = db["settings"]
demos_col = db["demos"]
used_screenshots_col = db["used_screenshots"]
broadcast_jobs_col = db["broadcast_jobs"]
content_items_col = db["content_items"]


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def ensure_indexes():
    users_col.create_index("user_id", unique=True)
    users_col.create_index([("status", 1), ("revoked", 1), ("expires_at", 1)])
    used_screenshots_col.create_index("file_hash", unique=True)
    content_items_col.create_index([("plan_key", 1), ("code", 1)])


def seed_defaults():
    ensure_indexes()
    defaults = {
        "upi_id": DEFAULT_UPI_ID,
        "qr_file_id": "",
        "offer_text": "",
        "offer_active": "0",
        "default_demo_ttl": "60",
    }
    for k, v in defaults.items():
        settings_col.update_one({"key": k}, {"$setOnInsert": {"value": v}}, upsert=True)

    seed_plans = [
        {"plan_key": "basic", "name": "Basic Plan (7 Days)", "price": "₹199", "days": 7, "active": 1},
        {"plan_key": "pro", "name": "Pro Plan (30 Days)", "price": "₹499", "days": 30, "active": 1},
        {"plan_key": "vip", "name": "VIP Plan (90 Days)", "price": "₹999", "days": 90, "active": 1},
    ]
    for p in seed_plans:
        plans_col.update_one({"plan_key": p["plan_key"]}, {"$setOnInsert": p}, upsert=True)


def get_setting(key: str, default: str = "") -> str:
    doc = settings_col.find_one({"key": key})
    return doc.get("value", default) if doc else default


def set_setting(key: str, value: str):
    settings_col.update_one({"key": key}, {"$set": {"value": value}}, upsert=True)


def upsert_user(user_id: int, full_name: str, username: str | None):
    users_col.update_one(
        {"user_id": user_id},
        {
            "$set": {"full_name": full_name, "username": username or ""},
            "$setOnInsert": {
                "plan_key": None,
                "status": "none",
                "revoked": 0,
                "expires_at": None,
                "reminded_24h": 0,
                "updated_at": now_utc(),
            },
        },
        upsert=True,
    )
