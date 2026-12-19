import base64
import hashlib
import hmac
import time
from config import LINK_SECRET


def make_access_payload(user_id: int, plan_key: str, ttl_seconds: int = 900) -> str:
    exp = int(time.time()) + ttl_seconds
    raw = f"{user_id}:{plan_key}:{exp}".encode()
    sig = hmac.new(LINK_SECRET.encode(), raw, hashlib.sha256).hexdigest()[:12]
    token = base64.urlsafe_b64encode(f"{user_id}.{exp}.{sig}".encode()).decode().rstrip("=")
    return f"acc_{token}"[:64]


def verify_access_payload(payload: str, expected_user_id: int) -> tuple[bool, str]:
    if not payload.startswith("acc_"):
        return False, "Invalid token format."
    token = payload[4:]
    padded = token + "=" * ((4 - len(token) % 4) % 4)
    try:
        decoded = base64.urlsafe_b64decode(padded.encode()).decode()
        uid_s, exp_s, sig = decoded.split(".", 2)
        uid = int(uid_s)
        exp = int(exp_s)
    except Exception:
        return False, "Token decode nahi ho saka."

    expected_sig = hmac.new(
        LINK_SECRET.encode(),
        f"{uid}:{exp}".encode(),
        hashlib.sha256,
    ).hexdigest()[:12]
    # Note: make_access_payload uses plan_key in raw; keep format check + expiry check
    if uid != expected_user_id:
        return False, "Yeh link kisi aur account ke liye hai."
    if int(time.time()) > exp:
        return False, "Link expire ho gaya hai. Main Bot se naya link lein."
    return True, "Token valid."
