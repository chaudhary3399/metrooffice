"""Loads environment variables and route configuration settings."""
import os
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

VERIFY_TOKEN = os.getenv("VERIFY_TOKEN", "")
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
WHATSAPP_TOKEN = os.getenv("WHATSAPP_TOKEN", "")
PHONE_NUMBER_ID = os.getenv("PHONE_NUMBER_ID", "")
GRAPH_API_VERSION = os.getenv("GRAPH_API_VERSION", "v21.0")
# Which payment provider to use for new bookings: "phonepe" or "razorpay".
PAYMENT_PROVIDER = os.getenv("PAYMENT_PROVIDER", "phonepe").strip().lower()
RAZORPAY_PAYMENT_LINK = os.getenv("RAZORPAY_PAYMENT_LINK", "")
RAZORPAY_KEY_ID = os.getenv("RAZORPAY_KEY_ID", "")
RAZORPAY_KEY_SECRET = os.getenv("RAZORPAY_KEY_SECRET", "")
RAZORPAY_WEBHOOK_SECRET = os.getenv("RAZORPAY_WEBHOOK_SECRET", "")
RAZORPAY_CALLBACK_URL = os.getenv(
    "RAZORPAY_CALLBACK_URL", "https://metrooffice-api.onrender.com/razorpay/return"
)
CASH_FARE_RUPEES = int(os.getenv("CASH_FARE_RUPEES", "99"))
ONLINE_DISCOUNT_PERCENT = int(os.getenv("ONLINE_DISCOUNT_PERCENT", "10"))
ONLINE_FARE_RUPEES = os.getenv("ONLINE_FARE_RUPEES", "").strip()
PHONEPE_CLIENT_ID = os.getenv("PHONEPE_CLIENT_ID", "")
PHONEPE_CLIENT_SECRET = os.getenv("PHONEPE_CLIENT_SECRET", "")
PHONEPE_CLIENT_VERSION = os.getenv("PHONEPE_CLIENT_VERSION", "1")
PHONEPE_AUTH_BASE_URL = os.getenv("PHONEPE_AUTH_BASE_URL", "https://api-preprod.phonepe.com/apis/pg-sandbox")
PHONEPE_BASE_URL = os.getenv("PHONEPE_BASE_URL", "https://api-preprod.phonepe.com/apis/pg-sandbox")
PHONEPE_REDIRECT_URL = os.getenv("PHONEPE_REDIRECT_URL", "")
# Username/password configured in PhonePe Dashboard > Developer Settings > Webhooks; used to verify inbound callbacks.
PHONEPE_WEBHOOK_USERNAME = os.getenv("PHONEPE_WEBHOOK_USERNAME", "")
PHONEPE_WEBHOOK_PASSWORD = os.getenv("PHONEPE_WEBHOOK_PASSWORD", "")
BUSINESS_NAME = os.getenv("BUSINESS_NAME", "MetroOffice Shuttle")
WHATSAPP_CONTACT_NUMBER = os.getenv("WHATSAPP_CONTACT_NUMBER", "")
ADMIN_NOTIFICATION_PHONES = [
    phone.strip()
    for phone in os.getenv("ADMIN_NOTIFICATION_PHONES", "").split(",")
    if phone.strip()
]
SUPPORT_EMAIL = os.getenv("SUPPORT_EMAIL", "")
GIT_TOKEN = os.getenv("GIT_TOKEN", "")
SERVICE_START_HOUR = int(os.getenv("SERVICE_START_HOUR", "7"))
SERVICE_END_HOUR = int(os.getenv("SERVICE_END_HOUR", "21"))
DATABASE_URL = os.getenv("DATABASE_URL", "")
BOOKING_STORAGE = os.getenv("BOOKING_STORAGE", "json").strip().lower()
ROUTES_FILE = PROJECT_ROOT / "config" / "routes.yaml"
DATA_DIR = PROJECT_ROOT / "data"
SEAT_DIR = DATA_DIR / "seat_inventory"
BOOKINGS_FILE = DATA_DIR / "bookings.json"
CUSTOMERS_FILE = DATA_DIR / "customers.json"
SESSIONS_FILE = DATA_DIR / "sessions.json"
