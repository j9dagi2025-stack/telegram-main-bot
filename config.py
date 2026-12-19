import os

BOT_TOKEN = os.environ["BOT_TOKEN"]
CONTENT_BOT_USERNAME = os.environ["CONTENT_BOT_USERNAME"].lstrip("@")
SUPPORT_URL = os.environ.get("SUPPORT_URL", "https://t.me/your_support_username")

MONGO_URI = os.environ["MONGO_URI"]
MONGO_DB_NAME = os.environ.get("MONGO_DB_NAME", "telegram_bot_system")
LINK_SECRET = os.environ["LINK_SECRET"]

raw_admins = os.environ.get("ADMIN_IDS", "")
ADMIN_IDS = {int(x.strip()) for x in raw_admins.split(",") if x.strip().isdigit()}

DEFAULT_UPI_ID = os.environ.get("UPI_ID", "yourname@upi")
