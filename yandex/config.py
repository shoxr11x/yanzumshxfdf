import os
from dotenv import load_dotenv
from pathlib import Path

env_path = Path(__file__).resolve().parent / ".env"
load_dotenv(env_path)


UZUM_API_KEY = (os.getenv("UZUM_API_KEY") or "").strip() or None  # опционально — пользователи вводят сами
TELEGRAM_TOKEN = (os.getenv("TELEGRAM_TOKEN") or "").strip() or None
CHAT_ID_RAW = (os.getenv("CHAT_IDS") or os.getenv("CHAT_ID") or "").strip() or None
TELEGRAM_BOT_USERNAME = (
    (os.getenv("TELEGRAM_BOT_USERNAME") or "").strip().lstrip("@") or None
)

try:
    SHOP_ID = int(os.getenv("SHOP_ID", "100657"))
except ValueError as e:
    raise RuntimeError("SHOP_ID в .env должен быть целым числом") from e

BASE_URL = (
    os.getenv("UZUM_BASE_URL") or "https://api-seller.uzum.uz/api/seller-openapi"
).rstrip("/")

POLL_SECONDS = max(5, int(os.getenv("POLL_SECONDS", "10")))
REQUEST_TIMEOUT = float(os.getenv("REQUEST_TIMEOUT", "30"))

UZUM_RETRY_MAX = max(0, int(os.getenv("UZUM_RETRY_MAX", "6")))
UZUM_RETRY_BASE_SEC = float(os.getenv("UZUM_RETRY_BASE_SEC", "1.2"))
ORDER_PAGE_DELAY_SEC = float(os.getenv("ORDER_PAGE_DELAY_SEC", "0.4"))
GET_ORDER_CONCURRENCY = max(1, int(os.getenv("GET_ORDER_CONCURRENCY", "2")))

ERROR_NOTIFY_COOLDOWN_SEC = int(os.getenv("ERROR_NOTIFY_COOLDOWN_SEC", "300"))

MAX_ORDER_PAGES = max(1, int(os.getenv("MAX_ORDER_PAGES", "30")))
ORDER_PAGE_SIZE = max(1, min(50, int(os.getenv("ORDER_PAGE_SIZE", "50"))))
ORDERS_LIST_PAGE_SIZE = max(5, min(50, int(os.getenv("ORDERS_LIST_PAGE_SIZE", "18"))))

DATABASE_PATH = Path(
    os.getenv("DATABASE_PATH", str(Path(__file__).resolve().parent / "uzum.db"))
)
if not DATABASE_PATH.is_absolute():
    DATABASE_PATH = (Path(__file__).resolve().parent / DATABASE_PATH).resolve()

PICKUP_OVERDUE_ENABLED = os.getenv("PICKUP_OVERDUE_ENABLED", "1").strip().lower() not in (
    "0", "false", "no", "off",
)
PICKUP_REMINDER_COOLDOWN_SEC = int(
    os.getenv("PICKUP_REMINDER_COOLDOWN_SEC", str(24 * 3600))
)


def get_notify_chat_ids():
    """Возвращает список chat_id из .env (для обратной совместимости)."""
    if not CHAT_ID_RAW:
        return []
    return [int(x.strip()) for x in CHAT_ID_RAW.split(",")]


def validate_config():
    if not TELEGRAM_TOKEN:
        raise RuntimeError("В .env нужен TELEGRAM_TOKEN")
    # UZUM_API_KEY и CHAT_ID теперь опциональны — пользователи вводят сами через бота